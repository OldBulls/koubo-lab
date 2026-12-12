"""代码生成的抽象 B-roll（没有用户素材时的"兜底镜头"）。

现在的兜底是"渐变 + 柔光背景"（``render._bg_clip``），画面是静态的底纹，
一镜到底时容易看出是代码画的。本模块补一类**看起来像品牌片抽象背景**的动态素材：
低对比、慢速运动、有层次，可以直接当 B-roll 剪进时间线（竖屏/横屏两个版本都出）。

六个主题（每个 8~12 秒、30fps、h264、首尾无缝可循环）：

    grid-pulse       网格脉冲      科技 / 数据 / 系统
    wave-lines       流线          增长 / 趋势 / 流畅
    particles-drift  粒子漂移      氛围 / 呼吸 / 梦境
    gradient-mesh    流体色块      高级 / 品牌 / 情绪
    data-bars        柱状增长      业绩 / 对比 / 库存（呼吸式循环）
    topo-rings       等高线扩散    扩散 / 影响 / 层层递进

实现要点（为什么这样能好看又不慢）：

* 只在**低分辨率画布**上做数学（1080x1920 → 270x480），再用 PIL BI-CUBIC 放大 +
  ffmpeg lanczos 收尾。抽象色块本来就是柔的，放大看不出来；单帧成本因此只有 ~10ms。
* 每段的运动周期 = 片段时长（正弦/周期函数取整数个周期），所以**首尾相接无缝**，
  循环播放不会跳。
* 调色统一走"暗底 + 单一主色 + 一层辅色 + 大范围暗角"，最高亮度压在 0.6 以内，
  保证上面压卡片/字幕依然清晰。
* 颗粒感交给 ffmpeg 的 ``noise`` 滤镜（免费、逐帧不同），比在 numpy 里造噪点快得多。

接口::

    generate(kinds=None, *, out_dir="assets/stock/generated",
             sizes=None, seconds=10.0, force=False) -> list[str]
    contact_sheet(paths, out_path) -> str       # 自检用：抽帧拼联系表
"""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
FONTS = ROOT / "assets" / "fonts"
DEFAULT_OUT = ROOT / "assets" / "stock" / "generated"

FFMPEG = (os.environ.get("KOUBO_FFMPEG") or shutil.which("ffmpeg")
          or ("/opt/homebrew/bin/ffmpeg" if os.path.exists("/opt/homebrew/bin/ffmpeg") else "ffmpeg"))
FPS = 30
SIZES: list[tuple[int, int]] = [(1080, 1920), (1920, 1080)]

# 每个主题：tags（进素材库索引，参与台词匹配）、标题、主色
THEMES: dict[str, dict] = {
    "grid-pulse": {"tags": ["科技", "数据", "系统", "效率", "网格", "冷色", "抽象"],
                   "title": "网格脉冲 · 科技底片", "accent": (0.39, 0.82, 1.0)},
    "wave-lines": {"tags": ["增长", "趋势", "流动", "效率", "曲线", "抽象"],
                   "title": "流线 · 趋势底片", "accent": (0.55, 0.45, 1.0)},
    "particles-drift": {"tags": ["氛围", "呼吸", "梦境", "情绪", "粒子", "抽象"],
                        "title": "粒子漂移 · 氛围底片", "accent": (1.0, 0.82, 0.4)},
    "gradient-mesh": {"tags": ["高级", "品牌", "情绪", "质感", "色块", "抽象"],
                      "title": "流体色块 · 品牌底片", "accent": (0.36, 0.78, 0.72)},
    "data-bars": {"tags": ["业绩", "对比", "库存", "增长", "数据", "图表", "抽象"],
                  "title": "柱状增长 · 数据底片", "accent": (0.39, 0.82, 1.0)},
    "topo-rings": {"tags": ["扩散", "影响", "层层递进", "等高线", "波纹", "抽象"],
                   "title": "等高线扩散 · 波纹底片", "accent": (0.5, 0.9, 0.77)},
}


# ---------------------------------------------------------------- 小工具

def _hex(h: str) -> tuple[float, float, float]:
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]


def _smooth(x: np.ndarray | float) -> np.ndarray | float:
    """smoothstep 0..1 —— 比 clamp 更像"品牌片"的运动曲线。"""
    x = np.clip(x, 0.0, 1.0)
    return x * x * (3 - 2 * x)


def _raised_cos(x: np.ndarray | float) -> np.ndarray | float:
    """升余弦：0→1→0，首尾导数为 0（循环无缝的关键）。"""
    return 0.5 - 0.5 * np.cos(2 * math.pi * x)


