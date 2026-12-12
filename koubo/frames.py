"""口播工坊 —— 关键帧审看（联系表 + 逐帧 review.md）。

为什么要有这一层：以前只能等**整片渲完**再靠肉眼抽帧，发现问题时已经花掉一次
全片渲染的时间。这里改成"用当期真实文字/素材先出几张关键帧"：

    * 素材来源：已渲的卡片 PNG（cards/*.png）+ 镜头片段（clips/*.mp4），
      或者已经合好的 out/video_only*.mp4 / out/final_*.mp4；
    * 只抽帧/合成单帧，**不重新渲染整片**；
    * 每个帧带时间码，按卡 / 镜头 / 章节三个维度挑代表帧；
    * 同时产出 review.md，列出「时间 / 卡模板 / 字幕文本 / 该帧可能的问题」，
      给人逐条批注（通过 / 要改）。

时间码口径（很重要）：
    render.py 里画面走的是 xfade **压缩后**的时间轴（每镜起点提前一个转场），
    而卡片/字幕是按 Overlay.start / Line.start 的**稿子绝对时间**烧上去的。
    所以本模块取帧时：卡/章节帧用稿子时间（= 卡片真的出现的时间），
    镜头帧用压缩时间（= 这镜画面真的在的位置）；联系表上的时间码都是成片时间码。

两个来源的区别：
    video   —— 成片已合好（含卡片+字幕），帧最真实，适合"临发布前复核"；
    layers  —— 只有 clips + cards 时（**整片还没渲**），按 render 的几何把卡片
               贴到镜头帧上，适合"开渲之前先看图提意见"。
``source="auto"`` 优先 video，没有再退回 layers；两边都没有就明确返回
``{"ok": False, "reason": ...}``，绝不假装成功。
"""
from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import config
from .models import Line, Overlay, Plan, Shot

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
PER_CHOICES = ("card", "shot", "segment")

# 卡片动画普遍 0.2-0.32s 入场；+0.6s 视为"完全显示"
CARD_FULL_SECONDS = 0.6
CELL_W = {4: 300, 6: 260, 8: 230}       # 每行几张 → 单格宽（按张数自动降档）
MAX_CELL_W = 300
MIN_CELL_W = 150


# ---------------------------------------------------------------- 小工具

def _tc(t: float) -> str:
    t = max(0.0, float(t))
    m, s = divmod(t, 60.0)
    return f"{int(m):02d}:{s:05.2f}"


def _run(cmd: list[str], *, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)


def _probe_duration(path: str | Path) -> float:
    try:
        out = _run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                    "-of", "csv=p=0", str(path)], timeout=30).stdout.decode().strip()
        return float(out)
    except Exception:  # noqa: BLE001
        return 0.0


def _probe_wh(path: str | Path) -> tuple[int, int]:
    try:
        out = _run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=width,height", "-of", "csv=p=0",
                    str(path)], timeout=30).stdout.decode().strip()
        w, h = out.split(",")[:2]
        return int(float(w)), int(float(h))
    except Exception:  # noqa: BLE001
        return (0, 0)


def _find_font() -> str | None:
    for p in (config.FONTS / "MiSans-Semibold.otf", config.FONTS / "MiSans-Medium.otf",
              config.FONTS / "MiSans-Regular.otf",
              Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
              Path("/System/Library/Fonts/STHeiti Medium.ttc")):
        if Path(p).exists():
            return str(p)
    return None


_FONT_CACHE: dict[int, Any] = {}


def _font(size: int):
    from PIL import ImageFont
    size = max(10, int(size))
    if size in _FONT_CACHE:
        return _FONT_CACHE[size]
    path = _find_font()
    font = None
    if path:
        try:
            font = ImageFont.truetype(path, size)
        except Exception:  # noqa: BLE001
            font = None
    if font is None:
        font = ImageFont.load_default()
    _FONT_CACHE[size] = font
    return font


# ---------------------------------------------------------------- 项目 / 素材定位

def _find_project(plan: Plan, out_path: Path | None) -> Path | None:
    """先顺着 out_path 往上找，再按标题+台词指纹在 projects/ 里找。"""
    if out_path:
        p = Path(out_path).resolve()
        for parent in [p.parent, *p.parents]:
            if (parent / "cards").is_dir() or (parent / "plan.json").exists():
                return parent
            if parent == parent.parent:
                break
    sig = _plan_sig(plan)
    try:
        cands = sorted(config.WORKSPACE.iterdir())
    except OSError:
        return None
    for d in cands:
        pf = d / "plan.json"
        if not pf.is_file():
            continue
        try:
            other = Plan.load(str(pf))
        except Exception:  # noqa: BLE001
            continue
        if _plan_sig(other) == sig:
            return d
    return None


def _plan_sig(plan: Plan) -> str:
    import hashlib
    raw = "|".join([plan.title or "",
                    ";".join((l.text or "").strip() for l in (plan.lines or []))])
    return f"{len(plan.lines or [])}:{hashlib.md5(raw.encode('utf-8')).hexdigest()[:12]}"


def _style(plan: Plan):
    return config.resolve_style(getattr(plan, "style", None))


def _platform(plan: Plan):
    return config.resolve_platform(getattr(plan, "platform", None))


def _sub_top(plan: Plan, h: int) -> int:
    """和 pipeline.stage_render 同一条公式：字幕安全区上沿。"""
    style = _style(plan)
    plat = _platform(plan)
    fs = style.sub_size * (h / (1920 if h >= (plan.width or 1080) else 1080))
    return int(h - plat.safe_bottom - 2 * fs * 1.3)


