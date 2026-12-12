"""按章节分段渲染 + 只重编改动章节。

问题：现在 render 阶段是**整条重编码**（底片 xfade → 叠加层 → mux）。30 秒片要 20-35 秒，
改一句稿子也得整条重来。

做法：把成片的**画面**按章节切段，每段单独走一遍"底片 + 叠加"，最后用
`-f concat -c copy` 拼起来（各段编码参数完全一致、GOP 闭合，所以拼接不解码不重编）。
音频不切：整条 mix.wav 在最后 mux 一次，音画同步由"分段帧数之和 == 整片帧数"保证。

    底片（整片）   = xfade(镜头…)                          ← 参照物
    底片（第 i 段） = xfade(该段涉及的镜头…) → trim 到该段   ← 同一批片段，同一套转场
    成片（第 i 段） = 底片 + 卡片/字幕/进度条/装饰/水印       ← 时间整体平移 -seg.start
    成片            = concat(各段, -c copy) → mux(整条音轨)

切点策略（见 plan_segments）：
  * 章节之间画面有 `fadeblack` 黑场（visuals 在章节首镜上打 `chapter_start`），
    切点取黑场**正中**：两侧都是纯黑，肉眼看不出接缝。
  * 切点同时对齐"帧边界"和 ASS 的 0.01s 时间基（每 0.1s 有一个这样的点，30fps），
    这样逐段裁 ASS 时 Start/End 减去 seg.start 是精确的，不产生 10ms 级字幕抖动。
  * 没有章节（或没有黑场）→ 按目标时长 25-35s 均分。

时间偏移：render_final 吃的是绝对时间，这里喂给它"段内偏移后的副本"：
  * 镜头：底片按段 render + trim，段内时间天然从 0 开始；
  * 卡片/文字层：Overlay 的 start/end（以及多帧 _schedule）整体平移 -seg.start；
    跨段进来的叠加层把 start 夹到 0 并把入场动画置 none（入场动画在上一段已经播完）；
  * 字幕：不重建 ASS（重建会让字号/布局跟整片不一致），而是按 Dialogue 起止时间
    裁整片的 ASS —— 只改事件的 Start/End，事件体里的 \\t / 卡拉 OK 标签是相对事件起点的，
    一个字都不动。跨切点的事件把 Start 夹到 0（黑场里，肉眼不可见，报告里有量化）。

进度条：跨全片的，段内画的时候把"该段在整条里的起点"喂进去（bar_from/bar_total）。

缓存：segment_key = 该段全部输入的 sha1（镜头片段文件 + 叠加 PNG + 该段 ASS 文本 +
画幅/帧率/风格/帧数 + 编码参数版本）。改一句稿子只有那一章的 key 变。

兜底：任何一段失败（渲染/拼接/帧数校验）→ 整条退回 render.py 的整段渲染路径，
返回 {"fallback": True}，绝不出半条片子。

注：本模块**不改** render.py / pipeline.py / visuals.py / subtitles.py。为了和整片路径
像素级对齐，几何/装饰/字体等纯函数直接从 render 里 import（只读不改），只有"合成图"
这一段是按 render_final 复刻的（因为要多一个进度条全局偏移参数），复刻处都有 `# =render_final` 标记。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from PIL import Image

from . import cache as _cache
from . import render as _r
from .config import ASSETS, Style, resolve_style
from .models import Overlay, Plan, Shot

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"

# 编码参数版本：改了下面的 ENC_* 就 +1，让老缓存自然失效
ENC_VERSION = "seg-v1"
MIN_SEG_SEC = 1.5          # 单段最短 1.5s：比这更短的段没有意义（缓存粒度、开销都不划算）
TARGET_SEG_MIN = 25.0
TARGET_SEG_MAX = 35.0
TARGET_SEG_IDEAL = 30.0

_SHA1_MEMO: dict[tuple[str, int, int], str] = {}


def _cpu() -> float:
    """本进程所有子进程累计 CPU 秒（ffmpeg 的活都在这），用于负载无关的耗时对比。"""
    import resource
    u = resource.getrusage(resource.RUSAGE_CHILDREN)
    return u.ru_utime + u.ru_stime


# ---------------------------------------------------------------- 小工具

def _run(cmd: list[str], *, desc: str, check: bool = True) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True)
    if check and p.returncode != 0:
        tail = (p.stderr or "")[-1800:]
        raise RuntimeError(f"ffmpeg 失败（{desc}）:\n{' '.join(cmd)}\n{tail}")
    return p.stderr or ""


def _sha1_file(path: str | Path) -> str:
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return ""
    key = (str(p), st.st_size, int(st.st_mtime))
    hit = _SHA1_MEMO.get(key)
    if hit:
        return hit
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    _SHA1_MEMO[key] = h.hexdigest()
    return _SHA1_MEMO[key]


def _sha1_text(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _as_style(style, plan: Plan | None = None) -> Style:
    """Style 对象 / 风格 key / None（取 plan.style）都吃。"""
    if isinstance(style, Style):
        return style
    if style:
        return resolve_style(str(style))
    return resolve_style((plan.style if plan is not None else None) or "knowledge")


def _probe_frames(path: str | Path) -> int:
    out = subprocess.run([FFPROBE, "-v", "error", "-count_frames", "-select_streams", "v:0",
                          "-show_entries", "stream=nb_read_frames",
                          "-of", "default=nw=1:nk=1", str(path)],
                         capture_output=True, text=True, check=True).stdout.strip()
    try:
        return int(out)
    except ValueError:
        return 0


def duration_of(path: str | Path) -> float:
    return _r.duration_of(path)


def _enc_args(fps: int) -> list[str]:
    """所有段共用的编码参数（拼接 -c copy 的前提：完全一致 + GOP 闭合）。"""
    gop = max(1, int(round(fps * 2)))
    return [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
        "-profile:v", "high", "-pix_fmt", "yuv420p",
        "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
        # 关闭 open-gop：每个 GOP 自闭合，第一帧就是 IDR，段与段之间没有跨段参考
        "-x264-params", "open-gop=0:force-cfr=1",
        "-r", str(fps),
    ]


# ---------------------------------------------------------------- 时间轴（复刻 render_base）

def transition_seconds(shots: list[Shot], style: Style) -> float:
    """与 render_base 里的 T 完全同一条公式（含 cut 风格返回 0）。"""
    if style.transition == "cut" or len(shots) < 2:
        return 0.0
    return max(0.16, min(style.transition_seconds, min(s.duration for s in shots) * 0.45))


def _td_for(k: int, shots: list[Shot], base_t: float) -> float:
    if k <= 0 or base_t <= 0:
        return 0.0
    if shots[k].params.get("chapter_start"):
        return min(0.5, max(0.28, base_t * 1.5))
    return base_t


def timeline(plan: Plan, style: Style | None = None) -> dict:
    """整片底片的时间轴：镜头 PTS 起点、每段转场时长、总帧数。

    完全复刻 render_base 的 xfade 语义：
      * 转场会把总长压短 (n-1)*td，所以先把差值补到最后一镜（render_base 用均匀 T0 估）；
      * 第 k 镜在输出时间轴上的起点 = 前一镜起点 + 前一镜时长 - 本次转场时长。
    """
    style = _as_style(style, plan)
    shots = [Shot(s.kind, float(s.start), float(s.end), s.src, dict(s.params or {}))
             for s in (plan.shots or [])]
    if not shots:
        return {"shots": [], "starts": [], "tds": [], "total": 0.0,
                "frames": 0, "base_t": 0.0, "duration": float(plan.duration or 0.0)}
    fps = int(plan.fps or 30)
    target = float(plan.duration or 0.0)

    # =render_base：先补时长（xfade 压短的部分补到最后一镜）
    if target and len(shots) > 1 and style.transition != "cut":
        t0 = max(0.16, min(style.transition_seconds, min(s.duration for s in shots) * 0.45))
        total_now = sum(s.duration for s in shots) - (len(shots) - 1) * t0
        delta = target - total_now
        if delta > 0.02:
            last = shots[-1]
            shots[-1] = Shot(last.kind, last.start, last.end + delta, last.src, dict(last.params))

    base_t = transition_seconds(shots, style)
    tds = [0.0] + [_td_for(k, shots, base_t) for k in range(1, len(shots))]
    # render_base 里 acc 是"累计时长"，off = max(0, acc - td)；镜头真实起点就是 off，
    # 所以这里同时跟踪 acc 和 starts（两者只在"上一镜比转场还短"的畸形 plan 里才会分叉）
    starts = [0.0]
    acc = shots[0].duration
    for k in range(1, len(shots)):
        off = max(0.0, acc - tds[k])
        starts.append(off)
        acc = acc + shots[k].duration - tds[k]
    total = starts[-1] + shots[-1].duration

    # 整片帧数：render_final 用 -t plan.duration 出片，所以帧数 = round(duration*fps)
    frames = int(round((target or total) * fps))
    return {"shots": shots, "starts": starts, "tds": tds, "total": total,
            "frames": frames, "base_t": base_t, "duration": float(target or total),
            "fps": fps}


# ---------------------------------------------------------------- 切点

def _snap(t: float, fps: int, lo: float | None = None, hi: float | None = None) -> tuple[int, float]:
    """把切点吸附到"帧边界 + ASS 0.01s 时间基"上，且落在 [lo, hi] 里；返回 (frame, seconds)。

    为什么两样都要对齐：
      * 帧边界 → 段帧数整数、concat -c copy 后总帧数 == 整片帧数（音画不走样）；
      * 0.01s → 裁 ASS 时 Start/End 减去 seg.start 是精确的（ASS 只到厘秒）。
    30fps 下每 0.1s（3 帧）就有一个同时满足的点，黑场够宽，够挑。
    """
    def cs_ok(tt: float) -> bool:
        v = tt * 100.0
        return abs(v - round(v)) < 1e-6

    f_lo = int(math.floor((lo if lo is not None else t - 0.3) * fps - 1e-9))
    f_hi = int(math.ceil((hi if hi is not None else t + 0.3) * fps + 1e-9))
    best: tuple[tuple[int, float], int, float] | None = None
    for f in range(max(1, f_lo), f_hi + 1):
        tt = f / fps
        if lo is not None and tt < lo - 1e-9:
            continue
        if hi is not None and tt > hi + 1e-9:
            continue
        score = (0 if cs_ok(tt) else 1, abs(tt - t))
        if best is None or score < best[0]:
            best = (score, f, tt)
    if best is None:            # 区间太窄：退成"最近的帧"，ASS 时间会有 <5ms 误差
        f = max(0, int(round(t * fps)))
        return f, f / fps
    return best[1], best[2]


def _chapter_cuts(tl: dict, chapters: list | None) -> list[dict]:
    """章节黑场（fadeblack）正中的切点列表。"""
    shots, starts, tds = tl["shots"], tl["starts"], tl["tds"]
    fps = tl["fps"]
    cands: list[dict] = []
    for k in range(1, len(shots)):
        if not shots[k].params.get("chapter_start"):
            continue
        td = tds[k]
        if td <= 0.02:
            continue
        center = starts[k] + td / 2.0
        if center <= 0.0 or center >= tl["total"]:
            continue
        # 允许在黑场里挪动，但别挪出"接近全黑"的那一小段
        slack = min(td * 0.35, 0.10)
        lo = max(1.0 / fps, center - slack)
        hi = min(tl["total"] - 1.0 / fps, center + slack)
        if hi <= lo:
            lo, hi = center - 0.5 / fps, center + 0.5 / fps
        f, tt = _snap(center, fps, lo, hi)
        cands.append({"frame": f, "at": tt, "center": center, "shot": k,
                      "dropped": abs(tt - center)})
    # 同一时间轴上的重复/过近切点去掉（<1.5s 的段没有意义）
    cands.sort(key=lambda c: c["frame"])
    out: list[dict] = []
    for c in cands:
        if out and (c["frame"] - out[-1]["frame"]) < int(1.5 * fps):
            continue
        out.append(c)
    if chapters:
        wanted = len([c for c in chapters]) - 1
        if len(out) != wanted:
            for c in out:
                c["note"] = f"章节边界 {wanted} 个，可用黑场 {len(out)} 个"
    return out


def _duration_cuts(tl: dict) -> list[dict]:
    """没有章节黑场时：按目标时长 25-35s 均分。"""
    fps, frames, total = tl["fps"], tl["frames"], tl["total"]
    if total <= TARGET_SEG_MAX or frames <= 0:
        return []
    n = max(1, int(round(total / TARGET_SEG_IDEAL)))
    if total / n > TARGET_SEG_MAX:
        n += 1
    cuts = []
    for j in range(1, n):
        t = total * j / n
        f, tt = _snap(t, fps, max(1.0 / fps, t - 0.5), min(total - 1.0 / fps, t + 0.5))
        cuts.append({"frame": f, "at": tt, "center": t, "shot": None, "dropped": abs(tt - t)})
    return cuts


def _frame_at(tl: dict, t: float) -> int:
    return max(0, min(tl["frames"], int(round(t * tl["fps"]))))


def _chain_index(tl: dict, a_t: float, b_t: float) -> list[int]:
    """窗口 [a_t, b_t] 在输出时间轴上碰到的镜头下标（连续区间，含跨段转场的两镜）。"""
    shots, starts = tl["shots"], tl["starts"]
    n = len(shots)
    if not n:
        return []
    first = None
    for k in range(n):
        if starts[k] + shots[k].duration > a_t + 1e-6:
            first = k
            break
    if first is None:
        return []
    last = first
    for k in range(first, n):
        if starts[k] < b_t - 1e-6:
            last = k
    return list(range(first, last + 1))


def plan_segments(plan: Plan, chapters: list | None = None,
                  *, style: Style | None = None) -> list[dict]:
    """把整片切成段落，返回每段的元信息（不含渲染产物）。

    切点：章节 fadeblack 黑场正中（帧边界 + ASS 厘秒都对齐）；没有章节就按 25-35s 均分。
    """
    style = _as_style(style, plan)
    tl = timeline(plan, style)
    fps = tl["fps"]
    total_frames = tl["frames"]
    if not tl["shots"] or total_frames <= 0:
        return []

    cuts = _chapter_cuts(tl, chapters)
    source = "chapter_fadeblack"
    if not cuts:
        cuts = _duration_cuts(tl)
        source = "duration"
    # 段太短没意义（畸形 plan 里片头可能只挂了一个 0.06s 的空镜，会让切点落在第 1 帧）
    min_frames = int(round(min(MIN_SEG_SEC, total_frames / 3.0) * fps))
    cuts = [c for c in cuts if min_frames <= c["frame"] <= total_frames - min_frames]

    bounds = [0] + [c["frame"] for c in cuts] + [total_frames]
    segs: list[dict] = []
    for i in range(len(bounds) - 1):
        a, b = bounds[i], bounds[i + 1]
        if b - a <= 0:
            continue
        a_t, b_t = a / fps, b / fps
        lines = [j for j, ln in enumerate(plan.lines or [])
                 if ln.end > a_t + 1e-6 and ln.start < b_t - 1e-6]
        # 该段涉及的镜头（含跨段转场的两镜）：按**输出时间轴**判是否与窗口相交
        chain = _chain_index(tl, a_t, b_t)
        cut = cuts[i - 1] if 0 < i <= len(cuts) else None
        seg = {
            "index": i,
            "start": round(a_t, 6),
            "end": round(b_t, 6),
            "frame_start": a,
            "frame_end": b,
            "frames": b - a,
            "duration": round((b - a) / fps, 6),
            "lines": lines,
            "chain": chain,
            "cut_from": (dict(cut) if cut else None),
            "key": "",
            "cut_source": source,
        }
        seg["key"] = _plan_key(plan, style, seg, tl)
        segs.append(seg)
    return segs


def _plan_key(plan: Plan, style: Style, seg: dict, tl: dict) -> str:
    """plan 级内容 key（纯内存，不碰文件）：稿子/镜头/画幅/风格。

    渲染时真正的 key 由 segment_key() 用文件 sha1 重算（更严），这个 key 只用于
    "计划表"里肉眼比对哪一章变了。
    """
    lines = []
    for j in seg["lines"]:
        ln = plan.lines[j]
        lines.append([j, ln.text, round(ln.start, 3), round(ln.end, 3), ln.kind])
    shots = []
    for k in seg["chain"]:
        s = tl["shots"][k]
        shots.append([k, s.kind, str(s.src or ""), round(s.duration, 3),
                      json.dumps(s.params or {}, sort_keys=True, default=str)])
    raw = json.dumps({"v": ENC_VERSION, "lines": lines, "shots": shots,
                      "w": plan.width, "h": plan.height, "fps": plan.fps,
                      "style": style.key, "frames": [seg["frame_start"], seg["frame_end"]]},
                     ensure_ascii=False, sort_keys=True)
    return _sha1_text(raw)[:16]


# ---------------------------------------------------------------- 段内镜头链

def _chain_for(plan: Plan, seg: dict, tl: dict) -> dict:
    """该段的镜头子链：起点、每段转场、trim 位置（都相对子链本地时间）。

    子链 = 该段窗口 [start, end] 碰到的所有镜头（跨黑场的两镜都在内），
    这样 xfade 的偏移和整片完全一样，画面逐帧可对。
    """
    fps = tl["fps"]
    idx = seg["chain"]
    if not idx:
        return {}
    shots = [tl["shots"][k] for k in idx]
    tds = [0.0] + [tl["tds"][k] for k in idx[1:]]
    local0 = tl["starts"][idx[0]]
    # 子链本地第 0 帧对应整片第几帧
    local0_frame = _frame_at(tl, local0)
    start_frame = max(0, seg["frame_start"] - local0_frame)
    end_frame = start_frame + seg["frames"]
    # 亚帧相位：整片时间轴上"这一镜的起点"往往不落在帧边界上（如 13.27s*30=398.1），
    # 子链从 0 开始时那 0.1 帧相位就丢了 → 转场混合权重会差几个百分点（黑场最明显）。
    # 取最近的帧相位（±0.5 帧内，可能为负）补回去；链尾 setpts=PTS-STARTPTS 会把负相位归零，
    # 所以 trim 的帧号映射不受影响。
    phase = (local0 * fps) % 1.0
    d_frames = phase - round(phase)
    delta = d_frames / fps if abs(d_frames) > 1e-3 else 0.0
    return {"shots": shots, "tds": tds, "local0": local0, "delta": delta,
            "start_frame": start_frame, "end_frame": end_frame,
            "frames": seg["frames"]}


def _render_chain(chain: dict, clips: list[Path], out: Path, *, w: int, h: int, fps: int,
                  style: Style, duration: float) -> Path:
    """渲染该段的底片（不含音频）：复刻 render_base 的 xfade 链 + 帧精确裁剪。

    与 render_base 的差别只有两点，都是必须的：
      1) 每段转场时长按整片算好的 tds 传进来（不能重算：render_base 用"本批镜头最短
         时长"归一，段内镜头集不同 → T 会变 → 时间轴对不上）；
      2) 尾部 trim 到帧号 + tpad 兜底（链比目标短 1-2 帧时克隆末帧，保证段帧数精确，
         总帧数 == 整片帧数，音频不漂移）。
    """
    if not clips:
        raise RuntimeError(f"段内没有可渲染的镜头（{out.name}）")
    if len(clips) == 1:
        fc = (f"[0:v]trim=start_frame={chain['start_frame']},"
              f"tpad=stop_mode=clone:stop_duration=2,"
              f"trim=end_frame={chain['frames']},setpts=PTS-STARTPTS,"
              f"format=yuv420p[out]")
        inputs = ["-i", str(clips[0])]
    else:
        inputs = []
        for c in clips:
            inputs += ["-i", str(c)]
        trans = _r.XCUT.get(style.transition, "fade") if style.transition != "cut" else "fade"
        delta = float(chain.get("delta") or 0.0)
        # =render_base：chapter_start 的镜头用 fadeblack
        parts: list[str] = []
        acc = chain["shots"][0].duration
        if abs(delta) > 1e-9:
            # 把子链整体挪 delta，让每段转场的偏移保留整片时间轴上的亚帧相位
            parts.append(f"[0:v]setpts=PTS{delta:+.6f}/TB[s0]")
            cur = "[s0]"
        else:
            cur = "[0:v]"
        for k in range(1, len(clips)):
            tr = "fadeblack" if chain["shots"][k].params.get("chapter_start") else trans
            td = chain["tds"][k]
            off = max(0.0, max(0.0, acc - td) + delta)
            label = f"[x{k}]"
            parts.append(f"{cur}[{k}:v]xfade=transition={tr}:duration={td:.3f}:"
                         f"offset={off:.3f}{label}")
            cur = label
            acc = acc + chain["shots"][k].duration - td
        parts.append(f"{cur}trim=start_frame={chain['start_frame']},"
                     f"tpad=stop_mode=clone:stop_duration=2,"
                     f"trim=end_frame={chain['frames']},setpts=PTS-STARTPTS,"
                     f"format=yuv420p[out]")
        fc = ";".join(parts)

    cmd = [FFMPEG, "-y", "-v", "error", *inputs, "-filter_complex", fc,
           "-map", "[out]", "-an", *_enc_args(fps),
           "-frames:v", str(chain["frames"]), "-t", f"{duration:.6f}", str(out)]
    _run(cmd, desc=f"segment base {out.name}")
    return out


# ---------------------------------------------------------------- 叠加层（段内）

def _overlay_frames(o: Overlay) -> list[Path]:
    """render_final 认的多帧序列（数字滚动/逐条点亮）。"""
    frames = [Path(f) for f in (o.data.get("_frames") or [])]
    return [f for f in frames if f.exists()]


def _shift_overlays(overlays: list[tuple[Overlay, Path]], start: float, end: float
                    ) -> list[tuple[Overlay, Path]]:
    """平移 + 裁剪到段内窗口，返回可直接喂给合成器的 (Overlay, png) 列表。

    * 和段完全不相交的丢掉（省一路 overlay 滤镜）；
    * 多帧序列（`_frames` + `_schedule`）的 schedule 必须一起平移；
    * 从上一段跨进来的：start 夹到 0、入场动画置 none（动画已经播完，不重播；也避免
      overlay 输入拿负时间戳），多帧的丢掉已经播完的帧、只留"段首正在显示"的那一帧起；
      只有 drift（相位连续的浮动）保留原始负 start，位置才不跳；
    * 段末**不夹** end：合成器用 win_e 算淡出时刻，夹了会让叠加层在段尾提前淡出（实测可见：
      keypoint 卡片在段尾提前 1.6s 变淡）。只有当淡出点已经落在本段之外时，才把 end 收到段末。
    """
    out: list[tuple[Overlay, Path]] = []
    seg_len = max(0.0, end - start)
    for o, png in overlays:
        if o.end <= start + 1e-6 or o.start >= end - 1e-6:
            continue
        ns, ne = o.start - start, o.end - start
        data = dict(o.data or {})
        frames = list(o.data.get("_frames") or [])
        sched = [float(x) - start for x in (o.data.get("_schedule") or [])]
        anim = o.animation or "fade"
        if ns < 0:
            if anim == "drift":
                pass                        # 相位要连续，保留负 start
            else:
                anim = "none"               # 入场动画已经播完
                if str(png).lower().endswith(".webm"):
                    data["_webm_seek"] = round(-ns, 6)   # 动效视频要跳过已经播掉的一段
                ns = 0.0
                data["_cut_in"] = True       # 段首别再淡入一次（它本来就该是满不透明的）
                if frames and len(sched) == len(frames):
                    keep = 0
                    for k in range(len(sched)):
                        if sched[k] <= 1e-6:
                            keep = k
                    if keep:
                        frames, sched = frames[keep:], sched[keep:]
                    sched = [0.0] + sched[1:]
        if frames:
            data["_frames"] = frames
        if o.data.get("_schedule"):
            data["_schedule"] = sched
        if ne - 0.24 >= seg_len:
            # 淡出点本来就在本段之外（看不见）：把输入时长收到段末就好，别给 30s 的循环输入
            ne = seg_len + 0.3
        out.append((replace(o, start=round(ns, 6), end=round(ne, 6),
                            animation=anim, data=data), Path(png)))
    return out


# ---------------------------------------------------------------- 字幕（裁 ASS）

_TS_RE = re.compile(r"^(\d+):(\d{1,2}):(\d{1,2})(?:[.:](\d{1,3}))?$")


def _parse_ts(s: str) -> float | None:
    m = _TS_RE.match(s.strip())
    if not m:
        return None
    h, mi, se = int(m.group(1)), int(m.group(2)), int(m.group(3))
    frac = m.group(4) or "0"
    cs = int((frac + "00")[:2]) if len(frac) < 3 else int(frac)
    return h * 3600 + mi * 60 + se + cs / 100.0


def _fmt_ts(t: float) -> str:
    cs = int(round(max(0.0, t) * 100))
    h, cs = divmod(cs, 360000)
    mi, cs = divmod(cs, 6000)
    se, cs = divmod(cs, 100)
    return f"{h}:{mi:02d}:{se:02d}.{cs:02d}"


def slice_ass(ass_path: str | Path, start: float, end: float,
              out_path: str | Path) -> dict:
    """把整片 ASS 裁成 [start, end] 这一段（时间整体平移到 0）。

    只改事件的 Start/End 两个时间字段；事件体（\\t 动效、\\fad、卡拉 OK 标签、颜色标记）
    一个字都不动 —— 这些都是相对事件起点的，平移事件起点不影响它们。
    事件如果跨了切点，Start 夹到 0（报告里单独统计，实测落在黑场正中，看不出）。
    """
    src = Path(ass_path)
    txt = src.read_text(encoding="utf-8", errors="replace")
    keep: list[str] = []
    stats = {"events": 0, "kept": 0, "crossing": 0, "dropped": 0}
    for line in txt.splitlines():
        if not line.startswith(("Dialogue:", "Comment:")):
            keep.append(line)
            continue
        kind, rest = line.split(":", 1)
        # Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
        fields = rest.split(",", 9)
        fields[0] = fields[0].lstrip()
        if len(fields) < 10:
            keep.append(line)
            continue
        stats["events"] += 1
        t0 = _parse_ts(fields[1])
        t1 = _parse_ts(fields[2])
        if t0 is None or t1 is None:
            keep.append(line)
            continue
        a, b = t0 - start, t1 - start
        if b <= 0.0 or a >= (end - start) - 1e-9:
            stats["dropped"] += 1
            continue
        if a < 0.0:
            stats["crossing"] += 1
            a = 0.0
        if b > (end - start):
            b = end - start
        fields[1] = _fmt_ts(a)
        fields[2] = _fmt_ts(b)
        keep.append(f"{kind}: {','.join(fields)}")
        stats["kept"] += 1
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(keep) + "\n", encoding="utf-8")
    stats["sha1"] = _sha1_file(out)
    return stats


# ---------------------------------------------------------------- 合成（复刻 render_final）

def _compose(base: Path, out: Path, *, overlays: list[tuple[Overlay, Path]],
             ass: Path | None, w: int, h: int, fps: int, style: Style, duration: float,
             frames: int, watermark: str = "", sub_top: int | None = None,
             decor: bool | None = None, bar_from: float = 0.0, bar_total: float = 0.0,
             progress: bool | None = None) -> Path:
    """叠卡片 + 烧字幕 + 进度条 + 装饰 + 水印，一次编码。

    与 render_final 的差别只有进度条：跨全片的进度条按"本段在整条里的起点"换算，
    即 x = -w + w*clip((t + bar_from)/bar_total, 0, 1)。其余逐行复刻。
    """
    decor = True if decor is None else decor
    show_bar = (style.progress_bar if progress is None else bool(progress))
    bar_total = float(bar_total or duration)
    inputs: list[str] = ["-i", str(base)]
    filters: list[str] = []
    cur = "[0:v]"
    idx = 1

    for o, png in overlays:                                   # =render_final
        # Remotion 出的带 alpha 的 WebM：连续帧，直接叠（不要再套 fade/多帧逻辑）
        if str(png).lower().endswith(".webm"):
            cw, ch = _r._probe_wh(Path(png))
            if not cw or not ch:
                continue
            scale = min(1.0, (w * 0.86) / cw)
            tw, th = max(2, int(cw * scale)), max(2, int(ch * scale))
            x, y, _, _ = _r._card_geometry(o, w, h, tw, th, int(h * 0.06), sub_top)
            seek = float(o.data.get("_webm_seek") or 0.0)
            inputs += (["-ss", f"{seek:.3f}"] if seek > 1e-6 else []) + \
                      ["-c:v", "libvpx-vp9", "-i", str(png)]
            pts = "setpts=PTS-STARTPTS" if seek > 1e-6 else f"setpts=PTS+{o.start:.3f}/TB"
            filters.append(f"[{idx}:v]scale={tw}:{th},format=rgba,{pts}[c{idx}]")
            nxt = f"[v{idx}]"
            filters.append(f"{cur}[c{idx}]overlay=x='{x}':y='{y}':eval=frame:"
                           f"enable='between(t,{o.start:.3f},{o.end:.3f})':eof_action=pass{nxt}")
            cur = nxt
            idx += 1
            continue
        fr = list(o.data.get("_frames") or [])
        schedule = list(o.data.get("_schedule") or [])
        if not fr:
            fr, schedule = [png], [o.start]
        fr = [Path(f) for f in fr if Path(f).exists()]
        if not fr:
            continue
        first = fr[0]
        with Image.open(first) as im:
            cw, ch = im.size
        scale = min(1.0, (w * 0.86) / cw)
        tw, th = max(2, int(cw * scale)), max(2, int(ch * scale))
        x, y, _, _ = _r._card_geometry(o, w, h, tw, th, int(h * 0.06), sub_top)
        rise = int(h * 0.026)
        slide = int(w * 0.05)
        p_ = f"min(max(t-{o.start:.3f},0)/0.32,1)"
        anim = o.animation or "fade"

        if anim == "rise":
            xe, ye = f"{x}", f"{y}+{rise}*(1-{p_})"
        elif anim == "slide-left":
            xe, ye = f"{x}-{slide}*(1-{p_})", f"{y}"
        elif anim == "slide-right":
            xe, ye = f"{x}+{slide}*(1-{p_})", f"{y}"
        elif anim == "drift":
            xe, ye = f"{x}", f"{y}+{int(h * 0.012)}*sin((t-{o.start:.3f})*0.9)"
        elif anim == "pop":
            xe, ye = f"{x}", f"{y}+{int(rise * 0.5)}*(1-{p_})"
        else:
            xe, ye = f"{x}", f"{y}"

        for k, fp in enumerate(fr):
            win_s = o.start if k == 0 else max(o.start, float(schedule[min(k, len(schedule) - 1)]))
            win_e = o.end if k == len(fr) - 1 else max(
                win_s + 0.05, float(schedule[min(k + 1, len(schedule) - 1)]))
            fades = []
            if k == 0 and not o.data.get("_cut_in"):
                # 跨段进来的叠加层在上一段就已经淡入完了，这里再淡入一次就是"段首闪一下"
                fades.append("fade=t=in:st=0:d=0.20:alpha=1")
            if k == len(fr) - 1:
                fades.append(f"fade=t=out:st={max(0.0, (win_e - win_s) - 0.24):.3f}:d=0.24:alpha=1")
            pop = ""
            if anim == "pop" and k == 0:
                kk = max(4, int(fps * 0.26))
                pop = (f"zoompan=z='if(lt(on\\,{kk})\\,0.90+0.10*on/{kk}\\,1.0)'"
                       f":d=1:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                       f":s={cw}x{ch}:fps={fps},")
            filters.append(f"[{idx}:v]{pop}scale={tw}:{th},format=rgba[s{idx}]")
            filters.append(f"[s{idx}]" + (",".join(fades) + "," if fades else "") +
                           f"setpts=PTS+{win_s:.3f}/TB[c{idx}]")
            nxt = f"[v{idx}]"
            filters.append(
                f"{cur}[c{idx}]overlay=x='{xe}':y='{ye}':eval=frame:"
                f"enable='between(t,{win_s:.3f},{win_e:.3f})':eof_action=pass{nxt}")
            cur = nxt
            inputs += ["-loop", "1", "-framerate", str(fps), "-t",
                       f"{max(0.2, win_e - win_s):.3f}", "-i", str(fp)]
            idx += 1

    if ass and Path(ass).exists():                            # =render_final
        filters.append(f"{cur}ass='{ass}':fontsdir='{ASSETS / 'fonts'}'[vsub]")
        cur = "[vsub]"

    if decor:
        _r._decor_png(style, w, h)
        dec_path = ASSETS / "bg" / f"decor_{style.key}_{w}x{h}.png"
        inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{duration:.6f}", "-i", str(dec_path)]
        filters.append(f"{cur}[{idx}:v]overlay=x=0:y=0:format=auto[vdec]")
        cur = "[vdec]"
        idx += 1

    if show_bar and style.progress_bar:                       # =render_final（+全局偏移）
        bar_h = max(6, h // 190)
        inputs += ["-f", "lavfi", "-t", f"{duration:.6f}", "-i",
                   f"color=c={style.accent}:s={w}x{bar_h}:r={fps}"]
        inset = int(min(w, h) * 0.045)
        filters.append(
            f"{cur}[{idx}:v]overlay=x='-w+w*clip((t+{bar_from:.6f})/{max(0.1, bar_total):.6f},0,1)'"
            f":y={h - inset - bar_h}:eval=frame[vbar]")
        cur = "[vbar]"
        idx += 1

    if watermark:                                             # =render_final
        font = _r._pick_font()
        txt = _r._escape_drawtext(watermark)
        filters.append(
            f"{cur}drawtext=fontfile='{font}':text='{txt}':fontsize={max(20, w // 42)}:"
            f"fontcolor=white@0.34:x={w - int(w * 0.055) - int(len(watermark) * w / 42 * 0.6)}"
            f":y={int(min(w, h) * 0.052)}[vmark]")
        cur = "[vmark]"

    filters.append(f"{cur}format=yuv420p[vout]")
    cmd = [FFMPEG, "-y", "-v", "error", *inputs,
           "-filter_complex", ";".join(filters), "-map", "[vout]",
           *_enc_args(fps), "-an", "-frames:v", str(frames),
           "-t", f"{duration:.6f}", str(out)]   # 段是中间产物，faststart 留给拼接后的成片
    _run(cmd, desc=f"segment compose {Path(out).name}")
    return out


# ---------------------------------------------------------------- 缓存 key

def segment_key(plan: Plan, seg: dict, *, w: int, h: int, fps: int, style: Style | str,
                overlays: list[tuple[Overlay, Path]], clips_dir: str | Path,
                ass_path: str | Path | None = None, ass_text: str | None = None,
                watermark: str = "", sub_top: int | None = None, decor: bool | None = None,
                progress: dict | None = None) -> str:
    """该段所有输入的哈希（改一句稿子只会让那一章的 key 变）。

    构成：
      * 镜头片段文件 sha1（不是 clip key：片段内容一样就该复用）
      * 叠加层 PNG sha1（含多帧序列）+ 该段内的 start/end/动画/锚点
      * 该段字幕文本：裁好的 ASS 正文（ass_text）——只含落在本段里的事件，
        别的章改字不会动它；本段改字/字号布局变了就一定会变
      * 画幅 / 帧率 / 风格 / 段帧数（trim 位置也进 key）+ 编码参数版本
    """
    style = _as_style(style, plan)
    tl = timeline(plan, style)
    chain = _chain_for(plan, seg, tl)
    clips = _clip_paths(chain, clips_dir, w=w, h=h, fps=fps, style=style, render=False)
    parts = {
        "v": ENC_VERSION,
        "w": w, "h": h, "fps": fps, "style": style.key,
        "seg": [seg["frame_start"], seg["frame_end"]],
        "trim": [chain.get("start_frame"), chain.get("end_frame")],
        "phase": round(float(chain.get("delta") or 0.0), 6),
        "tds": [round(x, 4) for x in chain.get("tds", [])],
        "shots": [[_sha1_file(p) or Path(p).name, round(s.duration, 4)]
                  for s, p in zip(chain.get("shots", []), clips)],
        "ov": [[str(o.template), round(o.start, 4), round(o.end, 4), o.animation or "",
                o.anchor or "", _sha1_file(png)]
               + [_sha1_file(f) for f in _overlay_frames(o)]
               for o, png in _shift_overlays(overlays or [], seg["start"], seg["end"])],
        "ass": (hashlib.sha1((ass_text if ass_text is not None else "").encode("utf-8")).hexdigest()
                if ass_text is not None else
                (_sha1_file(ass_path) if ass_path else "")),
        # 进度条的总时长量化到 0.5s：改别的章会让整片时长微变，量化后不会连累所有段失效
        "bar": (None if progress is None else
                [round(float(progress.get("from", seg["start"])), 2),
                 round(float(progress.get("total", plan.duration or 0)) * 2) / 2]),
        "sub_top": None if sub_top is None else int(sub_top),
        "decor": None if decor is None else bool(decor),
        "wm": watermark,
    }
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return _sha1_text(raw)[:20]


def _clip_paths(chain: dict, clips_dir: str | Path, *, w: int, h: int, fps: int,
                style: Style, render: bool) -> list[Path]:
    """该段要用的镜头片段路径（render=True 时顺手渲染/复用）。"""
    out: list[Path] = []
    for s in chain.get("shots", []):
        if render:
            out.append(_r.render_shot(s, Path(clips_dir), w=w, h=h, fps=fps, style=style))
        else:
            k = _r._clip_key(s, w, h, fps, style)
            out.append(Path(clips_dir) / f"sh_{k}.mp4")
    return out


# ---------------------------------------------------------------- 单段渲染

def render_segment(plan: Plan, seg: dict, *, out_path: str | Path, w: int, h: int, fps: int,
                   style: Style | str, overlays: list[tuple[Overlay, Path]],
                   clips_dir: str | Path, ass_path: str | Path | None = None,
                   sub_top: int | None = None, decor: bool | None = None,
                   watermark: str = "", progress: dict | None = None,
                   cache_dir: str | Path | None = None, jobs: int = 3,
                   on_event=None) -> dict:
    """渲染单段的"底片 + 叠加"（不含音频）。命中缓存直接复用 mp4。

    progress: {"from": 本段在整条里的起点秒, "total": 整片时长}
              None → 自动取 seg.start / plan.duration；False → 不画进度条
    cache_dir: 缓存根（语义同 koubo.cache 的 project_dir）；None → clips_dir 的父目录
    """
    t0 = time.time()
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    style = _as_style(style, plan)
    fps = int(fps or plan.fps or 30)
    tl = timeline(plan, style)
    chain = _chain_for(plan, seg, tl)
    if not chain:
        raise RuntimeError(f"第 {seg.get('index')} 段没有镜头")

    # 缓存开关：progress=False 或 style 无进度条时也统一进 key（None/False 区分开）
    if progress is False:
        prog = None
    else:
        prog = {"from": float((progress or {}).get("from", seg["start"])),
                "total": float((progress or {}).get("total", plan.duration or tl["total"]))}

    # 1) 片段先落地（内容寻址，改稿只影响真的变了的镜头），再算 key（key 里放文件 sha1）
    clips = _clip_paths(chain, clips_dir, w=w, h=h, fps=fps, style=style, render=False)
    missing = [i for i, p in enumerate(clips) if not (p.exists() and p.stat().st_size > 1000)]
    if missing:
        def _w(i: int) -> None:
            _r.render_shot(chain["shots"][i], Path(clips_dir), w=w, h=h, fps=fps, style=style)
        with ThreadPoolExecutor(max_workers=max(1, min(jobs, len(missing)))) as ex:
            list(ex.map(_w, missing))
        clips = _clip_paths(chain, clips_dir, w=w, h=h, fps=fps, style=style, render=False)

    # 2) 段内叠加层 + 段内字幕
    ovs = _shift_overlays(overlays or [], seg["start"], seg["end"])
    work = Path(tempfile.mkdtemp(prefix="koubo-seg-"))
    ass_stats: dict = {}
    ass_seg: Path | None = None
    if ass_path and Path(ass_path).exists():
        ass_seg = work / f"seg{seg['index']:02d}.ass"
        ass_stats = slice_ass(ass_path, seg["start"], seg["end"], ass_seg)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    # key 里放"原始"叠加层列表：segment_key 内部会按段平移（这里再传一次 ovs 会二次平移）
    key = segment_key(plan, seg, w=w, h=h, fps=fps, style=style, overlays=overlays or [],
                      clips_dir=clips_dir, ass_path=ass_path,
                      ass_text=(ass_seg.read_text(encoding="utf-8") if ass_seg else None),
                      watermark=watermark, sub_top=sub_top, decor=decor, progress=prog)
    cache_root = Path(cache_dir) if cache_dir is not None else Path(clips_dir).parent
    try:
        hit = _cache.get("segments", key, ".mp4", project_dir=cache_root)
        if hit is not None:
            shutil.copyfile(hit, out_path)
            shutil.rmtree(work, ignore_errors=True)
            return {"path": str(out_path), "key": key, "cached": True,
                    "elapsed": round(time.time() - t0, 2), "frames": seg["frames"],
                    "duration": seg["duration"], "ass": ass_stats, "index": seg["index"]}
    except OSError:
        pass

    try:
        base = _render_chain(chain, clips, work / "base.mp4", w=w, h=h, fps=fps,
                             style=style, duration=seg["duration"])
        _compose(base, out_path, overlays=ovs, ass=ass_seg, w=w, h=h, fps=fps,
                 style=style, duration=seg["duration"], frames=seg["frames"],
                 watermark=watermark, sub_top=sub_top, decor=decor,
                 bar_from=(prog or {}).get("from", 0.0),
                 bar_total=(prog or {}).get("total", seg["duration"]),
                 progress=(None if prog else False))
        got = int(_video_sig(out_path)["frames"]) or _probe_frames(out_path)
        if got != seg["frames"]:
            raise RuntimeError(f"第 {seg['index']} 段帧数 {got} != 期望 {seg['frames']}")
        _cache.put("segments", key, out_path, project_dir=cache_root)
    finally:
        if os.environ.get("KOUBO_KEEP_SEG", "") not in ("1", "true", "yes"):
            shutil.rmtree(work, ignore_errors=True)

    if on_event:
        try:
            # 和 render.render_base 一样，回调吃字符串（pipeline 的 ev(msg) 直接转 _emit）
            on_event(f"第 {seg['index'] + 1} 段渲染完成（{seg['duration']:.1f}s）")
        except Exception:  # noqa: BLE001
            pass
    return {"path": str(out_path), "key": key, "cached": False,
            "elapsed": round(time.time() - t0, 2), "frames": seg["frames"],
            "duration": seg["duration"], "ass": ass_stats, "index": seg["index"]}


# ---------------------------------------------------------------- 拼接

def concat_segments(segs: list[dict], out_path: str | Path, *, video_only: bool = True,
                    verify: bool = True) -> str:
    """用 -f concat -c copy 顺序拼接（各段编码参数一致 + GOP 闭合，所以不重编）。"""
    out_path = Path(out_path)
    paths = [Path(s["path"] if isinstance(s, dict) else s) for s in segs]
    if not paths:
        raise RuntimeError("没有可拼接的段")
    for p in paths:
        if not p.exists() or p.stat().st_size < 1000:
            raise RuntimeError(f"段文件缺失：{p}")
    # 前置校验：编码参数必须完全一致，否则 -c copy 会出花屏/时间戳跳变
    sig = _video_sig(paths[0])
    for p in paths[1:]:
        s = _video_sig(p)
        if s["codec"] != sig["codec"] or s["size"] != sig["size"] or s["fps"] != sig["fps"]:
            raise RuntimeError(f"段编码参数不一致：{p.name} {s} vs {paths[0].name} {sig}")

    lst = out_path.parent / f"{out_path.stem}.concat.txt"
    lst.parent.mkdir(parents=True, exist_ok=True)
    lst.write_text("".join(f"file '{p.resolve()}'\n" for p in paths), encoding="utf-8")
    sigs = [_video_sig(p) for p in paths]
    want = sum(int(x["frames"]) for x in sigs) if verify else 0
    cmd = [FFMPEG, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
           "-map", "0:v:0", "-c", "copy"]
    if video_only:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", str(out_path)]
    _run(cmd, desc="concat segments")

    if verify:
        got = int(_video_sig(out_path)["frames"]) or _probe_frames(out_path)
        if got != want:
            raise RuntimeError(f"拼接后帧数 {got} != 各段之和 {want}（段参数不一致？）")
        # 整条解一遍，确认没有花屏/断流（-c copy 拼接最容易在这里翻车）
        err = _run([FFMPEG, "-v", "error", "-i", str(out_path), "-f", "null", "-"],
                   desc="verify concat decode", check=False)
        if err.strip():
            raise RuntimeError(f"拼接成片解码报错：{err.strip()[:400]}")
    return str(out_path)


def _video_sig(path: Path) -> dict:
    # nb_frames 是容器里现成的（ffmpeg 写 mp4 时必写），不解码；取不到再退化解码数帧
    out = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream=codec_name,width,height,r_frame_rate,"
                          "nb_frames,pix_fmt",
                          "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    st = (json.loads(out).get("streams") or [{}])[0]
    num, _, den = str(st.get("r_frame_rate", "0/1")).partition("/")
    try:
        fps = round(float(num) / float(den or 1), 4)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    frames = int(st.get("nb_frames") or 0) or _probe_frames(path)
    return {"codec": st.get("codec_name"), "size": [st.get("width"), st.get("height")],
            "fps": fps, "pix_fmt": st.get("pix_fmt"), "frames": frames}


# ---------------------------------------------------------------- 整条（含兜底）

def render_film(plan: Plan, *, ass_path: str | Path | None, overlays: list[tuple[Overlay, Path]],
                clips_dir: str | Path, out_dir: str | Path, mix_path: str | Path | None,
                w: int | None = None, h: int | None = None, fps: int | None = None,
                style: Style | str | None = None, sub_top: int | None = None,
                decor: bool | None = None, watermark: str = "", progress: bool | None = None,
                cache_dir: str | Path | None = None, chapters: list | None = None,
                jobs: int = 3, on_event=None, verify: bool = True) -> dict:
    """分段渲染整条片子；任何一处失败 → 退回整段渲染（返回 fallback=True）。

    产物：out_dir/segments/seg_XX.mp4、out_dir/segments/concat.mp4（video_only）、
          out_dir/segment_final.mp4（mux 后）。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    w = int(w or plan.width or 1080)
    h = int(h or plan.height or 1920)
    fps = int(fps or plan.fps or 30)
    style = _as_style(style, plan)
    seg_dir = out_dir / "segments"
    seg_dir.mkdir(parents=True, exist_ok=True)
    t_all = time.time()
    segs = plan_segments(plan, chapters, style=style)
    results: list[dict] = []
    try:
        if not segs:
            raise RuntimeError("没有可切的段落")
        for seg in segs:
            r = render_segment(plan, seg, out_path=seg_dir / f"seg_{seg['index']:02d}.mp4",
                               w=w, h=h, fps=fps, style=style, overlays=overlays,
                               clips_dir=clips_dir, ass_path=ass_path, sub_top=sub_top,
                               decor=decor, watermark=watermark,
                               progress=(None if progress is None else
                                         (False if progress is False else
                                          {"from": seg["start"], "total": plan.duration})),
                               cache_dir=cache_dir, jobs=jobs, on_event=on_event)
            results.append(r)
            if on_event:
                try:
                    on_event(f"段 {r['index'] + 1}/{len(segs)} "
                             f"{'缓存复用' if r['cached'] else f'新渲染 {r[chr(39) + 'elapsed' + chr(39)]}s'}")
                except Exception:  # noqa: BLE001
                    pass
        video_only = concat_segments(results, seg_dir / "concat.mp4", verify=verify)
        final = Path(video_only)
        if mix_path and Path(mix_path).exists():
            final = _r.mux(Path(video_only), Path(mix_path), out_dir / "segment_final.mp4")
        return {"fallback": False, "path": str(final), "video_only": str(video_only),
                "segments": results, "elapsed": round(time.time() - t_all, 2),
                "frames": sum(s["frames"] for s in segs)}
    except Exception as e:  # noqa: BLE001 —— 出片安全优先：退回整段渲染
        if on_event:
            try:
                on_event(f"分段渲染失败，退回整段渲染：{e}")
            except Exception:  # noqa: BLE001
                pass
        fb = _fallback_full(plan, ass_path=ass_path, overlays=overlays, clips_dir=clips_dir,
                            out_dir=out_dir, mix_path=mix_path, w=w, h=h, fps=fps,
                            style=style, sub_top=sub_top, decor=decor,
                            watermark=watermark, progress=progress, on_event=on_event)
        fb.update({"fallback": True, "reason": str(e), "segments": results,
                   "elapsed": round(time.time() - t_all, 2)})
        return fb


