"""渲染：镜头 → 底片 → 叠加卡片/字幕/进度条 → 混流成片。

三段式（每段都能单独重跑 + 缓存，方便返修）：
  1) base    每个镜头单独渲染成小片段（并行），再按转场串成一条底片
  2) final   叠卡片 PNG（带动画）、烧字幕、加进度条/水印
  3) mux     把人声+BGM+音效混好的音轨合进视频

为什么不用 Remotion：不装 Node 依赖、渲染确定性、几百条片子也能一台机器跑完；
卡片用 headless Chrome 出图保证排版质量，动画交给 ffmpeg 表达式。
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from .config import ASSETS, Style
from .models import Line, Overlay, Shot

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
XCUT = {"fade": "fade", "slide": "smoothleft", "whip": "wipeleft", "zoom": "circleopen"}
PATTERN_FOR = {"mesh": "dots", "grid": "lines", "paper": "fiber", "gradient": "scan",
               "noise": "arcs"}


# ---------------------------------------------------------------- 工具

def run(cmd: list[str], *, desc: str = "", quiet: bool = True) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        tail = (p.stderr or "")[-1800:]
        raise RuntimeError(f"ffmpeg 失败（{desc}）:\n{' '.join(shlex.quote(c) for c in cmd)}\n{tail}")
    if not quiet and p.stderr:
        print(p.stderr[-800:])
    return p.stdout


def duration_of(path: str | Path) -> float:
    out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", str(path)],
                         capture_output=True, text=True, check=True).stdout.strip()
    return float(out or 0)


def _hex(c: str) -> tuple[int, int, int]:
    c = c.strip()
    if c.lower().startswith("0x"):
        c = c[2:]
    c = c.lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def _ff(c: tuple[int, int, int]) -> str:
    return "0x%02X%02X%02X" % tuple(max(0, min(255, int(v))) for v in c)


def _mix(a: str, b: str, t: float) -> str:
    ca, cb = _hex(a), _hex(b)
    return _ff(tuple(ca[i] + (cb[i] - ca[i]) * t for i in range(3)))


def _shade(c: str, f: float) -> str:
    r, g, b = _hex(c)
    if f >= 0:
        return _ff((r + (255 - r) * f, g + (255 - g) * f, b + (255 - b) * f))
    return _ff((r * (1 + f), g * (1 + f), b * (1 + f)))


def palette(style: Style, variant: int) -> tuple[str, str, str]:
    """按 variant 给风格换气：同一套风格下镜头之间也有颜色呼吸。"""
    v = variant % 6
    bgf, bgt, acc = style.bg_from, style.bg_to, style.accent
    if v == 0:
        return bgf, bgt, acc
    if v == 1:
        return _mix(bgt, acc, 0.06), _shade(bgt, -0.10), acc
    if v == 2:
        return _shade(bgf, -0.12), _shade(bgt, 0.08), acc
    if v == 3:
        return _mix(bgf, bgt, 0.35), _shade(bgt, -0.15), acc
    if v == 4:
        return _mix(bgf, acc, 0.08), _shade(bgt, -0.05), acc
    return _shade(bgf, 0.06), _mix(bgt, acc, 0.12), acc


TEXTURE_KINDS = {"dots", "lines", "fiber", "scan", "arcs"}


def _pattern_png(kind: str, w: int, h: int, light: bool) -> Image.Image:
    """生成一张"质感纹理"（低透明度白/黑细纹），叠在渐变背景上让画面不空。

    纯代码画，缓存到 assets/bg/pat_<kind>_<w>x<h>_<l|d>.png。
    """
    tag = "l" if light else "d"
    cache = ASSETS / "bg" / f"pat_{kind}_{w}x{h}_{tag}.png"
    if cache.exists():
        try:
            return Image.open(cache).convert("RGBA")
        except OSError:
            pass
    ink = (0, 0, 0) if light else (255, 255, 255)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    rnd = random.Random(hash((kind, w, h)) & 0xFFFF)

    if kind == "dots":
        step = max(22, w // 44)
        a = 30 if not light else 22
        for y in range(step // 2, h, step):
            for x in range(step // 2, w, step):
                r = 1.6
                d.ellipse([x - r, y - r, x + r, y + r], fill=ink + (a,))
    elif kind == "lines":
        step, a = max(26, w // 38), 18
        for i in range(-h, w + h, step):
            d.line([(i, 0), (i + h, h)], fill=ink + (a,), width=1)
    elif kind == "fiber":
        a = 16
        for _ in range(max(120, (w * h) // 12000)):
            x, y = rnd.uniform(0, w), rnd.uniform(0, h)
            ln = rnd.uniform(16, 90)
            ang = rnd.uniform(-0.35, 0.35)
            d.line([(x, y), (x + ln * math.cos(ang), y + ln * math.sin(ang))],
                   fill=ink + (a,), width=1)
    elif kind == "scan":
        a = 12
        for y in range(0, h, 4):
            d.line([(0, y), (w, y)], fill=ink + (a,), width=1)
    elif kind == "arcs":
        a = 20
        cx, cy = int(w * 0.78), int(h * 0.22)
        for r in range(120, max(w, h), 90):
            d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=ink + (a,), width=1)

    cache.parent.mkdir(parents=True, exist_ok=True)
    img.save(cache)
    return img


def _plate_png(style: Style, variant: int, w: int, h: int, kind: str) -> Path:
    """生成"底片"：斜向渐变 + 2-3 团柔光 + 暗角，比纯 gradients 有层次得多。

    缓存到 assets/bg/plate_<style>_<variant>_<kind>_<w>x<h>.png，一次 200-400ms。
    """
    cache = ASSETS / "bg" / f"plate_{style.key}_{variant}_{kind}_{w}x{h}.png"
    if cache.exists():
        return cache
    def _fmt(c: str) -> str:
        return c[2:] if c.lower().startswith("0x") else c

    c0, c1, acc = palette(style, variant)
    r0, g0, b0 = _hex(_fmt(c0))
    r1, g1, b1 = _hex(_fmt(c1))
    if kind == "paper":
        r0, g0, b0 = _hex(_fmt(_shade(c0, 0.62)))
        r1, g1, b1 = _hex(_fmt(_shade(c1, 0.42)))

    # 1) 斜向线性渐变（numpy 直接算，比 PIL 逐像素快）
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    ang = {"gradient": 0.65, "mesh": 0.35, "grid": 0.15, "paper": 0.2}.get(kind, 0.5)
    t = (xx / max(1, w) * ang + (1 - yy / max(1, h)) * (1 - ang))
    arr = np.zeros((h, w, 3), dtype=np.float32)
    for i, (a, b) in enumerate([(r0, r1), (g0, g1), (b0, b1)]):
        arr[..., i] = a + (b - a) * t
    img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGB").convert("RGB")

    # 2) 柔光团（accent 染色），位置随 variant 变，避免整片一个样
    soft, _ = ensure_blobs()
    rnd = random.Random(hash((style.key, variant)) & 0xFFFF)
    glow = Image.open(soft).convert("RGBA")
    for k in range(2 + (variant % 2)):
        size = int(max(w, h) * rnd.uniform(0.55, 0.95))
        gl = glow.resize((size, size), Image.LANCZOS)
        tint = _hex(_fmt(acc)) if k == 0 else _hex(_fmt(_mix(acc, c1, 0.6)))
        alpha = int(rnd.uniform(16, 30) if kind != "paper" else rnd.uniform(26, 40))
        col = Image.new("RGBA", (size, size), tint + (0,))
        col.putalpha(gl.getchannel("A").point(lambda v: v * alpha // 255))
        px = int(rnd.uniform(-0.15, 0.85) * w)
        py = int(rnd.uniform(-0.10, 0.75) * h)
        img = img.convert("RGBA")
        img.alpha_composite(col, (px, py))
        img = img.convert("RGB")

    # 3) 斜向色带（点缀）
    if kind in ("gradient", "mesh"):
        band = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        bd = ImageDraw.Draw(band)
        y0 = int(h * (0.2 + 0.06 * (variant % 3)))
        bd.polygon([(0, y0), (w, y0 - int(h * 0.05)), (w, y0 + int(h * 0.16)),
                    (0, y0 + int(h * 0.21))], fill=_hex(_fmt(acc)) + (10,))
        band = band.filter(ImageFilter.GaussianBlur(int(min(w, h) * 0.08)))
        img = Image.alpha_composite(img.convert("RGBA"), band).convert("RGB")

    # 4) 暗角
    vig = Image.new("L", (w, h), 0)
    vd = ImageDraw.Draw(vig)
    vd.ellipse([-int(w * 0.25), -int(h * 0.10), int(w * 1.25), int(h * 1.10)], fill=255)
    vig = vig.filter(ImageFilter.GaussianBlur(int(min(w, h) * 0.09)))
    dark = Image.new("RGB", (w, h), (0, 0, 0))
    img = Image.composite(img, dark, vig)

    cache.parent.mkdir(parents=True, exist_ok=True)
    img.save(cache)
    return cache


def _decor_png(style: Style, w: int, h: int) -> Image.Image:
    """版式装饰层：内边框 + 四角标记 + 一枚强调色小方块。透明度很低，只为"设计感"。"""
    cache = ASSETS / "bg" / f"decor_{style.key}_{w}x{h}.png"
    if cache.exists():
        try:
            return Image.open(cache).convert("RGBA")
        except OSError:
            pass
    light = style.bg_kind == "paper"
    ink = (0, 0, 0) if light else (255, 255, 255)
    acc = _hex(style.accent)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    m = int(min(w, h) * 0.045)
    a = 34 if not light else 46
    d.rectangle([m, m, w - m, h - m], outline=ink + (a,), width=max(1, w // 700))
    tick = int(min(w, h) * 0.028)
    t = max(2, w // 420)
    for (x, y, dx, dy) in [(m, m, 1, 1), (w - m, m, -1, 1), (m, h - m, 1, -1), (w - m, h - m, -1, -1)]:
        d.line([(x, y), (x + dx * tick, y)], fill=acc + (150,), width=t)
        d.line([(x, y), (x, y + dy * tick)], fill=acc + (150,), width=t)
    d.rectangle([m, m, m + int(w * 0.055), m + max(2, h // 480)], fill=acc + (200,))
    cache.parent.mkdir(parents=True, exist_ok=True)
    img.save(cache)
    return img


def ensure_blobs() -> tuple[Path, Path]:
    """生成两张软光斑 PNG（代码生成的"灯光"），让纯渐变背景活起来。"""
    out = ASSETS / "bg"
    out.mkdir(parents=True, exist_ok=True)
    soft = out / "blob_soft.png"
    bokeh = out / "bokeh.png"
    if not soft.exists():
        size = 1400
        img = Image.new("L", (size, size), 0)
        d = ImageDraw.Draw(img)
        steps = 90
        for i in range(steps, 0, -1):
            r = size / 2 * i / steps
            v = int(255 * (1 - i / steps) ** 2.2)
            d.ellipse([size / 2 - r, size / 2 - r, size / 2 + r, size / 2 + r], fill=v)
        img = img.filter(ImageFilter.GaussianBlur(size // 16))
        rgba = Image.new("RGBA", (size, size), (255, 255, 255, 0))
        rgba.putalpha(img)
        rgba.save(soft)
    if not bokeh.exists():
        size = 900
        rgba = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(rgba)
        import random
        rnd = random.Random(11)
        for _ in range(28):
            r = rnd.uniform(24, 110)
            x, y = rnd.uniform(0, size), rnd.uniform(0, size)
            a = int(rnd.uniform(16, 70))
            d.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 255, a))
        rgba = rgba.filter(ImageFilter.GaussianBlur(26))
        rgba.save(bokeh)
    return soft, bokeh


# ---------------------------------------------------------------- 单镜渲染

def _bg_clip(shot: Shot, out: Path, *, w: int, h: int, fps: int, style: Style) -> Path:
    dur = shot.duration
    m = _parse_motion(shot.params, dur, fps)
    if m["active"]:
        return _bg_clip_pro(shot, out, w=w, h=h, fps=fps, style=style, m=m)
    c0, c1, acc = palette(style, int(shot.params.get("variant", 0)))
    drift = shot.params.get("drift", "none")
    W2, H2 = int(w * 1.12) // 2 * 2, int(h * 1.12) // 2 * 2
    soft, bokeh = ensure_blobs()
    kind = shot.params.get("bg_kind") or style.bg_kind
    if kind == "paper":
        c0, c1 = _shade(c0, 0.55), _shade(c1, 0.35)

    variant = int(shot.params.get("variant", 0))
    speed = 0.004 + 0.002 * (variant % 3)
    hue_deg = ((variant % 3) - 1) * 5.0          # -5° .. +5°，只做轻微换气
    dx = {"left": -1, "right": 1}.get(drift, 0) * (W2 - w) / 2 * 0.8
    dy = {"up": -1, "down": 1}.get(drift, 0) * (H2 - h) / 2 * 0.8

    # 背景分层：一团大柔光定基调，再撒几颗小光斑，避免纯渐变显得廉价
    blob_layer = soft          # 只用一整块柔光，避免小光斑在压缩后变成脏块
    blob_alpha = 0.20 if kind == "mesh" else 0.15
    tex_alpha = {"mesh": 0.55, "grid": 0.45, "paper": 0.65, "gradient": 0.40,
                 "noise": 0.50}.get(kind, 0.45)
    grid = ""
    if kind == "grid":
        grid = f",drawgrid=w={max(48, w // 10)}:h={max(48, w // 10)}:t=1:c=white@0.07"

    tex = _pattern_png(PATTERN_FOR.get(kind, "dots"), W2, H2, kind == "paper")
    tex_path = ASSETS / "bg" / ("pat_%s_%dx%d_%s.png" % (PATTERN_FOR.get(kind, "dots"), W2, H2,
                                                         "l" if kind == "paper" else "d"))
    punch = shot.params.get("punch")
    zoom = (f",zoompan=z='1+0.045*min(t/{max(0.6, dur):.2f}\\,1)':d=1"
            f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={W2}x{H2}:fps={fps}"
            if punch else "")
    vf = (
        f"[0:v]scale={W2}:{H2}:flags=lanczos,format=yuv420p[g];"
        f"[1:v]format=rgba,colorchannelmixer=aa={blob_alpha:.2f}[b];"
        f"[2:v]format=rgba,colorchannelmixer=aa={tex_alpha:.2f}[t];"
        f"[g][b]overlay=x='(main_w-overlay_w)/2+{0.10*W2:.0f}*sin(t*0.13)'"
        f":y='(main_h-overlay_h)/2+{0.07*H2:.0f}*cos(t*0.11)':eval=frame,"
        f"scale={W2*1.25:.0f}:{H2*1.25:.0f}:flags=bicubic,"
        f"crop={W2}:{H2}[g2];"
        f"[g2][t]overlay=x=0:y=0:format='auto',format=yuv420p{grid},"
        f"noise=alls={6 if kind != 'paper' else 7}:allf=t+u,"
        f"crop={w}:{h}:x='(in_w-out_w)/2+{dx:.0f}*sin(t*0.11)'"
        f":y='(in_h-out_h)/2+{dy:.0f}*cos(t*0.09)',"
        f"hue=h={hue_deg}:s={1.02 if kind != 'paper' else 0.9},"
        f"eq=brightness={0.0 if kind != 'paper' else 0.02}:saturation={1.08 if kind != 'paper' else 0.92},"
        f"vignette={'PI/5.5' if kind != 'paper' else 'PI/3.4'},"
        f"fps={fps},format=yuv420p"
    )
    pw, ph = int(W2 * 0.62) // 2 * 2, int(H2 * 0.62) // 2 * 2
    plate = _plate_png(style, variant, pw, ph, kind)
    cmd = [
        FFMPEG, "-y", "-v", "error",
        "-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}", "-i", str(plate),
        "-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}", "-i", str(blob_layer),
        "-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}", "-i", str(tex_path),
        "-filter_complex", vf, "-map", "[out]", "-an",
    ]
    # 需要给 overlay 输出打标签：把最后一段改成 [out]
    cmd[cmd.index("-filter_complex") + 1] = vf + "[out]"
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-t", f"{dur:.3f}", str(out)]
    run(cmd, desc=f"bg {out.name}")
    return out


# ---------------------------------------------------------------- 镜头语法
# Shot.params 新增的镜头键（渲染器按值分支；不认识的值/键一律静默退回上面的历史路径，
# 老 plan.json 因此逐帧不变）：
#   move      push_in | pull_out | parallax   推拉 / 2.5D 视差
#   layout    split                            左图右底（素材占 42% 宽，带描边 + 内阴影）
#   light     sweep                            单点扫光（只在章节头/关键句用）
#   letterbox in | in_out | true               电影上下黑边（0.3s 缓动进出）
#   hold      true                             末尾 0.4s 停止运动（呼吸）
#   whip_in / whip_out true                    16-18 帧甩镜进出（是否启用由 visuals 按
#                                              style.transition 决定，渲染器只认参数）
# 全部运动只用 t/on 的确定性表达式，不引入随机数；随机只发生在首帧之前（seeded rng）。

HOLD_SECONDS = 0.4          # 呼吸：落定后静止多久
MOVE_SECONDS = 3.0          # 推拉匀速段
PUSH_AMOUNT = 0.06          # 1.00 → 1.06
WHIP_SECONDS = 0.16         # 甩镜时长
SWEEP_SECONDS = 0.6         # 扫光穿过画面的时长
BAR_RATIO = 0.115           # 黑边高度（占画面高；竖屏 11.5% 不压字幕安全区）


def _parse_motion(params: dict, dur: float, fps: int) -> dict:
    """把 Shot.params 里的镜头键解析成渲染指令；不认识的键/值静默忽略。"""
    def pick(key: str, allowed: tuple) -> str | None:
        v = params.get(key)
        return v if isinstance(v, str) and v in allowed else None

    hold_s = min(HOLD_SECONDS, max(0.0, dur - 1.0)) if params.get("hold") else 0.0
    lb = params.get("letterbox")
    letterbox = "in_out" if (lb is True or lb == "in_out") else ("in" if lb == "in" else None)
    whip = "in" if params.get("whip_in") else ("out" if params.get("whip_out") else None)
    m = {
        "move": pick("move", ("push_in", "pull_out", "parallax")),
        "layout": pick("layout", ("split",)),
        "light": pick("light", ("sweep",)),
        "letterbox": letterbox,
        "whip": whip,
        "hold_s": round(hold_s, 3),
        "t_end": round(max(0.2, dur - hold_s), 3),
        "sweep_at": max(0.0, float(params.get("light_at") or 0.18)),
        "dur": round(dur, 3),
        "fps": int(fps),
    }
    m["active"] = bool(m["move"] or m["layout"] or m["light"] or m["letterbox"]
                       or m["whip"] or hold_s > 0)
    return m


def _clock(m: dict) -> str:
    """运动时钟：hold 到点后冻结（其余都是这个时钟的函数，所以一停全停）。"""
    return f"min(t,{m['t_end']:.3f})" if m["hold_s"] > 0 else "t"


def _ramp(m: dict, var: str = "t") -> str:
    """0→1 推拉进度：前段匀速、收尾 ease-out（1.4p-0.4p²，末端速度还剩 6 成）。"""
    T = max(0.6, min(MOVE_SECONDS, m["t_end"]))
    p = f"min({var}/{T:.3f},1)"
    return f"(1.4*{p}-0.4*{p}*{p})"


def _zoom_expr(m: dict) -> str | None:
    """zoompan 的 z 表达式（zoompan 里没有 t，用输出帧号 on 当时间）。"""
    if m["move"] not in ("push_in", "pull_out"):
        return None
    r = _ramp(m, "on")
    if m["move"] == "push_in":
        return f"(1+{PUSH_AMOUNT:.3f}*{r})"
    return f"({1 + PUSH_AMOUNT:.3f}-{PUSH_AMOUNT:.3f}*{r})"


def _zoompan(z: str, *, w: int, h: int, fps: int) -> str:
    return (f"zoompan=z='{z}':d=1:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            f":s={w}x{h}:fps={fps}")


def _sat(expr: str) -> str:
    return f"min(max({expr},0),1)"


def _ease(expr: str) -> str:
    """smoothstep：两端速度为 0（黑边进出、面板入场都用它）。"""
    return f"({expr}*{expr}*(3-2*{expr}))"


def _whip_filters(m: dict, *, w: int, h: int, dur: float, color: str) -> str:
    """甩镜：内容在 0.18s 内横移 55% 画宽滑出/滑入，配三级递增的横向运动模糊。

    纯位移 + 位移模糊（avgblur sizeY=1），是 ffmpeg 里最接近"甩镜头"的做法；
    滑走之后露出的底色用镜头自己的暗部色，和下一镜的 fade/fadeblack 接得上。
    """
    wd = min(0.20, WHIP_SECONDS + 0.02)
    shift = int(round(w * 0.55))
    r1, r2, r3 = max(3, w // 70), max(5, w // 38), max(7, w // 26)
    if m["whip"] == "out":
        pr = f"(1-{_sat(f'({dur - wd:.3f}-t)/{wd:.3f}')})"
        pad = f"pad={2 * w}:{h}:0:0:color={color}"
        cx = f"{shift}*{pr}"
        wins = [(dur - wd, dur - wd * 2 / 3, r1), (dur - wd * 2 / 3, dur - wd / 3, r2),
                (dur - wd / 3, dur, r3)]
    else:
        pr = f"(1-{_sat(f't/{wd:.3f}')})"
        pad = f"pad={2 * w}:{h}:{w}:0:color={color}"
        cx = f"{w}-{shift}*{pr}"
        wins = [(0.0, wd / 3, r3), (wd / 3, wd * 2 / 3, r2), (wd * 2 / 3, wd, r1)]
    blurs = ",".join(
        f"avgblur=sizeX={r}:sizeY=1:enable='between(t,{a:.3f},{b:.3f})'"
        for a, b, r in wins)
    return f"{pad},crop={w}:{h}:x='{cx}':y=0,{blurs}"


def _sweep_png(w: int, h: int) -> Path:
    """一条低不透明度的斜向高光带（单点光效，不是群发 glint）。"""
    bw, bh = int(w * 0.52) // 2 * 2, int(h * 1.24) // 2 * 2
    cache = ASSETS / "bg" / f"sweep_{bw}x{bh}.png"
    if cache.exists():
        try:
            with Image.open(cache) as im:
                im.convert("RGBA")
            return cache
        except OSError:
            pass
    yy, xx = np.mgrid[0:bh, 0:bw].astype(np.float32)
    ang = math.radians(-16.0)
    u = (xx - bw / 2) * math.cos(ang) + (yy - bh / 2) * math.sin(ang)
    v = -(xx - bw / 2) * math.sin(ang) + (yy - bh / 2) * math.cos(ang)
    sigma = bw * 0.10
    prof = np.exp(-(u * u) / (2 * sigma * sigma))
    ends = np.clip(1 - (v / (bh * 0.31)) ** 2, 0, 1) ** 1.5     # 带子两端收掉，不留硬边
    alpha = np.clip(prof * ends * 84, 0, 255).astype(np.uint8)  # 峰值 ~33% 白
    arr = np.dstack([np.full_like(alpha, 255)] * 3 + [alpha])
    cache.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(arr, "RGBA").save(cache)
    return cache


def _append_tail(parts: list[str], inputs: list[str], cur: str, idx: int, m: dict, *,
                 w: int, h: int, fps: int, dur: float, color: str) -> tuple[str, int]:
    """镜头尾部的通用语法：甩镜位移 → 单点扫光 → 电影黑边。返回新的标签与输入序号。"""
    if m["whip"]:
        # 甩镜不新增输入（pad/crop/avgblur 都在同一条流上），所以 idx 不动
        nxt = f"[vw{idx}]"
        parts.append(f"{cur}" + _whip_filters(m, w=w, h=h, dur=dur, color=color) + nxt)
        cur = nxt

    if m["light"] == "sweep":
        sp = _sweep_png(w, h)
        bw, bh = int(w * 0.52) // 2 * 2, int(h * 1.24) // 2 * 2
        t0 = min(max(m["sweep_at"], 0.08), max(0.12, dur - SWEEP_SECONDS))
        t1 = t0 + SWEEP_SECONDS
        p = _sat(f"(t-{t0:.3f})/{SWEEP_SECONDS:.3f}")
        x = f"(-{bw}+{w + bw}*{p})"
        y = f"(-{int(bh * 0.08)}-{int(bh * 0.08)}*{p})"
        inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}", "-i", str(sp)]
        parts.append(f"[{idx}:v]format=rgba[sw{idx}]")
        parts.append(f"{cur}[sw{idx}]overlay=x='{x}':y='{y}':eval=frame:"
                     f"enable='between(t,{t0:.3f},{t1 + 0.04:.3f})':eof_action=pass[vo{idx}]")
        cur, idx = f"[vo{idx}]", idx + 1

    if m["letterbox"]:
        bar = max(8, int(round(h * BAR_RATIO)) // 2 * 2)
        e_in = _ease(_sat("t/0.3"))
        e_out = _ease(_sat(f"({dur - 0.3:.3f}-t)/0.3")) if m["letterbox"] == "in_out" else "1"
        f = f"({e_in}*{e_out})"
        for y in (f"-{bar}*(1-{f})", f"{h}-{bar}*{f}"):
            inputs += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i",
                       f"color=c=black:s={w}x{bar}:r={fps}"]
            parts.append(f"{cur}[{idx}:v]overlay=x=0:y='{y}':eval=frame:shortest=1[vb{idx}]")
            cur, idx = f"[vb{idx}]", idx + 1
    return cur, idx


def _blurred_still(src: str, w: int, h: int) -> Path:
    """把一张素材预先做成"虚焦背景"静帧（缩到 1/4 模糊再放大，成本一次摊销）。"""
    key = hashlib.md5(f"{src}|{w}x{h}|v1".encode()).hexdigest()[:10]
    cache = ASSETS / "bg" / f"stillblur_{key}.png"
    if cache.exists():
        return cache
    small = (max(16, w // 4), max(16, h // 4))
    with Image.open(src) as im:
        im = im.convert("RGB")
        sw, sh = im.size
        sc = max(small[0] / sw, small[1] / sh)
        im = im.resize((max(2, int(sw * sc)), max(2, int(sh * sc))), Image.LANCZOS)
        im = im.filter(ImageFilter.GaussianBlur(max(3, small[0] // 48)))
        im = im.resize((w, h), Image.BICUBIC)
    cache.parent.mkdir(parents=True, exist_ok=True)
    im.save(cache)
    return cache


def _depth_png(style: Style, w: int, h: int, kind: str, variant: int = 0) -> Path:
    """视差的"中景"：几道斜向的柔光带（像光穿过百叶/窗棂），和远景柔光产生视差。

    为什么不是粒子/光点：群发的装饰光压缩后就是一坨脏块（廉价感的来源）。
    斜向柔光带是摄影里真实存在的"被光切开的空气"，形状简单、压缩友好，
    移动时能提供明确的中景参照，和慢速的远景柔光叠在一起就是 2.5D 的纵深。
    """
    cache = ASSETS / "bg" / f"depth_{style.key}_{kind}_{variant % 6}_{w}x{h}.png"
    if cache.exists():
        return cache
    acc = _hex(style.accent)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    rnd = random.Random(hash(("depth", style.key, kind, variant, w, h)) & 0xFFFF)
    slope = math.tan(math.radians(-17.0 + ((variant % 3) - 1) * 6.0))
    light_bg = kind == "paper"
    bands = [(0.08, 0.28, 26), (0.30, 0.12, 44), (0.47, 0.20, 20),
             (0.66, 0.08, 34), (0.84, 0.16, 17)]
    for y0f, tf, a in bands:
        y0 = int(h * (y0f + rnd.uniform(-0.02, 0.02)))
        t = int(h * tf)
        drop = int(w * slope)
        col = (255, 255, 255) if light_bg else (acc if a > 30 else (255, 255, 255))
        d.polygon([(0, y0), (w, y0 + drop), (w, y0 + drop + t), (0, y0 + t)],
                  fill=col + (a,))
    img = img.filter(ImageFilter.GaussianBlur(max(3, h // 62)))   # 虚焦，但带子边缘仍可辨
    # 再来一层更散的，避免带子边缘太"硬"（只占 45%，别把结构糊成云）
    soft = img.filter(ImageFilter.GaussianBlur(max(8, h // 22)))
    soft.putalpha(soft.getchannel("A").point(lambda v: v * 9 // 20))
    img = Image.alpha_composite(img, soft)
    cache.parent.mkdir(parents=True, exist_ok=True)
    img.save(cache)
    return cache


def _panel_assets(w: int, h: int, style: Style,
                  radius: int | None = None) -> tuple[Path | None, Path]:
    """素材面板的两张底片：圆角遮罩（alpha merge 用）+ 框（1px 描边 + 内阴影 + 外投影）。

    radius=0 时出方角框、不给遮罩（视频素材用：省掉每帧 alphamerge，成本降一档）。
    """
    sp = max(10, int(min(w, h) * 0.03))
    rounded = radius is None or radius > 0
    tag = "r" if rounded else "s"
    mask_p = ASSETS / "bg" / f"panelmask_{w}x{h}_{style.key}.png"
    frame_p = ASSETS / "bg" / f"panelframe_{w}x{h}_{style.key}_{sp}_{tag}.png"
    r = max(6, int(min(w, h) * 0.045)) if rounded else 0
    if rounded and not mask_p.exists():
        mk = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mk).rounded_rectangle([0, 0, w - 1, h - 1], radius=r, fill=255)
        mask_p.parent.mkdir(parents=True, exist_ok=True)
        mk.save(mask_p)
    if not rounded:
        mask_p = None
    if not frame_p.exists():
        tw, th = w + 2 * sp, h + 2 * sp
        # 外投影
        sh = Image.new("L", (tw, th), 0)
        ImageDraw.Draw(sh).rounded_rectangle([sp, sp + sp // 3, sp + w - 1, sp + h - 1 + sp // 3],
                                             radius=r, fill=120)
        sh = sh.filter(ImageFilter.GaussianBlur(max(4, sp * 0.55)))
        # 投影只留在面板外面（把面板自身从投影里抠掉，否则整块面板被压暗）
        hole = Image.new("L", (tw, th), 255)
        ImageDraw.Draw(hole).rounded_rectangle([sp, sp, sp + w - 1, sp + h - 1],
                                               radius=r, fill=0)
        sh = Image.composite(sh, Image.new("L", (tw, th), 0), hole)
        drop = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
        drop.putalpha(sh)
        # 内阴影（只在内边缘一圈，模拟面板压进去）
        ring = Image.new("L", (w, h), 0)
        rd = ImageDraw.Draw(ring)
        rd.rounded_rectangle([0, 0, w - 1, h - 1], radius=r, fill=255)
        rd.rounded_rectangle([max(2, w // 90), max(2, w // 90), w - 1 - max(2, w // 90),
                              h - 1 - max(2, w // 90)], radius=max(0, r - 2), fill=0)
        ring = ring.filter(ImageFilter.GaussianBlur(max(3, w // 120)))
        inner = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        inner.putalpha(ring.point(lambda v: v * 130 // 255))
        # 1px 描边（靠上偏亮，像被打光）
        stroke = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ImageDraw.Draw(stroke).rounded_rectangle(
            [1, 1, w - 2, h - 2], radius=r, outline=(255, 255, 255, 58),
            width=max(1, w // 500))

        out = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
        out.alpha_composite(drop)
        out.alpha_composite(inner, (sp, sp))
        out.alpha_composite(stroke, (sp, sp))
        out.save(frame_p)
    return mask_p, frame_p


def _append_split(parts: list[str], inputs: list[str], cur: str, idx: int, m: dict, *,
                  shot: Shot, w: int, h: int, fps: int, dur: float, style: Style,
                  kind: str) -> tuple[str, int]:
    """左图右底的素材面板：42% 宽、1px 描边 + 内阴影，0.45s ease-out 入场后呼吸。"""
    variant = int(shot.params.get("variant", 0))
    plate = _plate_png(style, variant, w, h, kind)      # 直接出满幅底片，渲染期不缩放
    pw = int(w * 0.42) // 2 * 2
    ph = int(h * 0.52) // 2 * 2
    mx = int(min(w, h) * 0.055)
    my = int(h * 0.13)
    video_panel = shot.kind == "video"
    mask_p, frame_p = _panel_assets(pw, ph, style, radius=0 if video_panel else None)
    sp = max(10, int(min(pw, ph) * 0.03))

    p = _ease(_sat(f"{_clock(m)}/0.45"))
    xe = f"{mx - (pw + mx + 24)}*(1-{p})"

    def add(path: str, *, video: bool = False) -> int:
        n = idx_used[0]
        if video:
            start = float(shot.params.get("src_start", 0.0))
            inputs.extend(["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", path])
        else:
            inputs.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}", "-i", path])
        idx_used[0] += 1
        return n

    idx_used = [idx]
    i_bg = add(str(plate))
    i_med = add(str(shot.src), video=video_panel)
    i_mask = add(str(mask_p)) if mask_p else -1
    i_frame = add(str(frame_p))
    # 0) 底：同风格底片铺满（动作只留给面板入场，底片不动）
    parts.append(f"[{i_bg}:v]eq=brightness=-0.11:saturation=0.94,format=yuv420p[sbg]")
    # 1) 素材 → 圆角遮罩 → 叠上去 → 盖框（1px 描边 + 内阴影 + 外投影）
    if shot.kind == "video":
        parts.append(f"[{i_med}:v]fps={fps},setpts=PTS-STARTPTS[smp]")
    else:
        parts.append(f"[{i_med}:v]fps={fps}[smp]")
    if i_mask >= 0:
        parts.append(f"[smp]scale={pw}:{ph}:force_original_aspect_ratio=increase,"
                     f"crop={pw}:{ph},setsar=1,eq=saturation=1.04:contrast=1.03,"
                     f"format=rgba[sfg]")
        parts.append(f"[{i_mask}:v]format=gray[smk]")
        parts.append(f"[sfg][smk]alphamerge[spanel]")
    else:
        parts.append(f"[smp]scale={pw}:{ph}:force_original_aspect_ratio=increase,"
                     f"crop={pw}:{ph},setsar=1,eq=saturation=1.04:contrast=1.03[spanel]")
    parts.append(f"{cur}[sbg][spanel]overlay=x='{xe}':y={my}:eval=frame[s1]")
    parts.append(f"[s1][{i_frame}:v]overlay=x='{xe}-{sp}':y={my - sp}:eval=frame[s2]")
    return "[s2]", idx_used[0]


def _bg_clip_pro(shot: Shot, out: Path, *, w: int, h: int, fps: int, style: Style,
                 m: dict) -> Path:
    """带新语法的底片：视差 / 推拉 / 黑边 / 扫光 / 甩镜 / 呼吸。

    与历史底片同一套分层（底片 + 柔光 + 纹理），但画布更大（裁切留余量），
    每层有独立的漂移速度（视差），最后按 move 叠 zoompan、按尾巴语法加黑边/扫光/甩镜。
    """
    dur = shot.duration
    variant = int(shot.params.get("variant", 0))
    c0, c1, acc = palette(style, variant)
    kind = shot.params.get("bg_kind") or style.bg_kind
    if kind == "paper":
        c0, c1 = _shade(c0, 0.55), _shade(c1, 0.35)
    soft, bokeh = ensure_blobs()
    depth = m["move"] == "parallax"
    CW = int(w * 1.16) // 2 * 2
    CH = int(h * 1.16) // 2 * 2
    blob_alpha = 0.20 if kind == "mesh" else 0.15
    grid = ""
    if kind == "grid":
        grid = f"drawgrid=w={max(48, w // 10)}:h={max(48, w // 10)}:t=1:c=white@0.07,"
    plate = _plate_png(style, variant, int(CW * 0.66) // 2 * 2, int(CH * 0.66) // 2 * 2, kind)

    clock = _clock(m)
    drift = shot.params.get("drift", "none")
    # 视差：底片/柔光是远景（慢、幅度小），纹理是中景，光斑是近景（快、幅度大）
    blob_amp, blob_fr = (0.032 * CW, 0.105) if depth else (0.085 * CW, 0.13)

    parts: list[str] = []
    inputs: list[str] = []
    n_in = [0]

    def add_img(path: Path) -> int:
        n = n_in[0]
        inputs.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}", "-i", str(path)])
        n_in[0] += 1
        return n

    i_plate = add_img(plate)
    i_blob = add_img(soft)
    sc = 1.12 if depth else 1.0          # 视差要留漂移余量；不动的镜头不用（省 overlay 面积）
    i_tex = add_img(_depth_png(style, int(CW * sc) // 2 * 2, int(CH * sc) // 2 * 2,
                               kind, variant))

    parts.append(f"[{i_plate}:v]scale={CW}:{CH}:flags=lanczos,format=yuv420p[g]")
    parts.append(f"[{i_blob}:v]format=rgba,colorchannelmixer=aa={blob_alpha:.2f}[b]")
    parts.append(f"[{i_tex}:v]format=rgba,colorchannelmixer=aa=1.0[t]")
    parts.append(f"[g][b]overlay=x='(main_w-overlay_w)/2+{blob_amp * 0.5:.0f}*sin({clock}*{blob_fr})'"
                 f":y='(main_h-overlay_h)/2+{blob_amp * 0.35:.0f}*cos({clock}*{blob_fr * 0.85:.3f})'"
                 f":eval=frame[g2]")
    if depth:
        # 中景结构速度约为柔光的 2.5 倍、方向相反 —— 视差就靠这个速度差
        parts.append(f"[g2][t]overlay="
                     f"x='(main_w-overlay_w)/2-{0.058 * CW:.0f}*sin({clock}*0.26)'"
                     f":y='(main_h-overlay_h)/2+{0.040 * CH:.0f}*cos({clock}*0.205)'"
                     f":eval=frame,format=yuv420p[gd]")
    else:
        # 不动的中景：overlay 只做一次静态合成，几乎不花时间
        parts.append(f"[g2][t]overlay=x={(CW - int(CW * 1.0)) // 2}:y=0:format=auto[gd]")

    dx = {"left": -1, "right": 1}.get(drift, 0) * (CW - w) / 2 * 0.55
    dy = {"up": -1, "down": 1}.get(drift, 0) * (CH - h) / 2 * 0.55
    parts.append(f"[gd]crop={w}:{h}:x='(in_w-out_w)/2+{dx:.0f}*sin({clock}*0.11)'"
                 f":y='(in_h-out_h)/2+{dy:.0f}*cos({clock}*0.09)',{grid}"
                 f"noise=alls={6 if kind != 'paper' else 7}:allf=t+u,"
                 f"hue=h={((variant % 3) - 1) * 5.0:.1f}:s={1.02 if kind != 'paper' else 0.9},"
                 f"eq=brightness={0.0 if kind != 'paper' else 0.02}:saturation={1.08 if kind != 'paper' else 0.92},"
                 f"vignette={'PI/5.5' if kind != 'paper' else 'PI/3.4'},fps={fps}[g5]")
    cur, idx = "[g5]", n_in[0]
    z = _zoom_expr(m)
    if z:
        parts.append(f"{cur}{_zoompan(z, w=w, h=h, fps=fps)}[g6]")
        cur = "[g6]"
    cur, idx = _append_tail(parts, inputs, cur, idx, m, w=w, h=h, fps=fps, dur=dur,
                            color=_shade(_mix(c0, c1, 0.5), -0.25))
    parts.append(f"{cur}format=yuv420p[out]")
    cmd = [FFMPEG, "-y", "-v", "error", *inputs, "-filter_complex", ";".join(parts),
           "-map", "[out]", "-an",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-pix_fmt", "yuv420p", "-t", f"{dur:.3f}", str(out)]
    run(cmd, desc=f"bg-pro {out.name}")
    return out


def _img_size(path: str) -> tuple[int, int]:
    try:
        with Image.open(path) as im:
            return im.size
    except Exception:  # noqa: BLE001
        return (0, 0)


def _fit_mode(src_w: int, src_h: int, w: int, h: int, want: str = "auto") -> str:
    """素材和画幅差得多就"模糊铺底 + 居中放全"（不裁掉内容），否则直接铺满。"""
    if want in ("cover", "pad"):
        return want
    if not src_w or not src_h:
        return "cover"
    return "pad" if abs(src_w / src_h - w / h) > 0.18 else "cover"


def _image_clip(shot: Shot, out: Path, *, w: int, h: int, fps: int, style: Style) -> Path:
    dur = shot.duration
    src = str(shot.src)
    m = _parse_motion(shot.params, dur, fps)
    if m["layout"] == "split" or m["move"] == "parallax" or m["active"]:
        return _image_clip_pro(shot, out, w=w, h=h, fps=fps, style=style, m=m)
    frames = max(2, int(dur * fps))
    iw, ih = _img_size(src)
    mode = _fit_mode(iw, ih, w, h, str(shot.params.get("fit", "auto")))
    z0 = float(shot.params.get("zoom_from", 1.0))
    z1 = float(shot.params.get("zoom_to", 1.08))
    zex = f"{z0}+({z1}-{z0})*on/{frames}"
    if mode == "pad":
        vf = (
            f"[0:v]split=2[bg][fg];"
            f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
            f"gblur=sigma={max(18, min(w, h) // 28)},eq=brightness=-0.12:saturation=0.9[bgz];"
            f"[fg]scale={int(w * 0.9)}:{int(h * 0.9)}:force_original_aspect_ratio=decrease[fgz];"
            f"[bgz][fgz]overlay=x='(main_w-overlay_w)/2':y='(main_h-overlay_h)/2'[comp];"
            f"[comp]zoompan=z='{zex}':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            f":s={w}x{h}:fps={fps},"
            f"eq=saturation=1.02:contrast=1.02:brightness=-0.05,vignette=PI/5.5,format=yuv420p[out]"
        )
    else:
        vf = (
            f"[0:v]scale={int(w*1.15)}:{int(h*1.15)}:force_original_aspect_ratio=increase,"
            f"crop={int(w*1.15)//2*2}:{int(h*1.15)//2*2},"
            f"zoompan=z='{zex}':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            f":s={w}x{h}:fps={fps},"
            f"eq=saturation=1.04:contrast=1.03:brightness=-0.05,vignette=PI/5,format=yuv420p[out]"
        )
    cmd = [FFMPEG, "-y", "-v", "error", "-i", src, "-filter_complex", vf,
           "-map", "[out]", "-an",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-pix_fmt", "yuv420p", "-t", f"{dur:.3f}", "-r", str(fps), str(out)]
    run(cmd, desc=f"image {Path(src).name} ({mode})")
    return out


def _video_clip(shot: Shot, out: Path, *, w: int, h: int, fps: int, style: Style) -> Path:
    dur = shot.duration
    start = float(shot.params.get("src_start", 0.0))
    m = _parse_motion(shot.params, dur, fps)
    if m["active"]:
        return _video_clip_pro(shot, out, w=w, h=h, fps=fps, style=style, m=m)
    talking = shot.kind == "talking"
    ybias = 0.42 if talking else 0.5
    mode = "cover" if talking else str(shot.params.get("fit", "cover"))
    dim = -0.06 if not talking else 0.0
    if mode == "pad":
        fc = (
            f"[0:v]split=2[bg][fg];"
            f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
            f"gblur=sigma={max(18, min(w, h) // 28)},eq=brightness=-0.12:saturation=0.9[bgz];"
            f"[fg]scale={int(w*0.9)}:{int(h*0.9)}:force_original_aspect_ratio=decrease[fgz];"
            f"[bgz][fgz]overlay=x='(main_w-overlay_w)/2':y='(main_h-overlay_h)/2'[comp];"
            f"[comp]fps={fps},eq=saturation=1.02:contrast=1.02:brightness={dim},"
            f"setpts=PTS-STARTPTS,format=yuv420p[out]"
        )
    else:
        fc = (
            f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h}:x='(in_w-out_w)/2':y='(in_h-out_h)*{ybias}',"
            f"fps={fps},eq=saturation=1.02:contrast=1.02:brightness={dim},"
            f"setpts=PTS-STARTPTS,format=yuv420p[out]"
        )
    cmd = [FFMPEG, "-y", "-v", "error",
           "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(shot.src),
           "-filter_complex", fc, "-map", "[out]", "-an",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-pix_fmt", "yuv420p", "-t", f"{dur:.3f}", "-r", str(fps), str(out)]
    run(cmd, desc=f"video {Path(str(shot.src)).name} ({mode})")
    return out


def _image_clip_pro(shot: Shot, out: Path, *, w: int, h: int, fps: int, style: Style,
                    m: dict) -> Path:
    """图片素材的新语法：push/pull 匀速推拉、2.5D 视差（主体快、背景慢），再叠尾巴语法。"""
    dur = shot.duration
    src = str(shot.src)
    frames = max(2, int(dur * fps))
    iw, ih = _img_size(src)
    mode = _fit_mode(iw, ih, w, h, str(shot.params.get("fit", "auto")))
    parts: list[str] = []
    inputs: list[str] = []

    if m["layout"] == "split":
        kind = str(shot.params.get("bg_kind") or style.bg_kind)
        cur, idx = _append_split(parts, inputs, "", 0, m, shot=shot,
                                 w=w, h=h, fps=fps, dur=dur, style=style, kind=kind)
    elif m["move"] == "parallax":
        # 背景 = 同一张图预模糊的静帧（远景，慢速漂移）
        # 主体 = 一张 84% 画幅的照片卡（近景，反向快速漂移）+ 圆角/描边/投影
        fw, fh = int(w * 0.84) // 2 * 2, int(h * 0.68) // 2 * 2
        BW, BH = int(w * 1.22) // 2 * 2, int(h * 1.22) // 2 * 2
        bg_png = _blurred_still(src, BW, BH)
        mask_p, frame_p = _panel_assets(fw, fh, style)
        sp = max(10, int(min(fw, fh) * 0.03))
        inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}", "-i", str(bg_png)]
        inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}", "-i", src]
        inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}", "-i", str(mask_p)]
        inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}", "-i", str(frame_p)]
        clock = _clock(m)
        parts.append("[0:v]eq=brightness=-0.14:saturation=0.84,format=yuv420p[sbg0]")
        parts.append(f"[sbg0]crop={w}:{h}:x='(in_w-out_w)/2+{0.030 * BW:.0f}*sin({clock}*0.085)'"
                     f":y='(in_h-out_h)/2+{0.022 * BH:.0f}*cos({clock}*0.07)'[sbg]")
        parts.append(f"[1:v]scale={fw}:{fh}:force_original_aspect_ratio=increase,"
                     f"crop={fw}:{fh},setsar=1,eq=saturation=1.05:contrast=1.04:brightness=-0.02,"
                     f"format=rgba[sfg]")
        parts.append("[2:v]format=gray[smk]")
        parts.append("[sfg][smk]alphamerge[spanel]")
        fx = f"(main_w-overlay_w)/2-{0.055 * w:.0f}*sin({clock}*0.22)"
        fy = f"(main_h-overlay_h)/2-{0.030 * h:.0f}*cos({clock}*0.17)"
        parts.append(f"[sbg][spanel]overlay=x='{fx}':y='{fy}':eval=frame[s1]")
        parts.append(f"[s1][3:v]overlay=x='{fx}-{sp}':y='{fy}-{sp}':eval=frame[s2]")
        cur, idx = "[s2]", 4
    else:
        frames_hint = frames
        z0 = float(shot.params.get("zoom_from", 1.0))
        z1 = float(shot.params.get("zoom_to", 1.08))
        zex = None
        if m["move"] in ("push_in", "pull_out"):
            r = _ramp(m, "on")
            zex = (f"(1+{PUSH_AMOUNT:.3f}*{r})" if m["move"] == "push_in"
                   else f"({1 + PUSH_AMOUNT:.3f}-{PUSH_AMOUNT:.3f}*{r})")
            frames_hint = max(2, int(round(max(0.6, min(MOVE_SECONDS, m["t_end"])) * fps)))
        elif m["hold_s"] > 0:
            n_hold = max(2, int(round(m["t_end"] * fps)))
            zex = f"{z0}+({z1}-{z0})*min(on/{n_hold},1)"
        else:
            zex = f"{z0}+({z1}-{z0})*on/{frames_hint}"
        inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}", "-i", src]
        if mode == "pad":
            parts.append(
                f"[0:v]split=2[bg][fg];"
                f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
                f"gblur=sigma={max(18, min(w, h) // 28)},eq=brightness=-0.12:saturation=0.9[bgz];"
                f"[fg]scale={int(w * 0.9)}:{int(h * 0.9)}:force_original_aspect_ratio=decrease[fgz];"
                f"[bgz][fgz]overlay=x='(main_w-overlay_w)/2':y='(main_h-overlay_h)/2'[comp];"
                f"[comp]zoompan=z='{zex}':d={frames_hint}:x='iw/2-(iw/zoom/2)'"
                f":y='ih/2-(ih/zoom/2)':s={w}x{h}:fps={fps},"
                f"eq=saturation=1.02:contrast=1.02:brightness=-0.05,vignette=PI/5.5[sp0]")
        else:
            parts.append(
                f"[0:v]scale={int(w * 1.15)}:{int(h * 1.15)}:force_original_aspect_ratio=increase,"
                f"crop={int(w * 1.15) // 2 * 2}:{int(h * 1.15) // 2 * 2},"
                f"zoompan=z='{zex}':d={frames_hint}:x='iw/2-(iw/zoom/2)'"
                f":y='ih/2-(ih/zoom/2)':s={w}x{h}:fps={fps},"
                f"eq=saturation=1.04:contrast=1.03:brightness=-0.05,vignette=PI/5[sp0]")
        cur, idx = "[sp0]", 1

    pc = palette(style, int(shot.params.get("variant", 0)))
    cur, idx = _append_tail(parts, inputs, cur, idx, m, w=w, h=h, fps=fps, dur=dur,
                            color=_shade(_mix(pc[0], pc[1], 0.5), -0.3))
    parts.append(f"{cur}format=yuv420p[out]")
    fc = ";".join(parts).replace(";;", ";")
    cmd = [FFMPEG, "-y", "-v", "error", *inputs, "-filter_complex", fc,
           "-map", "[out]", "-an",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-pix_fmt", "yuv420p", "-t", f"{dur:.3f}", "-r", str(fps), str(out)]
    run(cmd, desc=f"image-pro {Path(src).name}")
    return out


def _video_clip_pro(shot: Shot, out: Path, *, w: int, h: int, fps: int, style: Style,
                    m: dict) -> Path:
    """视频素材的新语法：分屏 / 黑边 / 扫光 / 甩镜 / 呼吸（不叠推拉，素材自己会动）。"""
    dur = shot.duration
    start = float(shot.params.get("src_start", 0.0))
    talking = shot.kind == "talking"
    ybias = 0.42 if talking else 0.5
    mode = "cover" if talking else str(shot.params.get("fit", "cover"))
    dim = -0.06 if not talking else 0.0
    parts: list[str] = []
    inputs: list[str] = []

    if m["layout"] == "split" and not talking:
        kind = str(shot.params.get("bg_kind") or style.bg_kind)
        cur, idx = _append_split(parts, inputs, "", 0, m, shot=shot,
                                 w=w, h=h, fps=fps, dur=dur, style=style, kind=kind)
    else:
        inputs += ["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(shot.src)]
        if mode == "pad":
            parts.append(
                f"[0:v]split=2[bg][fg];"
                f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
                f"gblur=sigma={max(18, min(w, h) // 28)},eq=brightness=-0.12:saturation=0.9[bgz];"
                f"[fg]scale={int(w * 0.9)}:{int(h * 0.9)}:force_original_aspect_ratio=decrease[fgz];"
                f"[bgz][fgz]overlay=x='(main_w-overlay_w)/2':y='(main_h-overlay_h)/2'[comp];"
                f"[comp]fps={fps},eq=saturation=1.02:contrast=1.02:brightness={dim},"
                f"setpts=PTS-STARTPTS[s0]")
        else:
            parts.append(
                f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h}:x='(in_w-out_w)/2':y='(in_h-out_h)*{ybias}',"
                f"fps={fps},eq=saturation=1.02:contrast=1.02:brightness={dim},"
                f"setpts=PTS-STARTPTS[s0]")
        cur, idx = "[s0]", 1

    pc = palette(style, int(shot.params.get("variant", 0)))
    cur, idx = _append_tail(parts, inputs, cur, idx, m, w=w, h=h, fps=fps, dur=dur,
                            color=_shade(_mix(pc[0], pc[1], 0.5), -0.3))
    parts.append(f"{cur}format=yuv420p[out]")
    fc = ";".join(parts).replace(";;", ";")
    cmd = [FFMPEG, "-y", "-v", "error", *inputs, "-filter_complex", fc,
           "-map", "[out]", "-an",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-pix_fmt", "yuv420p", "-t", f"{dur:.3f}", "-r", str(fps), str(out)]
    run(cmd, desc=f"video-pro {Path(str(shot.src)).name}")
    return out


def _clip_key(shot: Shot, w: int, h: int, fps: int, style: Style) -> str:
    # 注意：**不含 start** —— 改稿只会让后面的镜头整体平移，画面本身没变，片段可复用
    raw = json.dumps({"k": shot.kind, "d": round(shot.duration, 2),
                      "src": shot.src, "p": shot.params, "w": w, "h": h, "fps": fps,
                      "st": style.key}, ensure_ascii=False, sort_keys=True)
    return hashlib.md5(raw.encode()).hexdigest()[:12]


def render_shot(shot: Shot, clips_dir: Path, *, w: int, h: int, fps: int, style: Style) -> Path:
    # 文件名只由内容 key 决定（不含时间），时间轴平移时同一镜头的片段能直接复用
    out = clips_dir / f"sh_{_clip_key(shot, w, h, fps, style)}.mp4"
    if out.exists() and out.stat().st_size > 1000:
        return out
    if shot.kind in ("bg", "title", "chapter", "solid"):
        return _bg_clip(shot, out, w=w, h=h, fps=fps, style=style)
    if shot.kind == "image" and shot.src:
        return _image_clip(shot, out, w=w, h=h, fps=fps, style=style)
    if shot.kind in ("video", "talking") and shot.src:
        return _video_clip(shot, out, w=w, h=h, fps=fps, style=style)
    return _bg_clip(shot, out, w=w, h=h, fps=fps, style=style)


# ---------------------------------------------------------------- 底片

def render_base(shots: list[Shot], clips_dir: Path, out: Path, *, w: int, h: int,
                fps: int, style: Style, jobs: int = 3, on_event=None,
                target_duration: float | None = None) -> Path:
    clips_dir.mkdir(parents=True, exist_ok=True)
    # xfade 会让总时长变短 (n-1)*T，先把这段补到最后一镜上，保证音画等长
    if target_duration and len(shots) > 1 and style.transition != "cut":
        T0 = max(0.16, min(style.transition_seconds, min(s.duration for s in shots) * 0.45))
        total_now = sum(s.duration for s in shots) - (len(shots) - 1) * T0
        delta = target_duration - total_now
        if delta > 0.02:
            shots = list(shots)
            last = shots[-1]
            shots[-1] = Shot(last.kind, last.start, last.end + delta, last.src, dict(last.params))
    total = len(shots)
    done = 0

    def work(i_s: tuple[int, Shot]) -> Path:
        nonlocal done
        i, s = i_s
        p = render_shot(s, clips_dir, w=w, h=h, fps=fps, style=style)
        done += 1
        if on_event:
            on_event(f"渲染镜头 {done}/{total}")
        return p

    with ThreadPoolExecutor(max_workers=jobs) as ex:
        clips = list(ex.map(work, list(enumerate(shots))))

    if len(clips) == 1:
        run([FFMPEG, "-y", "-v", "error", "-i", str(clips[0]), "-c", "copy", str(out)],
            desc="copy single")
        return out

    trans = XCUT.get(style.transition, "fade") if style.transition != "cut" else None
    T = max(0.16, min(style.transition_seconds, min(s.duration for s in shots) * 0.45)) if trans else 0.0

    if not trans or T <= 0.05:
        # 硬切：concat
        lst = out.with_suffix(".txt")
        lst.write_text("".join(f"file '{c.resolve()}'\n" for c in clips))
        run([FFMPEG, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
             "-pix_fmt", "yuv420p", "-r", str(fps), str(out)], desc="concat")
        return out

    inputs: list[str] = []
    for c in clips:
        inputs += ["-i", str(c)]
    parts, acc = [], shots[0].duration
    cur = "[0:v]"

    def pick(k: int) -> tuple[str, float]:
        if shots[k].params.get("chapter_start"):
            return "fadeblack", min(0.5, max(0.28, T * 1.5))
        return trans, T

    for k in range(1, len(clips)):
        tr, td = pick(k)
        off = max(0.0, acc - td)
        label = f"[x{k}]"
        parts.append(f"{cur}[{k}:v]xfade=transition={tr}:duration={td:.3f}:offset={off:.3f}{label}")
        cur = label
        acc = acc + shots[k].duration - td
    fc = ";".join(parts)
    run([FFMPEG, "-y", "-v", "error", *inputs, "-filter_complex", fc, "-map", cur,
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
         "-pix_fmt", "yuv420p", "-r", str(fps), "-an", str(out)], desc="xfade")
    return out


# ---------------------------------------------------------------- 叠加层

def _escape_drawtext(text: str) -> str:
    for a, b in [("\\", r"\\\\"), (":", r"\:"), ("'", r"\'"), ("%", r"\%"), ("\n", " ")]:
        text = text.replace(a, b)
    return text


def _card_geometry(o: Overlay, w: int, h: int, cw: int, ch: int, panel: int,
                   sub_top: int | None = None) -> tuple[int, int, int, int]:
    """返回卡片左上角 (x, y) 和卡片的出图宽高 cw/ch（已按画幅缩放）。"""
    m = int(min(w, h) * 0.055)          # 与装饰内框对齐的安全边距
    if o.anchor == "top":
        x, y = (w - cw) // 2, int(h * 0.12)
    elif o.anchor == "upper":
        x, y = (w - cw) // 2, int(h * 0.125)
    elif o.anchor == "top-left":
        x, y = m, m
    elif o.anchor == "top-right":
        x, y = w - cw - m, m
    elif o.anchor == "right":
        x, y = w - int(cw * 0.82), (h - ch) // 2 - int(h * 0.08)
    elif o.anchor == "bottom-right":
        x, y = w - cw - m, (sub_top - ch - int(h * 0.02)) if sub_top else int(h * 0.66) - ch
    elif o.anchor == "lower-left":
        x, y = m, (sub_top - ch - int(h * 0.02)) if sub_top else int(h * 0.66) - ch
    elif o.anchor == "bottom":
        x, y = (w - cw) // 2, int(h * 0.60) - ch
    elif o.anchor == "lower-third":
        x, y = int(w * 0.06), int(h * 0.56) - ch
    else:
        x = (w - cw) // 2
        y = (h - ch) // 2 - int(h * 0.05)
    if sub_top:
        y = min(y, sub_top - ch)      # 卡片不许压到字幕
    return x, max(panel, y), cw, ch


def _probe_wh(path: Path) -> tuple[int, int]:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                              "-show_entries", "stream=width,height",
                              "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        a, b = out.split(",")[:2]
        return int(float(a)), int(float(b))
    except Exception:  # noqa: BLE001
        return (0, 0)


def render_final(base: Path, out: Path, *, overlays: list[tuple[Overlay, Path]], ass: Path | None,
                 w: int, h: int, fps: int, style: Style, duration: float,
                 watermark: str = "", show_bar: bool = True, on_event=None,
                 sub_top: int | None = None, decor: bool = True) -> Path:
    """叠卡片 + 烧字幕 + 进度条 + 水印，一次编码完成。"""
    inputs: list[str] = ["-i", str(base)]
    filters: list[str] = []
    cur = "[0:v]"
    idx = 1

    for o, png in overlays:
        # Remotion 出的带 alpha 的 WebM：连续帧，直接叠（不要再套 fade 逻辑）
        if str(png).lower().endswith(".webm"):
            try:
                cw, ch = _probe_wh(png)
            except Exception:  # noqa: BLE001
                continue
            if not cw or not ch:
                continue
            scale = min(1.0, (w * 0.86) / cw)
            tw, th = max(2, int(cw * scale)), max(2, int(ch * scale))
            x, y, _, _ = _card_geometry(o, w, h, tw, th, int(h * 0.06), sub_top)
            inputs += ["-c:v", "libvpx-vp9", "-i", str(png)]
            filters.append(f"[{idx}:v]scale={tw}:{th},format=rgba,"
                           f"setpts=PTS+{o.start:.3f}/TB[c{idx}]")
            nxt = f"[v{idx}]"
            filters.append(f"{cur}[c{idx}]overlay=x='{x}':y='{y}':eval=frame:"
                           f"enable='between(t,{o.start:.3f},{o.end:.3f})':eof_action=pass{nxt}")
            cur = nxt
            idx += 1
            continue
        frames = list(o.data.get("_frames") or [])
        schedule = list(o.data.get("_schedule") or [])
        if not frames:
            frames, schedule = [png], [o.start]
        frames = [Path(f) for f in frames if Path(f).exists()]
        if not frames:
            continue
        first = frames[0]
        with Image.open(first) as im:
            cw, ch = im.size
        scale = min(1.0, (w * 0.86) / cw)
        tw, th = max(2, int(cw * scale)), max(2, int(ch * scale))
        x, y, _, _ = _card_geometry(o, w, h, tw, th, int(h * 0.06), sub_top)
        rise = int(h * 0.026)
        slide = int(w * 0.05)
        dur = max(0.4, o.end - o.start)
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

        # 多帧（数字滚动 / 逐条点亮）：按 schedule 硬切，首帧淡入、末帧淡出
        for k, fp in enumerate(frames):
            win_s = o.start if k == 0 else max(o.start, float(schedule[min(k, len(schedule) - 1)]))
            win_e = o.end if k == len(frames) - 1 else max(win_s + 0.05,
                                                         float(schedule[min(k + 1, len(schedule) - 1)]))
            fades = []
            if k == 0:
                fades.append("fade=t=in:st=0:d=0.20:alpha=1")
            if k == len(frames) - 1:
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

    if ass and Path(ass).exists():
        filters.append(f"{cur}ass='{ass}':fontsdir='{ASSETS / 'fonts'}'[vsub]")
        cur = "[vsub]"

    if decor:
        dec = _decor_png(style, w, h)
        dec_path = ASSETS / "bg" / f"decor_{style.key}_{w}x{h}.png"
        inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{duration:.3f}", "-i", str(dec_path)]
        filters.append(f"{cur}[{idx}:v]overlay=x=0:y=0:format=auto[vdec]")
        cur = "[vdec]"
        idx += 1

    if show_bar and style.progress_bar:
        bar_h = max(6, h // 190)
        inputs += ["-f", "lavfi", "-t", f"{duration:.3f}", "-i",
                   f"color=c={style.accent}:s={w}x{bar_h}:r={fps}"]
        inset = int(min(w, h) * 0.045)
        filters.append(f"{cur}[{idx}:v]overlay=x='-w+w*min(t/{max(0.1, duration):.3f},1)'"
                       f":y={h - inset - bar_h}:eval=frame[vbar]")
        cur = "[vbar]"
        idx += 1

    if watermark:
        font = _pick_font()
        txt = _escape_drawtext(watermark)
        filters.append(
            f"{cur}drawtext=fontfile='{font}':text='{txt}':fontsize={max(20, w // 42)}:"
            f"fontcolor=white@0.34:x={w - int(w * 0.055) - int(len(watermark) * w / 42 * 0.6)}"
            f":y={int(min(w, h) * 0.052)}[vmark]")
        cur = "[vmark]"

    filters.append(f"{cur}format=yuv420p[vout]")
    cmd = [FFMPEG, "-y", "-v", "error", *inputs,
           "-filter_complex", ";".join(filters), "-map", "[vout]",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
           "-pix_fmt", "yuv420p", "-r", str(fps), "-an",
           "-t", f"{duration:.3f}", "-movflags", "+faststart", str(out)]
    run(cmd, desc="final compose")
    return out


def _pick_font() -> str:
    for p in [str(ASSETS / "fonts" / "MiSans-Semibold.otf"),
              str(ASSETS / "fonts" / "LXGWWenKai-Regular.ttf"),
              "/System/Library/Fonts/Hiragino Sans GB.ttc",
              "/System/Library/Fonts/STHeiti Medium.ttc",
              "/System/Library/Fonts/Supplemental/Songti.ttc"]:
        if Path(p).exists():
            return p
    return "/System/Library/Fonts/Geneva.ttf"


# ---------------------------------------------------------------- 混流

def mux(video: Path, audio: Path, out: Path, *, crf: int = 19) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    run([FFMPEG, "-y", "-v", "error", "-i", str(video), "-i", str(audio),
         "-map", "0:v:0", "-map", "1:a:0",
         "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
         "-shortest", "-movflags", "+faststart", str(out)], desc="mux")
    return out


def write_srt(lines: list[Line], out: Path) -> Path:
    def ts(t: float) -> str:
        h, m = int(t // 3600), int(t % 3600 // 60)
        s, ms = int(t % 60), int((t - int(t)) * 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    chunks = []
    for i, ln in enumerate(lines, 1):
        chunks.append(f"{i}\n{ts(ln.start)} --> {ts(ln.end)}\n{ln.text}\n")
    out.write_text("\n".join(chunks), encoding="utf-8")
    return out