def _load_index(project_dir: Path | None, plan: Plan) -> list[dict[str, Any]]:
    """读 cards/_index.json（含 _frames/_schedule）；没有就按 plan.overlays 反推。"""
    items: list[dict[str, Any]] = []
    if project_dir:
        idx = Path(project_dir) / "cards" / "_index.json"
        if idx.is_file():
            try:
                raw = json.loads(idx.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    return [x for x in raw if isinstance(x, dict)]
            except Exception:  # noqa: BLE001
                pass
    # 反推：文件名约定 <idx:02d>_<tpl>.png；没有 PNG 也保留条目（video 源不需要 PNG）
    overlays = sorted(plan.overlays or [], key=lambda o: (o.start, o.end))
    for i, o in enumerate(overlays):
        png = None
        if project_dir:
            stem = f"{i:02d}_{str(o.template).replace(':', '_')}"
            cand = Path(project_dir) / "cards" / f"{stem}.png"
            if cand.exists():
                png = str(cand)
            elif (Path(project_dir) / "cards").is_dir():
                hits = sorted((Path(project_dir) / "cards").glob(f"{i:02d}_*.png"))
                png = str(hits[0]) if hits else None
        items.append({"module": "txt" if str(o.template).startswith("txt:") else "card",
                      "tpl": str(o.template), "png": png, "start": o.start, "end": o.end,
                      "anchor": o.anchor, "animation": o.animation, "width": o.width,
                      "data": o.data or {}})
    return items


def _source_video(project_dir: Path | None, plan: Plan, source: str) -> str | None:
    if source == "layers" or not project_dir:
        return None
    d = Path(project_dir) / "out"
    if not d.is_dir():
        return None
    plat = plan.platform or "douyin"
    cands = [f"final_{plat}.mp4", "video_only.mp4", f"video_only_{plat}.mp4"]
    for name in cands:
        p = d / name
        if p.exists() and p.stat().st_size > 1000:
            return str(p)
    if source == "video":
        pool = sorted(list(d.glob("final_*.mp4")) + list(d.glob("video_only*.mp4")),
                      key=lambda x: -x.stat().st_mtime)
        return str(pool[0]) if pool else None
    # auto：任意已合好的成片都行（base.mp4 没有卡片，不要）
    pool = sorted([p for p in list(d.glob("final_*.mp4")) + list(d.glob("video_only*.mp4"))
                   if p.stat().st_size > 1000], key=lambda x: -x.stat().st_mtime)
    return str(pool[0]) if pool else None


# ---------------------------------------------------------------- 时间轴：稿子时间 → 成片时间
def _timeline(plan: Plan) -> dict[str, Any]:
    """与 segments.timeline 同一条公式（xfade 会压短总长），失败就退回稿子时间轴。"""
    try:
        from . import segments as _seg
        return _seg.timeline(plan, _style(plan))
    except Exception:  # noqa: BLE001 - 复用不了就自己算
        style = _style(plan)
        shots = [Shot(s.kind, float(s.start), float(s.end), s.src, dict(s.params or {}))
                 for s in (plan.shots or [])]
        fps = int(plan.fps or 30)
        if not shots:
            return {"shots": [], "starts": [], "tds": [], "total": 0.0, "fps": fps}
        target = float(plan.duration or 0.0)
        if target and len(shots) > 1 and style.transition != "cut":
            t0 = max(0.16, min(style.transition_seconds, min(s.duration for s in shots) * 0.45))
            total_now = sum(s.duration for s in shots) - (len(shots) - 1) * t0
            delta = target - total_now
            if delta > 0.02:
                last = shots[-1]
                shots[-1] = Shot(last.kind, last.start, last.end + delta, last.src,
                                 dict(last.params))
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



def _shot_at(tl: dict[str, Any], t: float) -> int:
    shots, starts = tl.get("shots") or [], tl.get("starts") or []
    if not shots:
        return 0
    idx = 0
    for k, st in enumerate(starts):
        if st <= t + 1e-6:
            idx = k
        else:
            break
    return min(idx, len(shots) - 1)


# ---------------------------------------------------------------- 取帧

def _grab(video: str | Path, t: float, out_png: Path, *, width: int | None = None) -> bool:
    """从视频里抽一帧（不重编整片，精确 seek）。"""
    out_path = Path(out_png)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    vf = [f"scale={int(width)}:-2"] if width else []
    cmd = [FFMPEG, "-y", "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", str(video),
           "-frames:v", "1"]
    if vf:
        cmd += ["-vf", vf[0]]
    cmd += [str(out_path)]
    try:
        proc = _run(cmd, timeout=60)
    except Exception:  # noqa: BLE001
        return False
    return proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 500


def _pick_card_png(item: dict[str, Any], t: float) -> str | None:
    """多帧卡（数字滚动/逐条点亮）按 _schedule 选"已经亮到第几帧"。"""
    data = item.get("data") or {}
    frames = [str(x) for x in (data.get("_frames") or []) if x]
    schedule = [float(x) for x in (data.get("_schedule") or [])]
    if frames:
        idx = 0
        for i, s in enumerate(schedule[: len(frames)]):
            if s <= t + 1e-6:
                idx = i
        for i in (idx, 0, len(frames) - 1):
            if 0 <= i < len(frames) and Path(frames[i]).exists():
                return frames[i]
    png = item.get("png")
    return str(png) if png and Path(str(png)).exists() else None


def _layer_order(tpl: str) -> int:
    if tpl == "txt:bignum":
        return 0
    if tpl in ("txt:corner", "txt:dots"):
        return 2
    return 1


def _active_items(items: list[dict[str, Any]], t: float) -> list[dict[str, Any]]:
    out = [x for x in items
           if float(x.get("start", 0)) <= t < float(x.get("end", 0))]
    out.sort(key=lambda x: (_layer_order(str(x.get("tpl"))), float(x.get("start", 0))))
    return out


def _compose_frame(plan: Plan, tl: dict[str, Any], t_out: float, items: list[dict[str, Any]],
                   project_dir: Path, out_png: Path, w: int, h: int) -> tuple[bool, str]:
    """layers 源：从镜头片段抽底片帧，再按 render 的几何把当期卡片贴上去。"""
    from PIL import Image
    try:
        from . import render as _render
    except Exception as e:  # noqa: BLE001
        return False, f"无法 import render 计算卡片几何：{e}"

    style = _style(plan)
    fps = int(plan.fps or 30)
    k = _shot_at(tl, t_out)
    shot = tl["shots"][k]
    local = max(0.0, min(t_out - tl["starts"][k], max(0.05, shot.duration - 0.05)))
    try:
        key = _render._clip_key(shot, w, h, fps, style)
    except Exception:  # noqa: BLE001
        return False, "无法计算镜头片段 key"
    clip = Path(project_dir) / "clips" / f"sh_{key}.mp4"
    if not clip.exists():
        return False, f"缺镜头片段 clips/sh_{key}.mp4（镜头 #{k + 1}）"
    with tempfile.TemporaryDirectory(prefix="koubo_frame_") as td:
        base_png = Path(td) / "base.png"
        if not _grab(clip, local, base_png, width=w):
            return False, f"从 {clip.name} 抽帧失败（t={local:.2f}s）"
        img = Image.open(base_png).convert("RGBA")
        sub_top = _sub_top(plan, h)
        # 与 render_final 一致：叠加层按 Overlay 的绝对时间出现（成片时间轴）
        for item in _active_items(items, t_out):
            png = _pick_card_png(item, t_out)
            if not png:
                continue
            try:
                card = Image.open(png).convert("RGBA")
            except Exception:  # noqa: BLE001
                continue
            scale = min(1.0, (w * 0.86) / max(1, card.width))
            tw, th = max(2, int(card.width * scale)), max(2, int(card.height * scale))
            card = card.resize((tw, th), Image.LANCZOS)
            o = Overlay(template=str(item.get("tpl")), start=float(item.get("start", 0)),
                        end=float(item.get("end", 0)), data=item.get("data") or {},
                        animation=str(item.get("animation", "fade")),
                        anchor=str(item.get("anchor", "center")), width=int(tw))
            try:
                x, y, _, _ = _render._card_geometry(o, w, h, tw, th, int(h * 0.06), sub_top)
            except Exception:  # noqa: BLE001
                x, y = (w - tw) // 2, (h - th) // 2
            img.alpha_composite(card, (int(x), int(y)))
        out_png.parent.mkdir(parents=True, exist_ok=True)
        img.convert("RGB").save(out_png)
    return out_png.exists() and out_png.stat().st_size > 500, ""


# ---------------------------------------------------------------- 选帧

def _targets(plan: Plan, tl: dict[str, Any], per: str,
             items: list[dict[str, Any]], max_frames: int) -> list[dict[str, Any]]:
    """按 per 维度生成"要出哪些帧"的清单（含稿子时间/成片时间/标题/注解）。"""
    targets: list[dict[str, Any]] = []
    if per == "card":
        for item in items:
            if str(item.get("tpl", "")).startswith("txt:"):
                continue
            a = float(item.get("start", 0.0))
            b = float(item.get("end", a + 1.0))
            # render_final 把卡片按 Overlay.start（稿子绝对时间）烧进成片，
            # 所以"卡片完全显示"的成片时间就是 start+0.6，不做 xfade 压缩映射。
            t_video = min(max(a + CARD_FULL_SECONDS, a + 0.05), max(a + 0.05, b - 0.05))
            targets.append({"t": round(t_video, 3), "dim": "card",
                            "label": str(item.get("tpl")), "card": item})
    elif per == "shot":
        for k, s in enumerate(tl.get("shots") or []):
            # 镜头帧按画面实际位置取：xfade 会把每镜的起点提前 td
            t_video = float(tl["starts"][k] + s.duration / 2.0)
            targets.append({"t": round(t_video, 3), "dim": "shot",
                            "label": f"#{k + 1} {s.kind}", "shot": k})
    else:  # segment
        chapters = _chapters(plan)
        for ci, ch in enumerate(chapters):
            a = float(ch["start"])
            b = float(ch["end"])
            for name, frac in (("开头", 0.12), ("中段", 0.5), ("结尾", 0.88)):
                # 章节帧跟着章节字幕/卡片走（同样按稿子绝对时间）
                t_video = a + (b - a) * frac
                targets.append({"t": round(t_video, 3), "dim": "segment",
                                "label": f"第{ci + 1}章·{name}", "chapter": ci})
    targets.sort(key=lambda x: x["t"])
    if max_frames and len(targets) > max_frames:
        if max_frames == 1:
            targets = [targets[0]]
        else:
            picked = []
            n = len(targets)
            for i in range(max_frames):
                idx = round(i * (n - 1) / (max_frames - 1))
                if idx not in picked:
                    picked.append(idx)
            targets = [targets[i] for i in sorted(picked)]
    return targets


def _chapters(plan: Plan) -> list[dict[str, Any]]:
    try:
        from . import visuals as _v
        chs = _v.split_chapters(plan.lines or [])
        if chs:
            return [{"start": ch.lines[0].start, "end": ch.lines[-1].end,
                     "title": getattr(ch, "title", "")} for ch in chs]
    except Exception:  # noqa: BLE001
        pass
    lines = plan.lines or []
    if not lines:
        return [{"start": 0.0, "end": float(plan.duration or 0.0), "title": ""}]
    return [{"start": lines[0].start, "end": lines[-1].end, "title": ""}]


# ---------------------------------------------------------------- 逐帧注解

def _line_at(plan: Plan, t: float) -> tuple[str, int | None, float]:
    best = None
    for i, ln in enumerate(plan.lines or []):
        if ln.start <= t < ln.end:
            best = (ln.text or "", i, ln.duration)
            break
        if ln.start <= t and (best is None or ln.end <= t):
            best = (ln.text or "", i, ln.duration)
    return best or ("", None, 0.0)


def _frame_issues(plan: Plan, t_out: float, items: list[dict[str, Any]],
                  png: Path | None, w: int, h: int) -> list[str]:
    """该帧"可能的问题"（字数/停留/遮挡/黑帧），供人先看再批注。"""
    issues: list[str] = []
    sub_top = _sub_top(plan, h)
    active = _active_items(items, t_out)
    cards = [x for x in active if not str(x.get("tpl", "")).startswith("txt:")]
    if not cards:
        issues.append("该帧没有卡片（只有底片/字幕）")
    for item in cards:
        tpl = str(item.get("tpl"))
        data = item.get("data") or {}
        chars = _card_chars(data)
        dwell = float(item.get("end", 0)) - float(item.get("start", 0))
        read = chars / 4.5 if chars else 0.0
        if chars > 30:
            issues.append(f"{tpl} 卡正文 {chars:.0f} 字 > 30")
        if read and dwell < read * 0.85:
            issues.append(f"{tpl} 卡停 {dwell:.2f}s < 可读 {read:.2f}s")
        png_path = _pick_card_png(item, t_out)
        if png_path:
            try:
                from PIL import Image
                with Image.open(png_path) as im:
                    cw, ch = im.size
                scale = min(1.0, (w * 0.86) / max(1, cw))
                tw, th = int(cw * scale), int(ch * scale)
                try:
                    from . import render as _render
                    _x, y, _, _ = _render._card_geometry(
                        Overlay(template=tpl, start=0, end=1,
                                anchor=str(item.get("anchor", "center"))),
                        w, h, tw, th, int(h * 0.06), sub_top)
                except Exception:  # noqa: BLE001
                    y = (h - th) // 2
                if y + th > sub_top:
                    issues.append(f"{tpl} 卡下沿 {y + th}px 压到字幕安全区 {sub_top}px")
                if (tw * th) / float(w * h) > 0.55:
                    issues.append(f"{tpl} 卡占屏 {(tw * th) / (w * h):.0%} 遮挡过重")
            except Exception:  # noqa: BLE001
                pass
    if png and png.exists():
        try:
            from PIL import Image
            with Image.open(png) as im:
                g = im.convert("L").resize((64, 64))
                raw = g.tobytes()
                mean = sum(raw) / max(1, len(raw))
            if mean < 12:
                issues.append(f"这一帧几乎全黑（平均亮度 {mean:.0f}/255）")
        except Exception:  # noqa: BLE001
            pass
    text, li, dur = _line_at(plan, t_out)
    if text and dur > 0:
        from .audit import _visible_chars
        cps = _visible_chars(text) / dur
        if cps > 9:
            issues.append(f"字幕 {cps:.1f} 字/秒，读不过来")
    return issues


def _card_chars(data: dict[str, Any]) -> float:
    from .audit import _visible_chars, _iter_texts
    return _visible_chars("".join(_iter_texts(data or {})))


# ---------------------------------------------------------------- 联系表

def _draw_sheet(frames: list[dict[str, Any]], out_path: Path, *, title: str, per: str,
                source: str, plan: Plan, w: int, h: int) -> None:
    from PIL import Image, ImageDraw

    n = max(1, len(frames))
    cols = 4 if n > 4 else max(1, n)
    if n > 12:
        cols = 6
    base_cell = CELL_W.get(cols, 220)
    cell_w = max(MIN_CELL_W, min(MAX_CELL_W, base_cell))
    cell_h = max(60, int(round(cell_w * h / max(1, w))))
    label_h = 52
    pad = 16
    header_h = 86
    sheet_w = pad + cols * (cell_w + pad)
    rows = math.ceil(n / cols)
    sheet_h = header_h + rows * (cell_h + label_h + pad) + pad
    sheet = Image.new("RGB", (sheet_w, sheet_h), (16, 18, 24))
    draw = ImageDraw.Draw(sheet)
    accent = (100, 210, 255)
    draw.rectangle([0, 0, sheet_w, 4], fill=accent)
    draw.text((pad, 14), f"关键帧联系表 · {title}", font=_font(28), fill=(240, 244, 250))
    meta = (f"维度 per={per} ｜ 来源 {source} ｜ {len(frames)} 帧 ｜ "
            f"{w}x{h} ｜ {time.strftime('%Y-%m-%d %H:%M')}")
    draw.text((pad, 52), meta, font=_font(15), fill=(150, 160, 176))
    for i, fr in enumerate(frames):
        r, c = divmod(i, cols)
        x = pad + c * (cell_w + pad)
        y = header_h + r * (cell_h + label_h + pad)
        draw.rectangle([x - 2, y - 2, x + cell_w + 2, y + cell_h + 2], fill=(38, 42, 52))
        png = fr.get("png")
        if png and Path(png).exists():
            try:
                with Image.open(png) as im:
                    thumb = im.convert("RGB").resize((cell_w, cell_h), Image.LANCZOS)
                sheet.paste(thumb, (x, y))
            except Exception:  # noqa: BLE001
                draw.text((x + 8, y + 8), "缩略图加载失败", font=_font(14), fill=(220, 120, 120))
        else:
            draw.text((x + 8, y + 8), "抓帧失败", font=_font(14), fill=(220, 120, 120))
        ly = y + cell_h + 4
        draw.rectangle([x, ly, x + cell_w, ly + label_h - 6], fill=(24, 27, 34))
        draw.text((x + 6, ly + 2), f"#{i + 1:02d}  {_tc(fr['t_out'])}", font=_font(16),
                  fill=(255, 209, 102))
        draw.text((x + 6, ly + 23), str(fr.get("label", ""))[:22], font=_font(13),
                  fill=(190, 198, 212))
        if fr.get("issues"):
            draw.text((x + cell_w - 24, ly + 2), f"⚠{len(fr['issues'])}", font=_font(14),
                      fill=(255, 120, 120))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path)