def _fallback_full(plan: Plan, *, ass_path, overlays, clips_dir, out_dir, mix_path,
                   w, h, fps, style, sub_top, decor, watermark, progress,
                   on_event=None) -> dict:
    """兜底：完全走 render.py 的整段渲染（与 stage_render 一致）。"""
    out_dir = Path(out_dir)
    base = _r.render_base(plan.shots, Path(clips_dir), out_dir / "fallback_base.mp4",
                          w=w, h=h, fps=fps, style=style, target_duration=plan.duration,
                          on_event=on_event)
    vo = _r.render_final(base, out_dir / "fallback_video_only.mp4", overlays=overlays,
                         ass=ass_path, w=w, h=h, fps=fps, style=style,
                         duration=plan.duration, watermark=watermark,
                         sub_top=sub_top, decor=True if decor is None else decor,
                         show_bar=(style.progress_bar if progress is None else bool(progress)))
    final = vo
    if mix_path and Path(mix_path).exists():
        final = _r.mux(vo, Path(mix_path), out_dir / "fallback_final.mp4")
    return {"path": str(final), "video_only": str(vo)}


# ---------------------------------------------------------------- 计划表（给人看）

def describe(segs: list[dict], plan: Plan | None = None) -> str:
    rows = ["段  时间窗(s)        帧数  剧本句        切点(章节黑场中心)    key"]
    for s in segs:
        cut = s.get("cut_from") or {}
        if not cut:
            cut_s = "—（片头/整片）"
        elif cut.get("shot") is None:
            cut_s = f"按目标时长 {cut['at']:.3f}s（±{cut.get('dropped', 0) * 1000:.0f}ms）"
        else:
            cut_s = (f"#{cut.get('shot')} {cut.get('at'):.3f}s (黑场 {cut.get('center'):.3f}±"
                     f"{cut.get('dropped', 0) * 1000:.0f}ms)")
        rows.append(f"{s['index']:<3} {s['start']:>6.3f}-{s['end']:<7.3f} "
                    f"{s['frames']:>5}  {str(s['lines'])[:16]:<16} {cut_s:<28} {s['key'][:12]}")
    if plan is not None:
        rows.append(f"合计 {len(segs)} 段 / {sum(s['frames'] for s in segs)} 帧 / "
                    f"整片 {plan.duration:.2f}s")
    return "\n".join(rows)


