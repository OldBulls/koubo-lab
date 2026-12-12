"""口播工坊 —— 文字质感层：撑住成片质感的那些「细碎小东西」。

背景
----
成片原本只有「背景 + 卡片 + 字幕」三层，中段大段只有字幕时画面很空。本模块补上
**文字层**：关键词气泡、角标、章节进度点、巨数字气氛层、手绘下划线、小标签条。
它是 ``koubo/cards.py`` 的轻量兄弟：同样吃「风格 + 数据 + 宽度」吐透明 PNG，
但不启 Chrome，纯 PIL 直接画（单张实测 10-40ms，比卡片快一个数量级）。

设计取向
--------
* **透明叠加层**：只交 PNG（RGBA），宽度严格等于入参 ``width``，高度按内容；
  四角必须 alpha=0，不留整块底板（验证见 ``--selftest``）。
* **配色只从 config 派生**：``accent`` / ``text`` / ``bg_from`` / ``bg_to`` 是唯一的
  颜色来源，不写死色值；深色由 bg_from 压深，浅色由 text 提亮。
* **可复现**：旋转角、手绘抖动都是 ``crc32(text)`` 派生的伪随机，同一文案每次出图一致。
* **预乘 alpha 超采样**：2x 画完先转预乘、再 LANCZOS 降采样、最后反预乘并把
  alpha<3 的像素 RGB 清零 —— 缩放/旋转不在透明区混进黑边，合成到视频上无彩色振铃。
* **对比度**：label/chip/corner 的文字对比度用 WCAG 公式现算，见 ``contrast_report()``。

用法
----
>>> from koubo.textlayer import render_layer, list_kinds, layer_schema
>>> render_layer("chip", {"text": "代码化剪辑"}, width=880,
...              style_key="knowledge", out_path="chip.png")

自检
----
``./.venv/bin/python -m koubo.textlayer --selftest``
（6 kind × 4 风格 × 4 宽度 = 96 张 → ``projects/_selftest/textlayer/``，另出联系表与成片叠加图）
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import shutil
import subprocess
import sys
import time
import zlib
from collections import deque
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from koubo import config

# ---------------------------------------------------------------- 常量

BASE_WIDTH = 880          # 设计基准宽度：下面所有 px 数字都是这个宽度下的像素
SS = 2                    # 超采样倍数（画 2x 再降采样，边缘干净）
MIN_FONT_PX = 22          # 任何文字在最终图里的最小字号
WIDTH_MIN, WIDTH_MAX = 240, 2400
ALPHA_T = 16              # "非透明像素"阈值（alpha > 16 即视为有内容）

KINDS = ("chip", "corner", "dots", "bignum", "stroke", "label")

SELFTEST_DIR = config.WORKSPACE / "_selftest" / "textlayer"
SELFTEST_STYLES = ("knowledge", "story", "sales", "news")
SELFTEST_WIDTHS = (880, 900, 1060, 1240)
SAMPLE_VIDEO = config.WORKSPACE / "261126-剪映字幕太慢-我把口播全流程写成代码-df13" / "out" / "final_douyin.mp4"

# 覆盖率合理区间（alpha>16 的像素占画布比例）
COVERAGE = {"chip": (0.05, 0.35), "dots": (0.02, 0.20), "stroke": (0.01, 0.15)}
MAX_BLOB = 0.60           # 最大连通不透明块不许超过画布 60%
MAX_MS = 120.0            # 单张渲染目标

_FONT_FILES = {
    "Regular": "MiSans-Regular.otf",
    "Medium": "MiSans-Medium.otf",
    "Semibold": "MiSans-Semibold.otf",
    "Heavy": "MiSans-Heavy.otf",
}
# 中文字面回退（MiSans 缺字时才用；只在缺字形时触发，不影响正常排版）
_FALLBACK_PATHS = (
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)

_WARNINGS: list[str] = []


def warnings() -> list[str]:
    """渲染过程中收集到的降级/告警（自检会打印）。"""
    return list(_WARNINGS)


# ---------------------------------------------------------------- 颜色工具

def _rgb(color: str) -> tuple[int, int, int]:
    c = str(color).strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    if len(c) != 6:
        return (255, 255, 255)
    try:
        return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    except ValueError:
        return (255, 255, 255)


def _hex(rgb: tuple[float, float, float]) -> str:
    return "#{:02X}{:02X}{:02X}".format(*(max(0, min(255, round(v))) for v in rgb))


def _mix(a: str, b: str, t: float) -> str:
    ra, rb = _rgb(a), _rgb(b)
    return _hex(tuple(ra[i] + (rb[i] - ra[i]) * t for i in range(3)))


def _rel_lum(color: str) -> float:
    def ch(v: float) -> float:
        v /= 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = _rgb(color)
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast(a: str, b: str) -> float:
    """WCAG 2.1 相对对比度（1:1 ~ 21:1）。"""
    la, lb = _rel_lum(a), _rel_lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_contrast(color: str, bg: str, target: float = 4.5) -> str:
    """把 color 往「远离 bg」的方向推，直到对比度达标（原料不足时给天花板那端）。"""
    if contrast(color, bg) >= target:
        return color
    dark_head = contrast("#000000", bg)
    light_head = contrast("#FFFFFF", bg)
    order = ("#000000", "#FFFFFF") if dark_head >= light_head else ("#FFFFFF", "#000000")
    for toward in order:
        for i in range(1, 41):
            cand = _mix(color, toward, i / 40.0)
            if contrast(cand, bg) >= target:
                return cand
    return "#000000" if dark_head >= light_head else "#FFFFFF"


def _deep_tone(color: str, target: float = 5.0) -> str:
    """把颜色压深到「白字 target:1」的临界，但**保色相保饱和**（HLS 降亮度）。
    直接往近黑里混会发灰发脏，压出来的深青/深粉/深橙才有质感。
    """
    try:
        import colorsys

        r, g, b = (v / 255.0 for v in _rgb(color))
        h, l, sat = colorsys.rgb_to_hls(r, g, b)
    except Exception:                          # pragma: no cover
        return color
    sat = min(1.0, sat * 1.10 + 0.04)
    best = color
    lo, hi = 0.0, l
    for _ in range(26):
        mid = (lo + hi) / 2.0
        cand = _hex(tuple(v * 255 for v in colorsys.hls_to_rgb(h, mid, sat)))
        if contrast("#FFFFFF", cand) >= target:
            best, lo = cand, mid
        else:
            hi = mid
    return best


def _readable_on(bg: str, target: float = 4.5) -> str:
    cands = ["#FFFFFF", "#0B0F16", "#14110D", "#F7F4EC"]
    ranked = sorted(cands, key=lambda c: -contrast(c, bg))
    for c in ranked:
        if contrast(c, bg) >= target:
            return c
    return ranked[0]


# ---------------------------------------------------------------- 字体

_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}
_MISS_CACHE: dict[tuple[str, str], bool] = {}
_NOTDEF: dict[str, tuple[tuple[int, int], bytes]] = {}


def _font_path(weight: str) -> str | None:
    name = _FONT_FILES.get(weight, _FONT_FILES["Regular"])
    p = config.FONTS / name
    if p.exists():
        return str(p)
    for alt in _FALLBACK_PATHS:
        if Path(alt).exists():
            return alt
    return None


def _fallback_path() -> str | None:
    for alt in _FALLBACK_PATHS:
        if Path(alt).exists():
            return alt
    return None


def _load(path: str, px: int) -> ImageFont.FreeTypeFont:
    key = (path, px)
    f = _FONT_CACHE.get(key)
    if f is None:
        try:
            f = ImageFont.truetype(path, px)
        except OSError:                      # pragma: no cover - 字体损坏的兜底
            f = ImageFont.load_default(px)
        _FONT_CACHE[key] = f
    return f


def _font(weight: str, px: int) -> ImageFont.FreeTypeFont:
    path = _font_path(weight)
    if path is None:                          # pragma: no cover - 仓库自带字体，正常不会有
        _WARNINGS.append("缺少 MiSans 字体，退回 PIL 默认字体（中文会缺字）")
        return ImageFont.load_default(px)
    return _load(path, px)


def _notdef_sig(path: str) -> tuple[tuple[int, int], bytes]:
    """某个字体的「缺字豆腐块」位图签名（32px 下取样，与字号无关）。"""
    sig = _NOTDEF.get(path)
    if sig is None:
        f = _load(path, 32)
        try:
            m = f.getmask("\uffff")
            sig = (m.size, bytes(m) if m.size[0] and m.size[1] else b"")
        except Exception:                      # pragma: no cover
            sig = ((0, 0), b"")
        _NOTDEF[path] = sig
    return sig


def _missing(path: str, ch: str) -> bool:
    """ch 在 path 这个字体里是不是缺字（渲染出来 = 豆腐块）。"""
    if ch.isspace():
        return False
    key = (path, ch)
    hit = _MISS_CACHE.get(key)
    if hit is None:
        f = _load(path, 32)
        try:
            m = f.getmask(ch)
            sig = (m.size, bytes(m) if m.size[0] and m.size[1] else b"")
        except Exception:                      # pragma: no cover
            sig = ((0, 0), b"")
        hit = sig == _notdef_sig(path)
        _MISS_CACHE[key] = hit
    return hit


class _FontSet:
    """一个字号 + 字重，带逐字符中文回退；量出来的尺寸都是「最终像素」。"""

    __slots__ = ("weight", "size", "ss", "primary", "fallback")

    def __init__(self, weight: str, size_px: float, ss: int = SS):
        self.weight = weight
        self.size = max(MIN_FONT_PX, int(round(size_px)))
        self.ss = ss
        px = max(4, int(round(self.size * ss)))
        self.primary = _font(weight, px)
        fb = _fallback_path()
        self.fallback = _load(fb, px) if fb else self.primary

    # -- 度量
    def pick(self, ch: str) -> ImageFont.FreeTypeFont:
        if self.fallback is self.primary:
            return self.primary
        return self.fallback if _missing(self.primary.path, ch) else self.primary

    def advance(self, ch: str) -> float:
        return self.pick(ch).getlength(ch) / self.ss

    def getlength(self, text: str, tracking: float = 0.0) -> float:
        if not text:
            return 0.0
        return sum(self.advance(c) for c in text) + tracking * max(0, len(text) - 1)

    def getbbox(self, text: str, anchor: str = "ls") -> tuple[float, float, float, float]:
        b = self.primary.getbbox(text or " ", anchor=anchor)
        return tuple(v / self.ss for v in b)  # type: ignore[return-value]

    def line_height(self) -> float:
        a, d = self.primary.getmetrics()
        return (a + d) / self.ss


def _draw_text(scene: "_Scene", x: float, baseline: float, text: str, fs: _FontSet,
               fill: Any, *, tracking: float = 0.0, stroke: float = 0.0,
               stroke_fill: Any = None, draw: ImageDraw.ImageDraw | None = None) -> float:
    """逐字画（支持回退字体 + 字距），坐标为最终像素；返回实际宽度。"""
    if not text:
        return 0.0
    d = draw if draw is not None else scene.d
    ss = fs.ss
    cx = x * ss
    by = baseline * ss
    sw = int(round(stroke * ss)) if stroke > 0 else 0
    for ch in text:
        f = fs.pick(ch)
        d.text((cx, by), ch, font=f, fill=fill, anchor="ls",
               stroke_width=sw, stroke_fill=stroke_fill if sw else None)
        cx += f.getlength(ch) + tracking * ss
    return (cx - x * ss) / ss - tracking


# ---------------------------------------------------------------- 预乘 alpha 收尾

def _premult_planes(img: Image.Image) -> tuple[list[Image.Image], Image.Image]:
    a = np.asarray(img, np.float32) / 255.0
    alpha = a[..., 3]
    planes = [Image.fromarray(a[..., i] * alpha, "F") for i in range(3)]
    return planes, Image.fromarray(alpha, "F")


def _planes_to_rgba(planes: list[Image.Image], alpha_img: Image.Image, size: tuple[int, int],
                    resample: int | str | None = None) -> Image.Image:
    """反预乘出图；alpha<3 的像素 RGB 清零，杜绝合成时的彩色振铃/黑边。

    ``resample="box"`` 在正好 2x 降采样时走 ``Image.reduce``（2x2 平均，等价于
    超采样的理想低通，比 LANCZOS 快 8 倍且没有振铃）。
    """
    if resample == "box" and size[0] * 2 == planes[0].size[0] and size[1] * 2 == planes[0].size[1]:
        planes = [p.reduce(2) for p in planes]
        alpha_img = alpha_img.reduce(2)
        resample = None
    elif resample == "box":
        resample = Image.LANCZOS
    if resample is not None:
        planes = [p.resize(size, resample) for p in planes]
        alpha_img = alpha_img.resize(size, resample)
    A = np.asarray(alpha_img, np.float32).clip(0.0, 1.0)
    out = np.zeros((size[1], size[0], 4), np.uint8)
    safe = A > (1.0 / 255.0)
    for i in range(3):
        v = np.nan_to_num(np.asarray(planes[i], np.float32), nan=0.0, posinf=1.0, neginf=0.0)
        val = np.zeros_like(v)
        np.divide(v, A, out=val, where=safe)
        out[..., i] = (np.clip(val, 0.0, 1.0) * 255.0).round().astype(np.uint8)
    out[..., 3] = (A * 255.0).round().astype(np.uint8)
    out[out[..., 3] < 3, :3] = 0
    return Image.fromarray(out, "RGBA")


# ---------------------------------------------------------------- 画布

class _Scene:
    """超采样画布：所有几何用最终像素给，内部乘 SS 画。"""

    def __init__(self, w: float, h: float, ss: int = SS):
        self.w = max(1, int(round(w)))
        self.h = max(1, int(round(h)))
        self.ss = ss
        self.size = (self.w * ss, self.h * ss)
        self.img = Image.new("RGBA", self.size, (0, 0, 0, 0))
        self.d = ImageDraw.Draw(self.img, "RGBA")

    def reset_draw(self) -> None:
        self.d = ImageDraw.Draw(self.img, "RGBA")

    def mask(self) -> Image.Image:
        return Image.new("L", self.size, 0)

    def paint(self, mask: Image.Image, color: str, alpha: float = 1.0, *,
              blur: float = 0.0, dx: float = 0.0, dy: float = 0.0,
              resample: int = Image.BICUBIC) -> None:
        """用 alpha 蒙版涂一个纯色层（阴影/发光/底色都走这里，不会染色到透明区）。"""
        m = mask
        if blur > 0:
            m = m.filter(ImageFilter.GaussianBlur(blur * self.ss))
        if dx or dy:
            shifted = Image.new("L", self.size, 0)
            shifted.paste(m, (int(round(dx * self.ss)), int(round(dy * self.ss))))
            m = shifted
        a = np.clip(np.asarray(m, np.float32) * max(0.0, min(1.0, alpha)), 0, 255)
        layer = Image.new("RGBA", self.size, _rgb(color) + (0,))
        layer.putalpha(Image.fromarray(a.round().astype(np.uint8), "L"))
        self.img = Image.alpha_composite(self.img, layer)
        self.reset_draw()

    def text_mask(self, x: float, baseline: float, text: str, fs: _FontSet, *,
                  tracking: float = 0.0, stroke: float = 0.0,
                  fill: int = 255) -> Image.Image:
        """文字蒙版；``fill=0, stroke>0`` 就是只描边不填充（巨数字的描边字）。"""
        m = self.mask()
        d = ImageDraw.Draw(m)
        _draw_text(self, x, baseline, text, fs, fill, tracking=tracking,
                   stroke=stroke, stroke_fill=255, draw=d)
        return m

    def rotate(self, deg: float) -> None:
        if abs(deg) < 0.01:
            return
        planes, A = _premult_planes(self.img)
        planes = [p.rotate(deg, resample=Image.BICUBIC, expand=False) for p in planes]
        A = A.rotate(deg, resample=Image.BICUBIC, expand=False)
        self.img = _planes_to_rgba(planes, A, self.size)
        self.reset_draw()

    def content_bbox(self, pad: int = 4) -> tuple[int, int, int, int]:
        """当前内容的非透明包围盒（超采样坐标，已留 pad）。"""
        a = np.asarray(self.img)[..., 3]
        ys, xs = np.where(a > 2)
        if len(xs) == 0:
            return (0, 0, self.size[0], self.size[1])
        x0, x1 = max(0, int(xs.min()) - pad), min(self.size[0], int(xs.max()) + pad + 1)
        y0, y1 = max(0, int(ys.min()) - pad), min(self.size[1], int(ys.max()) + pad + 1)
        return (x0, y0, x1, y1)

    def finish(self) -> Image.Image:
        planes, A = _premult_planes(self.img)
        return _planes_to_rgba(planes, A, (self.w, self.h), "box")

    def rotate_crop(self, deg: float, pad: int = 6) -> Image.Image:
        """裁到内容再旋转（省掉大片空白画布的旋转开销），返回 1x 的 RGBA。"""
        if abs(deg) < 0.01:
            return self.finish()
        box = self.content_bbox(pad * self.ss)
        planes, A = _premult_planes(self.img.crop(box))
        planes = [p.rotate(deg, resample=Image.BICUBIC, expand=True) for p in planes]
        A = A.rotate(deg, resample=Image.BICUBIC, expand=True)
        sw = max(self.ss, A.size[0] - A.size[0] % self.ss)   # 裁到 2 的整数倍才能 box 降采样
        sh = max(self.ss, A.size[1] - A.size[1] % self.ss)
        box2 = (0, 0, sw, sh)
        planes = [p.crop(box2) for p in planes]
        A = A.crop(box2)
        return _planes_to_rgba(planes, A, (sw // self.ss, sh // self.ss), "box")


class _Ctx:
    """一次渲染的上下文：宽度缩放进、风格配色出。"""

    def __init__(self, width: int, style_key: str | None):
        key = (style_key or "knowledge").strip()
        if "@" in key:                       # 兼容 cards 的 "knowledge@neon" 写法
            key = key.split("@", 1)[0] or "knowledge"
        self.style = config.resolve_style(key)
        self.style_key = self.style.key
        self.width = int(width)
        self.u = self.width / BASE_WIDTH     # 线性缩放比
        self.accent = self.style.accent
        # 透明层会盖在视频上：用风格背景的中间值当"假想底"，所有对比度都按它算
        self.assume = _mix(self.style.bg_from, self.style.bg_to, 0.55)
        self.ink = self._ink()
        self.light = self._light()
        self.text = _ensure_contrast(self.style.text, self.assume, 4.5)
        self._fonts: dict[tuple[str, int, int], _FontSet] = {}

    def _ink(self) -> str:
        cands = [self.style.text, self.style.bg_from, "#0B0F16", "#14110D"]
        return min(cands, key=_rel_lum)

    def _light(self) -> str:
        cands = [self.style.text, "#FFFFFF", "#F7F4EC"]
        return max(cands, key=_rel_lum)

    def px(self, v: float) -> float:
        return v * self.u

    def font(self, weight: str, size_px: float, ss: int = SS) -> _FontSet:
        key = (weight, max(MIN_FONT_PX, int(round(size_px))), ss)
        fs = self._fonts.get(key)  # type: ignore[assignment]
        if fs is None:
            fs = _FontSet(weight, size_px, ss)
            self._fonts[key] = fs
        return fs

    def visible(self, color: str, target: float = 3.0) -> str:
        """让强调色在假想底上看得见（细线/圆点这类装饰的可见度）。"""
        return _ensure_contrast(color, self.assume, target)


# ---------------------------------------------------------------- 文本点缀色策略

def _solid_palette(fill: str, ctx: _Ctx) -> dict[str, Any]:
    """强调色实底上的字色方案。

    白字与「强调色实底」在亮色（青/粉/橙/黄）上天生打架：白字只有 1.7-3:1。
    做法是 **把底压深到白字 5:1，再用原色描一条细边** —— 底色仍是风格强调色
    派生（压深），白字成立，边缘那圈高亮把颜色的"劲儿"找回来。
    """
    white = "#FFFFFF"
    r_white = contrast(white, fill)
    if r_white >= 4.5:                        # 深色强调（如极简风 #0F172A）：原色直接用
        return {"fill": fill, "text": white, "edge": None, "edge_px": 0.0,
                "marker": _mix(white, fill, 0.45), "r_text": r_white, "r_edge": None}
    deep = _deep_tone(fill, 5.0)
    if contrast(white, deep) < 4.9:           # pragma: no cover - 极端底色兜底
        deep = _mix(fill, ctx.ink, 0.85)
    edge = fill
    if contrast(edge, deep) < 2.4:            # 亮粉/亮黄压在深底上不够亮，就提一档
        edge = _mix(fill, "#FFFFFF", 0.45)
    return {"fill": deep, "text": white, "edge": edge,
            "edge_px": max(1.4, ctx.px(2.0)), "marker": edge,
            "r_text": contrast(white, deep), "r_edge": contrast(edge, deep)}


def _chip_palette(ctx: _Ctx, mode: str) -> dict[str, Any]:
    if mode == "outline":
        tint = _mix(ctx.assume, ctx.accent, 0.14)
        return {"fill": tint, "text": _readable_on(tint, 5.0),
                "edge": ctx.visible(ctx.accent, 3.2), "edge_px": max(1.6, ctx.px(2.6)),
                "marker": ctx.visible(ctx.accent, 3.2),
                "r_text": contrast(_readable_on(tint, 5.0), tint),
                "r_edge": contrast(ctx.visible(ctx.accent, 3.2), tint)}
    return _solid_palette(ctx.accent, ctx)


def _label_palette(ctx: _Ctx, tone: str) -> dict[str, Any]:
    if tone == "dark":
        fill = _mix(ctx.style.bg_from, "#000000", 0.55)
        text = _readable_on(fill, 5.0)
        return {"fill": fill, "text": text, "edge": None, "edge_px": 0.0,
                "marker": None, "tick": ctx.visible(ctx.accent, 3.2),
                "r_text": contrast(text, fill), "r_edge": None}
    if tone == "light":
        fill = _mix("#FFFFFF", ctx.style.bg_to, 0.35)
        text = _ensure_contrast(ctx.ink, fill, 5.0)
        return {"fill": fill, "text": text, "edge": _mix(text, fill, 0.72),
                "edge_px": max(1.0, ctx.px(1.2)), "marker": None, "tick": None,
                "r_text": contrast(text, fill), "r_edge": contrast(_mix(text, fill, 0.72), fill)}
    pal = _solid_palette(ctx.accent, ctx)
    pal.update({"tick": None})
    return pal


def _corner_colors(ctx: _Ctx) -> dict[str, Any]:
    main = _ensure_contrast(ctx.style.text, ctx.assume, 5.0)
    sub = _ensure_contrast(ctx.accent, ctx.assume, 4.5)
    return {"main": main, "sub": sub,
            "r_main": contrast(main, ctx.assume), "r_sub": contrast(sub, ctx.assume)}


# ---------------------------------------------------------------- 各 kind 的绘制

def _num(value: Any, default: float, lo: float | None = None,
         hi: float | None = None) -> float:
    """任何非数字（None / "" / 字符串 / 列表）都落回默认值，角度还会夹到区间里。"""
    try:
        v = float(value)                      # type: ignore[arg-type]
    except (TypeError, ValueError):
        v = float(default)
    if v != v:                                # NaN
        v = float(default)
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _clip_text(text: Any, limit: int) -> str:
    s = str(text or "").replace("\n", " ").strip()
    return s[:limit]


def _paint_gradient(scene: "_Scene", mask: Image.Image, top: str, bottom: str,
                    y0: float, y1: float, *, alpha_top: float = 1.0,
                    alpha_bottom: float = 1.0) -> None:
    """用蒙版涂一道竖渐变（贴纸的立体感就靠这个，且不会在透明区留脏色）。"""
    H, W = scene.size[1], scene.size[0]
    yy = np.arange(H, dtype=np.float32)
    span = max(1.0, (y1 - y0) * scene.ss)
    t = np.clip((yy - y0 * scene.ss) / span, 0.0, 1.0)
    rows_rgb = np.empty((H, 3), np.float32)
    for i in range(3):
        rows_rgb[:, i] = _rgb(top)[i] + (_rgb(bottom)[i] - _rgb(top)[i]) * t
    row_a = alpha_top + (alpha_bottom - alpha_top) * t
    mm = np.asarray(mask, np.float32) / 255.0
    alpha = (mm * row_a[:, None] * 255.0).clip(0, 255).astype(np.uint8)
    rgb = np.empty((H, W, 3), np.uint8)
    rgb[:] = rows_rgb[:, None, :].round().clip(0, 255).astype(np.uint8)
    layer = Image.fromarray(rgb, "RGB").convert("RGBA")
    layer.putalpha(Image.fromarray(alpha, "L"))
    scene.img = Image.alpha_composite(scene.img, layer)
    scene.reset_draw()


def _rot_extent(points: list[tuple[float, float]], cx: float, cy: float,
                deg: float) -> tuple[float, float]:
    """一组点绕 (cx,cy) 旋转后的包围盒宽高。"""
    a = math.radians(deg)
    ca, sa = math.cos(a), math.sin(a)
    xs, ys = [], []
    for x, y in points:
        dx, dy = x - cx, y - cy
        xs.append(cx + dx * ca - dy * sa)
        ys.append(cy + dx * sa + dy * ca)
    return max(xs) - min(xs), max(ys) - min(ys)


def _chip(ctx: _Ctx, data: dict) -> Image.Image:
    """关键词气泡：贴纸感的斜切胶囊 —— 主色压深后的竖渐变底、白字、亮边、
    右侧一小段引线带端点，整体轻旋（-4°~+4°），把这一句的关键词「贴」在画面上。
    """
    text = _clip_text(data.get("text"), 8) or "关键词"
    mode = str(data.get("style") or "solid").lower()
    if mode not in ("solid", "outline"):
        mode = "solid"
    pal = _chip_palette(ctx, mode)
    size = ctx.px(48)
    tail_len = size * 1.05                       # 右侧引线
    tail_thick = max(2.4, size * 0.085)
    track_ratio = 0.02
    for _ in range(6):
        fs = ctx.font("Semibold", size)
        track = size * track_ratio
        mark = size * 0.17                       # 前置菱形
        mark_gap = size * 0.36
        pad_x = size * 0.64
        tw = fs.getlength(text, track)
        chip_w = tw + pad_x * 2 + mark + mark_gap
        if chip_w + tail_len <= ctx.width * 0.94 or size <= MIN_FONT_PX:
            break
        size = max(MIN_FONT_PX, size * (ctx.width * 0.94 - tail_len) / max(1.0, chip_w))
    chip_h = size * 2.35                         # 字高 ≈ 高度的 0.42，贴纸是厚的
    radius = chip_h / 2
    angle = data.get("rotate")
    if angle is None or angle == "":
        rng = random.Random(zlib.crc32(text.encode("utf-8")))
        angle = round(rng.uniform(-3.2, 3.2), 2)
    angle = _num(angle, 0.0, -8.0, 8.0)

    # 先按"胶囊中心 = 画布中心"算几何，引线向右伸，再按旋转后的包围盒定画布高
    cx = ctx.width / 2.0
    box = (cx - chip_w / 2, 0.0, cx + chip_w / 2, chip_h)
    tail_y = box[1] + chip_h * 0.44
    tail_end = (box[2] + tail_len, tail_y - chip_h * 0.16)
    tail_r = tail_thick * 1.35
    pts = [(box[0], box[1]), (box[2], box[1]), (box[0], box[3]), (box[2], box[3]),
           (tail_end[0], tail_end[1] - tail_r), (tail_end[0], tail_end[1] + tail_r)]
    ext_w, ext_h = _rot_extent(pts, cx, chip_h / 2.0, angle)
    if ext_w > ctx.width * 0.99:                 # 极窄画布兜底
        ext_h *= (ctx.width * 0.99) / ext_w
        ext_w = ctx.width * 0.99
    canvas_h = math.ceil(ext_h + ctx.px(12))
    scene = _Scene(ctx.width, canvas_h)
    cy = canvas_h / 2.0
    box = (box[0], cy - chip_h / 2, box[2], cy + chip_h / 2)
    tail_y = cy - chip_h / 2 + chip_h * 0.44
    tail_end = (box[2] + tail_len, tail_y - chip_h * 0.16)

    # 1) 投影
    sh = scene.mask()
    sd = ImageDraw.Draw(sh)
    sd.rounded_rectangle([v * SS for v in box], radius=radius * SS, fill=255)
    sd.line([((box[2] - 2) * SS, tail_y * SS), (tail_end[0] * SS, tail_end[1] * SS)],
            fill=255, width=int(round(tail_thick * SS)))
    sd.ellipse([(tail_end[0] - tail_r) * SS, (tail_end[1] - tail_r) * SS,
                (tail_end[0] + tail_r) * SS, (tail_end[1] + tail_r) * SS], fill=255)
    scene.paint(sh, ctx.ink, 0.40, blur=chip_h * 0.14, dy=chip_h * 0.05)

    # 2) 引线（先画，压在胶囊下面一点）+ 端点
    tail_mask = scene.mask()
    td = ImageDraw.Draw(tail_mask)
    td.line([((box[2] - chip_h * 0.2) * SS, tail_y * SS),
             (tail_end[0] * SS, tail_end[1] * SS)],
            fill=255, width=int(round(tail_thick * SS)))
    td.ellipse([(tail_end[0] - tail_r) * SS, (tail_end[1] - tail_r) * SS,
                (tail_end[0] + tail_r) * SS, (tail_end[1] + tail_r) * SS], fill=255)
    scene.paint(tail_mask, pal.get("edge") or pal["text"], 0.92)

    # 3) 底色：主色 → 主色×0.82 的竖向渐变（压深版，白字仍过 5:1）
    face = scene.mask()
    fd = ImageDraw.Draw(face)
    if mode == "outline":
        fd.rounded_rectangle([v * SS for v in box], radius=radius * SS, fill=52)
        scene.paint(face, pal["fill"], 1.0)
        ring = scene.mask()
        ImageDraw.Draw(ring).rounded_rectangle(
            [v * SS for v in box], radius=radius * SS, outline=255,
            width=max(2, int(round(pal["edge_px"] * SS))))
        scene.paint(ring, pal["edge"], 1.0)
    else:
        fd.rounded_rectangle([v * SS for v in box], radius=radius * SS, fill=255)
        _paint_gradient(scene, face, pal["fill"], _mix(pal["fill"], ctx.ink, 0.18),
                        box[1], box[3])
        ew = pal["edge_px"]
        ring = scene.mask()
        inner = (box[0] + ew / 2, box[1] + ew / 2, box[2] - ew / 2, box[3] - ew / 2)
        ImageDraw.Draw(ring).rounded_rectangle(
            [v * SS for v in inner], radius=(radius - ew / 2) * SS, outline=255,
            width=max(1, int(round(ew * SS))))
        scene.paint(ring, pal["edge"], 0.92)
        # 顶部一线高光
        gloss = scene.mask()
        ImageDraw.Draw(gloss).rounded_rectangle(
            [v * SS for v in (box[0] + ew, box[1] + ew, box[2] - ew, box[1] + chip_h * 0.42)],
            radius=(radius - ew) * SS, fill=255)
        scene.paint(gloss, "#FFFFFF", 0.10, blur=chip_h * 0.06)

    # 4) 菱形标记 + 文字
    inner_w = chip_w - size * 0.64 * 2
    x = cx - inner_w / 2
    mark = size * 0.17
    mark_gap = size * 0.36
    dm = scene.mask()
    ImageDraw.Draw(dm).polygon([(v * SS, w * SS) for v, w in [
        (x + mark, cy), (x + mark * 2, cy - mark), (x + mark * 3, cy),
        (x + mark * 2, cy + mark)]], fill=255)
    scene.paint(dm, pal.get("marker") or pal["text"], 0.85)
    tx = x + mark * 2 + mark_gap
    bbox = fs.getbbox(text)
    baseline = cy - (bbox[1] + bbox[3]) / 2.0
    _draw_text(scene, tx, baseline, text, fs, pal["text"], tracking=track)
    rot = scene.rotate_crop(angle)
    out = Image.new("RGBA", (ctx.width, rot.height), (0, 0, 0, 0))
    out.alpha_composite(rot, ((ctx.width - rot.width) // 2, 0))
    return out


def _corner(ctx: _Ctx, data: dict) -> Image.Image:
    """角标：栏目名 / 期号 / 账号名，一根强调色短竖线起手，贴左上或右上，
    离画布边 5.5%（等于给安全边距），sub 小一号、字距 +0.08em。
    """
    text = _clip_text(data.get("text"), 26) or "口播工坊"
    sub_raw = _clip_text(data.get("sub"), 40)
    sub = sub_raw if 0 < len(sub_raw) <= 10 else ""   # 超 10 字宁可不显示，也不截成半句
    side = "right" if str(data.get("side") or "left").lower() == "right" else "left"
    mark = str(data.get("mark") or "bar").lower()
    col = _corner_colors(ctx)
    fs = ctx.font("Medium", ctx.px(46))
    track = ctx.px(46) * 0.05
    sub_fs = ctx.font("Regular", ctx.px(32)) if sub else None
    sub_track = ctx.px(32) * 0.08
    bar_w = max(3.0, ctx.px(3.8))
    bar_h = ctx.px(46) * 1.02
    dot_r = ctx.px(7)
    gap = ctx.px(17)
    sep_gap = ctx.px(15)
    tw = fs.getlength(text, track)
    sub_w = sub_fs.getlength(sub, sub_track) if sub_fs else 0.0
    tb = fs.getbbox(text)
    text_h = tb[3] - tb[1]
    sub_h = (sub_fs.getbbox(sub)[3] - sub_fs.getbbox(sub)[1]) if sub_fs else 0.0
    content_h = max(text_h, bar_h, sub_h, ctx.px(24))
    # 图层自带安全区：贴 (0,0) 时内容正好落在距顶边 7.5%、距左边 5.5% 的位置，
    # 避免和成片自带的装饰内框/角标叠在一起
    inset_ratio = _num(data.get("inset"), 0.075, 0.0, 0.35)
    top_inset = ctx.width * inset_ratio
    scene = _Scene(ctx.width, math.ceil(top_inset + content_h + ctx.px(6)))
    cy = top_inset + content_h / 2.0
    seq: list[tuple[str, float, Any]] = [(("dot", dot_r * 2, None) if mark == "dot"
                                          else ("bar", bar_w, None)),
                                         ("gap", gap, None), ("main", tw, fs)]
    if sub:
        seq += [("gap", sep_gap, None), ("sep", max(1.2, ctx.px(1.6)), None),
                ("gap", sep_gap, None), ("sub", sub_w, sub_fs)]
    total = sum(v for _, v, _ in seq)
    margin = ctx.width * 0.055
    x = margin if side == "left" else ctx.width - margin - total
    parts: list[tuple[str, Image.Image, float]] = []
    for kind, wdt, payload in seq:
        if kind == "bar":
            m = scene.mask()
            ImageDraw.Draw(m).rounded_rectangle(
                [x * SS, (cy - bar_h / 2) * SS, (x + wdt) * SS, (cy + bar_h / 2) * SS],
                radius=(wdt / 2) * SS, fill=255)
            parts.append((kind, m, 1.0))
        elif kind == "dot":
            r = wdt / 2
            m = scene.mask()
            ImageDraw.Draw(m).ellipse([x * SS, (cy - r) * SS, (x + wdt) * SS, (cy + r) * SS],
                                      fill=255)
            parts.append((kind, m, 1.0))
        elif kind == "sep":
            m = scene.mask()
            ImageDraw.Draw(m).rounded_rectangle(
                [x * SS, (cy - ctx.px(11)) * SS, (x + wdt) * SS, (cy + ctx.px(11)) * SS],
                radius=(wdt / 2) * SS, fill=255)
            parts.append((kind, m, 0.38))
        elif kind == "main":
            b = payload.getbbox(text)
            base = cy - (b[1] + b[3]) / 2.0
            parts.append((kind, scene.text_mask(x, base, text, payload, tracking=track), 1.0))
        elif kind == "sub":
            b = payload.getbbox(sub)
            base = cy - (b[1] + b[3]) / 2.0
            parts.append((kind, scene.text_mask(x, base, sub, payload, tracking=sub_track), 1.0))
        x += wdt
    # 统一投影（压在真人/亮帧上也读得清）
    shadow = scene.mask()
    for _, m, a in parts:
        shadow.paste(m, (0, 0), m if a >= 1 else m.point(lambda v, a=a: int(v * a)))
    scene.paint(shadow, ctx.ink, 0.55, blur=ctx.px(5), dy=ctx.px(1.6))
    for kind, m, a in parts:
        color = (ctx.accent if kind in ("bar", "dot") else
                 col["main"] if kind == "main" else
                 col["sub"] if kind == "sub" else col["main"])
        scene.paint(m, color, 0.38 if kind == "sep" else a)
    return scene.finish()


def _dots(ctx: _Ctx, data: dict) -> Image.Image:
    """章节进度点：点要够大（直径 ≥ 内容宽的 1/16）、间距 = 2×直径，
    当前章实心强调色 + 外发光，走过的半亮，没到的空心 1.5px 描边 55%。
    """
    total = int(data.get("total") or 6)
    total = max(1, min(12, total))
    current = int(data.get("current") or 1)
    current = max(1, min(total, current))
    label = _clip_text(data.get("label"), 8)
    d_base = ctx.px(18)
    d_cur = d_base * 1.55
    gap = d_base * 2.0                           # 间距 = 直径 × 2
    ring_w = max(1.5, ctx.px(1.9))
    widths = [d_cur if i + 1 == current else d_base for i in range(total)]
    dot_w = sum(widths) + gap * (total - 1)
    lab_fs = ctx.font("Semibold", ctx.px(24)) if label else None
    lab_track = ctx.px(24) * 0.06
    lab_w = lab_fs.getlength(label, lab_track) if lab_fs else 0.0
    gap_lab = d_base * 1.6 if label else 0.0
    content_w = dot_w + gap_lab + lab_w
    h = math.ceil(max(ctx.px(46), d_cur * 1.9))
    scene = _Scene(ctx.width, h)
    cy = h / 2.0
    x0 = (ctx.width - content_w) / 2.0
    centers: list[float] = []
    x = x0
    for wdt in widths:
        centers.append(x + wdt / 2)
        x += wdt + gap
    # 轨道
    track_h = max(1.5, ctx.px(2))
    tm = scene.mask()
    ImageDraw.Draw(tm).rounded_rectangle(
        [centers[0] * SS, (cy - track_h / 2) * SS, centers[-1] * SS, (cy + track_h / 2) * SS],
        radius=(track_h / 2) * SS, fill=255)
    scene.paint(tm, ctx.accent, 0.18)
    # 当前点的光晕
    glow_r = d_cur * 0.5 + ctx.px(9)
    glow = scene.mask()
    ImageDraw.Draw(glow).ellipse(
        [(centers[current - 1] - glow_r) * SS, (cy - glow_r) * SS,
         (centers[current - 1] + glow_r) * SS, (cy + glow_r) * SS], fill=255)
    scene.paint(glow, ctx.accent, 0.34, blur=d_cur * 0.42)
    # 投影
    sh = scene.mask()
    for i, wdt in enumerate(widths):
        r = wdt / 2
        ImageDraw.Draw(sh).ellipse(
            [(centers[i] - r) * SS, (cy - r + ctx.px(1.4)) * SS,
             (centers[i] + r) * SS, (cy + r + ctx.px(1.4)) * SS], fill=255)
    scene.paint(sh, ctx.ink, 0.34, blur=ctx.px(4), dy=ctx.px(1.6))
    for i, wdt in enumerate(widths):
        idx = i + 1
        r = wdt / 2
        m = scene.mask()
        d = ImageDraw.Draw(m)
        if idx <= current - 1:
            d.ellipse([(centers[i] - r) * SS, (cy - r) * SS,
                       (centers[i] + r) * SS, (cy + r) * SS], fill=255)
            scene.paint(m, ctx.accent, 0.55)
        elif idx == current:
            d.ellipse([(centers[i] - r) * SS, (cy - r) * SS,
                       (centers[i] + r) * SS, (cy + r) * SS], fill=255)
            scene.paint(m, ctx.accent, 1.0)
            hi = scene.mask()
            hr = r * 0.52
            ImageDraw.Draw(hi).ellipse(
                [(centers[i] - hr) * SS, (cy - r * 0.60) * SS,
                 (centers[i] + hr) * SS, (cy - r * 0.60 + hr * 1.3) * SS], fill=255)
            scene.paint(hi, "#FFFFFF", 0.28, blur=ctx.px(1.2))
        else:
            d.ellipse([(centers[i] - r) * SS, (cy - r) * SS,
                       (centers[i] + r) * SS, (cy + r) * SS],
                      outline=255, width=int(round(ring_w * SS)))
            scene.paint(m, ctx.accent, 0.55)
    if lab_fs:
        lab_x = centers[-1] + d_base / 2 + gap_lab
        b = lab_fs.getbbox(label)
        base = cy - (b[1] + b[3]) / 2.0
        scene.paint(scene.text_mask(lab_x, base + ctx.px(1.2), label, lab_fs, tracking=lab_track),
                    ctx.ink, 0.35, blur=ctx.px(3))
        scene.paint(scene.text_mask(lab_x, base, label, lab_fs, tracking=lab_track),
                    _ensure_contrast(ctx.accent, ctx.assume, 4.5), 0.95)
    return scene.finish()


def _bignum(ctx: _Ctx, data: dict) -> Image.Image:
    """巨数字气氛层：**描边字、不填充**，透明度 18-24%，字形填满画布高的一半左右，
    默认压在一侧（left/right），避免和居中的卡片/字幕打架。"""
    text = _clip_text(data.get("text"), 6) or "01"
    align = str(data.get("align") or "right").lower()
    if align not in ("left", "right", "center"):
        align = "right"
    try:
        opacity = float(data.get("opacity", 0.20))
    except (TypeError, ValueError):
        opacity = 0.20
    opacity = max(0.05, min(0.35, opacity))
    mode = str(data.get("mode") or "outline").lower()
    if mode not in ("solid", "outline"):
        mode = "outline"
    # 字形高 ≈ 画布高的 52%：先按宽度目标算字号，再按高度上限收一刀
    # 字形本身 500-1100px，FreeType 给的抗锯齿覆盖已经足够，不再 2x 超采样（省 4 倍内存）
    ss = 1
    probe = ctx.font("Heavy", 120, ss)
    per_w = probe.getlength(text) / 120.0 or 1.0       # 每 1px 字号对应的字宽
    per_h = (probe.getbbox(text)[3] - probe.getbbox(text)[1]) / 120.0 or 0.72
    size = min(ctx.width * 0.78 / per_w, ctx.width * 1.02 / per_h)
    fs = ctx.font("Heavy", size, ss)
    bb = fs.getbbox(text)
    glyph_w, glyph_h = bb[2] - bb[0], bb[3] - bb[1]
    while glyph_w > ctx.width * 0.98 and fs.size > MIN_FONT_PX:
        fs = ctx.font("Heavy", fs.size * 0.94, ss)
        bb = fs.getbbox(text)
        glyph_w, glyph_h = bb[2] - bb[0], bb[3] - bb[1]
    canvas_h = max(math.ceil(glyph_h / 0.52), math.ceil(ctx.px(80)))
    scene = _Scene(ctx.width, canvas_h, ss=ss)
    pad = max(2.0, fs.size * 0.015 * 2 + ctx.px(2))   # 描边自身占的宽度，别被画布切掉
    if align == "left":
        x = pad
    elif align == "right":
        x = ctx.width - glyph_w - pad
    else:
        x = (ctx.width - glyph_w) / 2.0
    baseline = (canvas_h - glyph_h) / 2.0 - bb[1]
    stroke = max(1.8, fs.size * 0.015)
    if mode == "outline":
        mask = scene.text_mask(x, baseline, text, fs, stroke=stroke, fill=0)
        scene.paint(mask, ctx.visible(ctx.accent, 2.8), opacity)
        pad_out = stroke * 1.5                       # 描边占位，右侧别被切
        mask_ = None
    else:
        mask = scene.text_mask(x, baseline, text, fs)
        _paint_gradient(scene, mask, ctx.accent, _mix(ctx.accent, ctx.assume, 0.55),
                        0.0, canvas_h, alpha_top=opacity, alpha_bottom=opacity * 0.45)
    return scene.finish()


def _stroke(ctx: _Ctx, data: dict) -> Image.Image:
    """手绘感下划线：极坐标噪声画出来的笔触，两头收锋、有干笔刷的补笔。"""
    try:
        ratio = float(data.get("width_ratio", 0.60))
    except (TypeError, ValueError):
        ratio = 0.60
    ratio = max(0.25, min(0.95, ratio))
    tilt = data.get("tilt")
    seed_src = str(data.get("seed") or data.get("width_ratio") or "stroke")
    if tilt is None:
        rng = random.Random(zlib.crc32(seed_src.encode("utf-8")))
        tilt = round(rng.uniform(-2.2, 2.2), 2)
    tilt = max(-8.0, min(8.0, float(tilt)))
    h = ctx.px(56)
    span = ctx.width * ratio
    thick = h * 0.27
    scene = _Scene(ctx.width, math.ceil(h))
    rng = random.Random(zlib.crc32((seed_src + "|noise").encode("utf-8")))
    ph = [rng.uniform(0, math.tau) for _ in range(6)]
    freq = [rng.uniform(1.1, 1.7), rng.uniform(3.2, 4.4)]

    def centerline(n: int, off: float, amp: float) -> list[tuple[float, float]]:
        pts = []
        slope = math.tan(math.radians(tilt))
        x0 = (ctx.width - span) / 2.0
        for i in range(n):
            t = i / (n - 1)
            x = x0 + span * t
            wob = (0.62 * math.sin(math.tau * freq[0] * t + ph[0])
                   + 0.38 * math.sin(math.tau * freq[1] * t + ph[1]))
            y = h / 2 + slope * (x - ctx.width / 2) + off + wob * amp
            pts.append((x, y))
        return pts

    def brush(points: list[tuple[float, float]], tmax: float, alpha: float,
              wob: float) -> None:
        n = len(points)
        upper, lower = [], []
        for i, (x, y) in enumerate(points):
            t = i / (n - 1)
            prof = (math.sin(math.pi * t) ** 0.72)
            w = tmax * 0.5 * (0.30 + 0.70 * prof) * (
                1.0 + wob * math.sin(math.tau * 4.7 * t + ph[2]))
            upper.append((x * SS, (y - w) * SS))
            lower.append((x * SS, (y + w) * SS))
        m = scene.mask()
        ImageDraw.Draw(m).polygon(upper + lower[::-1], fill=255)
        m = m.filter(ImageFilter.GaussianBlur(0.55 * SS))
        scene.paint(m, ctx.visible(ctx.accent, 3.0), alpha)

    brush(centerline(150, 0.0, h * 0.070), thick, 1.0, 0.10)
    brush(centerline(120, -h * 0.050, h * 0.055), thick * 0.40, 0.40, 0.16)
    return scene.finish()


def _label(ctx: _Ctx, data: dict) -> Image.Image:
    """小标签条：'实测' / '避坑' / '第 2 步'，高 56px（880 宽下）、字距 +0.14em、方角。"""
    text = _clip_text(data.get("text"), 10) or "实测"
    tone = str(data.get("tone") or "accent").lower()
    if tone not in ("accent", "dark", "light"):
        tone = "accent"
    pal = _label_palette(ctx, tone)
    h = ctx.px(56)
    size = ctx.px(26)
    fs = ctx.font("Semibold", size)
    track = size * 0.14
    tw = fs.getlength(text, track)
    pad_x = ctx.px(22)
    tick_w = ctx.px(3) if pal.get("tick") else 0.0
    tick_gap = ctx.px(12) if tick_w else 0.0
    box_w = tw + pad_x * 2 + tick_w + tick_gap
    scene = _Scene(ctx.width, math.ceil(h + ctx.px(10)))
    cy = scene.h / 2.0
    radius = ctx.px(6)
    x0 = (ctx.width - box_w) / 2.0
    box = (x0, cy - h / 2, x0 + box_w, cy + h / 2)
    sh = scene.mask()
    ImageDraw.Draw(sh).rounded_rectangle([v * SS for v in box], radius=radius * SS, fill=255)
    scene.paint(sh, ctx.ink, 0.38, blur=ctx.px(7), dy=ctx.px(2))
    face = scene.mask()
    ImageDraw.Draw(face).rounded_rectangle(
        [v * SS for v in box], radius=radius * SS, fill=255)
    _paint_gradient(scene, face, pal["fill"], _mix(pal["fill"], ctx.ink, 0.18),
                    box[1], box[3])
    if pal.get("edge"):
        ew = pal["edge_px"]
        ring = scene.mask()
        inner = (box[0] + ew / 2, box[1] + ew / 2, box[2] - ew / 2, box[3] - ew / 2)
        ImageDraw.Draw(ring).rounded_rectangle(
            [v * SS for v in inner], radius=max(1.0, radius - ew / 2) * SS, outline=255,
            width=max(1, int(round(ew * SS))))
        scene.paint(ring, pal["edge"], 0.95)
    if tick_w:
        tm = scene.mask()
        th = h * 0.42
        ImageDraw.Draw(tm).rounded_rectangle(
            [(box[0] + pad_x * 0.62) * SS, (cy - th / 2) * SS,
             (box[0] + pad_x * 0.62 + tick_w) * SS, (cy + th / 2) * SS],
            radius=(tick_w / 2) * SS, fill=255)
        scene.paint(tm, pal["tick"], 1.0)
    tx = box[0] + pad_x + tick_w + tick_gap
    bbox = fs.getbbox(text)
    baseline = cy - (bbox[1] + bbox[3]) / 2.0
    _draw_text(scene, tx, baseline, text, fs, pal["text"], tracking=track)
    return scene.finish()


_DRAWERS: dict[str, Callable[[_Ctx, dict], Image.Image]] = {
    "chip": _chip,
    "corner": _corner,
    "dots": _dots,
    "bignum": _bignum,
    "stroke": _stroke,
    "label": _label,
}


# ---------------------------------------------------------------- 契约接口

def list_kinds() -> list[str]:
    """可用 kind（固定顺序，前端/pipeline 可据此建列表）。"""
    return [k for k in KINDS if k in _DRAWERS]


def _field(type_: str, desc: str, example: Any, *, values: list | None = None,
           default: Any = None, minimum: float | None = None,
           maximum: float | None = None) -> dict:
    d: dict[str, Any] = {"type": type_, "desc": desc, "example": example}
    if values is not None:
        d["values"] = values
    if default is not None:
        d["default"] = default
    if minimum is not None:
        d["min"] = minimum
    if maximum is not None:
        d["max"] = maximum
    return d


LAYERS: dict[str, dict[str, Any]] = {
    "chip": {
        "cn": "关键词气泡",
        "anchor": "center",
        "usage": "把这一句的关键词「贴」在画面上（卡片旁 / 上三分之一），最多 8 字",
        "required": {"text": _field("str", "关键词，最多 8 字（超出截断）", "代码化剪辑")},
        "optional": {
            "style": _field("enum", "实底或描边空心", "solid", values=["solid", "outline"], default="solid"),
            "rotate": _field("float", "整体旋转角度（度）；不给则按文字哈希取 -3.4~3.4", -3.0, minimum=-8, maximum=8),
        },
        "sample": {"text": "代码化剪辑", "style": "solid"},
    },
    "corner": {
        "cn": "角标",
        "anchor": "top-left / top-right",
        "usage": "左上或右上的一行小字：栏目名 / 期号 / 账号名；自带 7.5% 顶部 / 5.5% 侧边安全区，贴 (0,0) 即可",
        "required": {"text": _field("str", "主文字（栏目名/期号/账号）", "EP.03 口播工坊")},
        "optional": {
            "sub": _field("str", "次级文字（最多 10 字，超了整条不显示），右侧跟一条细分隔线", "第 3 期"),
            "side": _field("enum", "贴哪一边（决定内容对齐边）", "left", values=["left", "right"], default="left"),
            "mark": _field("enum", "起手记号：短竖线或小圆点", "bar", values=["bar", "dot"], default="bar"),
            "inset": _field("float", "顶部安全区 = 画布宽 × 该比例（默认 0.075；0 = 贴顶）", 0.075,
                            minimum=0.0, maximum=0.35),
        },
        "sample": {"text": "EP.03 口播工坊", "sub": "第 3 期", "side": "left"},
    },
    "dots": {
        "cn": "章节进度点",
        "anchor": "center",
        "usage": "一排小圆点，当前章高亮放大，其余空心/半透明；横排内容宽约 200-500px",
        "required": {
            "total": _field("int", "总章节数 1-12", 6, minimum=1, maximum=12),
            "current": _field("int", "当前章节（1 起）", 3, minimum=1, maximum=12),
        },
        "optional": {"label": _field("str", "点右侧的数字标签（可选）", "03/06")},
        "sample": {"total": 6, "current": 3},
    },
    "bignum": {
        "cn": "巨数字气氛层",
        "anchor": "center / left / right",
        "usage": "超大字号（占宽 70-90%）+ 8-14% 透明度，垫在字幕后面当「这句在讲数字」的气氛",
        "required": {"text": _field("str", "数字或短词，最多 6 字（建议 1-3 字）", "02")},
        "optional": {
            "align": _field("enum", "水平对齐", "center", values=["left", "center", "right"], default="center"),
            "opacity": _field("float", "峰值不透明度", 0.11, minimum=0.03, maximum=0.35),
            "mode": _field("enum", "实心或描边", "solid", values=["solid", "outline"], default="solid"),
        },
        "sample": {"text": "02", "align": "center", "opacity": 0.11},
    },
    "stroke": {
        "cn": "手绘下划线",
        "anchor": "center",
        "usage": "一条带手绘抖动的强调笔触，给字幕/标题里的关键词划一下",
        "required": {},
        "optional": {
            "width_ratio": _field("float", "笔触占画布宽度比例", 0.58, minimum=0.25, maximum=0.95),
            "tilt": _field("float", "整体倾斜角（度）；不给则按种子取 -2.2~2.2", -1.2, minimum=-8, maximum=8),
            "seed": _field("str", "噪声种子（同一 seed 出笔画一致）", "keyword-1"),
        },
        "sample": {"width_ratio": 0.58, "tilt": -1.2},
    },
    "label": {
        "cn": "小标签条",
        "anchor": "center",
        "usage": "极小的信息条：实测 / 避坑 / 第 2 步，高约 46px（880 宽下），字距拉开",
        "required": {"text": _field("str", "标签文字，最多 10 字", "实测")},
        "optional": {
            "tone": _field("enum", "配色：强调色底 / 深底白字 / 浅底深字", "accent",
                           values=["accent", "dark", "light"], default="accent"),
        },
        "sample": {"text": "实测 3 小时", "tone": "accent"},
    },
}


def layer_schema(kind: str) -> dict:
    """该 kind 的 data 必填/可选字段 + 示例（前端表单与数据校验用）。"""
    if kind not in LAYERS:
        raise KeyError(f"未知 kind {kind!r}，可用：{', '.join(list_kinds())}")
    spec = LAYERS[kind]
    return {
        "kind": kind,
        "cn": spec["cn"],
        "anchor": spec["anchor"],
        "usage": spec["usage"],
        "width_default": BASE_WIDTH,
        "sizing": "字号与内边距按 width/base 线性缩放；文字最小 22px；内容居中（corner 贴边、bignum 按 align）",
        "required": [{"key": k, **v} for k, v in spec["required"].items()],
        "optional": [{"key": k, **v} for k, v in spec.get("optional", {}).items()],
        "sample": spec["sample"],
    }


def validate(kind: str, data: dict) -> list[str]:
    """校验 data（空列表 = 通过）。render_layer 渲染前会调用。"""
    if kind not in LAYERS:
        return [f"未知 kind {kind!r}"]
    if not isinstance(data, dict):
        return ["data 必须是 dict"]
    spec = LAYERS[kind]
    problems = [f"缺少必填 key: {k}" for k in spec["required"]
                if data.get(k) in (None, "", [], {})]
    allowed = set(spec["required"]) | set(spec.get("optional", {}))
    problems += [f"未知 key: {k}（可用：{', '.join(sorted(allowed))}）" for k in data if k not in allowed]
    return problems


def render_layer(kind: str, data: dict, *, width: int, style_key: str, out_path: str) -> str:
    """把一个文字层 kind 渲染成透明 PNG（宽度 = width，高度按内容）。"""
    if kind not in _DRAWERS:
        raise KeyError(f"未知 kind {kind!r}，可用：{', '.join(list_kinds())}")
    if not isinstance(data, dict):
        raise TypeError("data 必须是 dict")
    data = dict(data)
    problems = validate(kind, data)
    soft = [p for p in problems if p.startswith("未知 key")]
    if soft:
        _WARNINGS.extend(f"{kind}: {p}" for p in soft)
    hard = [p for p in problems if not p.startswith("未知 key")]
    if hard:
        raise ValueError(f"{kind} 数据不合法：{'; '.join(hard)}")
    w = int(width)
    if not (WIDTH_MIN <= w <= WIDTH_MAX):
        raise ValueError(f"width 需在 {WIDTH_MIN}-{WIDTH_MAX} 之间，收到 {width}")
    ctx = _Ctx(w, style_key)
    img = _DRAWERS[kind](ctx, data)
    if img.size[0] != w:                       # 契约：出图宽度必须等于入参
        img = img.crop((0, 0, w, img.size[1]))
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    img.save(p, "PNG", compress_level=3)     # 速度优先：叠加层还会被 ffmpeg 再编码
    return str(p)


def contrast_report() -> list[dict[str, Any]]:
    """label / chip / corner 的字色对比度明细（WCAG 2.1，自检与报告共用）。"""
    rows: list[dict[str, Any]] = []
    for key in SELFTEST_STYLES:
        ctx = _Ctx(BASE_WIDTH, key)
        for mode in ("solid", "outline"):
            pal = _chip_palette(ctx, mode)
            rows.append({"kind": "chip", "style": key, "variant": mode,
                         "fg": pal["text"], "bg": pal["fill"], "edge": pal.get("edge"),
                         "ratio": pal["r_text"], "edge_ratio": pal.get("r_edge")})
        for tone in ("accent", "dark", "light"):
            pal = _label_palette(ctx, tone)
            rows.append({"kind": "label", "style": key, "variant": tone,
                         "fg": pal["text"], "bg": pal["fill"], "edge": pal.get("edge"),
                         "ratio": pal["r_text"], "edge_ratio": pal.get("r_edge")})
        col = _corner_colors(ctx)
        rows.append({"kind": "corner", "style": key, "variant": "main",
                     "fg": col["main"], "bg": ctx.assume, "edge": None,
                     "ratio": col["r_main"], "edge_ratio": None})
        rows.append({"kind": "corner", "style": key, "variant": "sub",
                     "fg": col["sub"], "bg": ctx.assume, "edge": None,
                     "ratio": col["r_sub"], "edge_ratio": None})
    return rows


# ---------------------------------------------------------------- 自检工具

def _largest_blob_ratio(alpha: np.ndarray, thr: int = ALPHA_T, block: int = 4) -> float:
    """最大连通不透明区域占画布比例（4x4 块最大值下采样后 BFS，近似上界）。"""
    m = alpha > thr
    h, w = m.shape
    hh, ww = h - h % block, w - w % block
    if hh < block or ww < block or not m.any():
        return float(m.mean())
    b = m[:hh, :ww].reshape(hh // block, block, ww // block, block).any(axis=(1, 3))
    bh, bw = b.shape
    seen = np.zeros_like(b, bool)
    best = 0
    for y in range(bh):
        row = b[y]
        if not row.any():
            continue
        for x in range(bw):
            if not row[x] or seen[y, x]:
                continue
            n = 0
            q = deque([(y, x)])
            seen[y, x] = True
            while q:
                cy, cx = q.popleft()
                n += 1
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < bh and 0 <= nx < bw and b[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        q.append((ny, nx))
            best = max(best, n)
    return (best * block * block) / float(h * w)


def _corners_clear(alpha: np.ndarray, pad: int = 3) -> bool:
    return bool(alpha[:pad, :pad].max() == 0 and alpha[:pad, -pad:].max() == 0
                and alpha[-pad:, :pad].max() == 0 and alpha[-pad:, -pad:].max() == 0)


def _run_render(kind: str, data: dict, width: int, style: str, out: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    path = render_layer(kind, data, width=width, style_key=style, out_path=str(out))
    ms = (time.perf_counter() - t0) * 1000.0
    with Image.open(path) as im:
        rgba = im.convert("RGBA")
        arr = np.asarray(rgba, np.uint8)
    alpha = arr[..., 3]
    peak = int(alpha.max())
    py, px = np.unravel_index(int(alpha.argmax()), alpha.shape)
    cov = float((alpha > ALPHA_T).mean())
    return {"kind": kind, "style": style, "width": width, "path": str(out), "ms": ms,
            "size": (int(rgba.size[0]), int(rgba.size[1])),
            "coverage": cov, "peak": peak, "peak_at": (int(px), int(py)),
            "blob": _largest_blob_ratio(alpha),
            "corners_clear": _corners_clear(alpha),
            "colors": int(len(np.unique(arr[..., :3].reshape(-1, 3), axis=0)))}


def _gradient_panel(size: tuple[int, int], top: str, bottom: str, radius: int = 18) -> Image.Image:
    w, h = size
    rows = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    arr = np.zeros((h, w, 3), np.float32)
    for i in range(3):
        arr[..., i] = _rgb(top)[i] + (_rgb(bottom)[i] - _rgb(top)[i]) * rows
    img = Image.fromarray(arr.clip(0, 255).round().astype(np.uint8), "RGB").convert("RGBA")
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=255)
    img.putalpha(mask)
    return img


def _contact_sheet(out_path: Path, style_key: str = "knowledge") -> str:
    """一行一个 kind、四列四种风格的联系表（深色渐变底上叠放，给人眼看）。"""
    cell_w, cell_inner, gap, pad = 560, 26, 26, 46
    header_h, label_h = 240, 58
    cols = len(SELFTEST_STYLES)
    total_w = pad * 2 + cols * cell_w + (cols - 1) * gap
    rows: list[tuple[str, list[Image.Image], str]] = []
    for kind in list_kinds():
        imgs = []
        for style in SELFTEST_STYLES:
            p = SELFTEST_DIR / f"{kind}__{style}__880.png"
            if not p.exists():
                continue
            im = Image.open(p).convert("RGBA")
            scale = (cell_w - cell_inner * 2) / im.width
            imgs.append(im.resize((max(1, round(im.width * scale)),
                                   max(1, round(im.height * scale))), Image.LANCZOS))
        rows.append((kind, imgs, LAYERS[kind]["cn"]))
    row_heights = [max(i.height for i in imgs) + cell_inner * 2 for _, imgs, _ in rows]
    total_h = header_h + sum(label_h + rh + gap for rh in row_heights) + pad * 2
    sheet = Image.new("RGBA", (total_w, total_h), (10, 15, 26, 255))
    sheet = Image.alpha_composite(sheet, _gradient_panel((total_w, total_h), "#0A0F1A", "#150E24", radius=0))
    d = ImageDraw.Draw(sheet)
    f_title = _FontSet("Heavy", 58, 1)
    f_sub = _FontSet("Regular", 24, 1)
    f_label = _FontSet("Semibold", 30, 1)
    f_cell = _FontSet("Medium", 22, 1)
    f_note = _FontSet("Regular", 21, 1)
    acc = config.resolve_style(style_key).accent
    _draw_text(None, pad, 92, "口播工坊 · 文字质感层", f_title, "#FFFFFF", draw=d)  # type: ignore[arg-type]
    _draw_text(None, pad, 140,
               "koubo/textlayer.py --selftest · 6 kind × 4 风格 × 4 宽度 = 96 张 · "
               "宽度 880px 出图，叠在深色渐变上看边缘与对比",
               f_sub, "#8FA3BF", draw=d)  # type: ignore[arg-type]
    _draw_text(None, pad, 176, "一行一个 kind；四列 = knowledge / story / sales / news（config.STYLES 的配色）",
               f_sub, "#5F7288", draw=d)  # type: ignore[arg-type]
    for ci, style in enumerate(SELFTEST_STYLES):
        x = pad + ci * (cell_w + gap)
        _draw_text(None, x + 2, header_h - 22, f"{style} · 880px", f_cell, "#7E93AE", draw=d)  # type: ignore[arg-type]
    y = header_h
    for (kind, imgs, cn), rh in zip(rows, row_heights):
        _draw_text(None, pad, y + label_h - 18, kind, f_label, acc, draw=d)  # type: ignore[arg-type]
        _draw_text(None, pad + 132, y + label_h - 17, cn, f_label, "#DCE6F2", draw=d)  # type: ignore[arg-type]
        y += label_h
        for ci, (style, im) in enumerate(zip(SELFTEST_STYLES, imgs)):
            x = pad + ci * (cell_w + gap)
            panel = _gradient_panel((cell_w, rh), "#141C2C", "#0D1420")
            sheet.alpha_composite(panel, (x, y))
            ImageDraw.Draw(sheet).rounded_rectangle(
                [x, y, x + cell_w - 1, y + rh - 1], radius=18,
                outline=(255, 255, 255, 24), width=1)
            px = x + (cell_w - im.width) // 2
            py = y + (rh - im.height) // 2
            sheet.alpha_composite(im, (px, py))
        y += rh + gap
    foot = ("文字层只交透明 PNG：宽度严格等于入参、四角 alpha=0、无整块底色；字号/内边距随 width 线性缩放；"
            "颜色全部由 config.STYLES 派生（accent / text / bg_from / bg_to）。")
    _draw_text(None, pad, total_h - pad * 0.55, foot, f_note, "#6E8199", draw=d)  # type: ignore[arg-type]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.convert("RGB").save(out_path, "PNG")
    return str(out_path)


def _ffmpeg() -> str | None:
    for cand in ("/opt/homebrew/bin/ffmpeg", shutil.which("ffmpeg"), "/usr/local/bin/ffmpeg"):
        if cand and Path(cand).exists():
            return cand
    return None


FRAME_T = (4.0, 12.0, 24.0)     # 抽帧时间点（秒）
FRAME_W = 1080                 # 图层按成片宽度出图，1:1 叠上去


def _onframe_items(style: str = "knowledge") -> list[tuple[str, dict]]:
    """每个 kind 一组「像样」的数据（验收图用）。"""
    return [
        ("chip", {"text": "逐词高亮", "style": "solid", "rotate": -3.0}),
        ("corner", {"text": "口播工坊 · 代码化剪辑", "sub": "EP.03", "side": "left", "mark": "bar"}),
        ("dots", {"total": 6, "current": 3, "label": "03/06"}),
        ("bignum", {"text": "03", "align": "right", "opacity": 0.22, "mode": "outline"}),
        ("stroke", {"width_ratio": 0.62, "tilt": -1.4, "seed": "逐词高亮"}),
        ("label", {"text": "实测 3 小时", "tone": "accent"}),
    ]


# 贴 (0,0) 时各 kind 的落位（corner 自带安全区；其余按画布宽度铺开、垂直手工给）
_POS = {
    "chip": (0.5, 0.245),      # 水平居中比例（对 (W-w) 取比例）
    "corner": (0.0, 0.0),
    "dots": (0.0, 0.545),
    "bignum": (0.0, 0.045),
    "stroke": (0.0, 0.365),
    "label": (0.0, 0.452),
}


def _onframe_gallery(video: Path) -> list[str]:
    """从真实成片抽 3 帧当底，把 6 个 kind 各叠一版（+ 全叠加一版 + 一张总览表）。"""
    ff = _ffmpeg()
    if not ff or not video.exists() or video.stat().st_size < 4096:
        _WARNINGS.append(f"跳过成片叠加图：缺 ffmpeg 或视频不存在 {video}")
        return []
    frames_dir = SELFTEST_DIR / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    bases: list[Image.Image] = []
    for i, t in enumerate(FRAME_T, start=1):
        dst = frames_dir / f"frame-{i}.png"
        subprocess.run([ff, "-y", "-v", "error", "-ss", str(t), "-i", str(video),
                        "-frames:v", "1", str(dst)], check=True)
        bases.append(Image.open(dst).convert("RGBA"))
    W, H = bases[0].size
    out: list[str] = []
    layers: dict[str, Image.Image] = {}
    for kind, data in _onframe_items():
        p = SELFTEST_DIR / f"_tmp-{kind}.png"
        render_layer(kind, data, width=FRAME_W, style_key="knowledge", out_path=str(p))
        layers[kind] = Image.open(p).convert("RGBA")

    def place(canvas: Image.Image, kind: str) -> None:
        layer = layers[kind]
        fx, fy = _POS[kind]
        x = int((W - layer.width) * fx)
        y = int(H * fy)
        canvas.alpha_composite(layer, (max(0, x), max(0, y)))

    cells: list[tuple[str, str, Image.Image]] = []
    for i, base in enumerate(bases, start=1):
        for kind, _ in _onframe_items():
            canvas = base.copy()
            place(canvas, kind)
            dst = SELFTEST_DIR / f"_onframe-{kind}-{i}.png"
            canvas.convert("RGB").save(dst, "PNG")
            out.append(str(dst))
            cells.append((kind, f"f{i}", canvas.copy()))
        canvas = base.copy()
        for kind, _ in _onframe_items():
            place(canvas, kind)
        dst = SELFTEST_DIR / f"_onframe-all-{i}.png"
        canvas.convert("RGB").save(dst, "PNG")
        out.append(str(dst))
        cells.append(("all", f"f{i}", canvas.copy()))
    for p in SELFTEST_DIR.glob("_tmp-*.png"):
        p.unlink(missing_ok=True)

    # 总览表：一行一个 kind、一列一帧（左侧留一列写 kind 名）
    kinds = [k for k, _ in _onframe_items()] + ["all"]
    pad, gap, cell_w, label_col = 30, 14, 320, 96
    cw = int(cell_w)
    ch = int(round(cw * H / W))
    cols = len(FRAME_T)
    x0 = pad + label_col
    sheet_w = x0 + cols * cw + (cols - 1) * gap + pad
    head_h = 132
    row_head = 26
    sheet_h = head_h + len(kinds) * (row_head + ch + gap) + pad
    sheet = Image.new("RGBA", (sheet_w, sheet_h), (9, 13, 20, 255))
    d = ImageDraw.Draw(sheet)
    f_title = _FontSet("Heavy", 34, 1)
    f_sub = _FontSet("Regular", 17, 1)
    f_lab = _FontSet("Semibold", 19, 1)
    f_small = _FontSet("Regular", 15, 1)
    _draw_text(None, pad, 46, "文字层 · 真实成片叠加验收", f_title, "#FFFFFF", draw=d)  # type: ignore[arg-type]
    _draw_text(None, pad, 76,
               f"底：final_douyin.mp4 抽 {len(FRAME_T)} 帧（{', '.join(f'{t:g}s' for t in FRAME_T)}）"
               f" · 图层按 {FRAME_W} 宽 1:1 叠加 · koubo/textlayer.py --selftest",
               f_sub, "#8FA3BF", draw=d)  # type: ignore[arg-type]
    _draw_text(None, pad, 108,
               "每一格 = 一个 kind 单独叠上去；最后一行 = 六个 kind 全叠。",
               f_small, "#5F7288", draw=d)  # type: ignore[arg-type]
    y = head_h
    by_key = {(k, f): im for k, f, im in cells}
    accent = config.resolve_style("knowledge").accent
    for kind in kinds:
        _draw_text(None, pad, y + 18, kind, f_lab, accent, draw=d)  # type: ignore[arg-type]
        for ci, t in enumerate(FRAME_T):
            cell = by_key.get((kind, f"f{ci+1}"))
            if cell is None:
                continue
            x = x0 + ci * (cw + gap)
            sheet.alpha_composite(cell.convert("RGBA").resize((cw, ch), Image.LANCZOS), (x, y + row_head))
        y += row_head + ch + gap
    grid = SELFTEST_DIR / "_onframe-grid.png"
    sheet.convert("RGB").save(grid, "PNG")
    out.append(str(grid))
    return out


def _selftest() -> int:
    SELFTEST_DIR.mkdir(parents=True, exist_ok=True)
    ncpu = os.cpu_count() or 4
    try:
        load1 = os.getloadavg()[0]
    except OSError:                            # pragma: no cover
        load1 = 0.0
    busy = load1 > ncpu * 1.2                  # 机器被别的活占满时，单张计时只告警不判失败
    print(f"[textlayer] 自检输出目录：{SELFTEST_DIR}")
    print(f"[textlayer] 机器：{ncpu} 核，1 分钟负载 {load1:.2f}"
          f"{'（偏高，计时断言放宽为告警）' if busy else ''}")
    failures: list[str] = []
    slow_warn: list[str] = []
    results: list[dict[str, Any]] = []
    worst_ms = (0.0, "")
    t_all = time.perf_counter()
    for kind in list_kinds():
        for style in SELFTEST_STYLES:
            for width in SELFTEST_WIDTHS:
                data = dict(LAYERS[kind]["sample"])
                out = SELFTEST_DIR / f"{kind}__{style}__{width}.png"
                r = _run_render(kind, data, width, style, out)
                results.append(r)
                if r["ms"] > worst_ms[0]:
                    worst_ms = (r["ms"], f"{kind}/{style}/{width}")
                cov = r["coverage"]
                lo, hi = COVERAGE.get(kind, (0.0, 1.0))
                flags = []
                if r["size"][0] != width:
                    flags.append(f"宽度 {r['size'][0]}≠{width}")
                    failures.append(f"{kind}/{style}/{width}: 宽度不等于入参")
                if r["size"][1] < 8:
                    flags.append("高度过小")
                    failures.append(f"{kind}/{style}/{width}: 高度 {r['size'][1]}")
                if not r["corners_clear"]:
                    flags.append("四角非空")
                    failures.append(f"{kind}/{style}/{width}: 四角 alpha≠0")
                if r["peak"] == 0:
                    flags.append("空图")
                    failures.append(f"{kind}/{style}/{width}: 没有画出任何内容")
                if kind in COVERAGE and not (lo <= cov <= hi):
                    flags.append(f"覆盖率 {cov:.1%} 越界")
                    failures.append(f"{kind}/{style}/{width}: 覆盖率 {cov:.1%} 不在 {lo:.0%}-{hi:.0%}")
                if r["blob"] > MAX_BLOB:
                    flags.append(f"整块底色 {r['blob']:.0%}")
                    failures.append(f"{kind}/{style}/{width}: 最大连通块 {r['blob']:.0%} > 60%")
                if r["ms"] > MAX_MS:
                    flags.append(f"慢 {r['ms']:.0f}ms")
                    if busy:
                        slow_warn.append(f"{kind}/{style}/{width}: {r['ms']:.0f}ms")
                    else:
                        failures.append(f"{kind}/{style}/{width}: {r['ms']:.0f}ms > {MAX_MS:.0f}ms")
                print(f"  {kind:<7}{style:<10}w={width:<5} -> {r['size'][0]}x{r['size'][1]:<4} "
                      f"cov={cov:5.1%} peak=a{r['peak']}@({r['peak_at'][0]},{r['peak_at'][1]}) "
                      f"blob={r['blob']:4.0%} {r['ms']:6.1f}ms"
                      + ("  ⚠ " + "、".join(flags) if flags else ""))
    total_ms = (time.perf_counter() - t_all) * 1000.0
    times = sorted(r["ms"] for r in results)
    median = times[len(times) // 2]
    print(f"\n[textlayer] {len(results)} 张完成，总耗时 {total_ms/1000:.2f}s，"
          f"单张中位 {median:.1f}ms，均 {sum(times)/len(times):.1f}ms，"
          f"最慢 {worst_ms[0]:.1f}ms（{worst_ms[1]}）")
    if median > 80.0:
        failures.append(f"中位耗时 {median:.0f}ms > 80ms")
    if slow_warn:
        print(f"[textlayer] 负载偏高，以下 {len(slow_warn)} 张单张 >{MAX_MS:.0f}ms 仅告警："
              + "、".join(slow_warn[:6]) + ("…" if len(slow_warn) > 6 else ""))

    # -- 1080 宽实测（成片 1:1 叠加时真正用到的尺寸）
    print("\n[textlayer] 1080 宽实测（成片 1080 宽、图层 1:1 叠加时的真实尺寸）")
    for kind in list_kinds():
        dst = SELFTEST_DIR / f"_1080-{kind}.png"
        t0 = time.perf_counter()
        render_layer(kind, dict(LAYERS[kind]["sample"]), width=1080,
                     style_key="knowledge", out_path=str(dst))
        ms = (time.perf_counter() - t0) * 1000.0
        with Image.open(dst) as im:
            arr = np.asarray(im.convert("RGBA"))[..., 3]
        ys, xs = np.where(arr > ALPHA_T)
        bw = int(xs.max() - xs.min() + 1) if len(xs) else 0
        bh = int(ys.max() - ys.min() + 1) if len(ys) else 0
        print(f"  {kind:<7} PNG 1080x{arr.shape[0]:<5} 内容 {bw}x{bh:<5} "
              f"覆盖率 {(arr > ALPHA_T).mean():5.1%} {ms:5.0f}ms")

    # -- WCAG 对比度
    print("\n[textlayer] 文字对比度（WCAG 2.1；chip/label/角标要求 ≥ 4.5:1）")
    print(f"  {'kind':<7}{'style':<11}{'variant':<9}{'字色':<9}{'底色':<9}{'对比度':>8}"
          f"  {'描边色':<9}{'描边/底':>8}")
    rows = contrast_report()
    for row in rows:
        ratio = row["ratio"]
        ok = ratio >= 4.5
        edge = row.get("edge")
        edge_ratio = row.get("edge_ratio") or 0.0
        if not ok:
            failures.append(f"对比度不足 {row['kind']}/{row['style']}/{row['variant']}: {ratio:.2f}")
        print(f"  {row['kind']:<7}{row['style']:<11}{row['variant']:<9}{row['fg']:<9}{row['bg']:<9}"
              f"{ratio:8.2f}  {(edge or '-'):<9}{(f'{edge_ratio:8.2f}' if edge else '       -')}"
              f"  {'✓' if ok else '✗'}")

    # -- 联系表 & 成片叠加
    contact = _contact_sheet(SELFTEST_DIR / "_contact.png")
    print(f"\n[textlayer] 联系表：{contact}")
    frames = _onframe_gallery(SAMPLE_VIDEO)
    for f in frames:
        print(f"[textlayer] 成片叠加：{f}")
    if _WARNINGS:
        print("\n[textlayer] 告警：")
        for w in _WARNINGS:
            print(f"  ⚠ {w}")
    print("\n[textlayer] 断言：" + ("全部通过 ✅" if not failures else f"{len(failures)} 项失败 ❌"))
    for msg in failures[:30]:
        print(f"  ✗ {msg}")
    return 0 if not failures else 1


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="koubo.textlayer", description="文字质感层渲染")
    ap.add_argument("--selftest", action="store_true", help="跑 96 张自检 + 联系表 + 成片叠加图")
    ap.add_argument("--kind", choices=list_kinds(), help="单独渲染一个 kind")
    ap.add_argument("--width", type=int, default=BASE_WIDTH)
    ap.add_argument("--style", default="knowledge")
    ap.add_argument("--data", default="{}", help="JSON 字符串")
    ap.add_argument("--out", default="layer.png")
    ap.add_argument("--schema", metavar="KIND", help="打印某 kind 的 schema（JSON）")
    ap.add_argument("--kinds", action="store_true", help="列出所有 kind")
    args = ap.parse_args(argv)
    if args.kinds:
        print(json.dumps(list_kinds(), ensure_ascii=False))
        return 0
    if args.schema:
        print(json.dumps(layer_schema(args.schema), ensure_ascii=False, indent=2))
        return 0
    if args.selftest:
        return _selftest()
    if args.kind:
        data = json.loads(args.data or "{}")
        p = render_layer(args.kind, data, width=args.width, style_key=args.style, out_path=args.out)
        with Image.open(p) as im:
            print(f"{p} {im.size[0]}x{im.size[1]} {im.mode}")
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