def _write_review(frames: list[dict[str, Any]], out_path: Path, *, plan: Plan, per: str,
                  source: str, sheet: Path, w: int, h: int) -> None:
    L: list[str] = []
    L.append(f"# 关键帧审看 —— {plan.title or ''}")
    L.append("")
    L.append(f"> 维度 `per={per}` ｜ 素材来源 **{source}** ｜ {len(frames)} 帧 ｜ "
             f"{w}x{h} ｜ 生成于 {time.strftime('%Y-%m-%d %H:%M:%S')}")
    L.append(f"> 联系表：`{sheet.name}`（同目录）；每帧单独 PNG 在 `frames/` 下")
    L.append("")
    L.append("**怎么用**：先看联系表找可疑帧，再对着下面逐帧列表核"
             "「时间 / 卡模板 / 字幕」，在「批注」里打勾或写要改什么。")
    L.append("")
    L.append("## 总览")
    L.append("")
    L.append("| # | 时间码 | 维度 | 卡模板 | 字幕（该时刻） | 可能的问题 |")
    L.append("|---|---|---|---|---|---|")
    for i, fr in enumerate(frames):
        text, _li, _d = _line_at(plan, fr["t_out"])
        issues = "；".join(fr.get("issues") or []) or "—"
        L.append(f"| {i + 1:02d} | `{_tc(fr['t_out'])}` | {fr['dim']} | "
                 f"{fr.get('label', '')} | {(text or '—')[:28]} | {issues} |")
    L.append("")
    L.append("## 逐帧")
    L.append("")
    for i, fr in enumerate(frames):
        text, li, dur = _line_at(plan, fr["t_out"])
        L.append(f"### #{i + 1:02d} · `{_tc(fr['t_out'])}` · {fr.get('label', '')}")
        L.append("")
        L.append(f"- 单帧：`{Path(fr['png']).name if fr.get('png') else '抓帧失败'}`")
        L.append(f"- 字幕：{('「' + text + '」') if text else '（该时刻没有字幕）'}"
                 + (f"（第 {li + 1} 句 / {dur:.2f}s）" if li is not None and dur else ""))
        cards = [x for x in _active_items(fr.get("items") or [], fr["t_out"])
                 if not str(x.get("tpl", "")).startswith("txt:")]
        if cards:
            for c in cards:
                chars = _card_chars(c.get("data") or {})
                dwell = float(c.get("end", 0)) - float(c.get("start", 0))
                L.append(f"- 卡片：`{c.get('tpl')}` ｜ 正文 {chars:.0f} 字 ｜ "
                         f"停留 {dwell:.2f}s ｜ 可读需 {chars / 4.5:.2f}s")
        else:
            L.append("- 卡片：无")
        issues = fr.get("issues") or []
        L.append("- 可能的问题：" + ("；".join(issues) if issues else "无"))
        L.append("- 批注：☐ 通过　☐ 要改：________________")
        L.append("")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(L) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- 主函数