# ---------------------------------------------------------------- 自检

def freeze_project(proj: str | Path, dst: str | Path | None = None) -> Path:
    """把自检用的项目输入冻一份快照（plan/project/cards/texts/clips/ass/mix）。

    自检的数字必须可复现：真实项目随时会被别的流程重跑（plan.json 一变，时间轴、叠加层、
    段 key 全变），所以自检默认跑在快照上。`--freeze` 重新拍快照。
    """
    from . import config
    proj = Path(proj)
    if not (proj / "plan.json").exists():            # 也接受裸项目 id
        proj = config.project_dir(str(proj))
    dst = Path(dst) if dst else config.WORKSPACE / "_selftest" / "segments" / "fixture"
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)
    for name in ("plan.json", "project.json", "script.txt"):
        if (proj / name).exists():
            shutil.copyfile(proj / name, dst / name)
    for sub in ("cards", "texts", "clips"):
        if (proj / sub).exists():
            shutil.copytree(proj / sub, dst / sub)
    (dst / "out").mkdir(parents=True, exist_ok=True)
    for name in ("subtitles.ass", "mix.wav", "narration.wav"):
        src = proj / "out" / name
        if src.exists():
            shutil.copyfile(src, dst / "out" / name)
    (dst / "FIXTURE.txt").write_text(
        f"由 freeze_project() 从 {proj} 拍的快照（{time.strftime('%Y-%m-%d %H:%M:%S')}）。\n"
        f"自检跑在这个快照上，保证数字可复现；真实项目改动不会影响它。\n", encoding="utf-8")
    return dst