def _fbm(fw: int, fh: int, rng: np.random.Generator, octaves: int = 4) -> np.ndarray:
    """静态分形噪声（0..1）：低分辨率随机格 + 双三次放大，够柔够有机。"""
    acc = np.zeros((fh, fw), dtype=np.float32)
    amp, total = 1.0, 0.0
    for o in range(octaves):
        gw = max(3, fw // (2 ** (o + 2)))
        gh = max(3, fh // (2 ** (o + 2)))
        grid = rng.random((gh, gw)).astype(np.float32)
        up = np.asarray(Image.fromarray((grid * 255).astype(np.uint8), "L").resize(
            (fw, fh), Image.BICUBIC), dtype=np.float32) / 255.0
        acc += up * amp
        total += amp
        amp *= 0.55
    acc /= max(total, 1e-6)
    return acc


def _smooth_noise(fw: int, fh: int, rng: np.random.Generator, cells: int = 7) -> np.ndarray:
    """很柔的噪声：小网格随机 + 双三次放大，用来"揉歪"几何线条。"""
    gw = max(3, cells)
    gh = max(3, int(round(cells * fh / max(fw, 1))))
    grid = rng.random((gh, gw)).astype(np.float32)
    up = np.asarray(Image.fromarray((grid * 255).astype(np.uint8), "L").resize(
        (fw, fh), Image.BICUBIC), dtype=np.float32) / 255.0
    return up


@dataclass
class Ctx:
    """一段素材的渲染上下文（几何、渐晕、噪声都在这里预算好）。"""
    w: int
    h: int
    fw: int                     # 字段（低分辨率画布）宽
    fh: int
    seconds: float
    frames: int
    rng: np.random.Generator
    X: np.ndarray = field(init=False)      # 0..1（列）
    Y: np.ndarray = field(init=False)      # 0..1（行）
    px: np.ndarray = field(init=False)     # 字段像素坐标（列，形状 1xfw）
    py: np.ndarray = field(init=False)     # 字段像素坐标（行，形状 fhx1）
    S: float = field(init=False)           # 短边（几何单位）
    vig: np.ndarray = field(init=False)    # 暗角
    cache: dict = field(default_factory=dict)   # 逐帧不变的中间量（各主题自己放）
    noise: np.ndarray = field(init=False)  # 静态有机噪声（fbm，细节多）
    soft: np.ndarray = field(init=False)   # 静态柔噪声（只揉几何形状）

    def __post_init__(self) -> None:
        self.X = (np.arange(self.fw, dtype=np.float32) + 0.5) / self.fw
        self.Y = (np.arange(self.fh, dtype=np.float32) + 0.5) / self.fh
        self.px = (self.X * self.fw)[None, :]
        self.py = (self.Y * self.fh)[:, None]
        self.S = float(min(self.fw, self.fh))
        # 渐变/暗角按"归一化坐标"算（px/py 是像素坐标，不能直接用）
        u = (self.X - 0.5) * (self.fw / self.S)
        v = (self.Y - 0.5) * (self.fh / self.S)
        r2 = (v[:, None] ** 2 + u[None, :] ** 2).astype(np.float32)
        self.vig = np.clip(1.0 - 0.42 * np.clip(r2 - 0.10, 0, None) ** 1.10, 0.46, 1.0).astype(np.float32)
        self.noise = _fbm(self.fw, self.fh, self.rng, octaves=4)
        self.soft = _smooth_noise(self.fw, self.fh, self.rng, cells=6)


class Theme:
    """主题基类：子类只需实现 ``render(ctx, t)``，并给出 ``kind`` / ``rf``。"""
    kind = ""
    rf = 2                          # 字段分辨率 = 输出 / rf（越大越省，越柔）

    def render(self, ctx: Ctx, t: float) -> np.ndarray:      # pragma: no cover
        raise NotImplementedError


def _finish(field_rgb: np.ndarray, ctx: Ctx) -> bytes:
    """场 → 暗角/曲线后的低分辨率 RGB 字节（放大交给 ffmpeg 的 lanczos，比 PIL 快）。"""
    arr = np.clip(field_rgb, 0.0, 1.0)
    arr = arr * ctx.vig[..., None]
    arr = np.power(arr, 0.92) * 254.9
    return arr.astype(np.uint8).tobytes()


def _base_gradient(ctx: Ctx, top: tuple[float, float, float],
                   bottom: tuple[float, float, float]) -> np.ndarray:
    t = (ctx.Y ** 1.2)[:, None, None]
    a = np.array(top, dtype=np.float32)[None, None, :]
    b = np.array(bottom, dtype=np.float32)[None, None, :]
    return np.broadcast_to(a * (1 - t) + b * t, (ctx.fh, ctx.fw, 3)).astype(np.float32)


# ---------------------------------------------------------------- 六个主题

class GridPulse(Theme):
    """暗底上一层细网格 + 一圈从中心扩散的脉冲光。科技/数据感，运动极慢。"""

    kind = "grid-pulse"
    rf = 3

    def render(self, ctx: Ctx, t: float) -> np.ndarray:
        p = t / ctx.seconds
        S = ctx.S
        sp = S * 0.175
        # 网格在一个片段里正好平移一格 → 循环无缝
        fx = (ctx.px + (p % 1.0) * sp) % sp
        fy = (ctx.py + (p % 1.0) * sp) % sp
        dx = np.minimum(fx, sp - fx)
        dy = np.minimum(fy, sp - fy)
        w = max(0.8, sp * 0.032)
        gx = np.exp(-(dx / w) ** 2)
        gy = np.exp(-(dy / w) ** 2)
        grid = np.maximum(gx, gy) * 0.70 + gx * gy * 0.95   # 交点更亮 → 有"节点"感

        env = float(np.sin(math.pi * (p % 1.0)) ** 1.2)     # 首尾淡入淡出
        static = ctx.cache.get("gp")
        if static is None:                                   # 半径场/环境光逐帧不变，算一次
            cx, cy = ctx.fw * 0.5, ctx.fh * 0.52
            r = (np.sqrt((ctx.px - cx) ** 2 + (ctx.py - cy) ** 2) / S).astype(np.float32)
            static = (r, (np.exp(-(r ** 2) / 0.55) * 0.13).astype(np.float32))
            ctx.cache["gp"] = static
        r, ambient = static
        ring_r = 0.05 + (p % 1.0) * 1.10
        d = r - ring_r
        sigma = np.where(d > 0, 0.085, 0.028)       # 前沿锐、尾巴长 → 像波前
        ring = np.exp(-(d ** 2) / (2 * sigma ** 2)) * (0.46 * env)

        accent = np.array(THEMES["grid-pulse"]["accent"], dtype=np.float32)
        base = _base_gradient(ctx, _hex("#070C18"), _hex("#0D1B2E"))
        breathe = 0.80 + 0.20 * float(_raised_cos(p))
        light = (grid * 0.22 * breathe + ring * 1.0 + ambient)[..., None] * accent
        cool = (0.04 + 0.05 * (1 - ctx.Y[:, None]))[..., None] * np.array(
            [0.50, 0.68, 0.95], dtype=np.float32)
        return base + light + cool


class WaveLines(Theme):
    """十几条缓慢起伏的流线，像品牌片里的"增长曲线"底纹。"""

    kind = "wave-lines"
    rf = 3

    def render(self, ctx: Ctx, t: float) -> np.ndarray:
        p = t / ctx.seconds
        S = ctx.S
        n = 14
        base = _base_gradient(ctx, _hex("#0A0714"), _hex("#150D22"))
        accent_a = np.array(_hex("#7B5CFF"), dtype=np.float32)
        accent_b = np.array(_hex("#FF7AB6"), dtype=np.float32)
        field = np.zeros((ctx.fh, ctx.fw), dtype=np.float32)
        phase0 = 2 * math.pi * p
        for i in range(n):
            u = i / max(1, n - 1)
            cycles = 1 + (i % 3)                     # 整数周期 → 循环无缝
            freq = 0.8 + 0.6 * ((i * 7) % 5) / 4.0
            amp = S * (0.05 + 0.10 * (1 - abs(u - 0.5) * 2))
            ycen = ctx.fh * (0.08 + 0.84 * u)
            y = (ycen
                 + amp * np.sin(2 * math.pi * (ctx.px / ctx.fw) * freq + phase0 * cycles + i * 0.9)
                 + amp * 0.42 * np.sin(2 * math.pi * (ctx.px / ctx.fw) * freq * 2.1
                                       - phase0 * cycles + i * 2.3))
            wdt = max(1.0, S * (0.012 + 0.009 * (1 - u)))
            q = np.clip(1.0 - ((ctx.py - y) ** 2) / (3.2 * wdt * wdt), 0.0, 1.0)
            band = q * q * q
            field = np.maximum(field, band.astype(np.float32) *
                               float(0.55 + 0.45 * (1 - abs(u - 0.5) * 2)))
        tint = accent_a[None, None, :] * (1 - ctx.Y[:, None][..., None]) + \
            accent_b[None, None, :] * ctx.Y[:, None][..., None]
        glow = field[..., None] * tint * 0.60
        # 极淡的整体色晕，让线条之间有空气
        haze = ((ctx.fh - ctx.py) / ctx.fh * 0.07)[..., None]
        return base + glow + haze * accent_b * 0.5


class ParticlesDrift(Theme):
    """粒子缓慢斜向漂移 + 几团散景，像夜里的尘埃 / 梦境氛围。"""

    kind = "particles-drift"
    rf = 3

    def __init__(self) -> None:
        self._params: tuple | None = None

    def render(self, ctx: Ctx, t: float) -> np.ndarray:
        p = t / ctx.seconds
        S = ctx.S
        base = _base_gradient(ctx, _hex("#05070C"), _hex("#0C121C"))
        warm = np.array(_hex("#FFD166"), dtype=np.float32)
        cool = np.array(_hex("#4CC9F0"), dtype=np.float32)

        # 四团超慢散景（1 个周期 → 无缝）
        field = np.zeros((ctx.fh, ctx.fw, 3), dtype=np.float32)
        for bx, by, br, col, ph in ((0.26, 0.28, 0.46, cool, 0.0),
                                    (0.74, 0.60, 0.52, warm, 0.32),
                                    (0.42, 0.88, 0.40, cool, 0.62),
                                    (0.62, 0.18, 0.34, warm, 0.85)):
            ang = 2 * math.pi * (p + ph)
            cx = ctx.fw * (bx + 0.045 * math.sin(ang))
            cy = ctx.fh * (by + 0.035 * math.cos(ang))
            r = np.sqrt((ctx.px - cx) ** 2 + (ctx.py - cy) ** 2) / (S * br)
            field += (np.exp(-r ** 2 * 1.5) * 0.13)[..., None] * col

        if self._params is None:
            n = 120
            rng = ctx.rng
            mag = 1.0 + rng.integers(0, 3, (n, 2)).astype(np.float32)   # 整数圈数
            sign = np.where(rng.random((n, 2)) < 0.5, -1.0, 1.0).astype(np.float32)
            self._params = (
                rng.random((n, 2)).astype(np.float32),      # 初始位置
                mag * sign,                                 # 位移（整数圈）
                rng.random(n).astype(np.float32),           # 亮度
                rng.random(n).astype(np.float32),           # 大小
                rng.random(n).astype(np.float32),           # 色温
            )
        p0, disp, bright, size, warm_i = self._params
        for i in range(len(bright)):
            pos = p0[i] + disp[i] * p
            x = (pos[0] % 1.0) * ctx.fw
            y = (pos[1] % 1.0) * ctx.fh
            # 靠近边缘压暗，避免环绕时"瞬移"被看见
            ex = min(1.0, min(x, ctx.fw - x) / (ctx.fw * 0.09))
            ey = min(1.0, min(y, ctx.fh - y) / (ctx.fh * 0.09))
            a = max(0.0, ex) * max(0.0, ey) * (0.40 + 0.60 * math.sin(math.pi * p) ** 2)
            rad = max(1.0, S * (0.005 + 0.016 * size[i]))
            r0 = int(rad * 3)
            x0, x1 = max(0, int(x) - r0), min(ctx.fw, int(x) + r0 + 1)
            y0, y1 = max(0, int(y) - r0), min(ctx.fh, int(y) + r0 + 1)
            if x0 >= x1 or y0 >= y1:
                continue
            gx = (np.arange(x0, x1, dtype=np.float32) - x)[None, :]
            gy = (np.arange(y0, y1, dtype=np.float32) - y)[:, None]
            g = np.exp(-(gx ** 2 + gy ** 2) / (2 * rad ** 2)) * a * (0.32 + 0.55 * bright[i])
            col = warm * warm_i[i] + cool * (1 - warm_i[i])
            field[y0:y1, x0:x1] += g[..., None] * col
        return base + field


class GradientMesh(Theme):
    """流体色块：几个大的柔和色团缓慢游动，最像"品牌片背景"。"""

    kind = "gradient-mesh"
    rf = 4

    def render(self, ctx: Ctx, t: float) -> np.ndarray:
        p = t / ctx.seconds
        S = ctx.S
        base = _base_gradient(ctx, _hex("#08131A"), _hex("#0C2026"))
        anchors = (
            (0.20, 0.20, 0.42, _hex("#1E8A8F"), 0.00),
            (0.82, 0.16, 0.36, _hex("#2E4FA8"), 0.18),
            (0.24, 0.78, 0.30, _hex("#B4703A"), 0.41),
            (0.86, 0.84, 0.34, _hex("#5A3AAE"), 0.63),
            (0.50, 0.46, 0.46, _hex("#0F6B5C"), 0.82),
            (0.62, 0.70, 0.28, _hex("#9C4E90"), 0.55),
        )
        acc = np.zeros((ctx.fh, ctx.fw, 3), dtype=np.float32)
        wsum = np.zeros((ctx.fh, ctx.fw), dtype=np.float32)
        for i, (ax, ay, ar, col, ph) in enumerate(anchors):
            ang = 2 * math.pi * (p * (1 if i % 2 == 0 else -1) + ph)
            cx = ctx.fw * (ax + 0.14 * math.sin(ang) * (0.7 + 0.15 * (i % 3)))
            cy = ctx.fh * (ay + 0.11 * math.cos(ang))
            d = ((ctx.px - cx) ** 2 + (ctx.py - cy) ** 2) / (S * ar) ** 2
            wgt = 1.0 / (1.0 + 2.6 * d) ** 2 + 1e-4
            acc += wgt[..., None] * np.array(col, dtype=np.float32)
            wsum += wgt
        mix = acc / wsum[..., None]
        # 很淡的结构噪声，消掉"纯高斯圆"的塑料感（高频噪声会显脏，只用柔的）
        mix = np.clip(mix * (1.0 + (ctx.soft - 0.5)[..., None] * 0.22), 0.0, 1.0)
        out = base * 0.42 + mix * 0.62
        # 一层很淡的冷色（避免多色平均后发灰发脏）
        out = out + (0.05 * (1 - ctx.Y[:, None]))[..., None] * np.array(
            [0.35, 0.62, 0.80], dtype=np.float32)
        # 缓慢扫过的高光带（1 个周期 → 无缝）
        band = np.exp(-((ctx.Y[:, None] - (p % 1.0)) ** 2) / (2 * 0.20 ** 2)) * 0.06
        # 左上角一抹柔光，制造"光从侧上方来"的层次
        glare = np.exp(-(((ctx.px - ctx.fw * 0.22) ** 2 + (ctx.py - ctx.fh * 0.14) ** 2)
                         / (S * 0.55) ** 2)) * 0.06
        return out + band[..., None] * np.array(_hex("#CFEDE6"), dtype=np.float32) + \
            glare[..., None] * np.array(_hex("#BFE4FF"), dtype=np.float32)


class DataBars(Theme):
    """柱状增长：一排柱子呼吸式起落，可无缝循环，适合讲业绩/库存/对比。"""

    kind = "data-bars"
    rf = 3

    def render(self, ctx: Ctx, t: float) -> np.ndarray:
        p = t / ctx.seconds
        base = _base_gradient(ctx, _hex("#050910"), _hex("#0B1624"))
        accent = np.array(THEMES["data-bars"]["accent"], dtype=np.float32)
        hot = np.array(_hex("#FF5C8A"), dtype=np.float32)
        bars = np.zeros((ctx.fh, ctx.fw), dtype=np.float32)
        hot_mask = np.zeros_like(bars)
        n = 13
        baseline = int(ctx.fh * 0.82)
        gap = ctx.fw / (n + 1)
        barw = max(2, int(gap * 0.54))
        for i in range(n):
            cyc = 1 + (i % 2)                        # 整数周期 → 无缝
            grow = float(_smooth(_raised_cos((p * cyc + i * 0.11) % 1.0) * 1.05))
            hgt = int(ctx.fh * (0.14 + 0.40 * grow * (0.55 + 0.45 * ((i * 5) % 7) / 6)))
            x0 = int(gap * (i + 1) - barw / 2)
            x1 = min(ctx.fw, x0 + barw)
            y0 = max(0, baseline - hgt)
            # 柱内做一点上下渐变（顶部亮），比纯色块高级
            col = np.linspace(1.15, 0.45, max(1, baseline - y0), dtype=np.float32)[:, None]
            bars[y0:baseline, x0:x1] = col
            if i in (4, 9):
                hot_mask[y0:baseline, x0:x1] = 1.0
        grid = np.zeros((ctx.fh, ctx.fw), dtype=np.float32)
        for frac in (0.18, 0.42, 0.66):
            y = int(ctx.fh * frac)
            grid[max(0, y - 1):y + 1, :] = 0.22
        yb = int(ctx.fh * 0.82)
        grid[max(0, yb - 1):yb + 2, :] = 0.55
        band = np.exp(-((ctx.px - (p % 1.0) * ctx.fw) ** 2) / (2 * (ctx.fw * 0.11) ** 2)) * 0.45
        bloom = np.asarray(Image.fromarray(
            (np.clip(bars, 0, 1) * 255).astype(np.uint8), "L").filter(
            ImageFilter.GaussianBlur(radius=max(1.2, ctx.S * 0.018))), dtype=np.float32) / 255.0
        out = base
        out = out + (grid * 0.30)[..., None] * np.array(_hex("#8AA2C0"), dtype=np.float32)
        out = out + (bars * (0.62 + 0.18 * band))[..., None] * accent
        out = out + (hot_mask * 0.55)[..., None] * hot
        out = out + bloom[..., None] * accent * 0.30
        return out


class TopoRings(Theme):
    """等高线 / 水波扩散：一层层从中心荡开的细线，"扩散/影响"用得上。"""

    kind = "topo-rings"
    rf = 3

    def render(self, ctx: Ctx, t: float) -> np.ndarray:
        p = t / ctx.seconds
        S = ctx.S
        cx, cy = ctx.fw * 0.5, ctx.fh * 0.46
        r = np.sqrt((ctx.px - cx) ** 2 + (ctx.py - cy) ** 2) / S
        rr = r + (ctx.soft - 0.5) * 0.05               # 柔噪声把正圆揉成有机等高线
        k = 8.0
        phase = math.pi * k * rr - 2 * math.pi * p     # 整数周期 → 无缝
        lines = np.power(0.5 + 0.5 * np.cos(phase), 14.0)
        halo = np.exp(-r * 1.10) * 0.90 + 0.10
        fade = np.exp(-np.clip(r - 0.72, 0, None) ** 2 / 0.12)
        inten = (lines * fade * halo).astype(np.float32) * 1.7
        teal = np.array(THEMES["topo-rings"]["accent"], dtype=np.float32)
        gold = np.array(_hex("#FFD166"), dtype=np.float32)
        mix = np.clip(inten * 0.30, 0, 1)[..., None]
        col = teal[None, None, :] * (1 - mix) + gold[None, None, :] * mix
        base = _base_gradient(ctx, _hex("#05100E"), _hex("#0A1C16"))
        core = np.exp(-(r ** 2) / (2 * 0.18 ** 2)) * 0.12
        return base + inten[..., None] * col * 0.62 + core[..., None] * teal * 0.7


THEME_IMPL: dict[str, Theme] = {t.kind: t for t in (
    GridPulse(), WaveLines(), ParticlesDrift(), GradientMesh(), DataBars(), TopoRings())}


# ---------------------------------------------------------------- 编码

def _encode(kind: str, theme: Theme, *, w: int, h: int, seconds: float,
            out: Path) -> dict:
    """渲一帧一帧往 ffmpeg 里灌，返回耗时等信息。"""
    t0 = time.perf_counter()
    fw = max(2, (w // theme.rf) // 2 * 2)
    fh = max(2, (h // theme.rf) // 2 * 2)
    import zlib
    rng = np.random.default_rng(zlib.crc32(f"{kind}|{w}|{h}".encode()) & 0x7FFFFFFF)
    ctx = Ctx(w=w, h=h, fw=fw, fh=fh, seconds=seconds,
              frames=max(2, int(round(seconds * FPS))), rng=rng)
    if hasattr(theme, "_params"):
        theme._params = None                      # 每段重新随机粒子（确定性 seed）
    vf = (f"scale={w}:{h}:flags=lanczos,"
          f"noise=alls=3:allf=t,"
          f"eq=saturation=1.02:contrast=1.0,format=yuv420p")
    cmd = [FFMPEG, "-y", "-v", "error",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{fw}x{fh}", "-r", str(FPS),
           "-i", "-",
           "-vf", vf, "-c:v", "libx264", "-preset", "superfast", "-crf", "25",
           "-pix_fmt", "yuv420p", "-profile:v", "high", "-movflags", "+faststart",
           str(out)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for f in range(ctx.frames):
            rgb = theme.render(ctx, f / FPS)
            proc.stdin.write(_finish(rgb, ctx))
        proc.stdin.close()
        err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
        rc = proc.wait(timeout=180)
    except BrokenPipeError:
        rc, err = 1, "ffmpeg 提前退出"
    finally:
        try:
            proc.kill()
        except Exception:
            pass
    elapsed = time.perf_counter() - t0
    if rc != 0:
        raise RuntimeError(f"ffmpeg 编码失败：{err.strip().splitlines()[-1:]}")

    side = {
        "tags": list(THEMES[kind]["tags"]),
        "title": THEMES[kind]["title"],
        "source": "generated", "generator": "koubo.brollgen",
        "theme": kind, "width": w, "height": h, "duration": round(seconds, 3),
        "fps": FPS, "loop": True,
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "field_resolution": [fw, fh],
    }
    # 旁车：`clip.mp4` → `clip.mp4.json`，能被 stock.scan 直接收进索引
    (out.parent / (out.name + ".json")).write_text(
        json.dumps(side, ensure_ascii=False, indent=2), encoding="utf-8")
    legacy = out.with_suffix(".json")
    if legacy.exists():                     # 清掉早期版本留下的 clip.json
        legacy.unlink()
    return {"path": str(out), "seconds": round(seconds, 2), "encode_s": round(elapsed, 2),
            "size_kb": round(out.stat().st_size / 1024, 1), "quad": f"{w}x{h}"}


def generate(kinds: list[str] | None = None, *, out_dir: str = "assets/stock/generated",
             sizes: list[tuple[int, int]] | None = None, seconds: float = 10.0,
             force: bool = False) -> list[str]:
    """生成兜底 B-roll（默认 6 主题 × 2 画幅 = 12 段），返回 mp4 路径列表。

    ``force=False`` 时已存在的文件直接跳过（秒回）；``generate.last_timings``
    里留着上一批的逐段耗时，方便自检/报告引用。
    """
    kinds = list(kinds) if kinds else list(THEME_IMPL)
    sizes = [tuple(s) for s in (sizes or SIZES)]
    out = Path(out_dir).expanduser()
    if not out.is_absolute():
        out = ROOT / out
    out.mkdir(parents=True, exist_ok=True)
    paths: list[str] = []
    timing_file = out / "_timings.json"
    try:                                      # 上次实测耗时（跳过重编码时沿用）
        old_timings: dict[str, float] = {k: float(v) for k, v in
                                         json.loads(timing_file.read_text(encoding="utf-8")).items()}
    except (OSError, ValueError, TypeError):
        old_timings = {}
    timings: dict[str, float] = {}
    info: list[dict] = []
    for kind in kinds:
        theme = THEME_IMPL.get(kind)
        if theme is None:
            raise ValueError(f"不认识的主题：{kind}（可选 {list(THEME_IMPL)}）")
        for (w, h) in sizes:
            name = f"{kind}_{w}x{h}.mp4"
            dst = out / name
            if dst.exists() and dst.stat().st_size > 4096 and not force:
                paths.append(str(dst))
                timings[name] = old_timings.get(name, 0.0)
                info.append({"path": str(dst), "seconds": seconds, "encode_s": 0.0,
                             "size_kb": round(dst.stat().st_size / 1024, 1),
                             "quad": f"{w}x{h}"})
                continue
            r = _encode(kind, theme, w=w, h=h, seconds=seconds, out=dst)
            paths.append(r["path"])
            timings[name] = r["encode_s"]
            info.append(r)
    try:
        timing_file.write_text(json.dumps(timings, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    generate.last_timings = timings          # type: ignore[attr-defined]
    generate.last_info = info                # type: ignore[attr-defined]
    return paths


generate.last_timings = {}                   # type: ignore[attr-defined]
generate.last_info = []                      # type: ignore[attr-defined]


# ---------------------------------------------------------------- 联系表（自检）

def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in ("MiSans-Semibold.otf", "MiSans-Medium.otf", "LXGWWenKai-Regular.ttf"):
        p = FONTS / name
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size)
            except OSError:
                continue
    return ImageFont.load_default()


def _frame_at(video: Path, at: float, w: int, h: int) -> Image.Image:
    cmd = [FFMPEG, "-v", "error", "-nostdin", "-ss", f"{at:.2f}", "-i", str(video),
           "-frames:v", "1", "-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase,"
                                    f"crop={w}:{h}", "-f", "image2pipe", "-vcodec", "png", "-"]
    r = subprocess.run(cmd, capture_output=True, timeout=60)
    import io
    return Image.open(io.BytesIO(r.stdout)).convert("RGB")


def contact_sheet(paths: list[str], out_path: str, *, cols: int = 4,
                  cell: tuple[int, int] = (270, 480), at: float = 0.45,
                  timings: dict[str, float] | None = None) -> str:
    """每段抽一帧拼成联系表（带主题名/耗时标签），给报告与人工审看用。"""
    paths = [p for p in paths if Path(p).exists()]
    if not paths:
        raise ValueError("没有可用的素材")
    rows = math.ceil(len(paths) / cols)
    cw, ch = cell
    pad, label_h = 12, 34
    W = cols * cw + (cols + 1) * pad
    H = rows * (ch + label_h) + (rows + 1) * pad
    sheet = Image.new("RGB", (W, H), (14, 16, 20))
    d = ImageDraw.Draw(sheet)
    f_small = _font(16)
    f_label = _font(18)
    timings = timings if timings is not None else (getattr(generate, "last_timings", {}) or {})
    for i, p in enumerate(paths):
        r, c = divmod(i, cols)
        x = pad + c * (cw + pad)
        y = pad + r * (ch + label_h + pad)
        try:
            fr = _frame_at(Path(p), _probe_duration(Path(p)) * at, cw, ch)
        except Exception:
            fr = Image.new("RGB", (cw, ch), (40, 40, 44))
        sheet.paste(fr, (x, y))
        d.rectangle([x, y, x + cw - 1, y + ch - 1], outline=(70, 76, 88))
        name = Path(p).stem
        sec = timings.get(Path(p).name, 0.0)
        d.text((x + 4, y + ch + 6), name[:26], font=f_small, fill=(226, 232, 240))
        d.text((x + 4, y + ch + 6 + 18), f"生成 {sec:.1f}s", font=f_small,
               fill=(150, 200, 230) if sec else (140, 148, 160))
    d.text((pad, 4), f"koubo.brollgen · {len(paths)} 段 · 抽帧 {at:.0%} 处",
           font=f_label, fill=(190, 200, 214))
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out, quality=92)
    return str(out)


def _probe_duration(p: Path) -> float:
    cmd = [FFMPEG.replace("ffmpeg", "ffprobe"), "-v", "error", "-show_entries",
           "format=duration", "-of", "default=nw=1:nk=1", str(p)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return float((r.stdout or "0").strip() or 0) or 2.0
    except (ValueError, subprocess.TimeoutExpired):
        return 2.0


def preview(kind: str, *, w: int = 1080, h: int = 1920, seconds: float = 10.0,
            at: float = 0.45) -> Image.Image:
    """渲染单帧（不编码），调试观感 / 自检出图用。"""
    import zlib
    theme = THEME_IMPL[kind]
    fw = max(2, (w // theme.rf) // 2 * 2)
    fh = max(2, (h // theme.rf) // 2 * 2)
    rng = np.random.default_rng(zlib.crc32(f"{kind}|{w}|{h}".encode()) & 0x7FFFFFFF)
    ctx = Ctx(w=w, h=h, fw=fw, fh=fh, seconds=seconds,
              frames=max(2, int(round(seconds * FPS))), rng=rng)
    if hasattr(theme, "_params"):
        theme._params = None
    rgb = theme.render(ctx, max(0.0, min(seconds - 1e-3, seconds * at)))
    img = Image.frombytes("RGB", (ctx.fw, ctx.fh), _finish(rgb, ctx))
    return img.resize((w, h), Image.LANCZOS)


def _print(msg: str = "") -> None:
    print(msg, flush=True)


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="koubo.brollgen", description="生成抽象 B-roll 兜底素材")
    ap.add_argument("--kinds", nargs="*", default=None)
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--selftest", action="store_true", help="全 6 主题 × 2 画幅 + 联系表")
    args = ap.parse_args(argv)
    if args.selftest:
        t0 = time.perf_counter()
        paths = generate(out_dir=args.out, seconds=args.seconds, force=args.force)
        total = time.perf_counter() - t0
        for name, sec in (generate.last_timings or {}).items():   # type: ignore[attr-defined]
            _print(f"  {name:<32} {sec:5.1f}s")
        sheet = Path(ROOT / "projects" / "_selftest" / "stock" / "_generated-sheet.png")
        contact_sheet(paths, str(sheet))
        _print(f"共 {len(paths)} 段，总耗时 {total:.1f}s，联系表 → {sheet}")
        return 0
    t0 = time.perf_counter()
    paths = generate(args.kinds, out_dir=args.out, seconds=args.seconds, force=args.force)
    for name, sec in (generate.last_timings or {}).items():       # type: ignore[attr-defined]
        _print(f"  {name:<32} {sec:5.1f}s")
    _print(f"生成 {len(paths)} 段，耗时 {time.perf_counter() - t0:.1f}s → {paths[0].rsplit('/', 1)[0]}")
    return 0


if __name__ == "__main__":                        # pragma: no cover
    raise SystemExit(main())