def contact_sheet(plan: Plan, *, out_path: str, per: str = "card",
                  max_frames: int = 24, project_dir: str | None = None,
                  source: str = "auto", video: str | None = None) -> dict:
    """用当期真实文字/素材出关键帧联系表 + review.md，**不重渲整片**。

    Args:
        plan: 蓝图；帧的时间/字幕/卡片都从这里取。
        out_path: 联系表输出 PNG 路径（同目录生成 ``review.md`` 与 ``frames/``）。
        per: ``card``（卡片 start+0.6s）/ ``shot``（镜头中点）/ ``segment``（章节开头/中段/结尾）。
        max_frames: 最多出几帧（按时间均匀抽稀，保留首尾）。
        project_dir: 项目目录；不给就按 out_path 或标题+台词指纹自动找。
        source: ``auto``（有成片就用成片，否则用 clips+cards）/ ``video`` / ``layers``。
        video: 直接指定成片；不给按 source 规则找。

    Returns:
        成功：``{"ok": True, "sheet": ..., "review": ..., "frames": [...], "metrics": {...}}``
        失败：``{"ok": False, "reason": ..., ...}``（找不到素材/抽帧全失败，不假装成功）
    """
    if per not in PER_CHOICES:
        return {"ok": False, "reason": f"per 必须是 {PER_CHOICES}，收到 {per!r}",
                "per": per, "frames": []}
    out_png = Path(out_path)
    project = Path(project_dir) if project_dir else _find_project(plan, out_png)
    if project is not None and not Path(project).is_dir():
        return {"ok": False, "reason": f"project_dir 不存在：{project}", "per": per,
                "frames": []}

    w = int(plan.width or 1080)
    h = int(plan.height or 1920)
    tl = _timeline(plan)
    items = _load_index(project, plan)
    targets = _targets(plan, tl, per, items, int(max_frames or 24))
    if not targets:
        return {"ok": False, "reason": "没有可出帧的目标（plan 里没有卡片/镜头/章节）",
                "per": per, "project_dir": str(project) if project else None, "frames": []}

    src_video = None if source == "layers" else (video or _source_video(project, plan, source))
    if video and not Path(video).exists():
        return {"ok": False, "reason": f"指定的成片不存在：{video}", "per": per, "frames": []}
    if not src_video and (project is None or not (Path(project) / "clips").is_dir()):
        return {"ok": False,
                "reason": ("找不到已渲素材：既没有 out/final_*.mp4 / out/video_only*.mp4，"
                           "也没有 clips/ + cards/（可能还没渲染）。先跑 stage_visuals/render，"
                           "或用 --source video 指定成片。"),
                "per": per, "project_dir": str(project) if project else None, "frames": []}
    actual_source = "video" if src_video else "layers"

    frames_dir = out_png.parent / "frames"
    try:
        frames_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return {"ok": False, "reason": f"输出目录不可写：{frames_dir}（{e}）",
                "per": per, "frames": []}
    kept: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for i, tgt in enumerate(targets):
        t_out = float(tgt["t"])
        png = frames_dir / f"f{i + 1:02d}_{t_out:07.2f}s.png"
        if actual_source == "video":
            ok = _grab(str(src_video), t_out, png, width=w)
            err = "" if ok else f"从成片抽帧失败（t={t_out:.2f}s）"
        else:
            ok, err = _compose_frame(plan, tl, t_out, items, Path(project), png, w, h)
        if not ok:
            failed.append({"index": i + 1, "at": f"{t_out:.2f}", "reason": err})
            continue
        issues = _frame_issues(plan, t_out, items, png, w, h)
        kept.append({"index": len(kept) + 1, "t_out": round(t_out, 3),
                     "timecode": _tc(t_out), "dim": tgt["dim"],
                     "label": tgt.get("label", ""), "png": str(png),
                     "items": items, "issues": issues})
    if not kept:
        return {"ok": False,
                "reason": f"选中的 {len(targets)} 帧全部抓取失败：" +
                          "；".join(x["reason"] for x in failed[:3]),
                "per": per, "source": actual_source,
                "project_dir": str(project) if project else None,
                "failed": failed, "frames": []}

    _draw_sheet(kept, out_png, title=plan.title or "", per=per, source=actual_source,
                plan=plan, w=w, h=h)
    review = out_png.parent / "review.md"
    _write_review(kept, review, plan=plan, per=per, source=actual_source,
                  sheet=out_png, w=w, h=h)
    return {
        "ok": True, "per": per, "source": actual_source,
        "sheet": str(out_png), "review": str(review),
        "project_dir": str(project) if project else None,
        "video": str(src_video) if src_video else None,
        "frames": [{k: v for k, v in fr.items() if k != "items"} for fr in kept],
        "metrics": {"requested": len(targets), "frames": len(kept),
                    "failed": len(failed), "width": w, "height": h,
                    "duration": round(float(tl.get("total") or plan.duration or 0), 2),
                    "cards_indexed": sum(1 for x in items
                                         if not str(x.get("tpl", "")).startswith("txt:"))},
    }