def _selftest_project() -> Path | None:
    from . import config
    fixture = config.WORKSPACE / "_selftest" / "segments" / "fixture"
    if (fixture / "plan.json").exists() and (fixture / "cards" / "_index.json").exists():
        return fixture
    want = config.WORKSPACE / "261127-增量重跑测试-7045"
    if (want / "plan.json").exists() and (want / "cards" / "_index.json").exists():
        return want
    for d in sorted(config.WORKSPACE.iterdir(), key=lambda p: p.name):
        if d.name.startswith("_"):
            continue
        if (d / "plan.json").exists() and (d / "cards" / "_index.json").exists() \
                and (d / "out" / "mix.wav").exists() and (d / "out" / "subtitles.ass").exists():
            return d
    return None


def _ssim_frames(a: Path, b: Path, *, crop: tuple[int, int, int, int] | None = None) -> list[dict]:
    """逐帧 SSIM（ffmpeg ssim 滤镜），返回 [{n, all}]；crop=(x,y,w,h) 只比一块区域。"""
    tmp = Path(tempfile.mkdtemp(prefix="koubo-ssim-")) / "ssim.log"
    if crop:
        x, y, cw, ch = crop
        graph = f"[0:v]crop={cw}:{ch}:{x}:{y}[a];[1:v]crop={cw}:{ch}:{x}:{y}[b];[a][b]ssim=stats_file={tmp}"
    else:
        graph = f"[0:v][1:v]ssim=stats_file={tmp}"
    err = _run([FFMPEG, "-v", "error", "-i", str(a), "-i", str(b), "-lavfi", graph,
                "-f", "null", "-"], desc="ssim", check=False)
    rows: list[dict] = []
    if tmp.exists():
        for line in tmp.read_text(encoding="utf-8", errors="replace").splitlines():
            d = dict(kv.split(":", 1) for kv in line.split() if ":" in kv)
            if "n" in d and "All" in d:
                # ffmpeg 的 n 从 1 开始；这里统一换成 0 基帧号，免得证据里的帧号差一
                rows.append({"n": int(d["n"]) - 1, "all": float(d["All"])})
    shutil.rmtree(tmp.parent, ignore_errors=True)
    if not rows and err.strip():
        raise RuntimeError(f"SSIM 失败：{err.strip()[:300]}")
    return rows


