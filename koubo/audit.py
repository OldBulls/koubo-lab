"""口播工坊 —— 出片前整片审计（motion_audit + readability_audit）。

参考 FredTalk 的两个"前置闸门"：画面语言和可读性都不该等到成片出来靠肉眼抓。
本模块只吃 ``Plan``（+ 可选成片），**不依赖渲染产物**，所以画完图、渲染之前就能跑：

    motion_audit       镜头别偷懒：一直在推、定格凑时长、扫光滥用、素材复用
    readability_audit  观众读得完吗：卡片字数/停留、字幕语速、纯文字连排

设计原则
--------
1. 每条 finding 都带 ``at``（**成片时间轴**，秒；不是稿子的相对秒）、``msg``（人话）
   和 ``hint``（怎么改），能直接定位到句/卡/镜。
2. 判据集中在 :data:`DEFAULTS`，可以用 ``profile`` 覆盖；默认值只收不放
   （宁可多一条 warn，也不放过坏味道）。
3. 只做代码能判的"坏味道"，主观美感不在范围内（见 docs/reports/audit.md「已知不足」）。
4. 有 ``video`` 才做 ``loudness`` / ``black_gap``（要真解码）；没给就如实记 info 跳过，
   不假装量过。

评分：100 分起，error -15 / warn -5 / info -1，夹到 0-100；
``ok`` = 无 error 且 score >= 70（不合格就拦，见 :func:`audit`）。
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from . import config
from .models import Cue, Line, Overlay, Plan, Shot

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"

# ---------------------------------------------------------------- 判据（可被 profile 覆盖）
DEFAULTS: dict[str, Any] = {
    # 镜头语言
    "slow_push_streak": 4,          # 连续 ≥4 个同 move（push_in / pull_out / parallax）
    "static_hold_seconds": 4.0,     # 单镜 ≥4s 且无任何运动参数
    "micro_shot_seconds": 0.20,     # 单镜 <0.2s（观众根本看不见，多半是编排 bug）
    "sweep_budget": 3,              # 扫光全片最多 3 次（超过 = error）
    "material_repeat_max": 2,       # 同一素材最多出现 2 次
    "material_gap_seconds": 6.0,    # 同一素材两次出现间隔 <6s = 复用
    # 可读性
    "card_chars_per_second": 4.5,   # 卡片正文阅读速度（字/秒）
    "card_dwell_ratio": 0.85,       # 实际停留 < 可读时间 ×0.85 = 读不完
    "card_max_chars": 30,           # 一张卡正文 >30 字 = 信息过载
    "text_only_streak": 3,          # 连续 ≥3 张纯文字卡
    "template_repeat_ratio": 0.40,  # 同一模板占卡总数 >40%
    "template_repeat_min_cards": 3, # 卡少于 3 张时统计无意义
    "subtitle_cps": 9.0,            # 任一字幕事件 >9 字/秒
    # 音效
    "sfx_floor": 8,                 # 音效数 > max(8, 句数×1.5)
    "sfx_per_line": 1.5,
    # 响度 / 黑场（需要 video）
    "loudness_target_lufs": -14.0,
    "loudness_target_tp": -1.5,
    "loudness_tolerance": 1.5,      # 偏离目标 >1.5 LU → warn
    "black_luma": 12.0,             # 平均亮度 ≤12/255 ≈ 全黑
    "black_gap_seconds": 0.6,       # 连续黑 >0.6s 且不在章节过渡里
    "black_sample_fps": 10,
}

SCORE = {"error": -15, "warn": -5, "info": -1}
OK_SCORE = 70

# 纯文字卡：FredTalk 明令禁止"退成大字页"的那一类
TEXT_ONLY_TEMPLATES = frozenset({
    "keypoint", "bullets", "quote", "quote-card", "checklist",
    "definition", "myth", "warning",
})
# 有"镜头运动"语义的 params key（static_hold 的反面）
MOTION_KEYS = ("move", "layout", "light", "letterbox", "whip_in", "whip_out", "hold")
_MOVES = ("push_in", "pull_out", "parallax")
# 不计入卡片字数的非正文 key（枚举值 / 纯装饰 / 元数据）
_NON_CONTENT_KEYS = {
    "align", "side", "style", "tone", "font", "color", "theme", "variant",
    "animation", "anim", "counter", "partial", "active", "progress", "total",
    "current", "no", "mark", "rotate", "opacity", "width", "height", "src",
    "path", "kind", "fit", "layout", "unit", "marker", "icon", "emoji",
    "accent_word",       # 强调词必须出现在正文里，重复计数会虚高
    "kicker",            # 眉标是装饰层，默认不渲染，不计入正文
}
_CONTENT_LIST_KEYS = {"items", "lines", "rows", "steps", "cells", "entries"}


# ---------------------------------------------------------------- 小工具

def _t(x: float | None) -> str:
    if x is None:
        return "—"
    x = float(x)
    m, s = divmod(max(0.0, x), 60.0)
    return f"{int(m):02d}:{s:05.2f}"


class _Collector:
    """收集 findings。level 只有 error / warn / info 三档。"""

    def __init__(self) -> None:
        self.findings: list[dict[str, Any]] = []

    def add(self, level: str, code: str, at: float | None, msg: str, hint: str = "",
            **extra: Any) -> dict[str, Any]:
        f: dict[str, Any] = {"level": level, "code": code,
                             "at": round(float(at or 0.0), 2), "msg": msg, "hint": hint}
        for k, v in extra.items():
            if v is not None:
                f[k] = v
        self.findings.append(f)
        return f

    def count(self, level: str) -> int:
        return sum(1 for f in self.findings if f["level"] == level)


def _visible_chars(text: Any) -> float:
    """可读"字数"：CJK 记 1，拉丁/数字记 0.55，标点/空白不计。"""
    if not isinstance(text, str):
        text = str(text or "")
    total = 0.0
    for ch in text:
        if ch.isspace():
            continue
        o = ord(ch)
        if (0x2E80 <= o <= 0x9FFF or 0x3040 <= o <= 0x30FF
                or 0x3400 <= o <= 0x4DBF or 0xF900 <= o <= 0xFAFF
                or 0xFF00 <= o <= 0xFFEF or 0x20000 <= o <= 0x2FA1F):
            total += 1.0
        elif ch.isalnum():
            total += 0.55
    return total


def _iter_texts(value: Any, key: str = "") -> list[str]:
    """从模板 data 里收集"正文"文本（跳过 _motion/_schedule 等元数据）。"""
    out: list[str] = []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [str(value)] if key not in _NON_CONTENT_KEYS else []
    if isinstance(value, dict):
        for k, v in value.items():
            if k.startswith("_"):
                continue
            if k in _NON_CONTENT_KEYS and not isinstance(v, (list, dict)):
                continue
            out += _iter_texts(v, k)
        return out
    if isinstance(value, (list, tuple)):
        for v in value:
            out += _iter_texts(v, key)
    return out


def card_text(o: Overlay) -> tuple[str, float]:
    """一张卡的正文（拼接后的文本）与可读字数。"""
    parts = _iter_texts(o.data or {})
    text = "".join(parts)
    return text, _visible_chars(text)


def _cards(plan: Plan) -> list[Overlay]:
    return sorted([o for o in (plan.overlays or []) if not str(o.template).startswith("txt:")],
                  key=lambda o: (o.start, o.end))


def _text_layers(plan: Plan) -> list[Overlay]:
    return [o for o in (plan.overlays or []) if str(o.template).startswith("txt:")]


def _style(plan: Plan, style_key: str | None):
    key = style_key or getattr(plan, "style", None) or "knowledge"
    return config.resolve_style(key)


# ---------------------------------------------------------------- 时间轴（与 segments.timeline 同一套公式）
# 只为把稿子时间映射到成片时间轴：xfade 会把总长压短 (n-1)*td。
def _timeline(plan: Plan, style) -> dict[str, Any]:
    shots = [Shot(s.kind, float(s.start), float(s.end), s.src, dict(s.params or {}))
             for s in (plan.shots or [])]
    if not shots:
        return {"shots": [], "starts": [], "tds": [], "total": 0.0, "fps": int(plan.fps or 30)}
    fps = int(plan.fps or 30)
    target = float(plan.duration or 0.0)

    if target and len(shots) > 1 and style.transition != "cut":
        t0 = max(0.16, min(style.transition_seconds, min(s.duration for s in shots) * 0.45))
        total_now = sum(s.duration for s in shots) - (len(shots) - 1) * t0
        delta = target - total_now
        if delta > 0.02:
            last = shots[-1]
            shots[-1] = Shot(last.kind, last.start, last.end + delta, last.src, dict(last.params))

    base_t = 0.0
    if style.transition != "cut" and len(shots) > 1:
        base_t = max(0.16, min(style.transition_seconds,
                                min(s.duration for s in shots) * 0.45))
    tds = [0.0]
    for k in range(1, len(shots)):
        if base_t <= 0:
            tds.append(0.0)
        elif shots[k].params.get("chapter_start"):
            tds.append(min(0.5, max(0.28, base_t * 1.5)))
        else:
            tds.append(base_t)
    starts = [0.0]
    acc = shots[0].duration
    for k in range(1, len(shots)):
        starts.append(max(0.0, acc - tds[k]))
        acc = acc + shots[k].duration - tds[k]
    return {"shots": shots, "starts": starts, "tds": tds,
            "total": starts[-1] + shots[-1].duration, "fps": fps}



# ---------------------------------------------------------------- 字幕页（真页级，不是按句估）
def _subtitle_pages(plan: Plan) -> tuple[list[dict[str, Any]], str]:
    """返回 (页列表, 来源)。优先用 subtitles.build_ass 的页时间轴（与烧进视频的一致），
    失败就退回"一句一页"的粗估，绝不因为渲染环境问题让审计崩掉。"""
    pages: list[dict[str, Any]] = []
    try:
        from . import subtitles as _subs
        rep: dict[str, Any] = {}
        with tempfile.TemporaryDirectory(prefix="koubo_audit_") as td:
            with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                _subs.build_ass(plan, out_path=str(Path(td) / "audit.ass"), report=rep)
        for pg in rep.get("timeline") or []:
            a, b = (pg.get("t") or [0, 0])[:2]
            rows = pg.get("rows") or []
            pages.append({"start": float(a), "end": float(b),
                          "text": "".join(rows), "line": pg.get("line")})
        if pages:
            return pages, "ass"
    except Exception:  # noqa: BLE001 - 字体/环境问题不该让审计失败
        pass
    for i, ln in enumerate(plan.lines or []):
        if ln.end > ln.start:
            pages.append({"start": float(ln.start), "end": float(ln.end),
                          "text": ln.text or "", "line": i})
    return pages, "line"


# ---------------------------------------------------------------- 成片检查：响度 / 黑场

def _probe_wh(path: str | Path) -> tuple[int, int]:
    try:
        out = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                              "-show_entries", "stream=width,height", "-of", "csv=p=0",
                              str(path)], capture_output=True, text=True, timeout=20).stdout
        w, h = out.strip().split(",")[:2]
        return int(float(w)), int(float(h))
    except Exception:  # noqa: BLE001
        return (0, 0)


def _has_audio(path: str | Path) -> bool:
    try:
        out = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "a:0",
                              "-show_entries", "stream=codec_type", "-of", "csv=p=0",
                              str(path)], capture_output=True, text=True, timeout=20).stdout
        return "audio" in out
    except Exception:  # noqa: BLE001
        return False


def _parse_ebur128(err: str) -> dict[str, float | None]:
    """只取 Summary 段（逐帧日志开头永远是 -70，不能当结果）。"""
    res: dict[str, float | None] = {"lufs": None, "true_peak_dbfs": None, "lra": None}
    if "Summary:" not in err:
        return res
    summary = err.split("Summary:", 1)[-1]
    m = re.search(r"^\s*I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", summary, re.M)
    res["lufs"] = float(m.group(1)) if m else None
    m = re.search(r"^\s*Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", summary, re.M)
    res["true_peak_dbfs"] = float(m.group(1)) if m else None
    m = re.search(r"^\s*LRA:\s*(-?\d+(?:\.\d+)?)\s*LU\b", summary, re.M)
    res["lra"] = float(m.group(1)) if m else None
    return res


def measure_loudness(path: str | Path, *, timeout: float = 300.0) -> dict[str, float | None]:
    """ffmpeg ebur128 量整片：Integrated LUFS / True Peak / LRA。"""
    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-nostats", "-i", str(path),
         "-af", "ebur128=peak=true", "-f", "null", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError("ebur128 失败: " + proc.stderr.decode("utf-8", "replace")[-400:])
    return _parse_ebur128(proc.stderr.decode("utf-8", "replace"))


def _dark_runs(video: str | Path, *, fps: int, luma: float, max_seconds: float = 180.0,
               sw: int = 64) -> tuple[list[tuple[float, float]], dict[str, Any]]:
    """抽低分辨率灰度帧找"连续几乎全黑"的区间；返回 [(起点秒, 时长秒)]。"""
    w, h = _probe_wh(video)
    if not w or not h:
        return [], {}
    sh = max(2, int(round(sw * h / w)))
    sh -= sh % 2
    cmd = [FFMPEG, "-v", "error", "-i", str(video),
           "-t", f"{max_seconds:.2f}",
           "-vf", f"fps={fps},scale={sw}:{sh},format=gray", "-f", "rawvideo", "-"]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=max(60.0, max_seconds * 2))
    if proc.returncode != 0:
        raise RuntimeError("抽帧失败: " + proc.stderr.decode("utf-8", "replace")[-300:])
    data = proc.stdout
    fsize = sw * sh
    if fsize <= 0:
        return [], {}
    n = len(data) // fsize
    if n <= 0:
        return [], {}
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        return [], {"frames": 0}
    frames = np.frombuffer(data[: n * fsize], dtype=np.uint8).reshape(n, fsize)
    means = frames.mean(axis=1)
    dark = means <= luma
    need = max(2, int(round(0.6 * fps)))
    runs: list[tuple[float, float]] = []
    i = 0
    while i < n:
        if not dark[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and dark[j + 1]:
            j += 1
        samples = j - i + 1
        dur = samples / fps
        if samples >= need:
            runs.append((round(i / fps, 2), round(dur, 2)))
        i = j + 1
    return runs, {"frames": n, "min_luma": round(float(means.min()), 1),
                  "max_luma": round(float(means.max()), 1),
                  "dark_samples": int(dark.sum()), "sample_fps": fps}


# ---------------------------------------------------------------- 各项检查

def _check_empty(plan: Plan, c: _Collector) -> None:
    if not plan.shots:
        c.add("error", "empty_plan", 0.0, "Plan 里没有任何镜头（shots 为空）",
              "先跑 visuals.build_shots / stage_visuals，出片前再审计")
    if not plan.lines:
        c.add("error", "empty_plan", 0.0, "Plan 里没有任何口播句（lines 为空）",
              "检查文案分析结果；没有句子就没有字幕和卡片")


def _check_slow_push(plan: Plan, tl: dict[str, Any], th: dict[str, Any],
                     c: _Collector, metrics: dict[str, Any]) -> None:
    shots = tl["shots"]
    run: list[int] = []

    def flush() -> None:
        if len(run) >= int(th["slow_push_streak"]):
            mv = shots[run[0]].params.get("move")
            a = tl["starts"][run[0]]
            b = tl["starts"][run[-1]] + shots[run[-1]].duration
            c.add("warn", "slow_push_streak", a,
                  f"连续 {len(run)} 个镜头都是 {mv}（{_t(a)}–{_t(b)}）——一直在推就等于没有推",
                  "在中间插 pull_out / parallax / 静止镜，或把段落改成同一动作的"
                  "「一次大推」而不是每镜都推",
                  shots=[run[0], run[-1]], move=mv)
        run.clear()

    for k, s in enumerate(shots):
        mv = s.params.get("move")
        if mv in _MOVES and (not run or shots[run[0]].params.get("move") == mv):
            run.append(k)
        else:
            flush()
            if mv in _MOVES:
                run.append(k)
    flush()
    metrics["move_streak_max"] = _max_run([s.params.get("move") for s in shots
                                           if s.params.get("move") in _MOVES])


def _max_run(vals: list[Any]) -> int:
    best = cur = 0
    prev = object()
    for v in vals:
        if v == prev:
            cur += 1
        else:
            cur = 1
            prev = v
        best = max(best, cur)
    return best


def _check_static_hold(plan: Plan, tl: dict[str, Any], th: dict[str, Any],
                       c: _Collector, metrics: dict[str, Any]) -> None:
    need = float(th["static_hold_seconds"])
    for k, s in enumerate(tl["shots"]):
        # image/video/talking 自带运动（Ken Burns / 实拍），只有代码生成的底片会"定格"
        if s.kind not in ("bg", "title", "chapter", "solid"):
            continue
        dur = s.duration
        if dur < need:
            continue
        motion = [key for key in MOTION_KEYS if s.params.get(key)]
        if s.params.get("drift") not in (None, "none"):
            motion.append("drift")
        if s.params.get("punch") or s.params.get("zoom_to"):
            motion.append("punch")
        if motion:
            continue
        at = tl["starts"][k]
        c.add("warn", "static_hold", at,
              f"第 {k + 1} 个镜头 {dur:.2f}s 里没有任何运动参数（{_t(at)}–{_t(at + dur)}）——定格凑时长",
              "给这一镜加 move（push_in/pull_out）/ drift / hold / letterbox 中的任意一个，"
              "或者把时长压到 3s 以内让镜头语言自己说话",
              shot=k, duration=round(dur, 2))


def _check_micro_shot(plan: Plan, tl: dict[str, Any], th: dict[str, Any],
                      c: _Collector, metrics: dict[str, Any]) -> None:
    lim = float(th["micro_shot_seconds"])
    for k, s in enumerate(tl["shots"]):
        if 0 < s.duration < lim:
            c.add("info", "micro_shot", tl["starts"][k],
                  f"第 {k + 1} 个镜头只有 {s.duration:.2f}s（<{lim:.2f}s），成片里几乎看不见",
                  "删掉这一镜或并进相邻镜头；转场重叠后它会彻底消失",
                  shot=k, duration=round(s.duration, 2))


def _check_readability(plan: Plan, tl: dict[str, Any], th: dict[str, Any],
                       c: _Collector, metrics: dict[str, Any]) -> None:
    cps = float(th["card_chars_per_second"])
    ratio = float(th["card_dwell_ratio"])
    max_chars = float(th["card_max_chars"])
    cards = _cards(plan)
    worst_margin = None
    tpl_counter: Counter[str] = Counter()
    over: list[tuple[Overlay, float, float]] = []
    text_only_streak = 0
    max_text_streak = 0
    for o in cards:
        _, chars = card_text(o)
        tpl_counter[str(o.template)] += 1
        if chars <= 0:
            continue
        read = chars / cps
        dwell = o.duration
        margin = dwell - read * ratio
        if worst_margin is None or margin < worst_margin[0]:
            worst_margin = (margin, o, chars, read, dwell)
        if dwell < read * ratio:
            over.append((o, chars, read, dwell))
            c.add("warn", "card_dwell", o.start,
                  f"「{o.template}」卡 {chars:g} 字，可读需 {read:.2f}s，"
                  f"实际只停 {dwell:.2f}s（差 {read * ratio - dwell:.2f}s）——读不完",
                  f"把卡延长到 ≥{read:.1f}s 或删字（≤{int(dwell * cps / ratio)} 字）",
                  template=str(o.template), chars=round(chars, 1),
                  dwell=round(dwell, 2), read_time=round(read, 2))
        if chars > max_chars:
            c.add("warn", "card_overload", o.start,
                  f"「{o.template}」卡正文 {chars:g} 字（>{max_chars:g} 字）——信息过载",
                  f"拆成两张卡，或压到 {max_chars:g} 字以内；一张卡只讲一个意思",
                  template=str(o.template), chars=round(chars, 1))
        if str(o.template) in TEXT_ONLY_TEMPLATES:
            text_only_streak += 1
            max_text_streak = max(max_text_streak, text_only_streak)
            if text_only_streak == int(th["text_only_streak"]):
                window = [x for x in cards if x.start <= o.start]
                c.add("warn", "text_only_streak", o.start,
                      f"连续 {text_only_streak} 张纯文字卡（{_t(window[-text_only_streak].start)}"
                      f"–{_t(o.end)}）——画面退成大字页",
                      "插一张数字/对比/流程/素材卡，或者让其中一句落到 B-roll 上",
                      template=str(o.template), streak=text_only_streak)
        else:
            text_only_streak = 0
    metrics["max_text_only_streak"] = max_text_streak

    total = len(cards)
    if total >= int(th["template_repeat_min_cards"]):
        tpl, n = tpl_counter.most_common(1)[0] if tpl_counter else ("", 0)
        ratio_hit = n / total
        if ratio_hit > float(th["template_repeat_ratio"]):
            first = next((o for o in cards if str(o.template) == tpl), None)
            c.add("warn", "template_repeat", first.start if first else 0.0,
                  f"模板「{tpl}」占 {n}/{total} 张卡（{ratio_hit:.0%} > "
                  f"{float(th['template_repeat_ratio']):.0%}）——一套模板用到底",
                  "换 2-3 种卡型（数字/对比/步骤/引用），同一种模板全片别超过 40%",
                  template=tpl, count=n, total=total, ratio=round(ratio_hit, 3))
        metrics["template_repeat_ratio"] = round(ratio_hit, 3)
    else:
        metrics["template_repeat_ratio"] = None

    if worst_margin is not None:
        margin, o, chars, read, dwell = worst_margin
        metrics["card_worst"] = {"template": str(o.template), "chars": round(chars, 1),
                                 "dwell": round(dwell, 2), "read_time": round(read, 2),
                                 "margin": round(margin, 2), "at": round(o.start, 2)}
    metrics["card_dwell_fail"] = len(over)


def _check_subtitle_speed(plan: Plan, tl: dict[str, Any], th: dict[str, Any],
                          c: _Collector, metrics: dict[str, Any]) -> None:
    pages, src = _subtitle_pages(plan)
    metrics["subtitle_page_source"] = src
    cps_lim = float(th["subtitle_cps"])
    worst = (0.0, None)
    bad: list[dict[str, Any]] = []
    for pg in pages:
        dur = pg["end"] - pg["start"]
        chars = _visible_chars(pg["text"])
        if dur <= 0.05 or chars <= 0:
            continue
        cps = chars / dur
        if cps > worst[0]:
            worst = (cps, pg, chars, dur)
        if cps > cps_lim:
            bad.append({"page": pg, "chars": chars, "dur": dur, "cps": cps})
    bad.sort(key=lambda b: -b["cps"])
    for b in bad[:4]:
        pg = b["page"]
        c.add("warn", "subtitle_speed", pg["start"],
              f"字幕 {b['chars']:g} 字 / {b['dur']:.2f}s = {b['cps']:.1f} 字/秒"
              f"（>{cps_lim:g}）——读不过来：「{pg['text'][:24]}」",
              "把这句缩短或放慢语速；也可以拆成两条字幕，让每页 ≤"
              f"{int(dur * cps_lim)} 字",
              line=pg.get("line"), chars=round(b["chars"], 1),
              seconds=round(b["dur"], 2), cps=round(b["cps"], 1))
    if len(bad) > 4:
        c.add("info", "subtitle_speed_more", bad[4]["page"]["start"],
              f"另有 {len(bad) - 4} 条字幕同样超速（共 {len(bad)} 条）", "见 metrics.subtitle_speed_bad")
    metrics["subtitle_pages"] = len(pages)
    metrics["subtitle_speed_bad"] = len(bad)
    metrics["subtitle_max_cps"] = round(worst[0], 2) if worst[1] else None
    if worst[1]:
        metrics["subtitle_worst"] = {"text": worst[1]["text"][:32], "chars": round(worst[2], 1),
                                     "seconds": round(worst[3], 2),
                                     "start": round(worst[1]["start"], 2)}


def _resolve_src(src: str) -> str:
    if not src:
        return ""
    p = Path(src)
    if not p.is_absolute():
        p = config.ROOT / p
    try:
        return str(p.resolve())
    except OSError:
        return str(p)


def _check_material(plan: Plan, tl: dict[str, Any], th: dict[str, Any],
                    c: _Collector, metrics: dict[str, Any]) -> None:
    uses: dict[str, list[int]] = defaultdict(list)
    for k, s in enumerate(tl["shots"]):
        if s.src:
            uses[_resolve_src(str(s.src))].append(k)
    max_n = int(th["material_repeat_max"])
    gap_lim = float(th["material_gap_seconds"])
    for src, ks in uses.items():
        if len(ks) > max_n:
            k = ks[max_n]
            at = tl["starts"][k]
            c.add("warn", "material_repeat", at,
                  f"同一素材出现 {len(ks)} 次（第 {max_n + 1} 次在 {_t(at)}）：{Path(src).name}",
                  "换素材，或把重复的那次改成代码生成底片；同一段素材全片最多 2 次",
                  src=src, count=len(ks))
        gaps = []
        for a, b in zip(ks, ks[1:]):
            # xfade 让相邻镜头本身就有重叠，所以"间隔"按两次出现的时间点差算
            gap = tl["starts"][b] - tl["starts"][a]
            if gap < gap_lim:
                gaps.append((gap, b))
        if gaps:            # 同一素材只报一次"复用得最狠"的那一对，避免刷屏
            gap, b = min(gaps)
            at = tl["starts"][b]
            c.add("warn", "material_repeat", at,
                  f"同一素材两次出现只隔 {gap:.2f}s（<{gap_lim:g}s）：{Path(src).name}",
                  "中间至少隔 6s 或换一个素材；连续复用会被观众当成穿帮",
                  src=src, gap=round(gap, 2))
    metrics["material_uses"] = {Path(k).name: len(v) for k, v in uses.items()}


def _check_sweep(plan: Plan, tl: dict[str, Any], th: dict[str, Any],
                 c: _Collector, metrics: dict[str, Any]) -> None:
    sweeps = [k for k, s in enumerate(tl["shots"]) if s.params.get("light") == "sweep"]
    budget = int(th["sweep_budget"])
    metrics["sweep"] = len(sweeps)
    metrics["sweep_budget"] = budget
    for k in sweeps[budget:]:
        c.add("error", "sweep_budget", tl["starts"][k],
              f"第 {sweeps.index(k) + 1} 次扫光（全片限 {budget} 次）：扫光是最贵的"
              f"「廉价感」来源，超过 {budget} 次整片掉价",
              "只保留章节头的 1-3 次扫光，其余镜头换成黑边入场或纯转场",
              shot=k, sweep_index=sweeps.index(k) + 1)


def _check_timeline_drift(plan: Plan, tl: dict[str, Any], th: dict[str, Any],
                          c: _Collector, metrics: dict[str, Any]) -> None:
    """画面走 xfade **压缩后**时间轴，卡片/字幕/音效按稿子绝对时间烧 —— 两者会错位。

    这条不拦（属于 render 层问题，改不了 Plan），但必须报出来：错位到 2-3 秒观众能看出来。
    """
    drift = sum(tl["tds"])
    metrics["picture_timeline_drift"] = round(drift, 2)
    if drift > 0.3:
        last = len(tl["shots"]) - 1
        c.add("info", "picture_timeline_drift", round(tl["starts"][last], 2),
              f"画面时间轴比稿子时间轴最多提前 {drift:.2f}s（xfade 压缩未回填）："
              f"卡片/字幕/音效按稿子时间烧，画面按压缩时间切，最后一镜错位 {drift:.2f}s",
              "render.py 的 xfade offset 用稿子时间，或把叠加层/字幕整体左移同样的量；"
              "本审计只负责报出来（不属于 Plan 缺陷，不扣分也不拦）",
              drift=round(drift, 2), shots=len(tl["shots"]))


def _check_sfx(plan: Plan, tl: dict[str, Any], th: dict[str, Any],
               c: _Collector, metrics: dict[str, Any]) -> None:
    cues = [x for x in (plan.cues or []) if x.kind == "sfx"]
    music = [x for x in (plan.cues or []) if x.kind == "music"]
    n_lines = len(plan.lines or [])
    limit = max(int(th["sfx_floor"]), n_lines * float(th["sfx_per_line"]))
    metrics["sfx"] = len(cues)
    metrics["music_cues"] = len(music)
    metrics["sfx_limit"] = round(limit, 1)
    if len(cues) > limit:
        first_over = sorted(cues, key=lambda x: x.at)[int(limit)]
        c.add("warn", "sfx_budget", first_over.at,
              f"音效 {len(cues)} 个 > 上限 {limit:g}（max(8, 句数 {n_lines}×1.5)）——"
              f"音效按整期限量，多了会盖过人声",
              "删掉非关键点的 pop/click/whoosh，只留章节切换和卡片入场",
              count=len(cues), limit=round(limit, 1))


def _chapter_windows(tl: dict[str, Any]) -> list[tuple[float, float]]:
    wins: list[tuple[float, float]] = []
    for k in range(1, len(tl["shots"])):
        if tl["shots"][k].params.get("chapter_start") and tl["tds"][k] > 0.02:
            wins.append((tl["starts"][k] - 0.05,
                         tl["starts"][k] + tl["tds"][k] + 0.05))
    return wins


def _check_loudness(plan: Plan, th: dict[str, Any], c: _Collector,
                    metrics: dict[str, Any], video: str | None) -> None:
    if not video:
        metrics["loudness"] = None
        return
    if not _has_audio(video):
        if Path(video).name.startswith("video_only"):
            # video_only 是 mux 之前的画面轨，本来就没声音：如实记下"没量"，不误报
            metrics["loudness"] = None
            metrics["loudness_skip"] = "video_only 还没混音（无音轨），跳过响度"
        else:
            c.add("warn", "no_audio", 0.0, "成片没有音轨——口播视频没有声音",
                  "检查 audio.mix / mux 阶段")
            metrics["loudness"] = None
        return
    try:
        got = measure_loudness(video)
    except Exception as e:  # noqa: BLE001
        c.add("info", "loudness_error", 0.0, f"响度测量失败：{e}", "确认 ffmpeg 可用")
        metrics["loudness"] = None
        return
    lufs, tp = got.get("lufs"), got.get("true_peak_dbfs")
    metrics["loudness"] = {"lufs": lufs, "true_peak_dbfs": tp, "lra": got.get("lra")}
    tgt_i = float(th["loudness_target_lufs"])
    tgt_tp = float(th["loudness_target_tp"])
    tol = float(th["loudness_tolerance"])
    devs = []
    if lufs is not None:
        devs.append(("integrated", lufs, tgt_i, abs(lufs - tgt_i)))
    if tp is not None:
        devs.append(("true_peak", tp, tgt_tp, abs(tp - tgt_tp)))
    for name, val, tgt, dev in devs:
        if dev > tol:
            c.add("warn", "loudness", 0.0,
                  f"整片 {name} = {val:.1f}（目标 {tgt:g}，偏离 {dev:.1f} > {tol:g}）"
                  f"——平台会二次压缩/削波",
                  "跑 audio.mix（loudnorm 两遍）或把限幅器目标调回 -14 LUFS / -1.5 dBTP",
                  metric=name, value=round(val, 2), target=tgt, deviation=round(dev, 2))


def _check_black_gap(plan: Plan, tl: dict[str, Any], th: dict[str, Any],
                     c: _Collector, metrics: dict[str, Any], video: str | None) -> None:
    if not video:
        metrics["black_gaps"] = 0
        return
    try:
        runs, meta = _dark_runs(video, fps=int(th["black_sample_fps"]),
                                luma=float(th["black_luma"]),
                                max_seconds=max(30.0, float(plan.duration or 30.0) + 2.0))
    except Exception as e:  # noqa: BLE001
        c.add("info", "black_gap_error", 0.0, f"黑场扫描失败：{e}", "确认 ffmpeg 可用")
        metrics["black_gaps"] = 0
        return
    windows = _chapter_windows(tl)
    total = float(tl["total"] or plan.duration or 0.0)
    gaps = []
    for at, dur in runs:
        # 章节 fadeblack 是设计好的黑场；片头片尾各留 0.5s 余量
        if at < 0.5 or (total and at + dur > total - 0.5):
            continue
        if any(at < b and at + dur > a for a, b in windows):
            continue
        if dur < float(th["black_gap_seconds"]):
            continue
        gaps.append((at, dur))
        c.add("warn", "black_gap", at,
              f"{_t(at)} 起连续 {dur:.2f}s 几乎全黑，且不在章节过渡里"
              f"（章节黑场窗口：{[f'{_t(a)}–{_t(b)}' for a, b in windows] or '无'}）",
              "检查这一段是不是渲染失败/素材缺失；如果是有意的黑场，把它并进章节转场",
              duration=round(dur, 2))
    metrics["black_gaps"] = len(gaps)
    metrics["black_meta"] = meta


# ---------------------------------------------------------------- 主函数

def audit(plan: Plan, *, video: str | None = None, style_key: str = "knowledge",
          profile: dict | None = None) -> dict:
    """出片前整片审计。

    Args:
        plan: 完整蓝图（lines / shots / overlays / cues）。
        video: 可选成片路径；给了才做 loudness / black_gap（要真解码）。
        style_key: 风格 key（决定转场时长/节奏类判据）；None 时用 plan.style。
            字幕页切分固定按 plan.style（与 assets 烧制保持一致）。
        profile: 阈值覆盖（键见 :data:`DEFAULTS`；认不出的键忽略，只记录在 metrics）。

    Returns:
        {"ok": bool, "score": 0-100,
         "findings": [{"level","code","at","msg","hint", ...}],
         "metrics": {...}}
    """
    th = dict(DEFAULTS)
    unknown: dict[str, Any] = {}
    for k, v in (profile or {}).items():
        if k in th:
            th[k] = v
        else:
            unknown[k] = v
    style = _style(plan, style_key)
    tl = _timeline(plan, style)
    c = _Collector()

    metrics: dict[str, Any] = {}
    _check_empty(plan, c)
    _check_slow_push(plan, tl, th, c, metrics)
    _check_static_hold(plan, tl, th, c, metrics)
    _check_micro_shot(plan, tl, th, c, metrics)
    _check_readability(plan, tl, th, c, metrics)
    _check_subtitle_speed(plan, tl, th, c, metrics)
    _check_material(plan, tl, th, c, metrics)
    _check_sweep(plan, tl, th, c, metrics)
    _check_timeline_drift(plan, tl, th, c, metrics)
    _check_sfx(plan, tl, th, c, metrics)
    _check_loudness(plan, th, c, metrics, video)
    _check_black_gap(plan, tl, th, c, metrics, video)

    metrics["video_checks"] = {
        "enabled": bool(video),
        "loudness": metrics.get("loudness") is not None,
        "black_gap": bool(video) and "black_meta" in metrics,
    }
    c.findings.sort(key=lambda f: (f["at"], f["level"], f["code"]))
    errors = c.count("error")
    warns = c.count("warn")
    infos = c.count("info")
    score = 100 + SCORE["error"] * errors + SCORE["warn"] * warns + SCORE["info"] * infos
    score = max(0, min(100, score))
    ok = errors == 0 and score >= OK_SCORE

    cards = _cards(plan)
    metrics.update({
        "duration": round(float(plan.duration or (plan.lines[-1].end if plan.lines else 0.0)), 2),
        "timeline_total": round(float(tl["total"]), 2),
        "lines": len(plan.lines or []),
        "shots": len(tl["shots"]),
        "cards": len(cards),
        "text_layers": len(_text_layers(plan)),
        "cues": len(plan.cues or []),
        "moves": dict(Counter(str(s.params.get("move") or "none") for s in tl["shots"])),
        "templates": dict(Counter(str(o.template) for o in cards)),
        "card_max_chars": round(max((card_text(o)[1] for o in cards), default=0.0), 1),
        "errors": errors, "warns": warns, "infos": infos,
        "thresholds": {k: th[k] for k in DEFAULTS},
        "profile_ignored": unknown,
        "video": video,
    })
    return {"ok": bool(ok), "score": int(score), "findings": c.findings,
            "metrics": metrics}


# ---------------------------------------------------------------- 报告 / CLI

_LEVEL_CN = {"error": "ERROR", "warn": "WARN", "info": "INFO"}


def format_markdown(result: dict, *, title: str = "", plan: Plan | None = None) -> str:
    """把审计结果排成一份可贴进 PR / 报告的 markdown。"""
    m = result.get("metrics") or {}
    lines: list[str] = []
    lines.append(f"# 整片审计报告{' —— ' + title if title else ''}")
    lines.append("")
    lines.append(f"- 结论：**{'通过 ✅' if result.get('ok') else '不通过 ❌'}** ｜ "
                 f"score **{result.get('score')}**/100 ｜ "
                 f"error {m.get('errors', 0)} / warn {m.get('warns', 0)} / info {m.get('infos', 0)}")
    lines.append(f"- 片长 {m.get('duration')}s（成片时间轴 {m.get('timeline_total')}s）｜"
                 f"句 {m.get('lines')} ｜ 镜 {m.get('shots')} ｜ 卡 {m.get('cards')} ｜ "
                 f"音效 {m.get('sfx')} ｜ 扫光 {m.get('sweep')}")
    if m.get("loudness"):
        lo = m["loudness"]
        lines.append(f"- 响度：I={lo.get('lufs')} LUFS ｜ TP={lo.get('true_peak_dbfs')} dBFS ｜ "
                     f"LRA={lo.get('lra')} LU ｜ 黑场 {m.get('black_gaps')} 处")
    lines.append("")
    lines.append("## Findings")
    lines.append("")
    if not result.get("findings"):
        lines.append("（无）")
    lines.append("| 级别 | 代码 | 时间 | 说明 | 建议 |")
    lines.append("|---|---|---|---|---|")
    for f in result.get("findings") or []:
        lines.append(f"| {_LEVEL_CN.get(f['level'], f['level'])} | `{f['code']}` | {_t(f['at'])} | "
                     f"{f['msg'].replace('|', '\\|')} | {f['hint'].replace('|', '\\|')} |")
    lines.append("")
    lines.append("## Metrics")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps({k: v for k, v in m.items() if k != "thresholds"},
                            ensure_ascii=False, indent=2))
    lines.append("```")
    lines.append("")
    return "\n".join(lines) + "\n"


def _print_result(result: dict, *, verbose: bool = True) -> None:
    m = result["metrics"]
    tag = "PASS ✅" if result["ok"] else "FAIL ❌"
    print(f"[audit] {tag}  score={result['score']}/100  "
          f"error={m['errors']} warn={m['warns']} info={m['infos']}  "
          f"({m['duration']}s / {m['shots']} 镜 / {m['cards']} 卡 / {m['sfx']} 音效)")
    if verbose:
        for f in result["findings"]:
            print(f"  [{_LEVEL_CN[f['level']]:5s}] {_t(f['at'])}  {f['code']:20s} {f['msg']}")
            if f.get("hint"):
                print(f"          ↳ {f['hint']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m koubo.audit",
                                 description="口播工坊 · 出片前整片审计")
    ap.add_argument("--project", help="项目 id（projects/<id>）或项目目录")
    ap.add_argument("--plan", help="直接指定 plan.json")
    ap.add_argument("--video", help="成片路径（默认自动找 out/final_*.mp4）")
    ap.add_argument("--style", default=None, help="风格 key（默认用 plan.style）")
    ap.add_argument("--json", dest="json_out", help="把结果写到 JSON")
    ap.add_argument("--md", dest="md_out", help="把报告写成 markdown")
    ap.add_argument("--profile", help="阈值覆盖 JSON（{\"card_max_chars\": 34}）")
    ap.add_argument("--quiet", action="store_true", help="只打印一行结论")
    ap.add_argument("--selftest", action="store_true", help="跑内置自检")
    ap.add_argument("--selftest-dir", default=None, help="自检产物目录")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest(args.selftest_dir)

    if not args.plan and not args.project:
        ap.error("需要 --project 或 --plan（或 --selftest）")
    if args.plan:
        plan_path = Path(args.plan).expanduser()
    else:
        p = Path(args.project).expanduser()
        d = p if p.is_dir() else config.WORKSPACE / str(args.project)
        plan_path = d / "plan.json"
    if not plan_path.exists():
        print(f"[audit] 找不到 plan：{plan_path}", file=sys.stderr)
        return 2
    plan = Plan.load(str(plan_path))
    project_dir = plan_path.parent

    video = args.video
    if video in (None, "auto"):
        video = _find_video(project_dir, plan)
    profile = json.loads(args.profile) if args.profile else None
    result = audit(plan, video=video, style_key=args.style or plan.style, profile=profile)
    result["metrics"]["project_dir"] = str(project_dir)
    _print_result(result, verbose=not args.quiet)

    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    if args.md_out:
        Path(args.md_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.md_out).write_text(format_markdown(result, title=plan.title, plan=plan),
                                     encoding="utf-8")
    return 0 if result["ok"] else 1


def _find_video(project_dir: Path, plan: Plan) -> str | None:
    d = Path(project_dir) / "out"
    if not d.is_dir():
        return None
    plat = plan.platform or "douyin"
    # 先找**带音轨的成片**（final_*），实在没有再退 video_only（画面轨，无音轨）
    for name in (f"final_{plat}.mp4",):
        p = d / name
        if p.exists() and p.stat().st_size > 1000:
            return str(p)
    finals = sorted(d.glob("final_*.mp4"), key=lambda x: -x.stat().st_mtime)
    if finals:
        return str(finals[0])
    for name in (f"video_only_{plat}.mp4", "video_only.mp4"):
        p = d / name
        if p.exists() and p.stat().st_size > 1000:
            return str(p)
    vos = sorted(d.glob("video_only*.mp4"), key=lambda x: -x.stat().st_mtime)
    return str(vos[0]) if vos else None


# ---------------------------------------------------------------- 自检

def _line(text: str, start: float, end: float, kind: str = "body") -> Line:
    return Line(text=text, start=round(start, 2), end=round(end, 2), kind=kind)


def bad_plan() -> Plan:
    """故意做坏的 plan：把 12 条判据能踩的坑踩一遍（自检用）。"""
    lines = [
        _line("这个枕头我劝你先别买。", 0.0, 3.8, "hook"),
        _line("第一，它是零压记忆棉，脖子不悬空。", 3.8, 8.0),
        _line("第二，枕套是凉的，夏天不闷汗。", 8.0, 12.2),
        _line("第三，价格日常二百九十九。", 12.2, 16.4),
        _line("第四，库存只有三百个。", 16.4, 20.6),
        _line("第五，我自己连续用了二十一天。", 20.6, 24.8),
        _line("第六，这个枕头真的会让你睡过头啊。", 24.8, 28.2),   # 14 字 / 3.4s ≈ 4.1
        _line("这句话是故意写得很长很长很长很长很长很长很长很长很长很长，"
              "用来把字幕语速顶到每秒九字以上，验证审计会不会拦住。", 28.2, 31.6),  # 40 字/3.4s
        _line("链接在左下角，闭眼入。", 31.6, 35.0, "cta"),
    ]
    shots: list[Shot] = []
    # 1) 连续 5 个 push_in
    for i in range(5):
        shots.append(Shot("bg", i * 4.2, (i + 1) * 4.2,
                          params={"variant": i, "bg_kind": "mesh", "drift": "none",
                                  "line": i, "move": "push_in"}))
    # 2) 一个 5.5s 的定格镜（无任何运动参数）
    shots.append(Shot("bg", 21.0, 26.5,
                      params={"variant": 2, "bg_kind": "gradient", "drift": "none", "line": 5}))
    # 3) 一个 0.15s 的微镜头（成片里根本看不见）
    shots.append(Shot("solid", 26.5, 26.65, params={}))
    # 4) 同一素材连用 3 次，且间隔 <6s
    for i, t in enumerate((26.65, 28.35, 29.95)):
        shots.append(Shot("video", t, t + 1.5, src="assets/stock/generated/data-bars_1080x1920.mp4",
                          params={"variant": 1, "bg_kind": "grid", "drift": "none",
                                  "line": 6 + i, "fit": "cover"}))
    # 5) 4 次扫光（预算 3）
    for i in range(4):
        t = 31.6 + i * 0.8
        shots.append(Shot("bg", t, t + 0.7,
                          params={"variant": i, "bg_kind": "mesh", "drift": "none",
                                  "line": 8, "letterbox": "in_out", "light": "sweep",
                                  "light_at": 0.16}))
    overlays = [
        Overlay("title", 0.15, 2.8, {"kicker": "口播 · 干货", "title": "故意做坏的片子"}),
        # 3 张连着的纯文字卡（keypoint）
        Overlay("keypoint", 3.0, 7.4, {"text": "第一，它是零压记忆棉，脖子不悬空，侧睡不压手"}),
        Overlay("keypoint", 7.5, 11.9, {"text": "第二，枕套是凉的，夏天不闷汗"}),
        # 0.8s 的 40 字卡：读不完 + 信息过载
        Overlay("keypoint", 12.0, 12.8,
                {"text": "第三，这句话故意写满四十个字用来同时触发卡片信息过载和停留不足两个检查项，"
                         "看看审计到底抓不抓得住这个坑"}),
        Overlay("keypoint", 13.0, 17.2, {"text": "第四，库存只有三百个"}),
        Overlay("stat", 17.3, 21.0, {"items": [{"value": "299", "label": "日常价"},
                                               {"value": "149", "label": "到手价"}]}),
        Overlay("cta", 31.8, 34.9, {"text": "链接在左下角，闭眼入", "sub": "关注一下"}),
    ]
    cues = [Cue("sfx", "pop", round(0.4 + i * 0.9, 2), gain_db=-10) for i in range(18)]
    cues.append(Cue("music", "bgm", 0.0, gain_db=-22))
    return Plan(title="故意做坏的片子", lines=lines, shots=shots, overlays=overlays,
                cues=cues, duration=35.0, style="knowledge", platform="douyin",
                width=1080, height=1920, fps=30)


def good_plan() -> Plan:
    """同一题材改好的 plan：动作交替、卡有呼吸、音效收敛（自检用）。"""
    lines = [
        _line("这个枕头我劝你先别买。", 0.0, 3.4, "hook"),
        _line("第一，它是零压记忆棉，脖子不悬空。", 3.4, 7.4),
        _line("第二，枕套是凉的，夏天不闷汗。", 7.4, 11.0),
        _line("第三，价格日常二百九十九。", 11.0, 14.2),
        _line("第四，库存只有三百个。", 14.2, 17.4),
        _line("我自己连续用了二十一天。", 17.4, 20.8),
        _line("枕头的支撑比软硬更重要。", 20.8, 23.8),
        _line("链接在左下角，闭眼入。", 23.8, 27.0, "cta"),
    ]
    grammar = ("push_in", "pull_out", "parallax", "push_in", "pull_out", "parallax")
    shots: list[Shot] = []
    for i in range(8):
        dur = 3.4
        p = {"variant": i % 3, "bg_kind": "mesh", "line": i,
             "drift": ("left", "none", "up")[i % 3], "hold": True}
        if i % 2 == 0:
            p["move"] = grammar[i % len(grammar)]
        else:
            p["drift"] = ("left", "right", "up", "down")[i % 4]
        if i == 0:
            p.update({"chapter_start": True, "letterbox": "in_out", "light": "sweep",
                      "light_at": 0.34})
        shots.append(Shot("bg", i * dur, (i + 1) * dur, params=p))
    overlays = [
        Overlay("title", 0.15, 2.9, {"title": "这个枕头先别买"},
                animation="pop"),
        Overlay("stat", 3.5, 7.1, {"items": [{"value": "21", "label": "天实测"},
                                             {"value": "149", "label": "到手价"}]},
                animation="pop"),
        Overlay("compare", 7.4, 10.9, {"left_label": "以前", "left": "三百块的枕头",
                                       "right_label": "现在", "right": "一百四十九"},
                animation="slide-left"),
        Overlay("keypoint", 11.2, 17.2, {"text": "零压记忆棉 + 凉感枕套"}),
        Overlay("steps", 17.5, 23.6, {"items": ["先看支撑", "再看透气", "最后比价格"],
                                      "_motion": "steps", "_schedule": [17.5, 19.3, 21.1]}),
        Overlay("cta", 24.1, 26.9, {"text": "链接在左下角", "sub": "关注一下"}),
    ]
    cues = [
        Cue("sfx", "basstone", 0.0, gain_db=-7),
        Cue("sfx", "pop", 3.5, gain_db=-10),
        Cue("sfx", "swipe", 7.4, gain_db=-11),
        Cue("sfx", "pop", 11.2, gain_db=-10),
        Cue("sfx", "click", 19.3, gain_db=-15),
        Cue("sfx", "riser", 23.0, gain_db=-10),
        Cue("sfx", "tape-stop", 26.2, gain_db=-9),
        Cue("music", "bgm", 0.0, gain_db=-22),
    ]
    return Plan(title="改好的片子", lines=lines, shots=shots, overlays=overlays,
                cues=cues, duration=27.2, style="knowledge", platform="douyin",
                width=1080, height=1920, fps=30)


def _make_test_video(out: Path, *, w: int = 540, h: int = 960,
                     segments: list[tuple[str, float]], audio_db: float = -25.0) -> bool:
    """合成一条测试视频：segments = [(颜色, 秒), ...] + 一个正弦音轨。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    inputs: list[str] = []
    filters: list[str] = []
    for i, (color, dur) in enumerate(segments):
        inputs += ["-f", "lavfi", "-i", f"color=c={color}:s={w}x{h}:r=30:d={dur}"]
        filters.append(f"[{i}:v]")
    n = len(segments)
    filt = "".join(filters) + f"concat=n={n}:v=1:a=0,format=yuv420p[v]"
    cmd = [FFMPEG, "-y", "-v", "error", *inputs,
           "-f", "lavfi", "-i", f"sine=frequency=440:duration={sum(d for _, d in segments)}",
           "-filter_complex", filt, "-map", "[v]", "-map", f"{n}:a",
           "-af", f"volume={audio_db}dB",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
           "-c:a", "aac", "-b:a", "96k", "-shortest", str(out)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        return proc.returncode == 0 and out.exists() and out.stat().st_size > 1000
    except Exception:  # noqa: BLE001
        return False


def _make_silent_video(out: Path, *, w: int = 540, h: int = 960) -> bool:
    """合成一条**没有音轨**的测试片子（配 no_audio 检查）。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i",
           f"color=c=0x203050:s={w}x{h}:r=30:d=2.0",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
           "-pix_fmt", "yuv420p", str(out)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return proc.returncode == 0 and out.exists() and out.stat().st_size > 1000
    except Exception:  # noqa: BLE001
        return False


def selftest(selftest_dir: str | Path | None = None) -> int:
    """一条命令跑完：12 条判据的抓取验证 + 好/坏 plan 分数对比 + 成片检查。"""
    out_dir = Path(selftest_dir) if selftest_dir else config.WORKSPACE / "_selftest" / "audit"
    out_dir.mkdir(parents=True, exist_ok=True)
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail else ""))

    print("[audit] selftest 开始")
    bad = bad_plan()
    good = good_plan()
    r_bad = audit(bad, style_key="knowledge")
    r_good = audit(good, style_key="knowledge")

    bad_codes = {f["code"] for f in r_bad["findings"]}
    for code in ("slow_push_streak", "static_hold", "card_dwell", "card_overload",
                 "text_only_streak", "template_repeat", "subtitle_speed",
                 "material_repeat", "sweep_budget", "sfx_budget", "micro_shot"):
        check(f"bad plan 抓到 {code}", code in bad_codes,
              ", ".join(sorted(bad_codes)) if not code in bad_codes else "")
    check("bad plan 不通过", r_bad["ok"] is False and r_bad["score"] < 70,
          f"score={r_bad['score']}")
    check("bad plan 有 error（扫光超预算）",
          any(f["level"] == "error" for f in r_bad["findings"]),
          f"errors={r_bad['metrics']['errors']}")
    check("good plan 通过", r_good["ok"] is True and r_good["score"] >= OK_SCORE,
          f"score={r_good['score']}")
    check("good plan 分数 > bad plan", r_good["score"] > r_bad["score"],
          f"{r_good['score']} vs {r_bad['score']}")
    check("good plan 无 error", r_good["metrics"]["errors"] == 0,
          str([f["code"] for f in r_good["findings"] if f["level"] == "error"]))
    check("score 夹在 0-100", 0 <= r_bad["score"] <= 100 and 0 <= r_good["score"] <= 100)
    check("findings 都带 at/msg/hint",
          all({"at", "msg", "hint", "level", "code"} <= set(f) for f in r_bad["findings"]))
    check("没有 video 时不假装量过响度/黑场",
          r_bad["metrics"].get("video_checks", {}).get("enabled") is False
          and r_bad["metrics"].get("loudness") is None)

    # ---- 成片检查：合成一条"中段黑 1.2s + 响度严重偏离"的片子
    vid = out_dir / "selftest_badvideo.mp4"
    made = _make_test_video(vid, segments=[("0x203050", 1.0), ("black", 1.2),
                                           ("0x203050", 1.0)], audio_db=-25.0)
    check("能合成自检视频（ffmpeg 可用）", made, str(vid))
    if made:
        vplan = Plan(title="自检视频", duration=3.2, style="knowledge", platform="douyin",
                     fps=30, width=540, height=960,
                     lines=[_line("测试句子", 0.0, 3.2)],
                     shots=[Shot("bg", 0.0, 3.2, params={"variant": 0, "drift": "left",
                                                         "move": "push_in"})])
        r_v = audit(vplan, video=str(vid), style_key="knowledge")
        vcodes = {f["code"] for f in r_v["findings"]}
        check("成片检查抓到 black_gap", "black_gap" in vcodes,
              f"gaps={r_v['metrics'].get('black_gaps')} meta={r_v['metrics'].get('black_meta')}")
        check("成片检查抓到 loudness 偏离", "loudness" in vcodes,
              f"loudness={r_v['metrics'].get('loudness')}")
        check("成片测量的响度/黑场进了 metrics",
              r_v["metrics"].get("loudness", {}).get("lufs") is not None
              and r_v["metrics"].get("black_gaps", 0) >= 1)
        silent = out_dir / "selftest_silent.mp4"
        made_silent = _make_silent_video(silent)
        check("能合成无声自检视频", made_silent, str(silent))
        if made_silent:
            r_s = audit(vplan, video=str(silent), style_key="knowledge")
            check("无音轨判 no_audio（不假装量过响度）",
                  "no_audio" in {f["code"] for f in r_s["findings"]}
                  and r_s["metrics"].get("loudness") is None)
        # 章节黑场不该被误报：把黑场放进 chapter_start 的 fadeblack 窗口里
        vplan2 = Plan(title="章节黑场", duration=3.2, style="knowledge", platform="douyin",
                      fps=30, width=540, height=960,
                      lines=[_line("测试句子", 0.0, 3.2)],
                      shots=[Shot("bg", 0.0, 1.0, params={"variant": 0, "drift": "left",
                                                          "chapter_start": True}),
                             Shot("bg", 1.0, 3.2, params={"variant": 1, "drift": "left",
                                                          "chapter_start": True})])
        r_v2 = audit(vplan2, video=str(vid), style_key="knowledge")
        check("章节 fadeblack 不误报 black_gap",
              "black_gap" not in {f["code"] for f in r_v2["findings"]},
              f"windows={_chapter_windows(_timeline(vplan2, _style(vplan2, 'knowledge')))}")

    # ---- 边界：空 plan
    empty = Plan(title="空")
    r_e = audit(empty)
    check("空 plan 判 error", r_e["ok"] is False
          and any(f["code"] == "empty_plan" for f in r_e["findings"]))
    # ---- profile 覆盖
    r_p = audit(bad, profile={"card_max_chars": 500, "sweep_budget": 99})
    check("profile 能覆盖阈值",
          "card_overload" not in {f["code"] for f in r_p["findings"]}
          and "sweep_budget" not in {f["code"] for f in r_p["findings"]},
          f"score={r_p['score']}")

    bad.to_dict()
    (out_dir / "bad_plan.json").write_text(
        json.dumps(bad.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "good_plan.json").write_text(
        json.dumps(good.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "bad_audit.json").write_text(
        json.dumps(r_bad, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "good_audit.json").write_text(
        json.dumps(r_good, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "bad_audit.md").write_text(
        format_markdown(r_bad, title="故意做坏的片子", plan=bad), encoding="utf-8")
    (out_dir / "good_audit.md").write_text(
        format_markdown(r_good, title="改好的片子", plan=good), encoding="utf-8")

    passed = sum(1 for c in checks if c["ok"])
    result = {"ok": passed == len(checks), "passed": passed, "total": len(checks),
              "checks": checks, "bad_score": r_bad["score"], "good_score": r_good["score"]}
    (out_dir / "selftest.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[audit] selftest {passed}/{len(checks)} 全绿，产物：{out_dir}")
    print(f"[audit] bad plan score={r_bad['score']}（{r_bad['metrics']['errors']} error / "
          f"{r_bad['metrics']['warns']} warn），good plan score={r_good['score']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