# ---------------------------------------------------------------- CLI

def _print_result(res: dict) -> None:
    if not res.get("ok"):
        print(f"[frames] FAIL ❌  {res.get('reason')}")
        return
    m = res.get("metrics") or {}
    print(f"[frames] OK ✅  {m.get('frames')} 帧（请求 {m.get('requested')}，"
          f"失败 {m.get('failed')}）｜ per={res.get('per')} ｜ 来源 {res.get('source')}")
    print(f"  联系表：{res.get('sheet')}")
    print(f"  review：{res.get('review')}")
    for fr in res.get("frames") or []:
        issues = "；".join(fr.get("issues") or []) or "—"
        print(f"  #{fr['index']:02d} {fr['timecode']}  {fr['label']:<18} {issues}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m koubo.frames",
                                 description="口播工坊 · 关键帧审看（联系表 + review.md）")
    ap.add_argument("--project", help="项目 id 或项目目录")
    ap.add_argument("--plan", help="直接指定 plan.json")
    ap.add_argument("--out", help="联系表输出路径（默认 <project>/out/contact_sheet_<per>.png）")
    ap.add_argument("--per", default="card", choices=PER_CHOICES)
    ap.add_argument("--max-frames", type=int, default=24)
    ap.add_argument("--source", default="auto", choices=("auto", "video", "layers"))
    ap.add_argument("--video", help="直接指定成片")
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
        print(f"[frames] 找不到 plan：{plan_path}", file=sys.stderr)
        return 2
    plan = Plan.load(str(plan_path))
    project_dir = plan_path.parent
    out = (Path(args.out) if args.out
           else project_dir / "out" / "quality" / args.per / f"contact_sheet_{args.per}.png")
    res = contact_sheet(plan, out_path=str(out), per=args.per,
                        max_frames=args.max_frames, project_dir=str(project_dir),
                        source=args.source, video=args.video)
    _print_result(res)
    return 0 if res.get("ok") else 1