def _frame_png(video: Path, idx: int, out: Path) -> Path:
    _run([FFMPEG, "-y", "-v", "error", "-i", str(video), "-vf", f"select=eq(n\\,{idx})",
          "-fps_mode", "passthrough", "-frames:v", "1", str(out)], desc="extract frame")
    return out


def _frame_pngs(video: Path, ns: list[int], out_dir: Path, prefix: str) -> dict[int, Path]:
    """一次 ffmpeg 调用抽出连续多帧（select=between），返回 {帧号: png}。"""
    lo, hi = min(ns), max(ns)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob(f"{prefix}_*.png"):
        old.unlink(missing_ok=True)
    _run([FFMPEG, "-y", "-v", "error", "-i", str(video),
          "-vf", f"select=between(n\\,{lo}\\,{hi})", "-fps_mode", "passthrough",
          str(out_dir / f"{prefix}_%04d.png")], desc="extract frames")
    files = sorted(out_dir.glob(f"{prefix}_*.png"))
    return {n: files[i] for i, n in enumerate(range(lo, hi + 1)) if i < len(files)}


def _bar_edge(png: Path, w: int, h: int, style: Style) -> tuple[int, int]:
    """量进度条：返回 (bar 行 y, 条右端 x)。用来验证"段内画的进度条仍是整片进度"。"""
    import numpy as _np
    from .render import _hex
    bar_h = max(6, h // 190)
    inset = int(min(w, h) * 0.045)
    y = h - inset - bar_h // 2
    arr = _np.asarray(Image.open(png).convert("RGB")).astype(int)
    row = arr[max(0, min(h - 1, y))]
    acc = _np.array(_hex(style.accent))
    hit = _np.abs(row - acc).max(axis=1) < 70
    xs = _np.where(hit)[0]
    return y, int(xs.max()) if xs.size else -1


def _bright_count(png: Path, box: tuple[int, int, int, int], thresh: int = 60) -> int:
    import numpy as _np
    x0, y0, x1, y1 = box
    arr = _np.asarray(Image.open(png).convert("L")).astype(int)
    return int((arr[y0:y1, x0:x1] > thresh).sum())


def _audio_sha1(video: Path, out_dir: Path) -> str:
    wav = out_dir / "audio_check.m4a"
    _run([FFMPEG, "-y", "-v", "error", "-i", str(video), "-map", "0:a:0", "-c", "copy",
          "-f", "mp4", str(wav)], desc="extract audio")
    return _sha1_file(wav)


def selftest(project: str | Path | None = None) -> int:
    """一条命令跑完：基线 / 分段冷渲染 / SSIM / 边界截图 / 音频 / 增量 / 缓存 / 兜底。"""
    from . import config, pipeline, visuals
    from .config import resolve_platform

    checks: list[tuple[str, bool, str]] = []
    t_all = time.time()
    proj = Path(project) if project else _selftest_project()
    if proj is None:
        print("找不到可用项目（需要 plan.json / cards/_index.json / out/mix.wav）")
        return 2
    out_dir = config.WORKSPACE / "_selftest" / "segments"
    out_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("baseline", "cold", "incremental", "boundary", "cache"):
        (out_dir / sub).mkdir(exist_ok=True)

    plan = Plan.load(str(proj / "plan.json"))
    meta = json.loads((proj / "project.json").read_text(encoding="utf-8"))
    style = resolve_style(plan.style)
    plat = resolve_platform(plan.platform)
    w, h, fps = plan.width, plan.height, plan.fps
    ass = proj / "out" / "subtitles.ass"
    mix = proj / "out" / "mix.wav"
    clips_dir = proj / "clips"
    overlays = pipeline._load_overlays(proj)
    sub_top = h - plat.safe_bottom - 2 * (style.sub_size * (h / 1920)) * 1.3
    chapters = visuals.split_chapters(plan.lines)
    cache_root = proj  # 与 koubo.cache 的 project_dir 语义一致 → projects/<id>/.cache/segments

    print("=" * 96)
    print(f"分段渲染自检  项目 {proj.name}  {w}x{h}@{fps}  {plan.duration:.2f}s  "
          f"{len(plan.lines)} 句 / {len(plan.shots)} 镜 / {len(overlays)} 叠加层 / "
          f"{len(chapters)} 章  风格 {style.key}")
    print("=" * 96)

    # ---------- 1. 切段计划
    segs = plan_segments(plan, chapters, style=style)
    print("\n[1] 切段计划（切点 = 章节 fadeblack 黑场正中，帧边界 + ASS 厘秒双对齐）")
    print(describe(segs, plan))
    checks.append(("切段计划非空", bool(segs), f"{len(segs)} 段"))
    checks.append(("各段帧数之和 == 整片帧数",
                   sum(s["frames"] for s in segs) == int(round(plan.duration * fps)),
                   f"{sum(s['frames'] for s in segs)} vs {int(round(plan.duration * fps))}"))
    checks.append(("切点全部落在章节黑场内",
                   all(c["dropped"] <= 0.10 + 1e-9 for s in segs
                       for c in ([s["cut_from"]] if s.get("cut_from") else [])),
                   "见上表 ±ms"))
    checks.append(("段首/段尾时间与帧号自洽",
                   all(abs(s["start"] * fps - s["frame_start"]) < 1e-3 and
                       abs(s["end"] * fps - s["frame_end"]) < 1e-3 for s in segs),
                   "frames = t*fps"))

    # ---------- 1b. 无章节（90s 长片）→ 按目标时长均分（纯函数，不渲染）
    from .models import Line as _Line, Shot as _Shot
    syn = Plan(title="syn", duration=90.0, style=plan.style,
               width=w, height=h, fps=fps)
    for i in range(6):
        a, b = 90.0 * i / 6, 90.0 * (i + 1) / 6
        syn.lines.append(_Line(text=f"第{i + 1}句", start=a, end=b - 0.2))
        syn.shots.append(_Shot("bg", a, b, None, {"variant": i % 6}))
    syn_segs = plan_segments(syn, [], style=style)
    syn_ok = (len(syn_segs) == 3
              and all(TARGET_SEG_MIN <= x["duration"] <= TARGET_SEG_MAX for x in syn_segs)
              and sum(x["frames"] for x in syn_segs) == int(round(90.0 * fps)))
    print(f"\n[1b] 无章节长片（90s，6 镜，无 chapter_start）→ 时长均分：")
    print("     " + " | ".join(f"段{x['index']} {x['start']:.1f}-{x['end']:.1f}s "
                               f"({x['frames']}帧, {x['cut_source']})" for x in syn_segs))
    checks.append(("无章节时长分片：25-35s/段且帧数守恒", syn_ok,
                   f"{len(syn_segs)} 段"))
    # 单章短片（30s，无章节）应该就是一段（整段照旧，不白切）
    short = Plan(title="short", duration=plan.duration, style=plan.style,
                 width=w, height=h, fps=fps,
                 lines=[_Line(text="一句话", start=0.0, end=plan.duration - 1)],
                 shots=[_Shot("bg", 0.0, plan.duration, None, {})])
    checks.append(("单段短片不分段（不白切）", len(plan_segments(short, [], style=style)) == 1,
                   f"{len(plan_segments(short, [], style=style))} 段"))

    # ---------- 2. 基线：整段渲染
    print("\n[2] 基线：整段渲染（render.py 老路径）")
    t0 = time.time()
    c0 = _cpu()
    tb: dict[str, float] = {}
    t = time.time()
    base = _r.render_base(plan.shots, clips_dir, out_dir / "baseline" / "base.mp4", w=w, h=h,
                          fps=fps, style=style, target_duration=plan.duration)
    tb["base"] = time.time() - t
    t = time.time()
    vo_ref = _r.render_final(base, out_dir / "baseline" / "video_only.mp4", overlays=overlays,
                             ass=ass, w=w, h=h, fps=fps, style=style, duration=plan.duration,
                             watermark="", sub_top=sub_top)
    tb["final"] = time.time() - t
    t = time.time()
    full = _r.mux(vo_ref, mix, out_dir / "baseline" / "final.mp4")
    tb["mux"] = time.time() - t
    tb["total"] = time.time() - t0
    tb["cpu"] = _cpu() - c0
    ref_frames = _probe_frames(vo_ref)
    print(f"    底片 {tb['base']:.2f}s + 叠加 {tb['final']:.2f}s + mux {tb['mux']:.2f}s "
          f"= {tb['total']:.2f}s（video_only {ref_frames} 帧）")

    # ---------- 3. 分段渲染（冷缓存）
    print("\n[3] 分段渲染（冷缓存：先清 projects/<id>/.cache/segments）")
    shutil.rmtree(cache_root / ".cache" / "segments", ignore_errors=True)
    _SHA1_MEMO.clear()
    t0 = time.time()
    c0 = _cpu()
    cold = []
    for seg in segs:
        r = render_segment(plan, seg, out_path=out_dir / "cold" / f"seg_{seg['index']:02d}.mp4",
                           w=w, h=h, fps=fps, style=style, overlays=overlays,
                           clips_dir=clips_dir, ass_path=ass, sub_top=sub_top,
                           progress={"from": seg["start"], "total": plan.duration},
                           cache_dir=cache_root)
        cold.append(r)
        print(f"    段 {seg['index']} [{seg['start']:6.2f}-{seg['end']:6.2f}] "
              f"{'缓存命中' if r['cached'] else '新渲染'} {r['elapsed']:5.2f}s  "
              f"key={r['key'][:12]}  字幕事件 {r['ass'].get('kept', 0)}"
              f"（跨切点 {r['ass'].get('crossing', 0)}）")
    t_concat = time.time()
    vo_seg = concat_segments(cold, out_dir / "cold" / "concat.mp4")
    t_concat = time.time() - t_concat
    t_mux = time.time()
    seg_final = _r.mux(Path(vo_seg), mix, out_dir / "cold" / "final.mp4")
    t_mux = time.time() - t_mux
    tc = time.time() - t0
    tc_cpu = _cpu() - c0
    print(f"    分段合计 {tc:.2f}s（CPU {tc_cpu:.2f}s；渲染 {sum(r['elapsed'] for r in cold):.2f}s + "
          f"拼接 {t_concat:.2f}s + mux {t_mux:.2f}s）")
    print(f"    整段渲染 CPU {tb['cpu']:.2f}s → 分段冷渲染 CPU {tc_cpu:.2f}s"
          f"（+{(tc_cpu / max(0.01, tb['cpu']) - 1) * 100:.0f}%：多出来的是一次性的段边界重叠帧"
          f"与 concat 校验）")
    checks.append(("分段冷渲染 CPU <= 整段渲染 * 1.25", tc_cpu <= tb["cpu"] * 1.25,
                   f"{tc_cpu:.2f}s vs {tb['cpu']:.2f}s（wall {tc:.2f}/{tb['total']:.2f}）"))
    seg_frames = _probe_frames(Path(vo_seg))
    checks.append(("分段 video_only 帧数 == 整片帧数", seg_frames == ref_frames,
                   f"{seg_frames} vs {ref_frames}"))

    # ---------- 4. SSIM
    print("\n[4] 画面对照：分段成片 vs 整段成片 逐帧 SSIM")
    rows = _ssim_frames(seg_final, full)
    vals = [r["all"] for r in rows]
    mean = sum(vals) / max(1, len(vals))
    worst = sorted(rows, key=lambda r: r["all"])[:8]
    bounds = {s["frame_end"] for s in segs[:-1]}
    fence = set()
    for b in bounds:
        fence |= {b - 3, b - 2, b - 1, b, b + 1, b + 2, b + 3}
    fence_rows = [r for r in rows if r["n"] in fence]
    fence_mean = sum(r["all"] for r in fence_rows) / max(1, len(fence_rows))
    low = [r for r in rows if r["all"] < 0.98]
    print(f"    逐帧 {len(rows)} 帧：均值 {mean:.5f}  最低 {min(vals):.4f}（第 {worst[0]['n']} 帧）")
    print(f"    边界 ±3 帧：{len(fence_rows)} 帧均值 {fence_mean:.5f}  "
          f"最低 {min((r['all'] for r in fence_rows), default=1.0):.4f}")
    print(f"    SSIM < 0.98 的帧：{len(low)} 个"
          + ("：" + ", ".join(f"#{r['n']}({r['all']:.3f})" for r in low[:10]) if low else ""))
    checks.append(("SSIM 均值 >= 0.99", mean >= 0.99, f"{mean:.5f}"))
    checks.append(("边界帧 SSIM >= 0.90", (not fence_rows) or min(
        r["all"] for r in fence_rows) >= 0.90,
        f"{min((r['all'] for r in fence_rows), default=1.0):.4f}"))

    # ---------- 5. 边界拼图
    print("\n[5] 拼接处：段边界前后各 3 帧截图拼图")
    from PIL import ImageDraw
    import numpy as _np
    sheets = []
    lum_all: list[list[float]] = []
    seam_log: list[dict] = []
    for i, b in enumerate(sorted(bounds)):
        ns = list(range(b - 3, b + 4))
        got = _frame_pngs(seg_final, ns, out_dir / "boundary", f"b{i}_seg")
        got_ref = _frame_pngs(full, ns, out_dir / "boundary", f"b{i}_ref")
        tiles = [(n, got[n], got_ref.get(n)) for n in ns if n in got]
        sc = 300 / h
        tw, th = int(w * sc), int(h * sc)
        sheet = Image.new("RGB", (tw * len(tiles), th + 26), (16, 16, 16))
        dr = ImageDraw.Draw(sheet)
        for j, (n, p, _) in enumerate(tiles):
            im = Image.open(p).convert("RGB").resize((tw, th), Image.LANCZOS)
            sheet.paste(im, (j * tw, 26))
            mark = "◀段尾" if n < b else ("段首▶" if n == b else "")
            dr.text((j * tw + 6, 6), f"f{n} {mark}", fill=(230, 230, 230))
        sp = out_dir / "boundary" / f"boundary_{i}.png"
        sheet.save(sp)
        sheets.append(sp)
        lum = [round(float(_np.asarray(Image.open(p).convert("L").resize((64, 64))).mean()), 1)
               for _, p, _ in tiles]
        lum_all.append(lum)
        # 拼接侧（段尾/段首）与整段路径同帧的像素差，证明"接缝处没有跳变"
        seam = [k for k, (n, _, _) in enumerate(tiles) if abs(n - b) <= 1 and tiles[k][2]]
        seam_d = []
        for k in seam:
            n, p, pr = tiles[k]
            da = _np.asarray(Image.open(p).convert("RGB")).astype(int)
            db = _np.asarray(Image.open(pr).convert("RGB")).astype(int)
            seam_d.append(round(float(_np.abs(da - db).mean()), 2))
        seam_log.append({"frame": b, "lumas": lum, "seam_diff_vs_full": seam_d,
                         "sheet": sp.name,
                         "ssim": [{"n": r["n"], "all": round(r["all"], 5)}
                                  for r in fence_rows if abs(r["n"] - b) <= 3]})
        print(f"    段 {i}|{i + 1} 边界 frame {b}: 前后 7 帧平均亮度 {lum}  "
              f"→ {sp.name}")
        print(f"      边界±1 帧与整段路径的平均像素差 {seam_d}（0-255 尺度，越小越'同一张图'）")
        checks.append((f"边界 {i} 切点帧落在黑场（亮度 < 10%）",
                       lum[3] <= 25.5, f"切点帧亮度 {lum[3]}/255"))
        checks.append((f"边界 {i} 前后帧亮度单调（无闪白/错帧）",
                       all(lum[k] <= lum[k + 1] + 6 for k in range(len(lum) - 1))
                       or all(lum[k] >= lum[k + 1] - 6 for k in range(len(lum) - 1)),
                       f"{lum}"))

    print("\n[6] 音频：整条只编码一次（分段视频 + 整条 mix.wav），音画同步校验")
    a_seg = _audio_sha1(seg_final, out_dir)
    a_ref = _audio_sha1(full, out_dir)
    dur_seg = duration_of(seg_final)
    dur_ref = duration_of(full)
    print(f"    音频流 sha1 {a_seg[:16]}… vs 整段 {a_ref[:16]}…  "
          f"{'一致' if a_seg == a_ref else '不同'}")
    print(f"    成片时长 分段 {dur_seg:.3f}s vs 整段 {dur_ref:.3f}s（差 "
          f"{abs(dur_seg - dur_ref) * 1000:.0f}ms）")
    checks.append(("音频流与整段路径逐字节一致", a_seg == a_ref, a_seg[:12]))
    checks.append(("成片时长一致（<1 帧）", abs(dur_seg - dur_ref) <= 1.0 / fps + 1e-6,
                   f"{dur_seg:.3f}s"))
    # 字幕落点：切点后连续帧的"字幕带"单独比 SSIM（文字/高亮位置差 1px 就会掉下来）
    if segs[:-1]:
        b = segs[0]["frame_end"]
        ns = list(range(b + 3, b + 22, 3))
        got = _frame_pngs(seg_final, ns, out_dir / "boundary", "subseg")
        got_ref = _frame_pngs(full, ns, out_dir / "boundary", "subref")
        band = (0, max(0, int(sub_top) - 40), w, min(h, h - int(min(w, h) * 0.03)) -
                max(0, int(sub_top) - 40))
        rr = []
        for n in ns:
            if n in got and n in got_ref:
                rr += _ssim_frames(got[n], got_ref[n], crop=band)
        vals2 = [x["all"] for x in rr]
        print(f"    切点后 {len(vals2)} 帧「字幕/卡片带」SSIM 均值 "
              f"{sum(vals2) / max(1, len(vals2)):.4f}  最低 {min(vals2, default=1.0):.4f}")
        checks.append(("切点后字幕/卡片位置一致（局部 SSIM）",
                       bool(vals2) and min(vals2) >= 0.95,
                       f"{min(vals2, default=1.0):.4f}"))

    # ---------- 6b. 跨段一致的叠加层：进度条 / 水印 / 装饰
    print("\n[6b] 进度条（跨全片）/ 水印 / 装饰：段内渲染也要和整片一致")
    smoke = out_dir / "overlay_smoke"
    smoke.mkdir(parents=True, exist_ok=True)
    smoke_base = smoke / "base.mp4"
    _run([FFMPEG, "-y", "-v", "error", "-f", "lavfi",
          "-i", f"color=c=0x101010:s={w}x{h}:r={fps}", "-t", "1",
          *_enc_args(fps), str(smoke_base)], desc="smoke base")
    probes = []
    for frac in (0.25, 0.60, 0.90):
        tag = f"{int(frac * 100):02d}"
        out1 = smoke / f"c{tag}.mp4"
        _compose(smoke_base, out1, overlays=[], ass=None, w=w, h=h, fps=fps, style=style,
                 duration=1.0, frames=fps, watermark="口播工坊", sub_top=sub_top,
                 bar_from=frac * plan.duration, bar_total=plan.duration)
        probe_t = (fps // 2) / fps
        png = _frame_png(out1, fps // 2, smoke / f"c{tag}.png")
        y, edge = _bar_edge(png, w, h, style)
        # 进度条右端 = w * (段起点 + 段内 t) / 整片时长
        want_x = int(round(w * (frac * plan.duration + probe_t) / plan.duration))
        probes.append((frac, edge, want_x))
        print(f"    进度 {frac:.0%}（+{probe_t:.2f}s）：期望右端 x={want_x}px  实测 x={edge}px"
              f"（bar 行 y={y}）")
    good_bar = all(abs(e - wnt) <= max(6, int(w * 0.02)) for _, e, wnt in probes)
    checks.append(("进度条按整片进度画（0.25/0.60/0.90）", good_bar,
                   " / ".join(f"{f:.0%}:{e}/{wnt}" for f, e, wnt in probes)))
    mark_box = (int(w * 0.62), int(min(w, h) * 0.045), int(w * 0.95), int(min(w, h) * 0.085))
    nb = _bright_count(smoke / "c60.png", mark_box)
    print(f"    水印「口播工坊」像素数（右上角 {mark_box}）：{nb}")
    checks.append(("水印/装饰在段内渲染里存在", nb > 200, f"{nb} 个亮像素"))

    # ---------- 7. 增量
    print("\n[7] 增量场景：改第 2 章一句话 → 只应重编第 2 段")
    plan2 = Plan.load(str(proj / "plan.json"))
    ch2 = chapters[1] if len(chapters) > 1 else None
    if ch2 is None:
        print("    只有一个章节，跳过（无第 2 章可改）")
        checks.append(("增量场景（需要 >=2 章）", False, "单章跳过"))
        inc_time, inc_rows, inc_cpu = 0.0, [], 0.0
    else:
        # 挑第 2 章第一句，换同义说法（字数不变，模拟"改一句稿子"）
        li = next((k for k, ln in enumerate(plan2.lines)
                   if abs(ln.start - ch2.lines[0].start) < 1e-6), None)
        old = plan2.lines[li].text if li is not None else ""
        new = old
        for a, b in (("也", "都"), ("不", "别"), ("真的", "确实"), ("最", "很")):
            if a in old and old.replace(a, b, 1) != old:
                new = old.replace(a, b, 1)
                break
        if new == old:
            new = old + "真的"
        if li is not None:
            plan2.lines[li].text = new
        from . import subtitles as _subs
        ass2 = out_dir / "incremental" / "subtitles_v2.ass"
        _subs.build_ass(plan2, out_path=str(ass2))
        segs2 = plan_segments(plan2, visuals.split_chapters(plan2.lines), style=style)
        key0 = {s["index"]: s["key"] for s in segs}
        key2 = {s["index"]: s["key"] for s in segs2}
        changed = [i for i in key2 if key2[i] != key0.get(i)]
        print(f"    改第 {li} 句：{old!r} → {new!r}")
        print(f"    plan 级 key 变化：{[i for i in key2 if key2[i] != key0.get(i)]}")
        t0 = time.time()
        c_inc = _cpu()
        inc_rows = []
        for seg in segs2:
            r = render_segment(plan2, seg,
                               out_path=out_dir / "incremental" / f"seg_{seg['index']:02d}.mp4",
                               w=w, h=h, fps=fps, style=style, overlays=overlays,
                               clips_dir=clips_dir, ass_path=ass2, sub_top=sub_top,
                               progress={"from": seg["start"], "total": plan.duration},
                               cache_dir=cache_root)
            inc_rows.append(r)
            print(f"    段 {seg['index']} cached={str(r['cached']).lower():5} "
                  f"{r['elapsed']:5.2f}s  key={r['key'][:12]}")
        vo_inc = concat_segments(inc_rows, out_dir / "incremental" / "concat.mp4")
        inc_final = _r.mux(Path(vo_inc), mix, out_dir / "incremental" / "final.mp4")
        inc_time = time.time() - t0
        inc_cpu = _cpu() - c_inc
        print(f"    增量总耗时 {inc_time:.2f}s（CPU {inc_cpu:.2f}s）；"
              f"整段渲染 {tb['total']:.2f}s（CPU {tb['cpu']:.2f}s）")
        print(f"    对照现在线上：整条重跑（项目记录的 elapsed {meta.get('elapsed', 0)}s）里"
              f"渲染段 {tb['total']:.2f}s → 现在只重编第 2 段")
        # 内容正确性：未改的第 1 段应逐帧完全一致（直接复用缓存文件），改过的第 2 段才应该变
        rr = _ssim_frames(Path(vo_inc), Path(vo_seg))
        cut_f = segs[0]["frame_end"]
        m0 = [x["all"] for x in rr if x["n"] <= cut_f]
        m1 = [x["all"] for x in rr if x["n"] > cut_f]
        worst1 = min((x for x in rr if x["n"] > cut_f), key=lambda x: x["all"], default=None)
        print(f"    改动前后逐帧对比：第 1 段 {len(m0)} 帧均值 {sum(m0) / max(1, len(m0)):.5f}"
              f"（没改 → 复用同一份段文件 = 逐帧一致）；第 2 段 {len(m1)} 帧均值 "
              f"{sum(m1) / max(1, len(m1)):.5f}，最低 #{worst1['n'] if worst1 else '-'}"
              f"({worst1['all'] if worst1 else 0:.3f}) = 改的那句字幕")
        checks.append(("未改的段逐帧完全一致（改动不外溢）",
                       bool(m0) and sum(m0) / len(m0) >= 0.9999,
                       f"{sum(m0) / max(1, len(m0)):.5f}"))
        checks.append(("改过的段确实变了（新稿生效）",
                       bool(m1) and min(m1) < 0.999,
                       f"最低 {worst1['all'] if worst1 else 0:.3f} @f{worst1['n'] if worst1 else '-'}"))
        rerendered = sorted(r["index"] for r in inc_rows if not r["cached"])
        only_ch2 = bool(changed) and rerendered == sorted(changed) and len(changed) == 1
        checks.append(("改第 2 章：只有第 2 段重编", only_ch2,
                       f"重编段 {rerendered}，plan key 变 {sorted(changed)}"))
        checks.append(("增量渲染 CPU <= 整段渲染 75%", inc_cpu <= tb["cpu"] * 0.75,
                       f"{inc_cpu:.2f}s vs {tb['cpu']:.2f}s（wall {inc_time:.2f}/{tb['total']:.2f}）"))

    # ---------- 8. 全缓存复用
    print("\n[8] 缓存复用：同一份 plan 再跑一遍（应全部 cached=true）")
    t0 = time.time()
    warm_rows = []
    for seg in segs:
        r = render_segment(plan, seg, out_path=out_dir / "cache" / f"seg_{seg['index']:02d}.mp4",
                           w=w, h=h, fps=fps, style=style, overlays=overlays,
                           clips_dir=clips_dir, ass_path=ass, sub_top=sub_top,
                           progress={"from": seg["start"], "total": plan.duration},
                           cache_dir=cache_root)
        warm_rows.append(r)
    warm_time = time.time() - t0
    print(f"    全部 cached={all(r['cached'] for r in warm_rows)}  "
          f"合计 {warm_time:.2f}s（只读缓存+拷贝）")
    checks.append(("二次渲染全部命中缓存", all(r["cached"] for r in warm_rows),
                   f"{warm_time:.2f}s"))

    # ---------- 9. 兜底
    print("\n[9] 兜底：故意让分段路径报错 → 必须退回整段渲染且出片")
    orig = globals()["_render_chain"]

    def _boom(*a, **kw):
        raise RuntimeError("selftest 注入的故障")

    globals()["_render_chain"] = _boom
    try:
        # 用一个空缓存目录，确保真的走到渲染（否则会命中缓存、兜底路径根本没被触发）
        fb = render_film(plan, ass_path=ass, overlays=overlays, clips_dir=clips_dir,
                         out_dir=out_dir / "fallback", mix_path=mix, w=w, h=h, fps=fps,
                         style=style, sub_top=sub_top, chapters=chapters,
                         cache_dir=Path(tempfile.mkdtemp(prefix="koubo-fb-")))
    finally:
        globals()["_render_chain"] = orig
    ok_fb = bool(fb.get("fallback")) and Path(fb.get("path", "")).exists() \
        and duration_of(fb["path"]) > plan.duration * 0.95
    print(f"    fallback={fb.get('fallback')}  原因：{str(fb.get('reason'))[:60]}")
    print(f"    兜底成片 {Path(str(fb.get('path'))).name} "
          f"{duration_of(fb['path']) if Path(str(fb.get('path'))).exists() else 0:.2f}s")
    checks.append(("失败自动退回整段渲染并出完整片", ok_fb,
                   f"fallback={fb.get('fallback')}"))

    # ---------- 10. 正常入口（render_film 一次跑完：分段→拼接→mux）
    print("\n[10] render_film 正常路径（缓存已热）：分段→拼接→mux 一次跑完")
    t0 = time.time()
    film = render_film(plan, ass_path=ass, overlays=overlays, clips_dir=clips_dir,
                       out_dir=out_dir / "film", mix_path=mix, w=w, h=h, fps=fps,
                       style=style, sub_top=sub_top, chapters=chapters,
                       cache_dir=cache_root)
    film_time = time.time() - t0
    ok_film = (not film.get("fallback")) and Path(film["path"]).exists()
    d_film = duration_of(film["path"]) if ok_film else 0.0
    print(f"    fallback={film.get('fallback')}  {film_time:.2f}s  "
          f"成片 {Path(str(film.get('path'))).name} {d_film:.2f}s  "
          f"段 {[r['index'] for r in film.get('segments', [])]}")
    checks.append(("render_film 正常路径出片", ok_film and d_film > plan.duration * 0.95,
                   f"{film_time:.2f}s {d_film:.2f}s"))

    # ---------- 汇总
    print("\n" + "=" * 96)
    print("结果汇总")
    print("=" * 96)
    ok = 0
    for name, good, note in checks:
        print(f"  {'✅' if good else '❌'} {name:<34} {note}")
        ok += bool(good)
    print("-" * 96)
    print(f"{ok}/{len(checks)} 通过    总耗时 {time.time() - t_all:.1f}s    产物：{out_dir}")
    psnr_rows: dict[int, float] = {}
    try:
        psnr_log = Path(tempfile.mkdtemp(prefix="koubo-psnr-")) / "psnr.log"
        _run([FFMPEG, "-v", "error", "-i", str(seg_final), "-i", str(full), "-lavfi",
              f"[0:v][1:v]psnr=stats_file={psnr_log}", "-f", "null", "-"],
             desc="psnr", check=False)
        if psnr_log.exists():
            for line in psnr_log.read_text(encoding="utf-8", errors="replace").splitlines():
                d = dict(kv.split(":", 1) for kv in line.split() if ":" in kv)
                if "n" in d and "psnr_avg" in d:
                    psnr_rows[int(d["n"]) - 1] = float(d["psnr_avg"])
    except Exception:  # noqa: BLE001
        pass
    if psnr_rows:
        pv = list(psnr_rows.values())
        print(f"    PSNR：均值 {sum(pv) / len(pv):.2f}dB  最低 {min(pv):.2f}dB  "
              f"（SSIM 最低那帧 {min(worst, key=lambda r: r['all'])['n']} → "
              f"{psnr_rows.get(min(worst, key=lambda r: r['all'])['n'], 0):.2f}dB）")

    report = {
        "project": proj.name, "style": style.key, "w": w, "h": h, "fps": fps,
        "duration": plan.duration, "chapters": len(chapters), "segments": len(segs),
        "baseline": {k: round(v, 2) for k, v in tb.items()},
        "cold_total": round(tc, 2), "cold_cpu": round(tc_cpu, 2), "cold_segments": cold,
        "concat": round(t_concat, 2), "mux": round(t_mux, 2),
        "incremental_total": round(inc_time, 2), "incremental_cpu": round(inc_cpu, 2),
        "incremental_diff": {"seg0_mean_ssim": round(sum(m0) / max(1, len(m0)), 6)
                             if inc_rows else None,
                             "seg1_mean_ssim": round(sum(m1) / max(1, len(m1)), 5)
                             if inc_rows else None,
                             "seg1_min_frame": (worst1["n"] if worst1 else None),
                             "seg1_min_ssim": (round(worst1["all"], 5) if worst1 else None)},
        "incremental_segments": inc_rows, "warm_total": round(warm_time, 2),
        "ssim_mean": round(mean, 5), "ssim_min": round(min(vals), 5),
        "ssim_boundary_mean": round(fence_mean, 5),
        "ssim_low_frames": [{"n": r["n"], "all": round(r["all"], 5)} for r in low],
        "ssim_below_099": sum(1 for r in rows if r["all"] < 0.99),
        "plan": [{"index": x["index"], "start": x["start"], "end": x["end"],
                  "frames": x["frames"], "lines": x["lines"], "cut": x.get("cut_from"),
                  "key": x["key"]} for x in segs],
        "boundary": seam_log,
        "psnr_mean": round(sum(psnr_rows.values()) / max(1, len(psnr_rows)), 2) if psnr_rows else None,
        "psnr_min": round(min(psnr_rows.values()), 2) if psnr_rows else None,
        "audio_sha1": [a_seg, a_ref], "audio_same": a_seg == a_ref,
        "duration_seg": round(dur_seg, 3), "duration_ref": round(dur_ref, 3),
        "checks": [{"name": n, "ok": bool(g), "note": s} for n, g, s in checks],
    }
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
    print(f"报告 JSON：{out_dir / 'report.json'}")
    return 0 if ok == len(checks) else 1


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="按章节分段渲染（segments）")
    ap.add_argument("--selftest", action="store_true", help="跑完整自检（基线/分段/SSIM/增量/兜底）")
    ap.add_argument("--project", default=None, help="自检用的项目 id（不给就用快照/默认项目）")
    ap.add_argument("--freeze", default=None, nargs="?", const="261127-增量重跑测试-7045",
                    help="从指定项目重新拍一份自检快照（默认 261127-增量重跑测试-7045）")
    ap.add_argument("--plan", action="store_true", help="只打印切段计划")
    args = ap.parse_args(argv)
    if args.freeze:
        d = freeze_project(args.freeze)
        print(f"快照已更新：{d}")
        return 0
    if args.selftest:
        return selftest(args.project)
    if args.plan:
        from . import visuals
        proj = _selftest_project()
        if proj is None:
            print("找不到可用项目")
            return 2
        plan = Plan.load(str(proj / "plan.json"))
        print(describe(plan_segments(plan, visuals.split_chapters(plan.lines)), plan))
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":  # pragma: no cover
    import sys
    sys.exit(main())