# ---------------------------------------------------------------- 自检

def _fixture(root: Path) -> tuple[Plan, Path]:
    """造一个最小项目：3 镜（真 clips）+ 3 张卡（真 PNG）+ _index.json。

    用生产的 render._clip_key 命名片段，所以和真项目走同一条取帧路径。
    """
    from PIL import Image, ImageDraw

    from . import render as _render

    project = root / "frames_fixture"
    if project.exists():
        import shutil
        shutil.rmtree(project)          # 自检可重复跑：清掉上一轮的产物
    (project / "cards").mkdir(parents=True, exist_ok=True)
    (project / "clips").mkdir(parents=True, exist_ok=True)
    (project / "out").mkdir(parents=True, exist_ok=True)
    w, h = 540, 960
    style = config.resolve_style("knowledge")
    colors = [(32, 48, 80), (52, 30, 66), (24, 62, 56)]
    plan = Plan(title="关键帧自检", duration=9.0, style="knowledge", platform="douyin",
                width=w, height=h, fps=30,
                lines=[Line(text="第一句测试字幕", start=0.0, end=3.0),
                       Line(text="第二句测试字幕", start=3.0, end=6.0),
                       Line(text="第三句测试字幕", start=6.0, end=9.0)])
    plan.shots = [Shot("bg", 0.0, 3.0, params={"variant": 0, "drift": "left",
                                               "move": "push_in"}),
                  Shot("bg", 3.0, 6.0, params={"variant": 1, "drift": "right",
                                               "move": "pull_out"}),
                  Shot("bg", 6.0, 9.0, params={"variant": 2, "drift": "up",
                                               "move": "parallax"})]
    cards_spec = [
        ("keypoint", 0.4, 2.7, {"text": "零压记忆棉，脖子不悬空"}, "要点"),
        ("stat", 3.2, 5.6, {"items": [{"value": "21", "label": "天实测"}]}, "21 天"),
        ("cta", 6.2, 8.7, {"text": "链接在左下角"}, "链接在左下角"),
    ]
    plan.overlays = [Overlay(t, a, b, d, animation="pop") for t, a, b, d, _ in cards_spec]
    index = []
    font = _font(30)
    for i, (tpl, a, b, data, title) in enumerate(cards_spec):
        png = project / "cards" / f"{i:02d}_{tpl}.png"
        im = Image.new("RGBA", (420, 260), (0, 0, 0, 0))
        dr = ImageDraw.Draw(im)
        dr.rounded_rectangle([2, 2, 417, 257], radius=28, fill=(250, 250, 252, 242),
                             outline=(120, 160, 220, 255), width=3)
        dr.text((28, 40), title, font=_font(34), fill=(22, 26, 36, 255))
        dr.text((28, 140), f"tpl={tpl}", font=font, fill=(110, 120, 140, 255))
        im.save(png)
        index.append({"module": "card", "tpl": tpl, "png": str(png), "start": a, "end": b,
                      "anchor": "center", "animation": "pop", "width": 420,
                      "data": data})
    (project / "cards" / "_index.json").write_text(json.dumps(index, ensure_ascii=False),
                                                   encoding="utf-8")
    # 真 clips：纯色底片（和 fixture 的背景色对上，便于验证合成取的是对的那一镜）
    # 注意：要用 render_base 适配后的镜头（xfade 会把最后一镜补长），否则 key 对不上
    tl = _timeline(plan)
    plan.save(str(project / "plan.json"))
    for k, shot in enumerate(tl["shots"]):
        key = _render._clip_key(shot, w, h, plan.fps, style)
        out = project / "clips" / f"sh_{key}.mp4"
        r, g, b = colors[k]
        cmd = [FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i",
               f"color=c=0x{r:02X}{g:02X}{b:02X}:s={w}x{h}:r=30:d={shot.duration:.3f}",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
               "-pix_fmt", "yuv420p", str(out)]
        proc = _run(cmd, timeout=60)
        if proc.returncode != 0:
            raise RuntimeError("fixture 片段生成失败：" + proc.stderr.decode()[-200:])
    return plan, project


def _pixel_mean(png: Path, box: tuple[int, int, int, int]) -> tuple[float, float, float]:
    from PIL import Image
    with Image.open(png) as im:
        crop = im.convert("RGB").crop(box)
        raw = crop.tobytes()
        n = max(1, len(raw) // 3)
        r = sum(raw[0::3]) / n
        g = sum(raw[1::3]) / n
        b = sum(raw[2::3]) / n
    return (r, g, b)


def selftest(selftest_dir: str | Path | None = None) -> int:
    """一条命令跑完：layers/video 两种来源 + 三种 per + 失败路径 + 联系表内容。"""
    out_dir = Path(selftest_dir) if selftest_dir else config.WORKSPACE / "_selftest" / "audit"
    out_dir.mkdir(parents=True, exist_ok=True)
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail else ""))

    print("[frames] selftest 开始")
    fixture_root = out_dir / "frames_fixture_root"
    fixture_root.mkdir(parents=True, exist_ok=True)
    plan, project = _fixture(fixture_root)
    check("fixture 生成（plan/卡片/镜头片段）",
          (project / "cards" / "_index.json").exists()
          and len(list((project / "clips").glob("*.mp4"))) == 3)

    # ---- 1) layers 源（整片还没渲）
    res = contact_sheet(plan, out_path=str(out_dir / "frames_selftest" / "sheet_card.png"),
                        per="card", project_dir=str(project), source="layers")
    check("layers 源出卡帧成功", res.get("ok") is True,
          res.get("reason", ""))
    if res.get("ok"):
        fr = res["frames"]
        check("每张卡一帧（3 帧）", len(fr) == 3, str([f["timecode"] for f in fr]))
        want = [o.start + CARD_FULL_SECONDS
                for o in sorted(plan.overlays, key=lambda o: o.start)]
        got = [f["t_out"] for f in fr]
        check("卡帧时间 = 卡片 start+0.6s", all(abs(a - b) < 0.06 for a, b in zip(got, want)),
              f"{got} vs {want}")
        check("联系表 PNG 落盘", Path(res["sheet"]).exists()
              and Path(res["sheet"]).stat().st_size > 10000)
        check("review.md 落盘且逐帧都有批注行",
              Path(res["review"]).exists()
              and Path(res["review"]).read_text(encoding="utf-8").count("批注：") == 3)
        # 卡帧底片必须是对应镜头的颜色（证明 clip key / 时间映射没问题）
        # 卡片居中，取左上角 6x6 的底片像素
        r0, g0, b0 = _pixel_mean(Path(fr[0]["png"]), (4, 4, 10, 10))
        check("卡帧底片来自第 1 镜（颜色对得上）",
              abs(r0 - 32) < 14 and abs(g0 - 48) < 14 and abs(b0 - 80) < 14,
              f"rgb=({r0:.0f},{g0:.0f},{b0:.0f}) vs (32,48,80)")
        check("每帧都有单张 PNG", all(Path(f["png"]).exists() for f in fr))
        check("帧里有卡片（图层合成生效）",
              _pixel_mean(Path(fr[0]["png"]), (250, 200, 290, 220))[0] > 150,
              f"卡片区域亮度 {_pixel_mean(Path(fr[0]['png']), (250, 200, 290, 220))}")

    # ---- 2) 另外两种 per
    for per, want_n in (("shot", 3), ("segment", 3)):
        r2 = contact_sheet(plan, out_path=str(out_dir / "frames_selftest" / f"sheet_{per}.png"),
                           per=per, project_dir=str(project), source="layers")
        check(f"per={per} 出帧成功且 {want_n} 帧",
              r2.get("ok") is True and len(r2.get("frames") or []) == want_n,
              r2.get("reason", "") or str(len(r2.get("frames") or [])))

    # ---- 3) max_frames 上限
    r3 = contact_sheet(plan, out_path=str(out_dir / "frames_selftest" / "sheet_cap.png"),
                       per="segment", max_frames=2, project_dir=str(project), source="layers")
    check("max_frames=2 时只出 2 帧",
          r3.get("ok") is True and len(r3.get("frames") or []) == 2,
          str([f["timecode"] for f in (r3.get("frames") or [])]))

    # ---- 4) video 源：把 3 段片段拼成"成片"，验证 video 路径
    video = project / "out" / "final_douyin.mp4"
    lst = project / "clips" / "_concat.txt"
    lst.write_text("".join(f"file '{p.resolve()}'\n" for p in
                           sorted((project / "clips").glob("sh_*.mp4"))), encoding="utf-8")
    proc = _run([FFMPEG, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                 "-c", "copy", str(video)], timeout=60)
    check("能拼出测试成片（ffmpeg）", proc.returncode == 0 and video.exists())
    r4 = contact_sheet(plan, out_path=str(out_dir / "frames_selftest" / "sheet_video.png"),
                       per="card", project_dir=str(project), source="auto")
    check("auto 源自动选成片（source=video）",
          r4.get("ok") is True and r4.get("source") == "video",
          r4.get("reason", "") or str(r4.get("source")))
    want4 = [o.start + CARD_FULL_SECONDS
             for o in sorted(plan.overlays, key=lambda o: o.start)]
    check("成片路径帧数与时间码一致",
          r4.get("ok") is True and len(r4.get("frames") or []) == 3
          and all(abs(f["t_out"] - w_) < 0.06 for f, w_ in
                  zip(r4.get("frames") or [], want4)),
          str([f["timecode"] for f in (r4.get("frames") or [])]))

    # ---- 5) 失败路径：没渲过任何东西
    empty = out_dir / "frames_fixture_empty"
    (empty / "cards").mkdir(parents=True, exist_ok=True)
    empty_plan = Plan(title="没渲过", duration=6.0, fps=30, width=540, height=960,
                      lines=[Line(text="测试", start=0.0, end=6.0)],
                      shots=[Shot("bg", 0.0, 6.0, params={"drift": "left"})],
                      overlays=[Overlay("keypoint", 0.5, 3.0, {"text": "还没渲"})])
    r5 = contact_sheet(empty_plan, out_path=str(empty / "sheet.png"), per="card",
                       project_dir=str(empty), source="layers")
    check("没有素材时明确失败（不假装成功）",
          r5.get("ok") is False and isinstance(r5.get("reason"), str)
          and "找不到已渲素材" in r5["reason"], r5.get("reason", ""))
    check("失败结果不被写成 sheet 文件", not (empty / "sheet.png").exists())

    # ---- 6) 非法 per
    r6 = contact_sheet(plan, out_path=str(out_dir / "frames_selftest" / "x.png"),
                       per="bogus", project_dir=str(project))
    check("非法 per 明确报错", r6.get("ok") is False and "per" in r6.get("reason", ""))

    passed = sum(1 for c in checks if c["ok"])
    result = {"ok": passed == len(checks), "passed": passed, "total": len(checks),
              "checks": checks, "fixture": str(project),
              "artifact": str(out_dir / "frames_selftest")}
    (out_dir / "frames_selftest.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[frames] selftest {passed}/{len(checks)} 全绿，产物：{out_dir / 'frames_selftest'}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
