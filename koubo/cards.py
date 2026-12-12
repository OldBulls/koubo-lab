"""口播工坊 —— 卡片视觉引擎：把「模板 + 数据 + 风格」渲染成透明 PNG 叠加层。

设计要点
--------
* 20 个模板：title / keypoint / stat / quote / steps / compare / terminal /
  chapter / bullets / lower-third / cta / warning（v1）
  + metric / timeline / proscons / myth / definition / flow / tagcloud / bignum-bg（v2），
  全部走同一套视觉系统（assets/cards/cards.css + cards.js），材质由
  ``config.STYLES[key].card_theme`` 决定（glass / paper / neon / bold），
  配色由 ``accent`` / ``text`` 派生。
* 动画友好：每张卡的画布四周留 ``BLEED`` 的透明外扩（raw_margin ≥ 40 设备像素），
  面板类卡片自带半透明底板 + 描边，不做整块满幅实底；``bignum-bg`` 是唯一的
  「背景层」，模板级 ``anim_safe=False``（不适合缩放类动画）。
* 出图：headless Chrome（``config.CHROME``），``--default-background-color=00000000``
  透明底 + DSF 2 超采样，PIL 按 alpha 裁掉多余透明边并缩放到 ``width``。
* 中文断行：页面内用 ``Intl.Segmenter`` 按词折行（每个词 nowrap），标点跟随相邻词，
  绝不把词切碎；字号自适应二分逼近，极端情况才截断，保证「不出画、不压字」。
* 速度：常驻一个 Chrome（CDP over websocket-client），单张实测 ≈0.35s。
* 「会动」的两条中间态通道（不引入 Remotion / 视频模型 / 新依赖，只靠
  "同一张卡渲多帧 PNG，ffmpeg 按时间切帧叠加"）：
  - ``data.active``（steps / flow / bullets / timeline / proscons）：逐条点亮。
    当前条全不透明 + 强调色序号 + 高亮背景条 + 轻微位移；未到 0.42；已过 0.78。
    三态只改 color / opacity / transform / 伪元素，**不碰盒模型**，多帧叠起来不抖。
  - ``data.partial``（stat / metric）：数字滚动。``partial < 1`` 时数字按比例滚到
    中间值，最终值做"隐形宽度尺"把槽位撑住，中间值在槽内居中 → 槽位/单位/label/note
    一动不动。``partial=1``（默认）走的还是原来的 HTML，逐像素一致。

用法
----
>>> from koubo.cards import render_card, render_frames, list_templates, template_schema
>>> render_card("keypoint", {"kicker": "要点 01", "text": "剪辑可以**代码化**。"},
...             width=880, style_key="knowledge", out_path="card.png")
>>> render_frames("steps", data, width=880, style_key="knowledge",
...               out_dir="frames/", variants=[{"active": 0}, {"active": 1}])

自检
----
``./.venv/bin/python -m koubo.cards --selftest``
"""
from __future__ import annotations

import argparse
import atexit
import base64
import html
import io
import json
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from koubo import config

# ---------------------------------------------------------------- 常量

ROOT = config.ROOT
ASSETS = config.ASSETS
CARD_DIR = ASSETS / "cards"
TEMPLATE_DIR = CARD_DIR / "templates"
SELFTEST_DIR = config.WORKSPACE / "_selftest" / "cards"

DEFAULT_WIDTH = 880
WIDTH_MIN, WIDTH_MAX = 320, 2000
BASE_WIDTH = 880          # CSS 设计基准宽度
BLEED = 120               # 阴影/发光留白（CSS px）：玻璃卡 72px 模糊的实际外扩约 108px，80 会被切
VIEWPORT_H = 1000         # 初始视口高度（CSS px），不够会自动加高重拍一次
DSF = 2                   # 设备像素比：2x 超采样后缩回 width，边缘更干净
MAX_CARD_H = 1180         # 单张卡片允许的最大高度（CSS px）
THEMES = ("glass", "paper", "neon", "bold")
THEME_CN = {"glass": "毛玻璃", "paper": "纸感", "neon": "霓虹", "bold": "大字报"}
TEMPLATE_ORDER = [
    # v1（前 12 个，顺序不动：webui / 发布包可能按位置取）
    "title", "keypoint", "stat", "quote", "steps", "compare",
    "terminal", "chapter", "bullets", "lower-third", "cta", "warning",
    # v2 新增 8 个（覆盖口播里剩下的表达：单指标 / 时间线 / 值不值 / 误区 /
    # 术语定义 / 流程 / 关键词云 / 巨字背景层）
    "metric", "timeline", "proscons", "myth",
    "definition", "flow", "tagcloud", "bignum-bg",
    # v4 新增 6 个（单数字冲击 / 图文并排 / 可执行清单 / 价格对比 / 金句 / 滚动关键词）
    "number-hero", "split-media", "checklist", "stat-pair", "quote-card", "ticker",
]

# 卡片分组（contact sheet 分节 + 报告的「哪类表达用哪张卡」）
TEMPLATE_GROUPS = [
    ("v1 · 基础 12", TEMPLATE_ORDER[:12]),
    ("v2 · 新增 8", TEMPLATE_ORDER[12:20]),
    ("v4 · 新增 6", TEMPLATE_ORDER[20:]),
]

# 模板级「不适合缩放类动画（pop/scale）」标记：消费方（动效/合成）读这里。
#   * bignum-bg 是背景层，本身占满画面一侧，放大缩小只会穿帮；
#   * 其余模板都是"独立信息卡"，fade / rise / slide / pop / wipe 都可以；
#   * 另有一层"整块满幅实底"判断在 theme（bold 大字报）上，见 animation_flags()。
ANIM_SAFE: dict[str, bool] = {"bignum-bg": False}

# 自检用的（style_key, theme）：每个材质挑一个最能体现它的配色
SELFTEST_STYLES = {
    # 材质矩阵是"同内容 × 四材质"的回归测试，必须显式 @theme 锁死材质，
    # 否则会被 THEME_PLAN 按模板改掉（那就不是矩阵了）。
    "glass": "knowledge@glass",
    "paper": "minimal@paper",
    "neon": "news@neon",
    "bold": "sales@bold",
}

_WARNINGS: list[str] = []


def warnings() -> list[str]:
    """渲染过程中收集到的降级/告警（自检会打印）。"""
    return list(_WARNINGS)


# ---------------------------------------------------------------- 颜色工具

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _rgb(color: str) -> tuple[int, int, int]:
    m = _HEX_RE.match(str(color).strip())
    if not m:
        return (255, 255, 255)
    h = m.group(1)
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _hex(rgb: tuple[float, float, float]) -> str:
    return "#{:02X}{:02X}{:02X}".format(*(max(0, min(255, round(c))) for c in rgb))


def _rgba(color: str, alpha: float) -> str:
    r, g, b = _rgb(color)
    return f"rgba({r},{g},{b},{alpha:.3f})"


def _mix(a: str, b: str, t: float) -> str:
    ra, rb = _rgb(a), _rgb(b)
    return _hex(tuple(ra[i] + (rb[i] - ra[i]) * t for i in range(3)))


def _blend(fg: str, alpha: float, bg: str) -> str:
    return _mix(bg, fg, alpha)


# 中性色偏色幅度：3-8 点。低于 3% 看不出来，高于 8% 就成了"第二个品牌色"。
NEUTRAL_TINT = 0.055


def _chroma(color: str) -> float:
    r, g, b = _rgb(color)
    return (max(r, g, b) - min(r, g, b)) / 255.0


def _is_neutral(color: str) -> bool:
    """近纯白 / 近纯黑 / 近无彩 —— 这些才是要往品牌色偏的"死中性色"。"""
    lum = _rel_lum(color)
    return lum > 0.86 or lum < 0.012 or _chroma(color) < 0.04


def _tint_neutral(color: str, accent: str, amount: float = NEUTRAL_TINT) -> str:
    """把接近 #FFF / #000 的中性色往品牌色偏 ``amount``（默认 5.5%）。

    设计准则：整套视觉里不存在纯白纯黑；纸白/墨黑都要带一点品牌色的体温。
    已经带彩的颜色原样返回（不重复染色）。
    """
    if not color:
        return color
    if not _is_neutral(color):
        return color
    return _mix(color, accent, amount)


def _rel_lum(color: str) -> float:
    def ch(c: float) -> float:
        c = c / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = _rgb(color)
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast(a: str, b: str) -> float:
    la, lb = _rel_lum(a), _rel_lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_contrast(color: str, bg: str, target: float = 4.5) -> str:
    """把 color 往「远离 bg」的方向推，直到对比度达标（WCAG）。

    注：不能只看背景亮度决定压深还是提亮——亮色块（如 #FF5C8A）上白字只有 3:1，
    反而压深才够，所以这里比较两个方向的"天花板"再选。
    """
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
    # 两个方向都到不了目标就取天花板更高的那端
    return "#000000" if dark_head >= light_head else "#FFFFFF"


def _readable_on(bg: str, target: float = 4.5) -> str:
    """在 bg 上挑一个够对比的文字色（白/黑/深墨/米白）。"""
    cands = ["#FFFFFF", "#0B0F16", "#14110D", "#F7F4EC"]
    ranked = sorted(cands, key=lambda c: -contrast(c, bg))
    for c in ranked:
        if contrast(c, bg) >= target:
            return c
    return ranked[0]


# ---------------------------------------------------------------- 文件资源

_CACHE: dict[str, tuple[float, str]] = {}
_CACHE_LOCK = threading.Lock()


def _asset(rel: str) -> str:
    path = CARD_DIR / rel
    with _CACHE_LOCK:
        key = str(path)
        try:
            mtime = path.stat().st_mtime
        except OSError as exc:  # pragma: no cover
            raise RuntimeError(f"缺少卡片资源 {path}") from exc
        hit = _CACHE.get(key)
        if hit and hit[0] == mtime:
            return hit[1]
    text = path.read_text(encoding="utf-8")
    with _CACHE_LOCK:
        _CACHE[str(path)] = (mtime, text)
    return text


_IMG_CACHE: dict[str, str] = {}


def inline_image(src: Any) -> str:
    """把 split-media 的图片变成可内联的 URL。

    headless Chrome 读的是临时目录里的 HTML（file:// 沙箱），远端地址根本取不到，
    所以本地位图一律读成 base64 data URI；``data:`` 原样放行；空值返回 ""。
    找不到文件就返回 "" —— 模板会走"无图"分支，正文独占整宽，不会渲染出一张破图。
    """
    raw = str(src or "").strip()
    if not raw:
        return ""
    if raw.startswith("data:"):
        return raw
    if raw.startswith(("http://", "https://")):
        return raw
    path = Path(raw)
    if not path.is_absolute():
        path = (config.ROOT / raw)
    if not path.is_file():
        return ""
    key = str(path.resolve())
    hit = _IMG_CACHE.get(key)
    if hit is not None:
        return hit
    suffix = path.suffix.lower()
    mime = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    }.get(suffix)
    if not mime:
        return ""
    try:
        blob = base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError:
        return ""
    url = f"data:{mime};base64,{blob}"
    if len(_IMG_CACHE) > 24:          # 单进程跑一整条片子也不会把内存吃满
        _IMG_CACHE.clear()
    _IMG_CACHE[key] = url
    return url


_GRAIN = (
    "url(\"data:image/svg+xml;charset=utf-8,"
    "%3Csvg xmlns='http://www.w3.org/2000/svg' width='160' height='160'%3E"
    "%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.85' numOctaves='3' stitchTiles='stitch'/%3E"
    "%3CfeColorMatrix type='saturate' values='0'/%3E%3C/filter%3E"
    "%3Crect width='160' height='160' filter='url(%23n)' opacity='0.6'/%3E%3C/svg%3E\")"
)


# ---------------------------------------------------------------- 风格/材质
_BG_ASSUMED = "#1B1240"   # 测试底 #0F172A→#2B1055 的中值，用于透明度叠加后的对比度推算


def resolve_style(style_key: str | None) -> tuple[config.Style, str]:
    """解析 ``style_key``，返回 (Style, theme)。

    额外语法（可选，方便用四种材质跑同一套配色）：
      * ``"knowledge@neon"`` —— 用 knowledge 的配色，强制 neon 材质；
      * ``"neon"`` / ``"bold"`` —— 直接当材质名，配色取默认风格。
    """
    key = (style_key or "knowledge").strip()
    theme = None
    if "@" in key:
        key, theme = key.split("@", 1)
    key = key or "knowledge"
    if key in THEMES and key not in config.STYLES:
        theme, key = key, "knowledge"
    style = config.resolve_style(key)
    if theme not in THEMES:
        theme = style.card_theme if style.card_theme in THEMES else "glass"
    return style, theme


# ---------------------------------------------------------------- 材质配比（v4）

# 设计准则 3：**默认毛玻璃**是 AI 味最重的 tell 之一 —— 26 张卡全挂一层半透明磨砂，
# 视频看起来像一叠 PPT 组件。这里给每个模板指定一个默认材质，glass 只留 10/26 = 38.5%，
# 其余走 paper（实底纸感）/ bold（大字报色块）/ neon（霓虹描边）。
#
# 语义分工：
#   glass —— 要"浮在画面上"的知识型信息卡（要点、引用、指标、术语、图卡、清单）
#   paper —— 要"被读到"的编辑型卡片（章节、清单、步骤、流程、值不值、关键词、人名条）
#   bold  —— 要"砸出来"的单点（数字、价格对比、避坑、关注引导、单数字英雄）
#   neon  —— 要"氛围"的界面型卡片（终端、误区对撞、滚动条、巨字背景层）
THEME_PLAN: dict[str, str] = {
    # glass 10（38.5%）
    "title": "glass", "keypoint": "glass", "quote": "glass", "compare": "glass",
    "metric": "glass", "timeline": "glass", "definition": "glass",
    "split-media": "glass", "checklist": "glass", "quote-card": "glass",
    # paper 8
    "chapter": "paper", "bullets": "paper", "steps": "paper", "flow": "paper",
    "proscons": "paper", "tagcloud": "paper", "lower-third": "paper",
    "number-hero": "paper",
    # bold 4
    "stat": "bold", "stat-pair": "bold", "warning": "bold", "cta": "bold",
    # neon 4
    "terminal": "neon", "myth": "neon", "ticker": "neon", "bignum-bg": "neon",
}

THEME_PLAN_ENV = "KOU BO_CARDS_THEME_PLAN"


def theme_plan_enabled() -> bool:
    """``KOU BO_CARDS_THEME_PLAN=0`` 可一键退回"所有卡都跟风格材质"的旧行为。"""
    return os.environ.get(THEME_PLAN_ENV, "1").strip().lower() not in ("0", "off", "false", "no")


_DATACLASS_DEFAULT_THEME = "glass"


def style_declares_theme(style: config.Style) -> bool:
    """风格是否**显式**声明了自己的材质（目前只有 ``minimal`` 声明成 paper）。

    数据类里 ``card_theme`` 的默认值就是 glass，所以"没写"和"写了 glass"分不开；
    这里的判断是：只要不是默认值，就当成显式声明，整套卡都跟这个材质走。
    """
    return style.card_theme in THEMES and style.card_theme != _DATACLASS_DEFAULT_THEME


def plan_theme(template: str, style: config.Style) -> str:
    """模板的默认材质。

    优先级：``style_key`` 里显式写了 ``@theme`` > 风格显式声明的材质 > 材质配比。
    配比表里没有的模板（外部新增）回落到风格自己的 ``card_theme``。
    """
    if not theme_plan_enabled() or style_declares_theme(style):
        return style.card_theme if style.card_theme in THEMES else "glass"
    return THEME_PLAN.get(template, style.card_theme if style.card_theme in THEMES else "glass")


def theme_mix() -> dict[str, Any]:
    """配比统计（自检 / 报告用）：每种材质几个模板、glass 占比多少。"""
    counts = {t: 0 for t in THEMES}
    for theme in THEME_PLAN.values():
        counts[theme] = counts.get(theme, 0) + 1
    total = sum(counts.values()) or 1
    return {
        "counts": counts,
        "total": total,
        "glass_ratio": round(counts.get("glass", 0) / total, 4),
        "plan": dict(THEME_PLAN),
    }


_FONT_FILES = {
    ("MiSans", 100, 450): "MiSans-Regular.otf",
    ("MiSans", 451, 550): "MiSans-Medium.otf",
    ("MiSans", 551, 750): "MiSans-Semibold.otf",
    ("MiSans", 751, 1000): "MiSans-Heavy.otf",
    ("LXGW WenKai", 100, 1000): "LXGWWenKai-Regular.ttf",
}


def _font_css() -> str:
    """@font-face 直接引用仓库自带字体（MiSans 四档字重 + 霞鹜文楷）。"""
    rules = []
    for (family, lo, hi), filename in _FONT_FILES.items():
        # 字体未随包提供（如 MiSans 许可禁止再分发）时跳过，避免 @font-face 指向不存在文件
        if not (config.FONTS / filename).exists():
            continue
        path = config.FONTS / filename
        if not path.exists():
            continue
        fmt = "opentype" if filename.endswith(".otf") else "truetype"
        url = path.resolve().as_uri()
        rules.append(
            f'@font-face{{font-family:"{family}";src:url("{url}") format("{fmt}");'
            f'font-weight:{lo} {hi};font-style:normal;font-display:block;}}'
        )
    return "\n".join(rules)


def _font_stack(style: config.Style) -> str:
    """字体族：style.sub_font（MiSans）→ Hirigana Sans GB → 系统黑体。"""
    families = []
    if style.sub_font:
        families.append(f'"{style.sub_font}"')
    families += ['"MiSans"', '"Hiragino Sans GB"', '"Heiti SC"', '"STHeiti"', '"Microsoft YaHei"']
    seen, out = set(), []
    for f in families:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return ", ".join(out) + ", sans-serif"


_KAI_STACK = '"LXGW WenKai", "MiSans", "Hiragino Sans GB", serif'


_MONO_STACK = '"SF Mono", "Menlo", "Monaco", "Courier New", "Hiragino Sans GB", monospace'


def is_anim_safe(template: str, data: dict | None = None) -> bool:
    """该模板能否直接上缩放类动画（pop / 缩放进出）。

    优先级：``data.anim_safe``（调用方显式指定）> 模板默认（``ANIM_SAFE`` > True）。
    """
    if isinstance(data, dict) and data.get("anim_safe") is not None:
        return bool(data.get("anim_safe"))
    return ANIM_SAFE.get(template, True)


def animation_flags(template: str, style_key: str = "knowledge",
                    data: dict | None = None) -> dict:
    """给动效/合成层的提示：能不能缩放、有没有整块实底、推荐哪种出入场。

    * ``anim_safe``   —— False 表示「别做 pop / 缩放」，fade / slide / wipe 仍然可以；
    * ``full_bleed``  —— 整块满幅实底（bold 大字报材质），缩放会露出画幅边，建议 fade/wipe；
    * ``scale_safe``  —— anim_safe 且非满幅实底，pop 之类的缩放最安全；
    * ``recommended`` —— 推荐出入场列表（仅建议，不强制）。
    """
    style, theme = resolve_style(style_key)
    full_bleed = theme == "bold"
    safe = is_anim_safe(template, data)
    scale_safe = safe and not full_bleed
    if scale_safe:
        rec = ["fade", "rise", "pop", "wipe", "slide-left", "slide-right", "drift"]
    elif safe:
        rec = ["fade", "rise", "wipe", "slide-left", "slide-right"]
    else:
        rec = ["fade", "wipe"]
    return {
        "template": template,
        "style": style.key,
        "theme": theme,
        "anim_safe": safe,
        "full_bleed": full_bleed,
        "scale_safe": scale_safe,
        "recommended": rec,
    }


def style_tokens(style: config.Style, theme: str, width: int) -> tuple[dict[str, str], dict[str, Any]]:
    """把 Style 翻译成一套 CSS 变量 + 对比度信息（selftest 会核对 ≥4.5:1）。"""
    scale = width / BASE_WIDTH
    accent = _hex(_rgb(style.accent))
    raw_text = _hex(_rgb(style.text))
    bg_from = _hex(_rgb(style.bg_from))
    light_text = _rel_lum(raw_text) > 0.5

    t: dict[str, str] = {}
    info: dict[str, Any] = {"theme": theme, "accent": accent, "panel": "", "text": "", "text2": ""}

    # ---- 每种材质的底色 / 描边 / 投影 / 底板
    if theme == "glass":
        if light_text:
            tint = _mix(bg_from, "#000000", 0.22)
            panel_fill = _rgba(tint, 0.58)
            panel_base = _blend(tint, 0.58, _BG_ASSUMED)
            panel_bg = "none"
            border = _rgba(_tint_neutral("#FFFFFF", accent), 0.26)
            shadow = "0 30px 72px rgba(0,0,0,.45)"
            sheen = _rgba(accent, 0.16)
            bare_bg = (
                f"linear-gradient(100deg, {_rgba(_mix(bg_from, '#000000', .30), .52)} 0%, "
                f"{_rgba(bg_from, .10)} 60%, rgba(0,0,0,0) 90%)"
            )
            border_w = "1px"
            bare_w = "0px"
            bare_border = "transparent"
            bare_shadow = "none"
            text_shadow = "0 2px 3px rgba(0,0,0,.42), 0 14px 40px rgba(0,0,0,.55)"
            kicker_shadow = "0 2px 12px rgba(0,0,0,.5)"
        else:  # 深字 → 浅色磨砂
            panel_base = _mix(_mix(bg_from, "#FFFFFF", 0.42), "#FFFFFF", 0.16)
            panel_fill = _rgba(panel_base, 0.90)
            panel_bg = "none"
            border = _rgba("#101010", 0.18)
            shadow = "0 26px 60px rgba(0,0,0,.34)"
            sheen = _rgba("#FFFFFF", 0.40)
            bare_bg = f"linear-gradient(180deg, {_rgba(panel_base, .94)}, {_rgba(_mix(panel_base, '#000000', .06), .90)})"
            border_w = "1px"
            bare_w = "1px"
            bare_border = border
            bare_shadow = shadow
            text_shadow = "none"
            kicker_shadow = "none"
        panel_bg_css = panel_bg
    elif theme == "paper":
        paper = _mix(bg_from if _rel_lum(bg_from) > 0.55 else "#F6F1E4", "#FFFDF7", 0.55)
        panel_base = paper
        panel_fill = paper
        panel_bg = f"linear-gradient(180deg, {_mix(paper, '#FFFFFF', 0.45)} 0%, {paper} 100%)"
        panel_bg_css = panel_bg
        ink_dark = _tint_neutral("#1B1712", accent, 0.045)
        border = _rgba(ink_dark, 0.18)
        shadow = "0 20px 46px rgba(24,18,8,.30), 10px 12px 0 rgba(24,18,8,.10)"
        sheen = _rgba("#FFFFFF", 0.5)
        bare_bg = panel_bg
        border_w = "1px"
        bare_w = "1px"
        bare_border = border
        bare_shadow = shadow
        text_shadow = "none"
        kicker_shadow = "none"
        t["--ink"] = ink_dark
    elif theme == "neon":
        tint = _mix(bg_from, "#000000", 0.52)
        panel_fill = _rgba(tint, 0.74)
        panel_base = _blend(tint, 0.74, _BG_ASSUMED)
        panel_bg = "none"
        border = _rgba(accent, 0.55)
        shadow = (
            f"0 0 0 1px rgba(0,0,0,.45), 0 0 48px {_rgba(accent, .42)}, "
            "inset 0 0 34px rgba(0,0,0,.35)"
        )
        panel_bg_css = "none"
        sheen = _rgba(accent, 0.12)
        bare_bg = (
            f"linear-gradient(96deg, {_rgba(tint, .58)} 0%, {_rgba(tint, .10)} 60%, rgba(0,0,0,0) 90%)"
        )
        border_w = "1px"
        bare_w = "0px"
        bare_border = "transparent"
        bare_shadow = "none"
        text_shadow = f"0 0 30px {_rgba(accent, .55)}, 0 2px 4px rgba(0,0,0,.65)"
        kicker_shadow = f"0 0 20px {_rgba(accent, .6)}"
    else:  # bold：大字报式实底块 + 墨色结构线，靠 Heavy 字重撑住视频观感
        bright = _rel_lum(accent) > 0.18      # 亮色 accent → 色块底 + 近黑墨字
        if bright:
            slab = accent
            ink = _ensure_contrast(_mix(bg_from, "#000000", 0.55), slab, 7.5)
            if _rel_lum(ink) > 0.42:
                ink = "#12100E"
            # 设计准则 1：结构墨色也要带品牌色体温（纯黑是最刺眼的"死黑"）
            ink = _ensure_contrast(_tint_neutral(ink, slab, 0.07), slab, 7.0)
            deco = ink
            text_c = ink
            on_accent = slab
        else:                                  # 暗色 accent → 深墨底 + 浅字
            slab = _mix(accent, "#000000", 0.16)
            ink = _ensure_contrast(raw_text if light_text else "#F7F4EC", slab, 9.0)
            deco = _ensure_contrast(_mix(accent, "#FFFFFF", 0.78), slab, 5.5)
            text_c = ink
            on_accent = slab
        panel_base = slab
        panel_fill = slab
        panel_bg_css = slab
        t["--ink"] = ink
        t["--bold-shadow"] = "rgba(0,0,0,.55)"
        t["--bold-top-bar"] = ink
        t["--bold-rule"] = ink
        t["--bold-chip-bg"] = ink
        t["--bold-num-color"] = ink          # 数字永远用结构墨色，在色块上最稳
        t["--on-accent"] = on_accent
        t["--bold-hl-bg"] = ink
        t["--bold-hl-color"] = slab
        border = ink
        shadow = "14px 14px 0 var(--bold-shadow)"
        sheen = "transparent"
        bare_bg = slab
        border_w = "3px"
        bare_w = "3px"
        bare_border = ink
        bare_shadow = "14px 14px 0 var(--bold-shadow)"
        text_shadow = "none"
        kicker_shadow = "none"
        t["--hl"] = deco
        t["--hl-shadow"] = "none"

    # ---- 文字色：保证前景/背景 ≥ 4.5:1（材质底板是半透明时按叠加后的实际色算）
    # 设计准则 1：不存在纯白纯黑。所有近白/近黑/无彩的中性色统一往 accent 偏 5.5%，
    # 偏完再复核一次对比度（偏色会挪动亮度，不能让 4.5:1 掉下去）。
    text_c = _ensure_contrast(raw_text if theme != "paper" else (raw_text if not light_text else "#1B1712"),
                              panel_base, 5.2) if theme not in ("bold",) else text_c
    if theme == "paper":
        text_c = _ensure_contrast("#1B1712", panel_base, 9.0)
    text_c = _ensure_contrast(_tint_neutral(text_c, accent), panel_base, 9.0 if theme == "paper" else 5.2)
    text2 = _ensure_contrast(_tint_neutral(_mix(text_c, panel_base, 0.24), accent), panel_base, 4.8)
    text3 = _ensure_contrast(_tint_neutral(_mix(text_c, panel_base, 0.38), accent), panel_base, 4.6)
    accent_ink = _ensure_contrast(accent, panel_base, 4.6)
    line = _rgba(text_c, 0.16)
    panel_fill_strong = _blend(panel_base, 0.95, _BG_ASSUMED)
    # 记号笔底色也必须从 accent 派生（以前是 accent 混 #FFC53D，等于给每张卡塞了第二个色相）
    marker = (_hex(_rgb(style.sub_highlight_color)) if style.sub_highlight_color
              else _mix(accent, _tint_neutral("#FFFFFF", accent), 0.55))
    if theme == "paper":
        t["--hl"] = text_c
        t["--hl-bg"] = _rgba(marker, 0.55)
        t["--hl-shadow"] = "none"
    # 设计准则 4：强调色锁定 —— 一张卡只有一个高饱和色（accent）。
    # warning / myth / proscons 以前各带一个"橙"和"红绿"，是第二个色相；现在全部
    # 退回 accent + 结构（斜纹、删除线、描边、字重）表达语义，不再借外来色相。
    warn_base = accent if theme != "bold" else t.get("--ink", accent)
    warn = _ensure_contrast(warn_base, panel_base, 3.0)
    warn_ink = _ensure_contrast(warn_base, panel_base, 4.6)
    # --neg / --pos 保留为 accent 的同色相别名（老 CSS / 外部调用还在读，不删）
    neg = _ensure_contrast(_mix(accent, text_c, 0.35), panel_base, 4.6)
    pos = accent_ink

    info.update(
        panel=_hex(_rgb(panel_base)),
        text=_hex(_rgb(text_c)),
        text2=_hex(_rgb(text2)),
        accent_ink=_hex(_rgb(accent_ink)),
        ratio_text=round(contrast(text_c, panel_base), 2),
        ratio_text2=round(contrast(text2, panel_base), 2),
        ratio_accent=round(contrast(accent_ink, panel_base), 2),
    )

    radius = int(round((style.card_radius or 40) * scale))
    pad = int(round(56 * scale))
    bleed = int(round(BLEED * scale))

    # ---- 终端配色
    if theme == "paper":
        term_bg = _mix(panel_base, "#000000", 0.05)
        term_bar = _mix(panel_base, "#000000", 0.10)
        term_border = _rgba("#1B1712", 0.22)
        term_text = _ensure_contrast("#1B1712", term_bg, 7.0)
        term_dim = _ensure_contrast(_mix("#1B1712", term_bg, 0.34), term_bg, 4.6)
        term_prompt = _ensure_contrast(_mix(accent, "#000000", 0.35), term_bg, 4.6)
        term_shadow = "0 18px 40px rgba(24,18,8,.28), 8px 8px 0 rgba(24,18,8,.10)"
    elif theme == "bold":
        term_bg = t["--ink"]
        term_bar = _mix(term_bg, panel_base, 0.14)
        term_border = _rgba(panel_base, 0.45)
        term_text = _ensure_contrast(panel_base, term_bg, 5.2)
        term_dim = _ensure_contrast(_mix(panel_base, term_bg, 0.28), term_bg, 4.6)
        term_prompt = term_text
        term_shadow = "10px 10px 0 var(--bold-shadow)"
    else:
        dark_term = _tint_neutral("#05070D" if theme == "glass" else "#03060D", accent, 0.07)
        term_bg = _rgba(dark_term, 0.84 if theme == "glass" else 0.90)
        term_base = _blend(dark_term, 0.84, _BG_ASSUMED)
        term_bar = _rgba(_tint_neutral("#FFFFFF", accent), 0.06)
        term_border = _rgba(accent, 0.30) if theme == "neon" else _rgba(_tint_neutral("#FFFFFF", accent), 0.16)
        term_text = _ensure_contrast(_tint_neutral("#EAF1FB", accent), term_base, 7.0)
        term_dim = _ensure_contrast(_mix(_tint_neutral("#EAF1FB", accent), term_base, 0.30), term_base, 4.6)
        term_prompt = _ensure_contrast(accent, term_base, 4.6)
        term_shadow = "0 24px 60px rgba(0,0,0,.45)"

    t.update({
        # 画布
        "--w": f"{width}px",
        "--s": f"{scale:.5f}",
        "--bleed": f"{bleed}px",
        "--pad": f"{pad}px",
        "--radius": f"{radius}px",
        # 字体
        "--font-sans": _font_stack(style),
        "--font-mono": _MONO_STACK,
        "--font-kai": _KAI_STACK,
        "--kicker-font": _MONO_STACK if theme == "neon" else _font_stack(style),
        # 眉标走"轻"一极（MiSans Regular 档）+ 大字距，与 900 主标题形成权重对撞；
        # neon / bold 需要撑住色块，才留 700。
        "--kicker-weight": "700" if theme in ("neon", "bold") else "400",
        "--kicker-shadow": kicker_shadow,
        # 字号
        "--fs-kicker": f"{round(25 * scale)}px",
        "--fs-h1": f"{round(86 * scale)}px",
        "--fs-lead": f"{round(40 * scale)}px",
        "--fs-body": f"{round(33 * scale)}px",
        "--fs-small": f"{round(25 * scale)}px",
        "--fs-tiny": f"{round(21 * scale)}px",
        # 材质
        "--panel-bg": panel_bg_css,
        "--panel-fill": panel_fill,
        "--panel-border": border,
        "--panel-border-w": border_w,
        "--panel-shadow": shadow,
        "--panel-fill-strong": panel_fill_strong,
        "--bare-bg": bare_bg,
        "--bare-border": bare_border,
        "--bare-border-w": bare_w,
        "--bare-shadow": bare_shadow,
        "--sheen": sheen,
        "--grain": _GRAIN,
        "--ink": _tint_neutral(t.get("--ink", _mix(text_c, panel_base, 0.15)), accent),
        # 设计准则 1 的落点：CSS 里所有"纯白/纯黑"都改成读这两个变量
        "--pure-light": _tint_neutral("#FFFFFF", accent),
        "--pure-dark": _tint_neutral("#000000", accent, 0.07),
        "--card-solid": panel_base,
        "--paper-shade": _mix(panel_base, "#000000", 0.07) if theme == "paper" else _rgba(text_c, 0.055),
        # 文字
        "--text": text_c,
        "--text-2": text2,
        "--text-3": text3,
        "--text-shadow": text_shadow,
        "--line": line,
        # 强调
        "--accent": t.get("--accent", deco if theme == "bold" else accent),
        "--accent-ink": accent_ink,
        "--accent-soft": _rgba(t.get("--accent", accent), 0.14),
        "--accent-line": _rgba(t.get("--accent", accent), 0.42),
        "--accent-glow": _rgba(t.get("--accent", accent), 0.45),
        "--on-accent": _tint_neutral(t.get("--on-accent", _readable_on(t.get("--accent", accent))),
                                     t.get("--accent", accent)),
        "--hl": t.get("--hl", accent_ink),
        "--hl-shadow": t.get("--hl-shadow", f"0 0 26px {_rgba(accent, .35)}"),
        "--hl-bg": t.get("--hl-bg", _rgba(t.get("--hl", accent_ink), 0.30)),
        # 正/负语义色（proscons / myth 用；在亮色块上会往深里推够对比）
        "--neg": neg,
        "--neg-soft": _rgba(neg, 0.14),
        "--neg-line": _rgba(neg, 0.48),
        "--pos": pos,
        "--pos-soft": _rgba(pos, 0.14),
        "--pos-line": _rgba(pos, 0.48),
        # 低透明度"巨字/幽灵字"（bignum-bg 与 chapter 的背景序号）
        "--ghost": _rgba(text_c, 0.11),
        # 流程/云图用的浅色小底
        "--chip-bg": _rgba(text_c, 0.06),
        "--chip-line": _rgba(text_c, 0.16),
        # 结构
        "--cmp-bg": _rgba(text_c, 0.055),
        "--cmp-label": neg,
        "--lt-shadow": "0 16px 40px rgba(0,0,0,.35)" if theme in ("glass", "neon") else ("none" if theme == "bold" else "0 14px 34px rgba(24,18,8,.26)"),
        # 数字/章节
        "--stat-color": text_c if theme != "bold" else t.get("--bold-num-color", text_c),
        "--stat-unit-color": accent_ink if theme != "bold" else t.get("--bold-num-color", text_c),
        "--stat-shadow": f"0 0 34px {_rgba(accent, .28)}" if theme == "neon" else "none",
        "--ch-num-color": "transparent" if theme in ("glass", "neon") else (t.get("--bold-num-color", text_c) if theme == "bold" else text_c),
        "--ch-num-stroke": f"3px {_rgba(accent, .85)}" if theme in ("glass", "neon") else "0px transparent",
        "--ch-num-shadow": f"0 0 42px {_rgba(accent, .40)}" if theme in ("glass", "neon") else "none",
        # 预警
        "--warn": warn,
        "--warn-ink": warn_ink,
        "--warn-glow": _rgba(warn, 0.45),
        # 终端
        "--term-bg": term_bg,
        "--term-bar-bg": term_bar,
        "--term-border": term_border,
        "--term-text": term_text,
        "--term-dim": term_dim,
        "--term-prompt": term_prompt,
        "--term-shadow": term_shadow,
    })
    return t, info


# ---------------------------------------------------------------- 文本处理

_MD_EMPH = re.compile(r"\*\*(.+?)\*\*")


def _inline(text: Any) -> str:
    """转义 + 行内高亮（**词**）+ 换行。"""
    raw = _plain(text)
    out = html.escape(raw, quote=False)
    out = _MD_EMPH.sub(lambda m: f'<span class="hl">{m.group(1)}</span>', out)
    out = out.replace("\n", "<br>")
    return out


_ACCENT_WARNED: set[tuple[str, str]] = set()


def _warn_accent_once(raw: str, word: str) -> None:
    key = (raw[:24], word)
    if key in _ACCENT_WARNED:
        return
    _ACCENT_WARNED.add(key)
    _WARNINGS.append(f"accent_word {word!r} 不在正文里，已按普通文字渲染（{raw[:18]}…）")


def _accented(text: Any, word: Any = None) -> str:
    """行内高亮 + 「强调词」：把 accent_word 包成强调色 + 记号笔底（.hl.hl-mark）。

    走的是**先定位再分别转义**的路子：命中片段单独 esc，前/后段仍走 _inline，
    所以 ``**`` 高亮、换行、HTML 转义都照旧生效；词找不到就退回普通渲染并记一条告警。
    """
    raw = _plain(text)
    if not raw:
        return ""
    word = _plain(word)
    if not word:
        return _inline(raw)
    idx = raw.find(word)
    if idx < 0:
        idx = raw.lower().find(word.lower())
    if idx < 0:
        _warn_accent_once(raw, word)
        return _inline(raw)
    head, hit, tail = raw[:idx], raw[idx:idx + len(word)], raw[idx + len(word):]
    return (
        f'{_inline(head)}<span class="hl hl-mark">{html.escape(hit, quote=False)}</span>'
        f'{_inline(tail)}'
    )


def _plain(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "、".join(_plain(v) for v in value)
    return str(value).strip()


def _s(value: Any) -> str:
    return html.escape(_plain(value), quote=False)


def _initial(name: str) -> str:
    """人名条左侧方块的字符：中文取首字，英文取首字母。"""
    name = _plain(name)
    if not name:
        return "·"
    lead = name.lstrip("@# ").strip()
    if not lead:
        return "·"
    first = lead[0]
    if re.match(r"[A-Za-z]", first):
        word = re.match(r"[A-Za-z]+", lead)
        return (word.group(0)[:2].upper() if word and len(word.group(0)) == 1 else first.upper())
    return first


# ---------------------------------------------------------------- 模板 schema

def _field(type_: str, desc: str, example: Any, *, values: list | None = None, default: Any = None) -> dict:
    d: dict[str, Any] = {"type": type_, "desc": desc, "example": example}
    if values is not None:
        d["values"] = values
    if default is not None:
        d["default"] = default
    return d


def _active_field(desc: str) -> dict:
    """``data.active`` 的 schema 描述（5 个"逐条点亮"模板共用）。"""
    return _field(
        "int",
        f"{desc}。0-based；-1 = 全部正常（默认，与不加这个参数逐像素一致）；"
        "越界自动夹到末条，非法值/缺失按 -1（不点亮）处理",
        1, default=-1,
    )


def _partial_field(desc: str) -> dict:
    """``data.partial`` 的 schema 描述（stat / metric 数字滚动）。"""
    return _field(
        "float",
        f"{desc}，0~1。1 = 最终值（默认，与不加这个参数逐像素一致）；"
        "<1 时数字按比例滚到中间值，数字槽位/单位/label/note 位置不动",
        0.5, default=1.0,
    )


TEMPLATES: dict[str, dict[str, Any]] = {
    "title": {
        "cn": "开篇大字",
        "anchor": "center",
        "required": {"title": _field("str", "主标题；用 **词** 或 accent_word 标出高亮片段", "剪辑不是手艺，是可以被代码化的流程")},
        "optional": {
            "kicker": _field("str", "眉标（英文/短词），全大写更稳", "EP.01 剪辑自动化"),
            "accent_word": _field("str", "要强调的词：强调色 + 记号笔底，必须出现在 title 里", "代码化"),
            "en": _field("str", "英文小标（字距拉开，跟在主标题下面）", "CUT LESS, SHIP MORE"),
            "sub": _field("str", "副标题，一行或两行", "12 分钟搭好你的第一条流水线"),
            "align": _field("enum", "对齐方式", "left", values=["left", "center"], default="left"),
        },
        "sample": {"kicker": "EP.01 剪辑自动化", "title": "剪辑不是手艺，是可以被代码化的流程",
                   "accent_word": "代码化", "en": "CUT LESS, SHIP MORE",
                   "sub": "12 分钟搭好你自己的一条流水线"},
    },
    "keypoint": {
        "cn": "要点卡",
        "anchor": "center",
        "required": {"text": _field("str", "要点正文，2-4 行最佳；**词** 或 accent_word 高亮", "真正拖慢你的不是拍摄，而是字幕、封面、上传这三件重复劳动")},
        "optional": {
            "kicker": _field("str", "眉标（**默认不渲染**：只有显式给值才出，整套卡里建议 ≤1/3 带）", "KEY POINT 01"),
            "accent_word": _field("str", "要强调的词（强调色 + 记号笔底）", "重复劳动"),
            "note": _field("str", "次要信息行（小字，隔一条细线）", "一条口播里最多 3 个要点"),
        },
        "sample": {"text": "真正拖慢你的不是拍摄，而是字幕、封面、上传这三件重复劳动",
                   "accent_word": "重复劳动", "note": "一条口播里最多 3 个要点，多了观众记不住"},
    },
    "stat": {
        "cn": "数字",
        "anchor": "center",
        "required": {
            "items": _field("list[1-3] of {value, label}", "数据项：value 可带单位（% / 倍 / 万），label 是解读", [{"value": "3.2", "label": "倍播放量"}, {"value": "87%", "label": "完播率"}, {"value": "9", "label": "张卡片"}]),
        },
        "optional": {
            "note": _field("str", "底部脚注（来源/口径）", "数据来源：账号后台 30 天均值"),
            "partial": _partial_field("数字滚动进度（count-up 中间帧）"),
        },
        "sample": {"items": [{"value": "3.2", "label": "倍播放量"}, {"value": "87%", "label": "完播率"}, {"value": "9", "label": "张卡片"}], "note": "数据来源：账号后台 30 天均值"},
    },
    "quote": {
        "cn": "引用",
        "anchor": "center",
        "required": {"text": _field("str", "引用正文，2-4 行；**词** 高亮", "剪辑的本质不是审美，是**信息压缩**。")},
        "optional": {
            "who": _field("str", "说话人", "FredTalk"),
            "role": _field("str", "身份补充", "开源口播 Skill"),
        },
        "sample": {"text": "剪辑的本质不是审美，是**信息压缩**。观众只记得住被压缩过的那一句。", "who": "FredTalk", "role": "开源口播 Skill"},
    },
    "steps": {
        "cn": "步骤",
        "anchor": "center",
        "required": {"items": _field("list[2-5] of str", "步骤文案，每步 ≤ 16 字最好", ["写稿：先定一句话结论", "配音：用 TTS 出干声", "字幕：词级时间戳对齐", "卡片：要点自动出图"])},
        "optional": {
            "kicker": _field("str", "眉标（**默认不渲染**：只有显式给值才出，整套卡里建议 ≤1/3 带）", "HOW IT WORKS"),
            "active": _active_field("当前讲到第几步（逐条点亮）"),
        },
        "sample": {"items": ["写稿：先定一句话结论", "配音：用 TTS 出干声", "字幕：词级时间戳对齐", "出片：卡片自动叠上去"]},
    },
    "compare": {
        "cn": "左右对比",
        "anchor": "center",
        "required": {
            "left_label": _field("str", "左栏标签（旧做法）", "以前"),
            "left": _field("str", "左栏文案", "一条片子剪 3 小时"),
            "right_label": _field("str", "右栏标签（新做法）", "现在"),
            "right": _field("str", "右栏文案", "模板跑完只要 8 分钟"),
        },
        "optional": {},
        "sample": {"left_label": "以前", "left": "一条片子手剪 3 小时", "right_label": "现在", "right": "一条命令跑完 8 分钟"},
    },
    "terminal": {
        "cn": "终端命令",
        "anchor": "center",
        "required": {"lines": _field("list of str", "命令行内容；以 $ / ❯ / > 开头的行按「命令」高亮，其余按输出", ["$ koubo run demo --style knowledge", "✓ 12 张卡片已出图", "✓ 字幕已烧录 1080x1920"])},
        "optional": {
            "title": _field("str", "窗口标题", "zsh — koubo-studio", default="zsh"),
            "command": _field("str", "单条命令的简写（等价于 lines 首行）", "koubo render --project demo"),
        },
        "sample": {"title": "zsh — koubo-studio", "lines": ["$ koubo run demo --style knowledge", "✓ 12 张卡片已出图 (transparent png)", "✓ 字幕已烧录 1080x1920", "→ out/demo_douyin.mp4  47.2s"]},
    },
    "chapter": {
        "cn": "章节号",
        "anchor": "center",
        "required": {
            "no": _field("str", "章节号（2 位更好看）", "02"),
            "title": _field("str", "章节标题", "把字幕变成资产"),
        },
        "optional": {
            "label": _field("str", "章节眉标（**默认不渲染**：AI 味 tell，显式给值才出）", "CHAPTER"),
            "total": _field("str", "本期总章节数（配合 counter=True 才显示 02 / 05）", "05"),
            "counter": _field("bool", "是否显示 02 / 05 计数（**默认 False**：数字计数是 AI 味第二 tell）", True),
            "sub": _field("str", "一句话说明", "词级时间戳决定一切"),
        },
        "sample": {"no": "02", "title": "把字幕变成资产", "sub": "词级时间戳决定一切"},
    },
    "bullets": {
        "cn": "清单",
        "anchor": "center",
        "required": {"items": _field("list[3-5] of str", "清单条目，每条 ≤ 14 字最好", ["一个命令出片", "字幕自动对齐", "卡片自动排版", "封面三尺寸"])},
        "optional": {
            "kicker": _field("str", "眉标（**默认不渲染**：只有显式给值才出，整套卡里建议 ≤1/3 带）", "这一套流程里"),
            "active": _active_field("当前讲到第几条（逐条点亮）"),
        },
        "sample": {"items": ["一个命令出片", "字幕自动对齐", "卡片自动排版", "封面三尺寸一次出"]},
    },
    "lower-third": {
        "cn": "下三分之一人名条",
        "anchor": "lower-third",
        "required": {"name": _field("str", "姓名/账号名", "大口")},
        "optional": {
            "role": _field("str", "身份", "AI 口播实验室"),
            "brand": _field("str", "右侧品牌字（小号，可空）", "KOUBO"),
        },
        "sample": {"name": "大口", "role": "AI 口播实验室 / 主理人", "brand": "KOUBO"},
    },
    "cta": {
        "cn": "关注引导",
        "anchor": "bottom",
        "required": {"text": _field("str", "引导语，短促有力", "把剪辑交给代码，**关注**我")},
        "optional": {
            "sub": _field("str", "补充说明", "下一期讲：封面怎么一次出三个尺寸"),
            "btn": _field("str", "按钮文案", "关注", default="关注"),
            "handle": _field("str", "账号名", "@口播工坊"),
        },
        "sample": {"text": "把剪辑交给代码，**关注**我", "sub": "下一期讲：封面怎么一次出三个尺寸", "btn": "关注", "handle": "@口播工坊"},
    },
    "warning": {
        "cn": "警告/避坑",
        "anchor": "center",
        "required": {"text": _field("str", "要避开的坑，2-3 行", "别再用白底纯文本框做叠加层，压字、出画、还糊")},
        "optional": {
            "sub": _field("str", "补充说明", "透明 PNG + 自适应字号，才是能进成片的做法"),
            "label": _field("str", "左上角标签（**默认不渲染**，显式给值才出）", "避坑"),
        },
        "sample": {"text": "别再用白底纯文本框做叠加层", "sub": "压字、出画、还糊——透明 PNG + 自适应字号才是能进成片的做法", "label": "避坑"},
    },
    # ---------------------------------------------------------------- v2 新增
    "metric": {
        "cn": "单指标",
        "anchor": "center",
        "required": {
            "value": _field("str", "主数字（可带单位，会自动拆到单位位）", "3.2"),
            "label": _field("str", "一行解释（1-2 行）", "同一份素材，换个开头，播放量翻三倍"),
        },
        "optional": {
            "unit": _field("str", "单位（倍 / % / 万 / 分钟）", "倍"),
            "kicker": _field("str", "眉标（**默认不渲染**：只有显式给值才出，整套卡里建议 ≤1/3 带）", "数据结论"),
            "note": _field("str", "脚注（来源/口径）", "样本：账号后台最近 30 天"),
            "partial": _partial_field("数字滚动进度（count-up 中间帧）"),
        },
        "sample": {"value": "3.2", "unit": "倍",
                   "label": "同一份素材，换个开头，**播放量**翻三倍", "note": "样本：账号后台最近 30 天，42 条视频"},
    },
    "timeline": {
        "cn": "时间线",
        "anchor": "center",
        "required": {
            "items": _field("list[3-5] of {time, text}", "节点：time 是时刻/阶段，text 是发生了什么",
                            [{"time": "07:40", "text": "写完最后一版稿"},
                             {"time": "07:45", "text": "TTS 出干声并校对"},
                             {"time": "07:52", "text": "字幕与卡片自动对齐"},
                             {"time": "08:00", "text": "片子已经导出"}]),
        },
        "optional": {
            "kicker": _field("str", "眉标（**默认不渲染**：只有显式给值才出，整套卡里建议 ≤1/3 带）", "8 分钟做完一条片子"),
            "orient": _field("enum", "横向 / 纵向（默认按宽度与节点数自动：≥1000 宽且 ≤4 节点走横向）", "auto", values=["auto", "h", "v"], default="auto"),
            "active": _active_field("当前讲到第几个节点（逐条点亮）"),
        },
        "sample": {"items": [
            {"time": "07:40", "text": "写完最后一版稿"},
            {"time": "07:45", "text": "TTS 出干声并校对"},
            {"time": "07:52", "text": "字幕与卡片自动对齐"},
            {"time": "08:00", "text": "片子已经导出"}]},
    },
    "proscons": {
        "cn": "值不值",
        "anchor": "center",
        "required": {
            "left_label": _field("str", "左栏标签（不值 / 缺点）", "不值"),
            "left": _field("list[1-4] of str", "左栏条目", ["一次性买三个软件", "模板改不回原样", "导出还要再压一遍"]),
            "right_label": _field("str", "右栏标签（值 / 优点）", "值"),
            "right": _field("list[1-4] of str", "右栏条目", ["一个命令出片", "字幕咬住每个字", "封面三尺寸一次出"]),
        },
        "optional": {
            "title": _field("str", "顶部标题", "这套模板到底值不值"),
            "active": _active_field("当前讲到第几条（0-based，按「先左栏后右栏」的顺序数）"),
        },
        "sample": {"title": "这套模板到底值不值", "left_label": "不值", "left": ["一次性买三个软件", "模板改不回原样", "导出还要再压一遍"],
                   "right_label": "值", "right": ["一个命令出片", "字幕咬住每个字", "封面三尺寸一次出"]},
    },
    "myth": {
        "cn": "误区",
        "anchor": "center",
        "required": {
            "wrong": _field("str", "被划掉的错误说法（1-2 行）", "字幕越花哨，观众越觉得专业"),
            "right": _field("str", "正确说法（1-2 行）", "字幕只做一件事：让人一眼读完"),
        },
        "optional": {
            "label": _field("str", "左上角标签（**默认不渲染**，显式给值才出）", "误区"),
            "right_label": _field("str", "正解前面那个小标签", "正解", default="正解"),
        },
        "sample": {"label": "误区", "wrong": "字幕越花哨，观众越觉得专业",
                   "right": "字幕只做一件事：让人**一眼读完**", "right_label": "正解"},
    },
    "definition": {
        "cn": "术语定义",
        "anchor": "center",
        "required": {
            "term": _field("str", "词条（中文/英文/中英都行）", "词级时间戳"),
            "text": _field("str", "一句定义（2-4 行）", "每一个字都有自己的开始和结束时间，字幕才能跟着声音逐字点亮。"),
        },
        "optional": {
            "sub": _field("str", "拼音 / 英文 / 读音", "word-level timestamp"),
            "kicker": _field("str", "眉标（**默认不渲染**：只有显式给值才出，整套卡里建议 ≤1/3 带）", "术语"),
        },
        "sample": {"term": "词级时间戳", "sub": "word-level timestamp",
                   "text": "每一个字都有自己的开始和结束时间，字幕才能**跟着声音逐字点亮**。"},
    },
    "flow": {
        "cn": "流程",
        "anchor": "center",
        "required": {"items": _field("list[3-4] of str", "流程节点，每步 ≤ 12 字最好", ["写稿：一句话结论", "配音：TTS 出干声", "字幕：词级对齐", "出片：卡片自动叠"])},
        "optional": {
            "kicker": _field("str", "眉标（**默认不渲染**：只有显式给值才出，整套卡里建议 ≤1/3 带）", "一条命令跑完"),
            "orient": _field("enum", "横向 / 纵向（默认按最长一条自动：>10 字走纵向）", "auto", values=["auto", "h", "v"], default="auto"),
            "active": _active_field("当前讲到第几个节点（逐条点亮）"),
        },
        "sample": {"items": ["写稿：一句话结论", "配音：TTS 出干声", "字幕：词级对齐", "出片：卡片自动叠"]},
    },
    "tagcloud": {
        "cn": "关键词云",
        "anchor": "center",
        "required": {"items": _field("list[3-7] of str", "关键词，第一个最大", ["完播率", "开头三秒", "字幕", "封面", "节奏", "钩子", "复盘"])},
        "optional": {"kicker": _field("str", "眉标（**默认不渲染**：只有显式给值才出，整套卡里建议 ≤1/3 带）", "这一期反复出现")},
        "sample": {"items": ["完播率", "开头三秒", "字幕", "封面", "节奏", "钩子", "复盘"]},
    },
    "bignum-bg": {
        "cn": "巨字背景层",
        "anchor": "center",
        "required": {"text": _field("str", "巨大数字或 1-2 个字（只做气氛，不做信息）", "127")},
        "optional": {
            "sub": _field("str", "一行小注（可空；别和字幕抢位置）", "条视频，一条流水线跑完"),
            "align": _field("enum", "压在哪一侧", "right", values=["left", "right"], default="right"),
        },
        "sample": {"text": "127", "sub": "条视频，一条流水线跑完", "align": "right"},
    },
    # ---------------------------------------------------------------- v4 新增 6 个
    # 覆盖口播里剩下没被满足的六种表达：单数字冲击 / 图文并排 / 可执行清单 /
    # 价格对比 / 金句 / 滚动关键词条。全部与既有 20 个不重复（见 docs/reports/design.md）。
    "number-hero": {
        "cn": "单数字英雄",
        "anchor": "center",
        "required": {
            "value": _field("str", "主数字（可带单位，会自动拆到单位位）；支持中文数字", "三"),
            "label": _field("str", "一句话（1-2 行，说清这个数字意味着什么）", "分钟，够你把一条口播从稿子做到能发"),
        },
        "optional": {
            "unit": _field("str", "单位（分钟 / 倍 / 条 / 元）", "分钟"),
            "note": _field("str", "脚注（可空；别超过一行）", "计时口径：从打开工程到导出成片"),
            "partial": _partial_field("数字滚动进度（count-up 中间帧）"),
        },
        "sample": {"value": "三", "unit": "分钟", "label": "够你把一条口播从稿子做到能发",
                   "note": "计时口径：从打开工程到导出成片"},
    },
    "split-media": {
        "cn": "左图右文",
        "anchor": "center",
        "required": {"text": _field("str", "右侧主文案，1-3 行；**词** 高亮", "素材库不用挑，画面跟着**语义**走")},
        "optional": {
            "image": _field("str", "本地图片路径（png/jpg/webp）；不传 = 无图，正文独占整宽", "projects/demo/assets/shot01.jpg"),
            "side": _field("enum", "图片在左还是在右", "left", values=["left", "right"], default="left"),
            "ratio": _field("str", "图片裁切比例（宽:高）", "4:5"),
            "note": _field("str", "一行脚注", "素材：项目自带的 12 张 B-roll"),
        },
        "sample": {"text": "素材库不用挑，画面跟着**语义**走", "ratio": "4:5",
                   "image": "projects/_selftest/design/assets/_test-shot.jpg",
                   "note": "素材：项目自带的 12 张 B-roll"},
    },
    "checklist": {
        "cn": "可执行清单",
        "anchor": "center",
        "required": {"items": _field("list[2-6] of str", "待办条目，每条 ≤ 14 字最好", ["定一句话结论", "TTS 出干声", "字幕词级对齐", "封面出三个尺寸"])},
        "optional": {
            "title": _field("str", "顶部标题（可空）", "发布前四件事"),
            "active": _active_field("当前勾到第几条（逐条点亮）"),
        },
        "sample": {"items": ["定一句话结论", "TTS 出干声并校对", "字幕按词对齐", "封面出三个尺寸"]},
    },
    "stat-pair": {
        "cn": "两数对比",
        "anchor": "center",
        "required": {
            "before": _field("dict{value,label}", "对比前（原价 / 旧做法 / 上个月）", {"value": "299", "label": "原价", "unit": "元"}),
            "after": _field("dict{value,label}", "对比后（现价 / 新做法 / 这个月）", {"value": "149", "label": "现价", "unit": "元"}),
        },
        "optional": {
            "delta": _field("str", "中间那个差额标记（可空）", "省一半"),
            "note": _field("str", "脚注", "价格口径：单条视频的软件成本"),
            "partial": _partial_field("数字滚动进度（两个数字一起滚）"),
        },
        "sample": {"before": {"value": "299", "label": "以前买三个软件", "unit": "元"},
                   "after": {"value": "149", "label": "现在一套模板", "unit": "元"},
                   "delta": "省一半", "note": "价格口径：单条视频的软件成本"},
    },
    "quote-card": {
        "cn": "金句卡",
        "anchor": "center",
        "required": {"text": _field("str", "金句正文，1-3 行；**词** 高亮", "观众记不住三十秒，只记得住**一句**")},
        "optional": {
            "source": _field("str", "出处（人名 / 账号 / 书名）", "FredTalk"),
            "role": _field("str", "身份补充", "开源口播 Skill"),
            "mark": _field("str", "引号字形（默认中文左双引号）", "“"),
        },
        "sample": {"text": "观众记不住三十秒，只记得住**一句**", "source": "FredTalk", "role": "开源口播 Skill"},
    },
    "ticker": {
        "cn": "滚动关键词条",
        "anchor": "center",
        "required": {"items": _field("list[3-10] of str", "关键词；会横向无缝滚动（首尾相接）", ["完播率", "开头三秒", "字幕", "封面", "节奏", "钩子"])},
        "optional": {
            "progress": _field("float", "滚动进度 0~1（0 = 静止首帧，与不带参数逐像素一致；给 30fps 逐帧渲染用）", 0.35),
        },
        "sample": {"items": ["完播率", "开头三秒", "字幕", "封面", "节奏", "钩子", "复盘"]},
    },
}


def list_templates() -> list[str]:
    """可用模板名（固定顺序，前端可据此建列表）。"""
    return [t for t in TEMPLATE_ORDER if t in TEMPLATES]


def template_schema(template: str) -> dict:
    """返回该模板 data 需要/可选的字段（含示例，前端与 pipeline 用来自检数据）。

    额外带 ``anim_safe``（False = 别做缩放类动画，动效层直接读它）。
    """
    if template not in TEMPLATES:
        raise KeyError(f"未知模板 {template!r}，可用：{', '.join(list_templates())}")
    spec = TEMPLATES[template]
    return {
        "template": template,
        "cn": spec.get("cn", ""),
        "anchor": spec.get("anchor", "center"),
        "width_default": DEFAULT_WIDTH,
        "anim_safe": ANIM_SAFE.get(template, True),
        "required": [{"key": k, **v} for k, v in spec["required"].items()],
        "optional": [{"key": k, **v} for k, v in spec.get("optional", {}).items()],
        "sample": spec.get("sample", {}),
    }


# 所有模板都接受的通用 key（不进 schema 的 required/optional 列表，单独放）
_COMMON_KEYS = {"anim_safe"}


def validate(template: str, data: dict) -> list[str]:
    """校验 data，返回问题列表（空 = 通过）。render_card 会在渲染前调用。"""
    problems: list[str] = []
    if template not in TEMPLATES:
        return [f"未知模板 {template!r}"]
    if not isinstance(data, dict):
        return ["data 必须是 dict"]
    spec = TEMPLATES[template]
    for key in spec["required"]:
        if key not in data or data[key] in (None, "", [], {}):
            problems.append(f"缺少必填 key: {key}")
    for key in data:
        if key not in spec["required"] and key not in spec.get("optional", {}) and key not in _COMMON_KEYS:
            problems.append(f"未知 key: {key}（可用：{', '.join(list(spec['required']) + list(spec.get('optional', {}))) }）")
    return problems


# ---------------------------------------------------------------- 数据 → 模板上下文


_CN_NUM_CHARS = "零〇一二三四五六七八九十百千万亿两"
_CN_NUM_RE = re.compile(rf"^([{_CN_NUM_CHARS}点]+)(.*)$")
_CN_PCT_RE = re.compile(rf"^百分之([{_CN_NUM_CHARS}点]+)(.*)$")


def _split_unit(value: Any) -> tuple[str, str]:
    """把 "3.2" / "87%" / "1,284 万" / "二十分钟" / "百分之八十" 拆成 (数字, 单位)。

    中文数字也要拆：metric 卡把数字放到巨字号、单位自动小一号，
    "二十分钟" 必须排成 二十（大）+ 分钟（小），不能整串当数字撑满。
    """
    raw = _plain(value)
    m = re.match(r"^([+\-−]?[\d.,]+)\s*(.*)$", raw)
    if m:
        return m.group(1), m.group(2).strip()
    m = _CN_PCT_RE.match(raw)
    if m:
        return m.group(1), "%" + m.group(2).strip()
    m = _CN_NUM_RE.match(raw)
    if m and m.group(2).strip():
        return m.group(1), m.group(2).strip()
    return raw, ""


# ---------------------------------------------------------------- 动效中间态：active / partial

# 三态 class（只在 card 带 is-live 时出现在模板上；active=-1 时一个都不加，
# 所以"最终态"的 DOM / CSS 级联与加动效之前完全一样）
STATE_ON = "is-on"
STATE_PAST = "is-past"
STATE_TODO = "is-todo"

_ACTIVE_WARNED: set[str] = set()


def _warn_once(scope: str, msg: str) -> None:
    if scope in _ACTIVE_WARNED:
        return
    _ACTIVE_WARNED.add(scope)
    _WARNINGS.append(msg)


def active_index(data: dict, n: int, *, template: str = "") -> int:
    """把 ``data.active`` 解析成 0-based 行号；-1 = 不点亮（全部正常）。

    兜底规则（越界/缺失/脏值都不许炸，也不许渲染出一张"全灭"的卡）：
      * 缺失 / None / bool / 非数字 / NaN / < 0 → -1（当作最终态）；
      * 小数按 floor 取整（2.7 → 2），方便调用方直接喂时间轴算出来的浮点数；
      * >= n → 夹到 n-1（讲完了 = 停在最后一条），并记一条告警。
    """
    if not isinstance(data, dict) or n <= 0:
        return -1
    raw = data.get("active")
    if raw is None or isinstance(raw, bool):
        return -1
    try:
        val = float(raw)
    except (TypeError, ValueError):
        _warn_once(f"active-bad:{template}:{raw!r}",
                   f"{template}: data.active={raw!r} 不是数字，按 -1（不点亮）渲染")
        return -1
    if val != val or val < 0:            # NaN / 负数
        return -1
    idx = int(val)
    if idx >= n:
        _warn_once(f"active-clamp:{template}:{n}",
                   f"{template}: data.active={raw!r} 越界（共 {n} 条），已夹到末条 {n - 1}")
        return n - 1
    return idx


def _states(n: int, active: int) -> list[str]:
    """每一条的三态 class 列表；active<0 时全是空串（= 不加 class）。"""
    if active < 0 or n <= 0:
        return [""] * n
    return [STATE_ON if i == active else (STATE_PAST if i < active else STATE_TODO)
            for i in range(n)]


def _live_flag(active: int) -> str:
    return "1" if active >= 0 else ""


def partial_value(data: dict) -> float:
    """``data.partial`` → [0,1]；缺失/脏值/1 都表示"最终态"。"""
    if not isinstance(data, dict):
        return 1.0
    raw = data.get("partial")
    if raw is None or isinstance(raw, bool):
        return 1.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 1.0
    if val != val:                        # NaN
        return 1.0
    return max(0.0, min(1.0, val))


_NUM_FMT_RE = re.compile(r"^([+\-−]?)(\d[\d,]*(?:\.\d+)?)(.*)$", re.S)


def scale_num(num: Any, partial: float) -> str:
    """把数字串按 ``partial`` 滚到一个中间值，单位/千分位/小数位风格原样保留。

    * ``"3.2"`` partial=.5   → ``"1.6"``（小数位不变）
    * ``"87%"`` partial=.25  → ``"22%"`
    * ``"1,284.6"`` partial=.5 → ``"642.3"``（千分位风格跟着走：整数部分 ≥1000 才加逗号）
    * 中文数字（"二十"）/ 破折号等拆不出阿拉伯数字的，原样返回（没有中间态可滚）。
    """
    raw = _plain(num)
    if partial >= 1.0 or not raw:
        return raw
    m = _NUM_FMT_RE.match(raw)
    if not m:
        return raw
    sign, digits, tail = m.group(1), m.group(2), m.group(3)
    grouped = "," in digits
    plain = digits.replace(",", "")
    try:
        target = float(plain)
    except ValueError:
        return raw
    ndec = len(plain.split(".", 1)[1]) if "." in plain else 0
    value = target * max(0.0, min(1.0, partial))
    if ndec:
        body = f"{value:,.{ndec}f}" if grouped else f"{value:.{ndec}f}"
    else:
        iv = int(round(value))
        body = f"{iv:,}" if grouped else str(iv)
    return sign + body + tail


def countup_markup(final_html: str, live: str) -> str:
    """数字滚动的最小 HTML：隐形宽度尺（最终值）撑住槽位，中间值在槽里居中。

    ``cu-ghost`` 只占位（visibility:hidden），所以**字号自适应、单位、label、note
    的位置全部按"最终值"算**，中间帧不会因为位数变少而整体抽动；
    ``cu-live`` 绝对定位 + text-align:center，数字自己的 bbox 中心恒在槽心。
    """
    return (
        '<span class="cu-slot"><span class="cu-ghost" aria-hidden="true">'
        f"{final_html}"
        f'</span><span class="cu-live">{_s(live)}</span></span>'
    )


def _ctx(template: str, data: dict, *, width: int = DEFAULT_WIDTH) -> dict:
    data = data or {}
    if template == "title":
        return {
            "kicker": _s(data.get("kicker")),
            "title_html": _accented(data.get("title"), data.get("accent_word")),
            "en": _s(data.get("en")),
            "sub": _s(data.get("sub")),
            "sub_html": _inline(data.get("sub")),
            "center": str(data.get("align", "left")).lower() == "center",
        }
    if template == "keypoint":
        return {
            # 设计准则 3：kicker 默认不渲染（AI 味第一 tell）；显式给了才出
            "kicker": _s(data.get("kicker")),
            "text_html": _accented(data.get("text"), data.get("accent_word")),
            "note": _s(data.get("note")),
            "note_html": _inline(data.get("note")),
        }
    if template == "stat":
        partial = partial_value(data)
        raw_items = data.get("items") or []
        if isinstance(raw_items, dict):
            raw_items = [raw_items]
        items = []
        for it in list(raw_items)[:3]:
            if isinstance(it, dict):
                value, label = _plain(it.get("value")), _plain(it.get("label"))
                unit = _plain(it.get("unit"))
            else:
                value, label, unit = _plain(it), "", ""
            m = re.match(r"^([+\-−]?[\d.,]+)\s*(.*)$", value)
            if m:
                num, auto_unit = m.group(1), m.group(2)
            else:
                num, auto_unit = value, ""
            num_html = _s(num)
            live = scale_num(num, partial)
            if partial < 1.0 and live != num:
                num_html = countup_markup(num_html, live)
            items.append({
                "num_html": num_html,
                "unit": unit or auto_unit,
                "label_html": _inline(label),
            })
        if not items:
            items = [{"num_html": "—", "unit": "", "label_html": ""}]
        return {"items": items, "count": str(len(items)), "note": _s(data.get("note"))}
    if template == "quote":
        return {
            "text_html": _inline(data["text"]),
            "who": _s(data.get("who")),
            "role": _s(data.get("role")),
        }
    if template == "steps":
        items = [_plain(x) for x in (data.get("items") or []) if _plain(x)]
        items = items[:6]
        active = active_index(data, len(items), template=template)
        states = _states(len(items), active)
        return {
            "kicker": _s(data.get("kicker")),
            "live": _live_flag(active),
            "items": [
                {
                    "no": f"{i + 1:02d}",
                    "text_html": _inline(txt),
                    "line": i < len(items) - 1,      # 最后一条不画连接线
                    "cls": states[i],
                }
                for i, txt in enumerate(items)
            ],
        }
    if template == "compare":
        return {
            "left_label": _s(data.get("left_label")),
            "left_html": _inline(data.get("left")),
            "right_label": _s(data.get("right_label")),
            "right_html": _inline(data.get("right")),
        }
    if template == "terminal":
        lines = data.get("lines")
        if isinstance(lines, str):
            lines = lines.splitlines()
        lines = [_plain(x) for x in (lines or []) if _plain(x)]
        cmd = _plain(data.get("command"))
        if cmd:
            lines = [("$ " + cmd)] + lines
        norm = []
        for txt in lines[:9]:
            m = re.match(r"^\s*([$❯›>])\s*(.*)$", txt)
            if m:
                norm.append({"kind": "cmd", "prompt": m.group(1), "text_html": _inline(m.group(2))})
            else:
                norm.append({"kind": "out", "prompt": "", "text_html": _inline(txt)})
        return {"title": _s(data.get("title") or "zsh"), "lines": norm}
    if template == "chapter":
        no = _plain(data.get("no"))
        total = _plain(data.get("total"))
        # 设计准则 3：「02 / 05」这种计数是 AI 味第二 tell —— 默认不渲染，
        # 只有 data.counter=True 时才带（老数据里传了 total 也不会自动变成计数）。
        counter = data.get("counter")
        counter = counter is True or str(counter).strip().lower() in ("1", "true", "yes", "on")
        return {
            "label": _s(data.get("label")),
            "no": _s(no),
            "no_bg": _s(no.lstrip("0") or no or "·"),
            "count": _s(f"{no} / {total}" if (counter and total) else (no if counter else "")),
            "title_html": _inline(data["title"]),
            "sub": _s(data.get("sub")),
            "sub_html": _inline(data.get("sub")),
        }
    if template == "bullets":
        items = [_plain(x) for x in (data.get("items") or []) if _plain(x)][:6]
        active = active_index(data, len(items), template=template)
        states = _states(len(items), active)
        return {
            "kicker": _s(data.get("kicker")),
            "live": _live_flag(active),
            "items": [{"text_html": _inline(txt), "cls": states[i]}
                      for i, txt in enumerate(items)],
        }
    if template == "lower-third":
        name = _plain(data.get("name"))
        return {
            "name": _s(name),
            "initial": _s(_initial(name)),
            "role": _s(data.get("role")),
            "brand": _s(data.get("brand")),
        }
    if template == "cta":
        return {
            "text_html": _inline(data["text"]),
            "btn": _s(data.get("btn") or "关注"),
            "handle": _s(data.get("handle")),
            "sub": _s(data.get("sub")),
            "sub_html": _inline(data.get("sub")),
        }
    if template == "warning":
        return {
            "label": _s(data.get("label")),
            "text_html": _inline(data["text"]),
            "sub": _s(data.get("sub")),
            "sub_html": _inline(data.get("sub")),
        }
    if template == "metric":
        partial = partial_value(data)
        num, auto_unit = _split_unit(data.get("value"))
        unit = _plain(data.get("unit")) or auto_unit
        num_html = _s(num)
        live_num = scale_num(num, partial)
        if partial < 1.0 and live_num != num:
            num_html = countup_markup(num_html, live_num)
        # 中文数字是方块字，同样宽度比阿拉伯数字"重"得多：目标宽度和字号上限都退一档，
        # 免得"二十"两个字撑成一堵墙（阿拉伯数字仍然按 62% 卡片宽铺满）。
        cjk_num = bool(re.search(r"[\u3400-\u9fff]", num))
        return {
            "kicker": _s(data.get("kicker")),
            "num": _s(num),
            "num_html": num_html,
            "unit": _s(unit),
            "fitw": "0.50" if cjk_num else "0.62",
            "maxsize": "250" if cjk_num else "380",
            "label_html": _inline(data["label"]),
            "note": _s(data.get("note")),
            "note_html": _inline(data.get("note")),
        }
    if template == "timeline":
        raw = data.get("items") or []
        if isinstance(raw, dict):
            raw = [raw]
        items = []
        for it in list(raw)[:5]:
            if isinstance(it, dict):
                stamp, txt = _plain(it.get("time")), _plain(it.get("text"))
            else:
                stamp, txt = "", _plain(it)
            if not (stamp or txt):
                continue
            items.append({"time": _s(stamp), "text_html": _inline(txt), "stamp": _s(stamp)})
        if not items:
            items = [{"time": "", "text_html": "—", "stamp": ""}]
        n = len(items)
        active = active_index(data, n, template=template)
        states = _states(n, active)
        for i, it in enumerate(items):
            it["first"] = i == 0
            it["last"] = i == n - 1
            it["cls"] = states[i]
        orient = str(data.get("orient") or "auto").lower()
        if orient not in ("h", "v"):
            orient = "h" if (2 <= n <= 4 and width >= 1000) else "v"
        return {"kicker": _s(data.get("kicker")), "items": items,
                "is_h": orient == "h", "count": str(n), "live": _live_flag(active)}
    if template == "proscons":
        def _side(val: Any) -> list[dict]:
            if isinstance(val, str):
                val = [val]
            out = []
            for x in list(val or [])[:4]:
                txt = _plain(x)
                if txt:
                    out.append({"text_html": _inline(txt)})
            return out or [{"text_html": "—"}]

        left_items, right_items = _side(data.get("left")), _side(data.get("right"))
        # 讲的口播顺序 = 先左栏（不值）再右栏（值），active 按这个扁平顺序数
        active = active_index(data, len(left_items) + len(right_items), template=template)
        states = _states(len(left_items) + len(right_items), active)
        for i, it in enumerate(left_items):
            it["cls"] = states[i]
        for i, it in enumerate(right_items):
            it["cls"] = states[len(left_items) + i]
        return {
            "title": _s(data.get("title")),
            "title_html": _inline(data.get("title")),
            "left_label": _s(data.get("left_label")),
            "left_items": left_items,
            "right_label": _s(data.get("right_label")),
            "right_items": right_items,
            "live": _live_flag(active),
        }
    if template == "myth":
        return {
            "label": _s(data.get("label")),
            "right_label": _s(data.get("right_label") or "正解"),
            "wrong_html": _inline(data["wrong"]),
            "right_html": _inline(data["right"]),
        }
    if template == "definition":
        return {
            "kicker": _s(data.get("kicker")),
            "term": _s(data.get("term")),
            "sub": _s(data.get("sub")),
            "text_html": _inline(data["text"]),
        }
    if template == "flow":
        raw = data.get("items") or []
        if isinstance(raw, str):
            raw = [raw]
        words = [_plain(x) for x in raw if _plain(x)][:4] or ["—"]
        n = len(words)
        active = active_index(data, n, template=template)
        states = _states(n, active)
        longest = max(len(w) for w in words)
        orient = str(data.get("orient") or "auto").lower()
        if orient not in ("h", "v"):
            # 横向节点内容宽 ≈ (卡片宽 - 箭头) / 条目数，880 宽时只有 ~118px：
            # 放得下的只有"短标签"（≤6 字）。超过就换纵向，整行宽度给正文，
            # 字号才敢上 width/23，不会缩成缩略图。
            orient = "h" if (n <= 4 and longest <= 6) else "v"
        return {
            "kicker": _s(data.get("kicker")),
            "count": str(n),
            "is_v": orient == "v",
            "live": _live_flag(active),
            "items": [
                {"no": f"{i + 1:02d}", "text_html": _inline(txt), "arrow": i < n - 1,
                 "cls": states[i]}
                for i, txt in enumerate(words)
            ],
        }
    if template == "tagcloud":
        raw = data.get("items") or []
        if isinstance(raw, str):
            raw = [raw]
        words = [_plain(x) for x in raw if _plain(x)][:7] or ["—"]
        ladder = (0, 1, 1, 2, 2, 3, 3)
        return {
            "kicker": _s(data.get("kicker")),
            "count": str(len(words)),
            "items": [
                {"text": _s(w), "level": ladder[min(i, len(ladder) - 1)]}
                for i, w in enumerate(words)
            ],
        }
    if template == "bignum-bg":
        return {
            "text": _s(data.get("text")),
            "sub": _s(data.get("sub")),
            "sub_html": _inline(data.get("sub")),
            "right": str(data.get("align", "right")).lower() != "left",
        }
    # ---------------------------------------------------------------- v4 新增 6 个
    if template == "number-hero":
        partial = partial_value(data)
        num, auto_unit = _split_unit(data.get("value"))
        unit = _plain(data.get("unit")) or auto_unit
        num_html = _s(num)
        live = scale_num(num, partial)
        if partial < 1.0 and live != num:
            num_html = countup_markup(num_html, live)
        cjk_num = bool(re.search(r"[\u3400-\u9fff]", num))
        return {
            "num_html": num_html,
            "unit": _s(unit),
            # 中文数字是方块字，同样宽度比阿拉伯数字"重"：目标宽度退一档
            "fitw": "0.80" if cjk_num else "0.96",
            "maxsize": "300" if cjk_num else "460",
            "label_html": _inline(data["label"]),
            "note": _s(data.get("note")),
        }
    if template == "split-media":
        src = inline_image(data.get("image"))
        side = str(data.get("side") or "left").strip().lower()
        ratio = _plain(data.get("ratio") or "4:5")
        if not re.match(r"^\d{1,2}:\d{1,2}$", ratio):
            ratio = "4:5"
        return {
            "has_img": bool(src),
            "img": src,
            "ratio": ratio,
            "side": "right" if side == "right" else "left",
            "text_html": _inline(data["text"]),
            "note": _s(data.get("note")),
            "note_html": _inline(data.get("note")),
        }
    if template == "checklist":
        items = [_plain(x) for x in (data.get("items") or []) if _plain(x)][:6]
        active = active_index(data, len(items), template=template)
        states = _states(len(items), active)
        return {
            "title": _s(data.get("title")),
            "title_html": _inline(data.get("title")),
            "live": _live_flag(active),
            "items": [{"text_html": _inline(txt), "cls": states[i]}
                      for i, txt in enumerate(items)],
        }
    if template == "stat-pair":
        partial = partial_value(data)

        def _num(side: dict) -> dict:
            raw = _plain(side.get("value"))
            unit = _plain(side.get("unit"))
            m = re.match(r"^([+\-−]?[\d.,]+)\s*(.*)$", raw)
            num, auto_unit = (m.group(1), m.group(2)) if m else (raw, "")
            html = _s(num)
            live = scale_num(num, partial)
            if partial < 1.0 and live != num:
                html = countup_markup(html, live)
            return {"num_html": html, "unit": _s(unit or auto_unit),
                    "label_html": _inline(side.get("label"))}

        before = data.get("before") if isinstance(data.get("before"), dict) else {}
        after = data.get("after") if isinstance(data.get("after"), dict) else {}
        return {
            "before": _num(before),
            "after": _num(after),
            "delta": _s(data.get("delta")),
            "note": _s(data.get("note")),
        }
    if template == "quote-card":
        return {
            "text_html": _inline(data["text"]),
            "source": _s(data.get("source")),
            "role": _s(data.get("role")),
            "mark": _s(data.get("mark") or "“"),
        }
    if template == "ticker":
        raw = data.get("items") or []
        if isinstance(raw, str):
            raw = [raw]
        words = [_plain(x) for x in raw if _plain(x)][:10] or ["—"]
        try:
            prog = float(data.get("progress"))
        except (TypeError, ValueError):
            prog = 0.0
        prog = max(0.0, min(1.0, prog))
        return {
            "items": [{"text": _s(w)} for w in words],
            "count": str(len(words)),
            # --tick 单位是「轨道自身宽度的百分数」；轨道 = 两遍词表，
            # 所以走满一遍正好是 50%。progress=0 时与不带参数逐像素一致。
            "tick": f"{prog * 50:.4f}",
            "progress": f"{prog:.4f}",
        }
    raise KeyError(f"未知模板 {template!r}")


# ---------------------------------------------------------------- 迷你 mustache
_TOKEN = re.compile(r"\{\{\{([^{}]*)\}\}\}|\{\{\s*([#^/]?)\s*([\w.]+|\.)\s*\}\}")


def _lookup(name: str, ctx: Any) -> Any:
    if name == ".":
        if isinstance(ctx, dict):
            return ctx.get("_", "")
        return ctx
    cur = ctx
    for part in name.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part, "")
        else:
            return ""
    return cur


def _as_text(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return ""
    if isinstance(val, (list, tuple)):
        return ", ".join(_as_text(v) for v in val)
    return str(val)


def _truthy(val: Any) -> bool:
    return bool(val) if not isinstance(val, (int, float)) else bool(val)


def _section_end(tpl: str, start: int, name: str) -> int:
    depth = 1
    for m in _TOKEN.finditer(tpl, start):
        if m.group(1) is not None:
            continue
        sigil = m.group(2)
        if sigil in ("#", "^") and m.group(3) == name:
            depth += 1
        elif sigil == "/" and m.group(3) == name:
            depth -= 1
            if depth == 0:
                return m.start()
    raise ValueError(f"模板里 {{#{name}}} 没有闭合")


def _render_tpl(tpl: str, ctx: Any) -> str:
    out: list[str] = []
    pos = 0
    while True:
        m = _TOKEN.search(tpl, pos)
        if not m:
            out.append(tpl[pos:])
            break
        out.append(tpl[pos:m.start()])
        if m.group(1) is not None:                     # {{{raw}}}
            out.append(_as_text(_lookup(m.group(1).strip(), ctx)))
            pos = m.end()
            continue
        sigil, name = m.group(2), m.group(3)
        if sigil in ("#", "^"):
            inner_start = m.end()
            inner_end = _section_end(tpl, inner_start, name)
            inner = tpl[inner_start:inner_end]
            val = _lookup(name, ctx)
            truthy = _truthy(val)
            if sigil == "^":
                if not truthy:
                    out.append(_render_tpl(inner, ctx))
            elif truthy:
                if isinstance(val, list):
                    for item in val:
                        out.append(_render_tpl(inner, item if isinstance(item, dict) else {"_": item}))
                elif isinstance(val, dict):
                    out.append(_render_tpl(inner, val))
                else:
                    out.append(_render_tpl(inner, ctx))
            pos = inner_end + len("{{/" + name + "}}")
        elif sigil == "/":
            pos = m.end()
        else:
            out.append(html.escape(_as_text(_lookup(name, ctx)), quote=False))
            pos = m.end()
    return "".join(out)


# ---------------------------------------------------------------- HTML 组装

_SHELL = (
    '<!doctype html><html lang="zh-CN" data-theme="__THEME__" data-tpl="__TPL__" style="__VARS__">'
    '<head><meta charset="utf-8"><title>koubo-card</title><style>__CSS__</style></head>'
    '<body class="stage">__BODY__<script>__JS__</script></body></html>'
)


def build_html(template: str, data: dict, *, width: int = DEFAULT_WIDTH, style_key: str = "knowledge") -> tuple[str, dict]:
    """组装一张卡片的完整 HTML。返回 (html, info)。"""
    if template not in TEMPLATES:
        raise KeyError(f"未知模板 {template!r}，可用：{', '.join(list_templates())}")
    width = max(WIDTH_MIN, min(WIDTH_MAX, int(width)))
    style, theme = resolve_style(style_key)
    # style_key 没显式指定材质时，按 THEME_PLAN 给每个模板分材质（glass ≤ 40%）。
    # "显式"= 写了 ``@theme``，或 style_key 本身就是材质名（"neon" / "bold" / ...）。
    _key = (style_key or "").strip()
    if "@" not in _key and _key not in THEMES:
        theme = plan_theme(template, style)
    tokens, info = style_tokens(style, theme, width)
    ctx = _ctx(template, data, width=width)
    body = _render_tpl(_asset(f"templates/{template}.html"), ctx)
    vars_css = "".join(f"{k}:{v};" for k, v in tokens.items())
    html_doc = (
        _SHELL.replace("__THEME__", theme)
        .replace("__TPL__", template)
        .replace("__VARS__", html.escape(vars_css, quote=True))
        .replace("__CSS__", _font_css() + _asset("cards.css"))
        .replace("__BODY__", body)
        .replace("__JS__", _asset("cards.js"))
    )
    flags = animation_flags(template, style_key, data)
    info.update({
        "template": template,
        "theme": theme,
        "style": style.key,
        "width": width,
        "canvas_w": width + 2 * int(round(BLEED * width / BASE_WIDTH)),
        # 动效层可直接读这两个（写进 _report.json / 渲染产物 meta）
        "anim_safe": flags["anim_safe"],
        "full_bleed": flags["full_bleed"],
        "scale_safe": flags["scale_safe"],
    })
    return html_doc, info


# ---------------------------------------------------------------- Chrome 渲染器


_CHROME_ARGS = [
    "--headless=new",
    "--disable-gpu",
    "--hide-scrollbars",
    "--no-first-run",
    "--no-default-browser-check",
    "--mute-audio",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-sync",
    "--disable-features=Translate,BackForwardCache",
    "--allow-file-access-from-files",
    "--force-color-profile=srgb",
    "--font-render-hinting=none",
    "--run-all-compositor-stages-before-draw",
    # 透明底：整张图只有卡片自身有像素，边框外全透明
    "--default-background-color=00000000",
    "--virtual-time-budget=1800",
]


def _free_port() -> int:
    """给 Chrome 的调试端口挑一个空闲本地端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _CliRenderer:
    """headless Chrome 出图：每张卡启一个进程（--screenshot + --dump-dom）。

    这是一台被多会话共用的 24 核机器，实测常驻 CDP（Emulation.setDeviceMetricsOverride
    + Page.captureScreenshot）会被 Chrome 158 的渲染进程反复杀掉（Render process gone），
    而 chrome --screenshot 这条路径稳定，且单张 1.1~1.4s（含 2x 超采样 + 启动），
    满足 <1.5s/张；--dump-dom 顺带把页面里的溢出诊断读回来（cli 进程读不到 JS 变量）。
    """

    backend = "chrome-cli (fallback)"

    def __init__(self) -> None:
        chrome = config.CHROME
        if not chrome:
            raise RuntimeError("找不到 Chrome（config.CHROME 为空）")
        self._chrome = chrome
        self._profile = tempfile.mkdtemp(prefix="koubo-cards-")
        self._lock = threading.Lock()

    def render(self, html_doc: str, canvas_w: int, viewport_h: int = VIEWPORT_H) -> tuple[Image.Image, dict]:
        with self._lock:
            tmpdir = Path(tempfile.mkdtemp(prefix="koubo-card-"))
            html_path = tmpdir / "card.html"
            png_path = tmpdir / "card.png"
            html_path.write_text(html_doc, encoding="utf-8")
            last: Exception | None = None
            heights = [viewport_h, 1800, 3000]
            try:
                for attempt_h in heights:
                    viewport_h = attempt_h
                    try:
                        proc = subprocess.run(
                            [self._chrome, *_CHROME_ARGS,
                             "--force-device-scale-factor=2",
                             f"--window-size={canvas_w},{viewport_h}",
                             f"--screenshot={png_path}",
                             "--dump-dom",
                             f"--user-data-dir={self._profile}",
                             html_path.as_uri()],
                            capture_output=True, text=True, timeout=90,
                        )
                        if not png_path.exists():
                            raise RuntimeError(f"Chrome 未产出 PNG（rc={proc.returncode}）")
                        img = Image.open(png_path).convert("RGBA")
                        dom = proc.stdout or ""
                        bbox = img.getchannel("A").getbbox()
                        raw_margin = 0
                        if bbox:
                            raw_margin = min(bbox[0], bbox[1], img.width - bbox[2], img.height - bbox[3])
                        meta = {
                            "overflow": json.loads(self._dom_attr(dom, "data-overflow") or "[]"),
                            "ready": self._dom_attr(dom, "data-ready") == "1",
                            "fitlog": self._dom_attr(dom, "data-fitlog"),
                            "squeeze": float(self._dom_attr(dom, "data-squeeze") or 1.0),
                            "geom": self._dom_attr(dom, "data-geom"),
                            "raw_margin": raw_margin,
                            "raw_size": img.size,
                        }
                        if raw_margin < 2 and viewport_h < heights[-1]:
                            continue        # 十有八九是被视口高度切了，加高再拍一次
                        return img, meta
                    except Exception as exc:  # 偶发启动失败/超时，重试一次
                        last = exc
                        time.sleep(0.2)
                raise RuntimeError(f"Chrome 截图失败: {last}")
            finally:
                import shutil
                shutil.rmtree(tmpdir, ignore_errors=True)

    @staticmethod
    def _dom_attr(dom: str, name: str) -> str:
        m = re.search(rf'{name}="([^"]*)"', dom)
        if not m:
            return ""
        try:
            return html.unescape(m.group(1))
        except Exception:
            return m.group(1)

    def close(self) -> None:
        import shutil
        shutil.rmtree(self._profile, ignore_errors=True)


class _WarmRenderer:
    """常驻 headless Chrome + CDP 逐张出图（首选后端）。

    关键点（都是踩过的坑）：
      * 不要在 `--headless=new` 里用 Emulation.setDeviceMetricsOverride —— 会和
        截图/透明底打架，渲染进程直接崩（Inspector.detached: Render process gone）。
        改成在启动参数里固定 --window-size / --force-device-scale-factor。
      * 每个进程的「第一张」截图常常失败（"Unable to capture screenshot"），
        先拍一张 warmup 垫掉；目标页面另开会话。
      * 字体（MiSans 四档共 ~26MB）只解析一次，之后单张 0.6~0.9s。
    """

    backend = "chrome-cdp (warm)"

    def __init__(self) -> None:
        import websocket  # noqa: F401  (用到就抛，交给上层降级)

        self._chrome = config.CHROME
        if not self._chrome:
            raise RuntimeError("找不到 Chrome（config.CHROME 为空）")
        self._lock = threading.Lock()
        self._canvas_w = 0
        self._proc = None
        self._ws = None
        self._mid = 0
        self._profile = None

    # -- 进程生命周期 ---------------------------------------------------
    def _launch(self, canvas_w: int, viewport_h: int) -> None:
        import websocket

        self._close_proc()
        self._profile = tempfile.mkdtemp(prefix="koubo-cards-")
        port = _free_port()
        self._proc = subprocess.Popen(
            [self._chrome, *_CHROME_ARGS,
             "--force-device-scale-factor=2",
             f"--window-size={canvas_w},{viewport_h}",
             f"--remote-debugging-port={port}",
             f"--user-data-dir={self._profile}",
             "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        url = None
        deadline = time.time() + 25
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=0.5) as resp:
                    url = json.loads(resp.read())["webSocketDebuggerUrl"]
                break
            except Exception:
                time.sleep(0.04)
        if not url:
            raise RuntimeError("Chrome CDP 端口未就绪")
        self._ws = websocket.create_connection(url, timeout=30)
        self._canvas_w = canvas_w
        self._warmup()

    def _warmup(self) -> None:
        last: Exception | None = None
        for _ in range(5):
            try:
                tid, sid = self._new_page()
                frame = self._send("Page.getFrameTree", session=sid)["frameTree"]["frame"]["id"]
                self._send("Page.setDocumentContent",
                           {"frameId": frame, "html": "<!doctype html><html><body>warm</body></html>"},
                           session=sid)
                self._send("Page.captureScreenshot", {"format": "png"}, session=sid)
                self._send("Target.closeTarget", {"targetId": tid})
                return
            except Exception as exc:
                last = exc
                time.sleep(0.12)
        raise RuntimeError(f"Chrome warmup 失败: {last}")

    def _close_proc(self) -> None:
        try:
            if self._ws:
                self._ws.close()
        except Exception:
            pass
        self._ws = None
        if self._proc:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                pass
            self._proc = None
        if self._profile:
            import shutil
            shutil.rmtree(self._profile, ignore_errors=True)
            self._profile = None

    # -- CDP 基础 -------------------------------------------------------
    def _send(self, method: str, params: dict | None = None, session: str | None = None) -> dict:
        self._mid += 1
        msg: dict[str, Any] = {"id": self._mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self._ws.send(json.dumps(msg))
        while True:
            data = json.loads(self._ws.recv())
            if data.get("id") == self._mid:
                if "error" in data:
                    raise RuntimeError(f"CDP {method}: {data['error'].get('message')}")
                return data.get("result", {})

    def _eval(self, session: str, expr: str) -> Any:
        res = self._send("Runtime.evaluate", {"expression": expr, "returnByValue": True}, session=session)
        return res.get("result", {}).get("value")

    def _new_page(self) -> tuple[str, str]:
        tid = self._send("Target.createTarget", {"url": "about:blank"})["targetId"]
        sid = self._send("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"]
        self._send("Page.enable", session=sid)
        self._send("Runtime.enable", session=sid)
        return tid, sid

    # -- 出图 -----------------------------------------------------------
    def render(self, html_doc: str, canvas_w: int, viewport_h: int = VIEWPORT_H) -> tuple[Image.Image, dict]:
        with self._lock:
            if self._proc is None or self._canvas_w != canvas_w:
                self._launch(canvas_w, max(viewport_h, 1400))
            tid, sid = self._new_page()
            try:
                self._send("Emulation.setDefaultBackgroundColorOverride",
                           {"color": {"r": 0, "g": 0, "b": 0, "a": 0}}, session=sid)
                frame = self._send("Page.getFrameTree", session=sid)["frameTree"]["frame"]["id"]
                self._send("Page.setDocumentContent", {"frameId": frame, "html": html_doc}, session=sid)
                self._wait_ready(sid)
                meta = {
                    "overflow": json.loads(self._eval(sid, "JSON.stringify(window.__fits.overflow || [])") or "[]"),
                    "ready": bool(self._eval(sid, "!!(window.__fits && window.__fits.ready)")),
                    "squeeze": float(self._eval(sid, "Number((window.__fits && window.__fits.squeeze) || 1)") or 1.0),
                    "fitlog": self._eval(sid, "document.documentElement.dataset.fitlog || ''") or "",
                    "geom": self._eval(sid, "document.documentElement.dataset.geom || ''") or "",
                }
                img = self._capture(sid)
                bbox = img.getchannel("A").getbbox()
                raw_margin = 0
                if bbox:
                    raw_margin = min(bbox[0], bbox[1], img.width - bbox[2], img.height - bbox[3])
                meta["raw_margin"] = raw_margin
                meta["raw_size"] = img.size
                return img, meta
            finally:
                try:
                    self._send("Target.closeTarget", {"targetId": tid})
                except Exception:
                    pass

    def _wait_ready(self, sid: str, timeout: float = 15.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._eval(sid, "!!(window.__fits && window.__fits.ready)"):
                return
            time.sleep(0.006)
        raise RuntimeError("卡片排版未在限时内完成")

    def _capture(self, sid: str) -> Image.Image:
        last: Exception | None = None
        for _ in range(3):
            try:
                res = self._send("Page.captureScreenshot", {"format": "png"}, session=sid)
                return Image.open(io.BytesIO(base64.b64decode(res["data"]))).convert("RGBA")
            except Exception as exc:
                last = exc
                time.sleep(0.06)
        raise RuntimeError(f"截图失败: {last}")

    def close(self) -> None:
        self._close_proc()


_TLS = threading.local()
_RENDERERS: list[Any] = []
_RENDERER_LOCK = threading.Lock()


def _new_renderer() -> Any:
    r: Any
    try:
        r = _WarmRenderer()
        r.close()                 # 先别占着进程，真正用时再拉起来
    except Exception as exc:      # websocket-client 缺失 / Chrome 起不来
        _WARNINGS.append(f"CDP 常驻后端不可用（{exc}），降级 chrome-cli 逐张起进程")
        r = _CliRenderer()
    with _RENDERER_LOCK:
        _RENDERERS.append(r)
    return r


def _renderer() -> Any:
    r = getattr(_TLS, "renderer", None)
    if r is None:
        r = _new_renderer()
        _TLS.renderer = r
    return r


def _fallback_renderer() -> Any:
    """CDP 后端崩掉时用的兜底后端（每张新起进程，慢但稳）。"""
    r = getattr(_TLS, "fallback", None)
    if r is None:
        r = _CliRenderer()
        _TLS.fallback = r
        with _RENDERER_LOCK:
            _RENDERERS.append(r)
    return r


def _reset_renderer() -> None:
    r = getattr(_TLS, "renderer", None)
    if r is not None:
        try:
            r.close()
        except Exception:
            pass
        with _RENDERER_LOCK:
            if r in _RENDERERS:
                _RENDERERS.remove(r)
    _TLS.renderer = None


@atexit.register
def _shutdown() -> None:
    with _RENDERER_LOCK:
        renderers, _RENDERERS[:] = list(_RENDERERS), []
    for r in renderers:
        try:
            r.close()
        except Exception:
            pass


def _render_one_backend(html_doc: str, canvas_w: int) -> tuple[Image.Image, dict]:
    """优先用常驻 CDP；崩了就重拉；再不行降级 chrome-cli。"""
    renderer = _renderer()
    try:
        return renderer.render(html_doc, canvas_w)
    except Exception as exc:
        _WARNINGS.append(f"CDP 首轮失败，重启浏览器重试（{exc}）")
        _reset_renderer()
        try:
            return _renderer().render(html_doc, canvas_w)
        except Exception as exc2:
            _WARNINGS.append(f"CDP 重试仍失败，降级 chrome-cli（{exc2}）")
            return _fallback_renderer().render(html_doc, canvas_w)


def _scrub_alpha(img: Image.Image, floor: int = 8) -> Image.Image:
    """把 alpha ≤ floor 的"雾边"像素清成完全透明，并把透明像素的 RGB 归零。

    缩放（LANCZOS）会在硬边附近留下 alpha=1~6 的振铃，叠到视频上虽然看不见，
    但会让下游编码器产生彩色花边，所以在出图前统一擦干净。
    """
    img = img.convert("RGBA")
    alpha = img.getchannel("A").point(lambda v: 0 if v <= floor else v)
    img.putalpha(alpha)
    mask = alpha.point(lambda v: 255 if v == 0 else 0)
    return Image.composite(Image.new("RGBA", img.size, (0, 0, 0, 0)), img, mask)


def _alpha_bbox(img: Image.Image) -> tuple[int, int, int, int] | None:
    """阈值化 alpha 后的内容框（渲染多帧时用来算"所有帧共用的裁切框"）。"""
    return img.convert("RGBA").getchannel("A").point(lambda v: 255 if v > 3 else 0).getbbox()


def _postprocess(img: Image.Image, target_w: int,
                 box: tuple[int, int, int, int] | None = None) -> Image.Image:
    """按 alpha 裁掉多余透明边，再等比缩到 target_w（预乘 alpha，边缘不出黑边）。

    ``box`` 给定时用这个固定框（多帧渲染必须共用同一个框：不然每帧各自裁
    各自的 bbox，尺寸/缩放比例会不一样，叠起来就抖）。
    """
    img = img.convert("RGBA")
    # 先用阈值 alpha 找 bbox（快），别整张图做逐像素处理
    if box is None:
        box = _alpha_bbox(img)
    if box:
        img = img.crop(box)
    if img.width and img.width != target_w:
        h = max(1, round(img.height * target_w / img.width))
        img = img.convert("RGBa").resize((target_w, h), Image.LANCZOS).convert("RGBA")
    return _scrub_alpha(img)


_LAST_META = threading.local()


def last_meta() -> dict:
    """最近一次 render_card 的元信息（尺寸、耗时、溢出报告）。"""
    return dict(getattr(_LAST_META, "value", {}))


def _render_image(template: str, data: dict, *, width: int, style_key: str) -> tuple[Image.Image, dict]:
    html_doc, info = build_html(template, data, width=width, style_key=style_key)
    canvas_w = info["canvas_w"]
    t0 = time.time()
    raw, meta = _render_one_backend(html_doc, canvas_w)
    img = _postprocess(raw, width)
    info.update(meta)
    info["build_s"] = round(time.time() - t0, 3)
    max_h = MAX_CARD_H * (width / BASE_WIDTH)
    if img.height > max_h:
        _WARNINGS.append(
            f"{template} 渲染高度 {img.height}px 超过建议上限 {max_h:.0f}px（竖屏叠加会太满）"
        )
    return img, info


# ---------------------------------------------------------------- 公共 API

def render_card(template: str, data: dict, *, width: int = DEFAULT_WIDTH,
                style_key: str = "knowledge", out_path: str) -> str:
    """把一张卡片渲染成透明 PNG，返回 PNG 路径（高度由内容决定，宽度 == width）。"""
    problems = validate(template, data)
    hard = [p for p in problems if p.startswith("缺少必填")]
    if hard:
        raise ValueError(f"{template}: {'; '.join(hard)}")
    img, info = _render_image(template, data, width=width, style_key=style_key)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, "PNG", optimize=True)
    _LAST_META.value = {**info, "path": str(out), "size": img.size}
    return str(out)


def render_card_info(template: str, data: dict, *, width: int = DEFAULT_WIDTH,
                     style_key: str = "knowledge", out_path: str) -> tuple[str, dict]:
    """同 render_card，额外返回元信息（自检/调试用）。"""
    path = render_card(template, data, width=width, style_key=style_key, out_path=out_path)
    return path, last_meta()


# ---------------------------------------------------------------- 多帧（动效中间态）

_LAST_FRAMES = threading.local()


def last_frames_meta() -> list[dict]:
    """最近一次 ``render_frames`` 的每帧元信息（尺寸、耗时、共用裁切框、几何探针）。"""
    return list(getattr(_LAST_FRAMES, "value", []))


def geom_of(meta: dict) -> dict:
    """把 meta 里的几何探针（cards.js 写的 DOM 属性）解析成 dict。"""
    raw = (meta or {}).get("geom")
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


def _render_raw(template: str, data: dict, *, width: int,
                style_key: str) -> tuple[Image.Image, dict]:
    """出一张"原始画布"（未裁未缩放），多帧渲染靠它统一裁切框。"""
    html_doc, info = build_html(template, data, width=width, style_key=style_key)
    t0 = time.time()
    raw, meta = _render_one_backend(html_doc, info["canvas_w"])
    info.update(meta)
    info["build_s"] = round(time.time() - t0, 3)
    return raw, info


def render_frames(template: str, data: dict, *, width: int = DEFAULT_WIDTH,
                  style_key: str = "knowledge", out_dir: str,
                  variants: list[dict], prefix: str = "") -> list[str]:
    """同一张卡渲多帧 PNG（动效中间态），给 ffmpeg 按时间切帧叠加用。

    * ``variants`` 里每个 dict 浅合并到 ``data`` 后渲一张：例如
      ``[{"active": 0}, {"active": 1}, {"active": 2}]`` 或
      ``[{"partial": p} for p in (0, .25, .5, .75, 1)]``；
    * **所有帧的 PNG 尺寸完全一致**（两侧裁切框取所有帧 alpha 内容框的并集，
      再共用同一个缩放比例），返回前断言；不一致直接报错并把各帧尺寸打出来；
    * 复用同一个常驻 Chrome（``_render_one_backend`` 的线程内 warm 后端），不逐帧重启；
    * 输出 ``<out_dir>/<prefix><idx:03d>.png``（idx 从 0 开始，按 variants 顺序）。
    """
    problems = validate(template, data)
    hard = [p for p in problems if p.startswith("缺少必填")]
    if hard:
        raise ValueError(f"{template}: {'; '.join(hard)}")
    width = max(WIDTH_MIN, min(WIDTH_MAX, int(width)))
    variants = list(variants or [])
    if not variants:
        _LAST_FRAMES.value = []
        return []

    raws: list[tuple[Image.Image, dict]] = []
    for i, var in enumerate(variants):
        if var is not None and not isinstance(var, dict):
            raise TypeError(f"variants[{i}] 必须是 dict（浅合并到 data），拿到 {type(var).__name__}")
        merged = {**data, **var} if var else dict(data)
        raws.append(_render_raw(template, merged, width=width, style_key=style_key))

    # 共用裁切框：所有帧 alpha 内容框的并集（夹到最小画布尺寸内，防止后端高度不一致）
    min_w = min(r.width for r, _ in raws)
    min_h = min(r.height for r, _ in raws)
    boxes = [b for b in (_alpha_bbox(r) for r, _ in raws) if b]
    if boxes:
        box = (max(0, min(b[0] for b in boxes)), max(0, min(b[1] for b in boxes)),
               min(min_w, max(b[2] for b in boxes)), min(min_h, max(b[3] for b in boxes)))
    else:
        box = (0, 0, min_w, min_h)

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    paths: list[str] = []
    metas: list[dict] = []
    for i, (raw, info) in enumerate(raws):
        img = _postprocess(raw, width, box=box)
        path = out / f"{prefix}{i:03d}.png"
        img.save(path, "PNG", optimize=True)
        paths.append(str(path))
        metas.append({**info, "path": str(path), "size": img.size, "box": box,
                      "index": i, "variant": variants[i] or {}})

    sizes = [m["size"] for m in metas]
    if len(set(sizes)) > 1:
        for i, size in enumerate(sizes):
            print(f"  帧 {i:03d} 尺寸 {size[0]}x{size[1]}")
        raise RuntimeError(
            f"{template}: {len(sizes)} 帧尺寸不一致（裁切框 {box}，输出宽度 {width}）：{sizes}"
        )
    _LAST_FRAMES.value = metas
    return paths


# ---------------------------------------------------------------- 自检

_DARK_BG = ("#0F172A", "#2B1055")


def _pil_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    cands = [
        ("/System/Library/Fonts/Hiragino Sans GB.ttc", 1 if bold else 0),
        ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0),
        ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
        ("/System/Library/Fonts/HelveticaNeue.ttc", 0),
    ]
    for path, idx in cands:
        try:
            return ImageFont.truetype(path, size, index=idx)
        except Exception:
            continue
    return ImageFont.load_default()


def _vertical_gradient(size: tuple[int, int], top: str, bottom: str) -> Image.Image:
    w, h = size
    img = Image.new("RGB", (1, h))
    r1, g1, b1 = _rgb(top)
    r2, g2, b2 = _rgb(bottom)
    px = img.load()
    for y in range(h):
        t = y / max(1, h - 1)
        px[0, y] = (round(r1 + (r2 - r1) * t), round(g1 + (g2 - g1) * t), round(b1 + (b2 - b1) * t))
    return img.resize(size, Image.BILINEAR)


def _check_alpha(img: Image.Image, width: int) -> dict:
    """透明像素占比 / 四角是否透明 / 实心内容是否顶边。"""
    a = img.getchannel("A")
    hist = a.histogram()
    total = img.width * img.height
    transparent = hist[0] / total
    corners = [img.getpixel(p)[3] for p in ((0, 0), (img.width - 1, 0), (0, img.height - 1), (img.width - 1, img.height - 1))]
    corner_max = max(corners)
    bbox_solid = a.point(lambda v: 255 if v > 200 else 0).getbbox()
    margin = 0
    if bbox_solid:
        margin = min(bbox_solid[0], bbox_solid[1], img.width - bbox_solid[2], img.height - bbox_solid[3])
    return {
        "width_ok": img.width == width,
        "transparent_ratio": round(transparent, 4),
        # 8 = _scrub_alpha 的擦除阈值：≤8 的角像素肉眼不可见（chapter 的幽灵序号会压到角上）
        "corners_clear": corner_max <= 8,
        "corner_alpha_max": corner_max,
        "solid_margin": margin,
        "size": img.size,
    }


def _load_card(path: Path, target_w: int) -> Image.Image:
    img = Image.open(path).convert("RGBA")
    if img.width != target_w:
        h = max(1, round(img.height * target_w / img.width))
        img = img.convert("RGBa").resize((target_w, h), Image.LANCZOS).convert("RGBA")
    return img


def _warm_up_worker(_: int) -> float:
    """在计时开始前把每个线程的 Chrome 拉起来（首次启动 + 26MB 字体解析很贵）。"""
    t0 = time.time()
    renderer = _renderer()
    html_doc, info = build_html("keypoint", {"text": "预热"}, width=DEFAULT_WIDTH, style_key="knowledge")
    try:
        renderer.render(html_doc, info["canvas_w"])
    except Exception:
        _render_one_backend(html_doc, info["canvas_w"])
    return round(time.time() - t0, 3)


def whitespace_ratio(meta: dict) -> float | None:
    """留白占比 = (内容盒上方留白 + 下方留白) / 卡片高度（cards.js 几何探针实测）。

    设计准则 3b 要求 ≥ 18%：低于这个数，卡就"顶格"了，叠在视频上会闷。
    """
    g = geom_of(meta)
    card = g.get("card") or {}
    content = g.get("content") or {}
    h = float(card.get("h") or 0)
    if not h:
        return None
    return round((float(content.get("top") or 0) + float(content.get("bottom") or 0)) / h, 4)


def _render_one(args: dict) -> dict:
    tpl, theme, path, data, width, style_key = (
        args["tpl"], args["theme"], args["path"], args["data"], args["width"], args["style"]
    )
    started = time.time()
    _, meta = render_card_info(tpl, data, width=width, style_key=style_key, out_path=str(path))
    img = Image.open(path).convert("RGBA")
    alpha = _check_alpha(img, width)
    g = geom_of(meta)
    return {
        "tpl": tpl, "theme": theme, "style": style_key, "path": str(path),
        "seconds": round(time.time() - started, 3),
        "meta": meta, "alpha": alpha,
        "raw_margin": meta.get("raw_margin", 0),
        "ready": meta.get("ready", False),
        "ratio_text": meta.get("ratio_text"),
        "ratio_text2": meta.get("ratio_text2"),
        "whitespace": whitespace_ratio(meta),
        "kicker": bool(g.get("kicker")),
    }


_STEPS_WRAP_CASES = [
    {
        "out": "_steps-wrap-1.png",
        "width": 920,
        "style": "sales@bold",
        "data": {
            "kicker": "三步走",
            "items": [
                "它是零压记忆棉，脖子不悬空，侧睡不压手。",
                "枕套是凉的，夏天不闷汗",
                "能拆洗，机洗不变形",
            ],
        },
    },
    {
        "out": "_steps-wrap-2.png",
        "width": 880,
        "style": "sales@bold",
        "data": {
            "kicker": "极端：每条 30 字",
            "items": [
                "零压记忆棉加上分区支撑，脖子不会悬空，侧睡也不压手，翻身更省力。",
                "枕套用的是凉感面料，夏天睡一整晚也不闷汗，早上起来后背是干的。",
                "整套可以直接拆下来机洗，洗完拍一拍就回弹，用一年也不容易变形。",
            ],
        },
    },
]


def _stress_data(template: str) -> dict:
    """压力数据：超长文本 / 1 项 / 5 项 / 中英混排 / 数字带单位。

    目标不是"好看"，是验证「任何长度都不出画、不压字、字号还能读」。
    """
    stress = {
        "title": {"kicker": "EP.12 剪辑自动化流水线", "title": "把剪辑、字幕、封面、上传全部交给代码，你只负责说那句话",
                  "accent_word": "全部交给代码", "en": "FROM RAW TALK TO PUBLISHED VIDEO",
                  "sub": "从写稿到出片，一条命令跑完全部流程，连封面三个尺寸都一起出好"},
        "keypoint": {"kicker": "KEY POINT 03", "text": "真正拖慢你的不是拍摄，而是字幕、封面、上传这三件每天都要重复一遍的体力活",
                     "accent_word": "体力活", "note": "这三件事加起来，一条 60 秒的口播视频要花掉将近两个小时"},
        "stat": {"items": [{"value": "3.2", "label": "倍播放量提升"}, {"value": "87%", "label": "完播率"}, {"value": "12", "label": "张卡片出图"}], "note": "数据来源：账号后台最近 30 天均值，样本 42 条"},
        "quote": {"text": "剪辑的本质不是审美，而是把三十秒里说不完的话，压缩成观众能记住的那一句。", "who": "FredTalk 视觉库", "role": "开源口播 Skill / MIT"},
        "steps": {"kicker": "HOW IT WORKS", "items": ["写稿：先定一句话结论", "配音：用 TTS 出干声", "字幕：词级时间戳对齐", "卡片：要点自动出图", "出片：叠层合成导出"]},
        "compare": {"left_label": "以前", "left": "一条片子手剪三小时，字幕逐句对时间", "right_label": "现在", "right": "一条命令跑完八分钟，字幕自动咬住每个字"},
        "terminal": {"title": "zsh — koubo-studio", "lines": ["$ koubo run demo --style knowledge --platform douyin", "✓ 12 张卡片已出图 (transparent png, 880px)", "✓ 字幕已烧录 1080x1920 @ 30fps", "→ out/demo_douyin.mp4  47.2s"]},
        "chapter": {"no": "12", "total": "12", "title": "把字幕、封面、上传一次讲透", "label": "CHAPTER", "sub": "这一章解决三条流水线上的重复劳动"},
        "bullets": {"kicker": "这一套流程里", "items": ["一个命令出片", "字幕自动对齐每个字", "卡片自动排版不吃字", "封面三尺寸一次出", "发布包装随手就能交"]},
        "lower-third": {"name": "大口", "role": "AI 口播实验室 / 主理人", "brand": "KOUBO STUDIO"},
        "cta": {"text": "把剪辑交给代码，**关注**我，下一期讲封面怎么一次出三个尺寸", "sub": "评论区留下你的行业，我按行业给一套模板", "btn": "关注", "handle": "@口播工坊"},
        "warning": {"text": "别再用白底纯文本框做叠加层，压字、出画、还糊", "sub": "透明 PNG + 自适应字号 + 词级断行，才是能直接进成片的做法", "label": "避坑"},
        # ---------------- v2
        "metric": {"kicker": "数据结论（压力：超长 label + 中英混排）", "value": "1,284.6", "unit": "万次",
                   "label": "单条视频在 30 天里被推荐了 1284.6 万次，其中 62% 来自开头三秒",
                   "note": "样本：账号后台最近 30 天，42 条视频（口径：播放 ≥ 3s 记一次）"},
        "timeline": {"kicker": "一条片子的 8 分钟（压力：5 个节点 + 长文案 + 中英混排）", "items": [
            {"time": "07:40", "text": "写完最后一版稿，把结论压到一句话"},
            {"time": "07:45", "text": "TTS 出干声并逐句校对，改掉三个读错的字"},
            {"time": "07:52", "text": "字幕与卡片按 word-level timestamp 自动对齐"},
            {"time": "07:58", "text": "封面 A/B 三版一起导出，标题各写两条"},
            {"time": "08:00", "text": "片子导出，发布包已经躺在 publish/ 里"}]},
        "proscons": {"title": "这套模板到底值不值（压力：3+3 条长文案）", "left_label": "不值",
                     "left": ["一次性买三个软件，还得自己拼两条流水线", "模板改不回原样，二次编辑全靠手改 HTML", "导出还要再压一遍，画质又掉一档"],
                     "right_label": "值",
                     "right": ["一个命令出片，字幕卡片封面一起好", "每一层都能单独重跑，不用整片重来", "封面三尺寸一次出，横竖都有"]},
        "myth": {"label": "误区",
                 "wrong": "字幕越花哨、特效越多，观众越会觉得你的视频专业、用心、值得看完",
                 "right": "字幕只做一件事：让人一眼读完，然后继续看画面", "right_label": "正解"},
        "definition": {"kicker": "术语", "term": "词级时间戳 (word-level timestamp)", "sub": "word-level timestamp / ASR word timing",
                       "text": "每一个字都有自己的开始和结束时间，字幕才能跟着声音逐字点亮；没有它就只能按整句做卡拉 OK，节奏永远差半拍。"},
        "flow": {"kicker": "一条命令跑完（压力：4 条长文案 → 自动转纵向）", "items": [
            "写稿：先把结论压成一句话，再往外长",
            "配音：TTS 出干声，逐句校对后按词切时间戳",
            "字幕：词级对齐 + 关键词高亮，不用手调一行",
            "出片：卡片自动叠上去，封面和发布包一起给"]},
        "tagcloud": {"kicker": "这一期反复出现（压力：7 个词 + 中英混排）", "items": [
            "完播率", "开头三秒 Hook", "字幕", "封面 CTR", "节奏", "钩子", "复盘"]},
        "bignum-bg": {"text": "127", "sub": "条视频，一条流水线跑完（pressure: word-level timestamp + 中英混排）", "align": "right"},
        # ---------------- v4
        "number-hero": {"value": "1,284.6", "unit": "万次播放",
                        "label": "同一条口播换一个开头三秒，30 天里被推荐了一千两百多万次",
                        "note": "口径：播放 ≥ 3s 记一次（账号后台最近 30 天）"},
        "split-media": {"text": "素材库不用挑，画面跟着**语义**走；没有素材就用代码生成背景",
                        "image": "projects/_selftest/design/assets/_test-shot.jpg", "ratio": "1:1",
                        "note": "压力：超长正文 + 1:1 裁切 + 中文脚注"},
        "checklist": {"title": "发布前这六件事一件都不能漏（压力：6 条长文案）",
                      "items": ["定一句话结论，再往外长支撑", "TTS 出干声，逐句校对读错的字",
                                "字幕按词对齐，关键词高亮不手调", "封面出三个尺寸，标题各写两条",
                                "卡片叠上去，检查有没有压字", "发布包一次交，平台参数都在"]},
        "stat-pair": {"before": {"value": "1,299", "label": "以前买三个软件 + 两条流水线", "unit": "元/月"},
                      "after": {"value": "149", "label": "现在一套模板全包", "unit": "元/月"},
                      "delta": "省 88%", "note": "价格口径：单条视频的软件成本（压力：千分位 + 长 label）"},
        "quote-card": {"text": "观众记不住三十秒里说过的每一句话，只记得住被压缩过的那**一句**",
                       "source": "FredTalk 视觉库", "role": "开源口播 Skill / MIT"},
        "ticker": {"items": ["完播率", "开头三秒 Hook", "词级字幕", "封面 CTR", "节奏", "钩子",
                             "复盘", "选题", "口播稿", "B-roll"]},
    }
    return stress[template]


# ---------------------------------------------------------------- 边界用例 / 回归

# 四个真实使用宽度（竖屏 880 / 925 实测 / 横屏 1060 / 1240）
SWEEP_WIDTHS = (880, 900, 1060, 1240)

# lead 真机回归用的那组数据（原样照抄，用来证明"flow 不再是缩略图"）
_LEAD_FLOW = {
    "kicker": "三步走",
    "items": [
        "字幕逐词高亮，不用手调。",
        "画面自动配素材，没有素材就用代码生成背景。",
        "封面和三版标题一起生成，你只管点发布。",
    ],
}
_LEAD_METRIC = {"value": "二十分钟", "unit": "", "label": "封面再来"}

_EDGE_CASES: list[dict] = [
    {"out": "_edge-title-long-en.png", "tpl": "title", "width": 880, "style": "knowledge",
     "data": {"kicker": "EP.07 WORKFLOW", "title": "把剪辑、字幕、封面和发布包全部交给一条命令，你只负责说清那句最重要的话",
              "accent_word": "一条命令", "en": "ONE COMMAND, ZERO MANUAL WORK",
              "sub": "从 27 分钟到 7 分钟：一条流水线的 12 个动作，全部自动化"},
     "note": "超长标题 + 中英混排 + accent_word"},
    {"out": "_edge-title-badaccent.png", "tpl": "title", "width": 880, "style": "knowledge",
     "data": {"kicker": "回退测试", "title": "强调词不在正文里时要优雅降级", "accent_word": "不存在的词"},
     "note": "accent_word 不在正文 → 回退普通渲染 + 告警"},
    {"out": "_edge-keypoint-long.png", "tpl": "keypoint", "width": 880, "style": "knowledge",
     "data": {"kicker": "KEY POINT 09", "text": "真正拖慢你的不是拍摄，而是字幕、封面、上传这三件每天都要重复一遍的体力活",
              "accent_word": "体力活", "note": "这三件事加起来，一条 60 秒的口播视频要花掉将近两个小时，比你写稿还久"},
     "note": "超长正文 + 超长次要信息行"},
    {"out": "_edge-timeline-1.png", "tpl": "timeline", "width": 880, "style": "knowledge",
     "data": {"kicker": "只有 1 个节点", "items": [{"time": "NOW", "text": "现在就开始"}]},
     "note": "1 项"},
    {"out": "_edge-timeline-5.png", "tpl": "timeline", "width": 880, "style": "knowledge",
     "data": {"kicker": "5 个节点", "items": [{"time": f"0{i + 1}", "text": t} for i, t in enumerate(
         ["先定结论", "再写支撑", "配 TTS 干声", "字幕对齐", "卡片叠上去"])]},
     "note": "5 项"},
    {"out": "_edge-proscons-1.png", "tpl": "proscons", "width": 880, "style": "knowledge",
     "data": {"left_label": "不值", "left": ["要自己拼流水线"], "right_label": "值", "right": ["一个命令出片"]},
     "note": "左右各 1 项"},
    {"out": "_edge-tagcloud-1.png", "tpl": "tagcloud", "width": 880, "style": "knowledge",
     "data": {"kicker": "关键词", "items": ["完播率"]}, "note": "1 项"},
    {"out": "_edge-tagcloud-7.png", "tpl": "tagcloud", "width": 880, "style": "knowledge",
     "data": {"kicker": "7 项 + 中英混排", "items": ["完播率", "开头三秒 Hook", "字幕", "封面 CTR", "节奏", "钩子", "复盘"]},
     "note": "7 项 + 中英混排"},
    {"out": "_edge-metric-unit.png", "tpl": "metric", "width": 880, "style": "knowledge",
     "data": {"kicker": "数字带单位", "value": "1,284.6", "unit": "万次", "label": "30 天累计播放", "note": "口径：播放 ≥ 3s"},
     "note": "数字带单位"},
    {"out": "_edge-metric-cn.png", "tpl": "metric", "width": 880, "style": "knowledge",
     "data": _LEAD_METRIC, "note": "中文数字单位（lead 真机用例）"},
    {"out": "_edge-flow-long4.png", "tpl": "flow", "width": 880, "style": "knowledge",
     "data": {"kicker": "4 条长文案 → 纵向", "items": [
         "写稿：先把结论压成一句话，再往外长", "配音：TTS 出干声，逐句校对后按词切时间戳",
         "字幕：词级对齐 + 关键词高亮，不用手调一行", "出片：卡片自动叠上去，封面和发布包一起给"]},
     "note": "长文案自动转纵向（4 项）"},
    {"out": "_edge-flow-short3.png", "tpl": "flow", "width": 880, "style": "knowledge",
     "data": {"kicker": "短句 → 横向", "items": ["写稿", "配音", "出片"]}, "note": "短句保持横向（3 项）"},
    {"out": "_edge-myth-long.png", "tpl": "myth", "width": 880, "style": "knowledge",
     "data": {"label": "误区", "wrong": "字幕越花哨、特效越多，观众越觉得你的视频专业、用心、值得看完",
              "right": "字幕只做一件事：让人**一眼读完**", "right_label": "正解"},
     "note": "超长错误说法 + 高亮"},
    {"out": "_edge-definition-en.png", "tpl": "definition", "width": 880, "style": "knowledge",
     "data": {"kicker": "术语", "term": "词级时间戳 (word-level timestamp)", "sub": "word-level timestamp",
              "text": "每一个字都有自己的开始和结束时间，字幕才能**跟着声音逐字点亮**；没有它就只能按整句做卡拉 OK，节奏永远差半拍。"},
     "note": "中英混排词条 + 超长定义"},
    {"out": "_edge-bignum-2char.png", "tpl": "bignum-bg", "width": 880, "style": "knowledge",
     "data": {"text": "爆", "sub": "一条视频带来的全部咨询", "align": "left"}, "note": "1 个字 + 左对齐"},
    {"out": "_edge-chapter-nototal.png", "tpl": "chapter", "width": 880, "style": "knowledge",
     "data": {"no": "07", "title": "没有总章节数时的降级排版", "sub": "只显示单号"}, "note": "无 total"},
    {"out": "_edge-title-center.png", "tpl": "title", "width": 880, "style": "knowledge",
     "data": {"kicker": "CENTER", "title": "居中版式也要能压住", "accent_word": "压住", "en": "CENTERED LAYOUT",
              "align": "center"}, "note": "居中 + accent_word"},
    # ---------------- v4 边界：9:16 长标题溢出降级 / 无图 / 1 项 / 10 个词
    {"out": "_edge-title-24chars.png", "tpl": "title", "width": 880, "style": "knowledge",
     "data": {"title": "把剪辑字幕封面和发布包全部交给一条命令你只负责说清楚那句话"},
     "note": "9:16 · 标题 28 字（>20 字）降级策略验证"},
    {"out": "_edge-split-nomedia.png", "tpl": "split-media", "width": 880, "style": "knowledge",
     "data": {"text": "没有图的时候，正文独占整宽", "note": "无图分支"},
     "note": "无图 → 正文独占"},
    {"out": "_edge-split-right.png", "tpl": "split-media", "width": 880, "style": "knowledge",
     "data": {"text": "图在右边，**文字**先读", "side": "right", "ratio": "1:1",
              "image": "projects/_selftest/design/assets/_test-shot.jpg"},
     "note": "图右 + 1:1"},
    {"out": "_edge-checklist-1.png", "tpl": "checklist", "width": 880, "style": "knowledge",
     "data": {"items": ["只有一件事"]}, "note": "1 项"},
    {"out": "_edge-checklist-6.png", "tpl": "checklist", "width": 880, "style": "knowledge",
     "data": {"title": "六件事", "items": ["一", "二", "三", "四", "五", "六"]}, "note": "6 项"},
    {"out": "_edge-statpair-cn.png", "tpl": "stat-pair", "width": 880, "style": "knowledge",
     "data": {"before": {"value": "三小时", "label": "以前"}, "after": {"value": "八分钟", "label": "现在"},
              "delta": "快 22 倍"}, "note": "中文数字对比"},
    {"out": "_edge-ticker-3.png", "tpl": "ticker", "width": 880, "style": "knowledge",
     "data": {"items": ["完播率", "开头三秒", "字幕"]}, "note": "3 个词"},
    {"out": "_edge-ticker-progress.png", "tpl": "ticker", "width": 880, "style": "knowledge",
     "data": {"items": ["完播率", "开头三秒", "字幕", "封面", "节奏", "钩子"], "progress": 0.5},
     "note": "滚动 50% 中间态"},
    {"out": "_edge-numberhero-en.png", "tpl": "number-hero", "width": 880, "style": "knowledge",
     "data": {"value": "40", "unit": "分钟", "label": "以前一条片子手剪要这么久"},
     "note": "阿拉伯数字单数字"},
]


# ---------------------------------------------------------------- 版面拼图

def _load_card(path: Path, target_w: int) -> Image.Image:
    img = Image.open(path).convert("RGBA")
    if img.width != target_w:
        h = max(1, round(img.height * target_w / img.width))
        img = img.convert("RGBa").resize((target_w, h), Image.LANCZOS).convert("RGBA")
    return img


def _build_contact_sheet(entries: list[dict], out_path: Path, *,
                         width: int = 380, groups: list[tuple[str, list[str]]] | None = None,
                         title: str = "口播工坊 · 卡片视觉库",
                         subtitle: str = "", annotate: bool = False) -> Path:
    """20 模板 × 4 材质的联系表。groups 传 [(节标题, [模板...])] 会分节排版。"""
    pad, gap, label_h, head_h, section_h = 38, 22, 50, 150, 62
    by_key = {(e["tpl"], e["theme"]): e for e in entries}
    themes = [t for t in THEMES if any(e["theme"] == t for e in entries)]
    if groups is None:
        groups = [("", [t for t in TEMPLATE_ORDER if (t, themes[0]) in by_key])]
    thumbs: dict[tuple[str, str], Image.Image] = {}
    for e in entries:
        thumbs[(e["tpl"], e["theme"])] = _load_card(Path(e["path"]), width)
    row_h: dict[str, int] = {}
    for _, tpls in groups:
        for tpl in tpls:
            row_h[tpl] = max([thumbs[(tpl, th)].height for th in themes if (tpl, th) in thumbs] or [120])

    sheet_w = 2 * pad + len(themes) * width + (len(themes) - 1) * gap
    body_h = sum(section_h + sum(row_h[t] + label_h for t in tpls) + gap for _, tpls in groups if tpls)
    sheet_h = head_h + pad + body_h + pad
    sheet = _vertical_gradient((sheet_w, sheet_h), "#070A11", "#150C2E").convert("RGB")
    draw = ImageDraw.Draw(sheet, "RGBA")
    for gi in range(0, sheet_w, 80):
        draw.line([(gi, 0), (gi, sheet_h)], fill=(255, 255, 255, 6))
    for gj in range(0, sheet_h, 80):
        draw.line([(0, gj), (sheet_w, gj)], fill=(255, 255, 255, 5))

    f_title = _pil_font(46, bold=True)
    f_sub = _pil_font(21)
    f_head = _pil_font(26, bold=True)
    f_head2 = _pil_font(20)
    f_name = _pil_font(22, bold=True)
    f_meta = _pil_font(17)
    f_sect = _pil_font(25, bold=True)

    draw.text((pad, 30), title, font=f_title, fill=(240, 246, 255, 255))
    if subtitle:
        draw.text((pad, 88), subtitle, font=f_sub, fill=(150, 168, 200, 255))
    draw.text((sheet_w - pad, 40), "koubo/cards.py --selftest", font=f_meta, fill=(120, 136, 168, 255), anchor="ra")

    y_head = 118
    for ci, th in enumerate(themes):
        x = pad + ci * (width + gap)
        style_key = SELFTEST_STYLES.get(th, "knowledge")
        draw.text((x, y_head), th.upper(), font=f_head, fill=(236, 242, 255, 255))
        draw.text((x + 8 + draw.textlength(th.upper(), font=f_head), y_head + 5),
                  f"{THEME_CN[th]} · {style_key}", font=f_head2, fill=(130, 148, 182, 255))

    y = head_h + pad
    for gname, tpls in groups:
        if gname:
            draw.text((pad, y + 16), gname, font=f_sect, fill=(120, 210, 255, 255))
            lx = pad + draw.textlength(gname, font=f_sect) + 18
            draw.line([(lx, y + 30), (sheet_w - pad, y + 30)], fill=(90, 110, 160, 120), width=1)
            y += section_h
        for tpl in tpls:
            for ci, th in enumerate(themes):
                x = pad + ci * (width + gap)
                if ci == 0:
                    draw.text((x, y), tpl, font=f_name, fill=(226, 236, 255, 240))
                    draw.text((x + draw.textlength(tpl, font=f_name) + 8, y + 4),
                              TEMPLATES[tpl]["cn"], font=f_meta, fill=(130, 148, 182, 230))
                    e = by_key.get((tpl, th))
                    if annotate and e:
                        meta = e.get("meta") or {}
                        size = (e.get("alpha") or {}).get("size") or meta.get("size") or ()
                        tag = f"{size[0]}×{size[1]}" if len(size) == 2 else ""
                        bad = bool(meta.get("overflow")) or (e.get("squeeze") or 1) < 0.9
                        draw.text((x, y + 26), f"{tag}  {e.get('seconds', 0):.2f}s"
                                  + ("  ⚠︎" if bad else ""),
                                  font=f_meta, fill=(255, 190, 120, 255) if bad else (120, 140, 175, 230))
                thumb = thumbs.get((tpl, th))
                if thumb:
                    top = y + (30 if (annotate and ci == 0) else 30)
                    sheet.paste(thumb, (x, top), thumb)
            y += row_h[tpl] + label_h
        y += gap

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, "PNG", optimize=True)
    return out_path


def _cover(path: Path, w: int, h: int, blur: float = 0) -> Image.Image:
    im = Image.open(path).convert("RGB")
    s = max(w / im.width, h / im.height)
    im = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
    left, top = (im.width - w) // 2, (im.height - h) // 2
    im = im.crop((left, top, left + w, top + h))
    return im.filter(ImageFilter.GaussianBlur(blur)) if blur else im


def _material_bg(size: tuple[int, int] = (1080, 1920)) -> Image.Image:
    """程序化"素材图底"：不联网下素材，用仓库自带的 bokeh / blob 当一段 B-roll。

    做法：深色底铺 bokeh（亮斑当焦外高光）→ blob 铺一层柔光 → 双色调
    （深蓝 → 暖橙）→ 方向光 + 暗角 + 颗粒。目的是让卡片在"真实素材"上也能读，
    而不是只在纯渐变上好看。
    """
    W, H = size
    bg = config.ASSETS / "bg"
    spots = _cover(bg / "bokeh.png", W, H, blur=5).convert("RGBA")
    canvas = Image.alpha_composite(Image.new("RGBA", (W, H), (8, 11, 24, 255)), spots)
    blob = _cover(bg / "blob_soft.png", W, H, blur=130).convert("RGB")
    canvas = Image.blend(canvas.convert("RGB"), blob, 0.22).convert("RGBA")
    duotone = ImageOps.colorize(canvas.convert("L"), black=(4, 8, 20),
                                mid=(20, 52, 78), white=(240, 196, 148)).convert("RGBA")
    canvas = Image.blend(canvas, duotone, 0.62)
    streak = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(streak)
    sd.ellipse([-380, 180, 760, 1300], fill=(90, 160, 255, 34))
    sd.ellipse([520, 1000, 1560, 2000], fill=(255, 150, 80, 30))
    canvas = Image.alpha_composite(canvas, streak.filter(ImageFilter.GaussianBlur(170)))
    return Image.alpha_composite(canvas, Image.new("RGBA", (W, H), (4, 6, 16, 54)))


def _vignette_grain(base: Image.Image) -> Image.Image:
    W, H = base.size
    noise = Image.effect_noise((W, H), 22).convert("L").point(lambda v: int((v - 128) * 0.20 + 128))
    base = Image.alpha_composite(base, Image.merge("RGBA", (noise, noise, noise, Image.new("L", (W, H), 26))))
    vignette = Image.new("L", (W, H), 0)
    ImageDraw.Draw(vignette).ellipse([-W * 0.35, -H * 0.25, W * 1.35, H * 1.2], fill=255)
    vignette = vignette.filter(ImageFilter.GaussianBlur(160))
    dark = Image.new("RGBA", (W, H), (0, 0, 0, 120))
    return Image.composite(base, Image.alpha_composite(base, dark), vignette)


def _build_onbg(card_png: Path, out_path: Path, caption: str, *,
                card_w: int = 940, base: str = "grad") -> Path:
    """把同一张卡叠到两种底上：深色渐变底 / 素材图底（1080×1920）。"""
    W, H = 1080, 1920
    if base == "material":
        canvas = _material_bg((W, H))
        bg_note = "素材图底：assets/bg/bokeh + blob_soft 铺底（模拟 B-roll）"
    else:
        canvas = _vertical_gradient((W, H), _DARK_BG[0], _DARK_BG[1]).convert("RGBA")
        glow = Image.new("L", (W, H), 0)
        gd = ImageDraw.Draw(glow)
        gd.ellipse([-260, 260, 620, 1180], fill=46)
        gd.ellipse([620, 900, 1420, 1860], fill=34)
        glow = glow.filter(ImageFilter.GaussianBlur(180))
        tint = Image.new("RGBA", (W, H), (120, 150, 255, 255))
        canvas = Image.composite(tint, canvas, glow.point(lambda v: int(v * 0.55)))
        bg_note = "测试底：线性渐变 #0F172A → #2B1055 · 双柔光 + 噪声 + 暗角"

    canvas = _vignette_grain(canvas)
    card = _load_card(card_png, card_w)
    canvas.alpha_composite(card, ((W - card.width) // 2, int(H * 0.5 - card.height * 0.5)))
    # 底部压一条渐变遮罩：素材图底亮的地方也能读清说明文字
    ramp = Image.new("L", (1, 320))
    for i in range(320):
        ramp.putpixel((0, i), int(200 * (i / 319) ** 1.7))
    scrim = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    scrim.paste(Image.new("RGBA", (W, 320), (4, 6, 16, 255)), (0, H - 320), ramp.resize((W, 320)))
    canvas = Image.alpha_composite(canvas, scrim)
    d = ImageDraw.Draw(canvas, "RGBA")
    d.text((54, H - 96), caption, font=_pil_font(24), fill=(210, 222, 244, 155))
    d.text((54, H - 60), bg_note, font=_pil_font(20), fill=(150, 168, 200, 115))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out_path, "PNG", optimize=True)
    return out_path


# ---------------------------------------------------------------- 动效中间态：自检素材

# 「逐条点亮」自检用例：5 个模板各一组。flow 额外覆盖横向排版
# （横向时节点是一列一列排的，位移走 translateY，另一套规则）。
_ANIM_ACTIVE_CASES: list[dict] = [
    {"tpl": "steps", "slug": "steps", "note": "纵向步骤 · 4 条", "data": {
        "kicker": "HOW IT WORKS",
        "items": ["写稿：先定一句话结论", "配音：用 TTS 出干声",
                  "字幕：词级时间戳对齐", "出片：卡片自动叠上去"]}},
    {"tpl": "flow", "slug": "flow-v", "note": "纵向流程 · 4 节点", "data": {
        "kicker": "一条命令跑完", "orient": "v",
        "items": ["写稿：一句话结论", "配音：TTS 出干声", "字幕：词级对齐", "出片：卡片自动叠"]}},
    {"tpl": "bullets", "slug": "bullets", "note": "清单 · 4 条", "data": {
        "kicker": "这一套流程里",
        "items": ["一个命令出片", "字幕自动对齐", "卡片自动排版", "封面三尺寸一次出"]}},
    {"tpl": "timeline", "slug": "timeline", "note": "时间线 · 4 节点", "data": {
        "kicker": "8 分钟做完一条片子",
        "items": [{"time": "07:40", "text": "写完最后一版稿"},
                  {"time": "07:45", "text": "TTS 出干声并校对"},
                  {"time": "07:52", "text": "字幕与卡片自动对齐"},
                  {"time": "08:00", "text": "片子已经导出"}]}},
    {"tpl": "proscons", "slug": "proscons", "note": "值不值 · 左 3 + 右 3（active 按左→右扁平编号）", "data": {
        "title": "这套模板到底值不值",
        "left_label": "不值", "left": ["一次性买三个软件", "模板改不回原样", "导出还要再压一遍"],
        "right_label": "值", "right": ["一个命令出片", "字幕咬住每个字", "封面三尺寸一次出"]}},
    {"tpl": "flow", "slug": "flow-h", "note": "横向流程 · 3 短节点（位移走上移）", "data": {
        "kicker": "短句 → 横向", "orient": "h", "items": ["写稿", "配音", "出片"]}},
    {"tpl": "checklist", "slug": "checklist", "note": "可执行清单 · 4 条（勾选态）", "data": {
        "items": ["定一句话结论", "TTS 出干声并校对", "字幕按词对齐", "封面出三个尺寸"]}},
]

# 「数字滚动」自检用例：value 里故意带千分位 / 单位 / 整数，验证格式风格不变
_ANIM_COUNT_CASES: list[dict] = [
    {"tpl": "stat", "slug": "stat", "note": "三列数字（小数 / 百分号 / 整数）", "data": {
        "items": [{"value": "3.2", "label": "倍播放量"}, {"value": "87%", "label": "完播率"},
                  {"value": "9", "label": "张卡片"}],
        "note": "数据来源：账号后台 30 天均值"},
     "values": ["3.2", "87%", "9"]},
    {"tpl": "metric", "slug": "metric", "note": "巨数字 + 千分位小数（1,284.6 万次）", "data": {
        "kicker": "数据结论", "value": "1,284.6", "unit": "万次",
        "label": "30 天累计播放，**一条流水线**跑完", "note": "口径：播放 ≥ 3s 记一次"},
     "values": ["1,284.6"]},
    {"tpl": "number-hero", "slug": "number-hero", "note": "单数字英雄 · 阿拉伯数字 40", "data": {
        "value": "40", "unit": "分钟",
        "label": "以前一条片子手剪要这么久，现在只剩等渲染"},
     "values": ["40"]},
    {"tpl": "stat-pair", "slug": "stat-pair", "note": "两数对比 · 299 → 149（两个数字一起滚）", "data": {
        "before": {"value": "299", "label": "以前买三个软件", "unit": "元"},
        "after": {"value": "149", "label": "现在一套模板", "unit": "元"},
        "delta": "省一半"},
     "values": ["299", "149"]},
]

ANIM_PARTIALS = (0.0, 0.25, 0.5, 0.75, 1.0)


# ---------------------------------------------------------------- 动效中间态：量图工具


def _clamp_rect(rect: tuple[float, float, float, float], img: Image.Image) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = rect
    x0 = max(0, min(img.width - 1, int(round(x0))))
    y0 = max(0, min(img.height - 1, int(round(y0))))
    x1 = max(x0 + 1, min(img.width, int(round(x1))))
    y1 = max(y0 + 1, min(img.height, int(round(y1))))
    return x0, y0, x1, y1


def _alpha_center(img: Image.Image) -> tuple[float, tuple]:
    """非透明像素（alpha > 8）bbox 与它的 x/y 中心。"""
    box = img.convert("RGBA").getchannel("A").point(lambda v: 255 if v > 8 else 0).getbbox()
    if not box:
        return (0.0, 0.0), (0, 0, 0, 0)
    return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0), box


def _lum_mean(img: Image.Image, rect: tuple[float, float, float, float], inset: float = 0.10) -> float:
    """区域平均亮度（Rec.601 灰度均值，0~255）；四周内缩一点避开留白与圆角。"""
    x0, y0, x1, y1 = _clamp_rect(rect, img)
    dx, dy = (x1 - x0) * inset, (y1 - y0) * inset
    x0, x1 = int(x0 + dx), int(x1 - dx)
    y0, y1 = int(y0 + dy), int(y1 - dy)
    if x1 <= x0 or y1 <= y0:
        return 0.0
    g = img.convert("RGB").crop((x0, y0, x1, y1)).convert("L")
    hist = g.histogram()
    total = max(1, sum(hist))
    return sum(i * c for i, c in enumerate(hist)) / total


def _ink_bbox(img: Image.Image, rect: tuple[float, float, float, float]) -> tuple[int, int, int, int] | None:
    """区域里"少数派亮度"的 bbox —— 数字槽里的墨（亮字暗底 / 暗字亮底都吃）。"""
    x0, y0, x1, y1 = _clamp_rect(rect, img)
    g = img.convert("RGB").crop((x0, y0, x1, y1)).convert("L")
    hist = g.histogram()
    total = max(1, sum(hist))

    def pct(q: float) -> int:
        acc = 0
        for v, c in enumerate(hist):
            acc += c
            if acc >= total * q:
                return v
        return 255

    thr = (pct(0.04) + pct(0.96)) / 2.0
    bright = sum(hist[int(thr) + 1:])
    if bright <= total - bright:                      # 墨是少数派：亮字压暗底
        mask = g.point(lambda v: 255 if v > thr else 0)
    else:                                            # 暗字压亮底（paper）
        mask = g.point(lambda v: 255 if v < thr else 0)
    box = mask.getbbox()
    if not box:
        return None
    return (x0 + box[0], y0 + box[1], x0 + box[2], y0 + box[3])


def _frame_rect(css_rect: dict, box: tuple[int, int, int, int], out_w: int) -> tuple[float, float, float, float]:
    """cards.js 的 CSS 盒（文档坐标）→ 输出帧的像素坐标（同一条裁切+缩放链）。"""
    bx0, by0, _, _ = box
    scale = out_w / max(1, box[2] - bx0)
    return ((css_rect["x"] * DSF - bx0) * scale,
            (css_rect["y"] * DSF - by0) * scale,
            ((css_rect["x"] + css_rect["w"]) * DSF - bx0) * scale,
            ((css_rect["y"] + css_rect["h"]) * DSF - by0) * scale)


def _anim_item_count(tpl: str, data: dict) -> int:
    ctx = _ctx(tpl, data)
    if tpl == "proscons":
        return len(ctx["left_items"]) + len(ctx["right_items"])
    return len(ctx.get("items") or [])


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont,
               max_w: float) -> list[str]:
    """按测量宽度硬折行（中英混排都吃；\n 强制换行）。"""
    lines: list[str] = []
    for para in str(text).split("\n"):
        cur = ""
        for ch in para:
            if cur and draw.textlength(cur + ch, font=font) > max_w:
                lines.append(cur)
                cur = ch
            else:
                cur += ch
        lines.append(cur)
    return lines


def _build_anim_sheet(rows: list[tuple[str, str, list[tuple[str, str]]]], out_path: Path, *,
                      title: str, subtitle: str, thumb_w: int = 268) -> Path:
    """多组帧拼成一张条带（每组一行：左起 -1/0/1/2…），人眼直接看"像不像动画"。"""
    pad, gap, name_h, label_h = 34, 16, 34, 30
    prepared = []
    for name, note, items in rows:
        thumbs = [(_load_card(Path(path), thumb_w), label) for path, label in items]
        prepared.append((name, note, thumbs))
    row_h = [name_h + max(t.height for t, _ in thumbs) + label_h for _, _, thumbs in prepared]
    row_w = [len(thumbs) * thumb_w + max(0, len(thumbs) - 1) * gap for _, _, thumbs in prepared]
    sheet_w = 2 * pad + max(row_w or [thumb_w])
    f_title = _pil_font(40, bold=True)
    f_sub = _pil_font(19)
    f_name = _pil_font(25, bold=True)
    f_note = _pil_font(18)
    f_label = _pil_font(19, bold=True)
    probe = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    sub_lines = _wrap_text(probe, subtitle, f_sub, sheet_w - 2 * pad)
    head_h = 24 + 46 + 8 + 26 * len(sub_lines) + 22
    sheet_h = head_h + sum(row_h) + gap * max(0, len(prepared) - 1) + pad
    sheet = _vertical_gradient((sheet_w, sheet_h), "#070A11", "#160D31").convert("RGB")
    draw = ImageDraw.Draw(sheet, "RGBA")
    for gx in range(0, sheet_w, 80):
        draw.line([(gx, 0), (gx, sheet_h)], fill=(255, 255, 255, 6))
    for gy in range(0, sheet_h, 80):
        draw.line([(0, gy), (sheet_w, gy)], fill=(255, 255, 255, 5))
    draw.text((pad, 24), title, font=f_title, fill=(240, 246, 255, 255))
    for i, line in enumerate(sub_lines):
        draw.text((pad, 78 + i * 26), line, font=f_sub, fill=(150, 168, 200, 255))
    y = head_h
    for (name, note, thumbs), rh in zip(prepared, row_h):
        draw.text((pad, y + 4), name, font=f_name, fill=(226, 236, 255, 245))
        draw.text((pad + draw.textlength(name, font=f_name) + 12, y + 9), note,
                  font=f_note, fill=(130, 148, 182, 235))
        ty = y + name_h
        for ci, (thumb, label) in enumerate(thumbs):
            x = pad + ci * (thumb_w + gap)
            sheet.paste(thumb, (x, ty), thumb)
            draw.text((x + 2, ty + thumb.height + 6), label, font=f_label, fill=(120, 210, 255, 235))
        y += rh + gap
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, "PNG", optimize=True)
    return out_path


def _build_plan_sheet(rows: list[dict], out_path: Path, *, width: int = 300, cols: int = 4,
                      title: str = "", subtitle: str = "") -> Path:
    """默认材质配比表：每个模板一张（材质各不相同），按 cols 列网格排。

    和 _build_contact_sheet 的区别是"一卡一材质"，不是"一模板一行 × 四材质"。
    """
    pad, gap, label_h, head_h = 38, 22, 54, 132
    thumbs = [(r, _load_card(Path(r["path"]), width)) for r in rows]
    cell_w = width + gap
    n = len(thumbs)
    rows_n = (n + cols - 1) // cols
    row_h = [0] * rows_n
    for i, (_, im) in enumerate(thumbs):
        ri = i // cols
        row_h[ri] = max(row_h[ri], im.height)
    sheet_w = 2 * pad + cols * width + (cols - 1) * gap
    sheet_h = head_h + pad + sum(h + label_h for h in row_h) + pad
    sheet = _vertical_gradient((sheet_w, sheet_h), "#070A11", "#150C2E").convert("RGB")
    draw = ImageDraw.Draw(sheet, "RGBA")
    for gx in range(0, sheet_w, 80):
        draw.line([(gx, 0), (gx, sheet_h)], fill=(255, 255, 255, 6))
    for gy in range(0, sheet_h, 80):
        draw.line([(0, gy), (sheet_w, gy)], fill=(255, 255, 255, 5))
    f_title = _pil_font(44, bold=True)
    f_sub = _pil_font(20)
    f_name = _pil_font(21, bold=True)
    f_meta = _pil_font(16)
    draw.text((pad, 28), title, font=f_title, fill=(240, 246, 255, 255))
    if subtitle:
        draw.text((pad, 84), subtitle, font=f_sub, fill=(150, 168, 200, 255))
    y = head_h + pad
    for i, (r, im) in enumerate(thumbs):
        ri, ci = i // cols, i % cols
        x = pad + ci * cell_w
        if ci == 0 and ri > 0:
            y += row_h[ri - 1] + label_h
        yy = y
        theme = str(r.get("theme") or "")
        draw.text((x, yy), r["tpl"], font=f_name, fill=(226, 236, 255, 240))
        tw = draw.textlength(r["tpl"], font=f_name)
        draw.text((x + tw + 8, yy + 3), THEME_CN.get(theme, theme), font=f_meta,
                  fill=(120, 210, 255, 235))
        sheet.paste(im, (x, yy + 30), im)
        ws = r.get("whitespace")
        size = r.get("size") or ()
        meta_txt = (f"{theme} · " + (f"{size[0]}×{size[1]}" if len(size) == 2 else "")
                    + (f" · 留白 {ws:.0%}" if isinstance(ws, (int, float)) else "")
                    + (" · 眉标" if r.get("kicker") else ""))
        draw.text((x, yy + 34 + im.height), meta_txt, font=f_meta, fill=(126, 144, 180, 235))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, "PNG", optimize=True)
    return out_path


# ---------------------------------------------------------------- 自检

def selftest() -> int:
    from concurrent.futures import ThreadPoolExecutor

    SELFTEST_DIR.mkdir(parents=True, exist_ok=True)
    for old in SELFTEST_DIR.glob("*.png"):
        old.unlink()
    t_all = time.time()
    templates = list_templates()
    themes = list(THEMES)

    # ---- 1) 20 模板 × 4 材质（880 宽，各材质挑一个最能体现它的配色）
    jobs: list[dict] = [{
        "tpl": tpl, "theme": theme, "style": SELFTEST_STYLES[theme],
        "data": TEMPLATES[tpl]["sample"], "width": DEFAULT_WIDTH,
        "path": SELFTEST_DIR / f"{tpl}__{theme}.png",
    } for theme in themes for tpl in templates]

    results: list[dict] = []
    failures: list[str] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        warm_seconds = list(pool.map(_warm_up_worker, range(2)))
    with ThreadPoolExecutor(max_workers=2) as pool:
        for res in pool.map(_render_one, jobs):
            results.append(res)

    by_key = {(r["tpl"], r["theme"]): r for r in results}
    cold = max(results, key=lambda r: r["seconds"]) if results else None
    times = sorted(r["seconds"] for r in results)
    for r in results:
        a = r["alpha"]
        tag = f"{r['tpl']}__{r['theme']}"
        if not a["width_ok"]:
            failures.append(f"{tag}: 宽度不是 {DEFAULT_WIDTH}（{a['size']}）")
        if not r["ready"]:
            failures.append(f"{tag}: 页面排版未完成（JS 未 ready）")
        if not a["corners_clear"]:
            failures.append(f"{tag}: 四角不是全透明（角上 alpha={a.get('corner_alpha_max')} > 8）")
        if not (0.0003 <= a["transparent_ratio"] <= 0.985):
            failures.append(f"{tag}: 透明像素占比异常 {a['transparent_ratio']}")
        # 动画安全区：画布四周至少留 40 设备像素，进出场裁边时不切到卡片/阴影
        if r["raw_margin"] < 40:
            failures.append(f"{tag}: 画布留白不足 {r['raw_margin']}px < 40px（动画裁边会切到）")
        if r["meta"].get("overflow"):
            failures.append(f"{tag}: 文本溢出 {r['meta']['overflow']}")
        if r["meta"].get("theme") != r["theme"]:
            failures.append(f"{tag}: 实际材质 {r['meta'].get('theme')} != 期望 {r['theme']}")
        for key in ("ratio_text", "ratio_text2"):
            if r.get(key) is not None and r[key] < 4.5:
                failures.append(f"{tag}: {key} 对比度 {r[key]} < 4.5")

    load = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0
    timing_strict = load < 12.0
    if timing_strict and cold is not None and cold["seconds"] > 1.5:
        failures.append(f"单张耗时中位数/最慢 {cold['seconds']}s > 1.5s（机器负载 {load:.1f}）")
    if not timing_strict:
        _WARNINGS.append(
            f"当前机器负载 {load:.1f}（多会话共用），单张耗时会被拖慢，"
            "耗时数据仅作参考，不代表空闲机器性能"
        )

    # 契约命名 <tpl>.png = 默认配色（glass）
    for tpl in templates:
        src = SELFTEST_DIR / f"{tpl}__glass.png"
        if src.exists():
            (SELFTEST_DIR / f"{tpl}.png").write_bytes(src.read_bytes())

    # ---- 1.5) 默认材质配比：不写 @theme，按 THEME_PLAN 分材质
    # 这张表是"glass ≤ 40%""kicker ≤ 1/3""留白 ≥ 18%"三条设计准则的证据来源。
    plan_jobs = [{
        "tpl": tpl, "theme": "plan", "style": "knowledge",
        "data": TEMPLATES[tpl]["sample"], "width": DEFAULT_WIDTH,
        "path": SELFTEST_DIR / f"_plan-{tpl}.png",
    } for tpl in templates]
    plan_results: list[dict] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        for res in pool.map(_render_one, plan_jobs):
            plan_results.append(res)

    plan_rows = [{
        "tpl": r["tpl"], "theme": r["meta"].get("theme"), "size": r["alpha"]["size"],
        "kicker": r["kicker"], "whitespace": r["whitespace"],
        "overflow": r["meta"].get("overflow") or [],
        "seconds": r["seconds"], "path": str(Path(r["path"]).relative_to(config.ROOT)),
    } for r in plan_results]
    theme_counts: dict[str, int] = {t: 0 for t in THEMES}
    for row in plan_rows:
        theme_counts[row["theme"]] = theme_counts.get(row["theme"], 0) + 1
    n_tpl = max(1, len(plan_rows))
    glass_ratio = round(theme_counts.get("glass", 0) / n_tpl, 4)
    kicker_ratio = round(sum(1 for r in plan_rows if r["kicker"]) / n_tpl, 4)
    if glass_ratio > 0.40:
        failures.append(f"默认材质里 glass 占 {glass_ratio:.1%} > 40%（设计准则 3）")
    if kicker_ratio > 1 / 3 + 1e-9:
        failures.append(f"带 kicker 的卡占 {kicker_ratio:.1%} > 1/3（设计准则 3）")
    # 这些模板天生满幅：terminal 是"窗口"、ticker 是条带、bignum-bg 是背景层、
    # title / chapter / lower-third 是裸卡（没有底板，"留白"就是透明外扩，量不到）。
    _WS_EXEMPT = {"terminal", "ticker", "bignum-bg", "title", "chapter", "lower-third"}
    ws_low = [r for r in plan_rows
              if r["whitespace"] is not None and r["whitespace"] < 0.18
              and r["tpl"] not in _WS_EXEMPT]
    for r in ws_low:
        failures.append(f"{r['tpl']}: 留白 {r['whitespace']:.1%} < 18%（设计准则 3b）")
    for r in plan_rows:
        if r["overflow"]:
            failures.append(f"plan {r['tpl']}: 文本溢出 {r['overflow']}")
    plan_sheet = _build_plan_sheet(
        plan_rows, SELFTEST_DIR / "_plan-sheet.png", width=300, cols=4,
        title="口播工坊 · 默认材质配比（改后）",
        subtitle=(f"{len(plan_rows)} 模板按 THEME_PLAN 分材质："
                  + " / ".join(f"{THEME_CN.get(k, k)} {v}" for k, v in theme_counts.items())
                  + f" · glass {glass_ratio:.1%}（要求 ≤40%）· 带 kicker {kicker_ratio:.1%}（要求 ≤33.3%）"
                  + " · 缩略图下小字 = 材质 / 尺寸 / 实测留白占比"),
    )

    # ---- 2) 压力测试：超长文本 / 5 项 / 中英混排 / 数字带单位
    stress_jobs = [{
        "tpl": tpl, "theme": "glass", "style": "knowledge",
        "data": _stress_data(tpl), "width": DEFAULT_WIDTH,
        "path": SELFTEST_DIR / f"{tpl}__stress.png",
    } for tpl in templates]
    stress_results: list[dict] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        for res in pool.map(_render_one, stress_jobs):
            stress_results.append(res)
    for r in stress_results:
        if r["meta"].get("overflow"):
            failures.append(f"stress {r['tpl']}: 文本溢出 {r['meta']['overflow']}")
        if r["raw_margin"] < 40:
            failures.append(f"stress {r['tpl']}: 画布留白不足 {r['raw_margin']}px")
        if not r["ready"]:
            failures.append(f"stress {r['tpl']}: 页面排版未完成")

    # ---- 3) 边界用例（1 项 / 5 项 / 中英混排 / 中文数字 / accent 回退 …）
    edge_results: list[dict] = []
    for case in _EDGE_CASES:
        path, meta = render_card_info(case["tpl"], case["data"], width=case["width"],
                                      style_key=case["style"], out_path=str(SELFTEST_DIR / case["out"]))
        edge_results.append({
            "out": case["out"], "tpl": case["tpl"], "width": case["width"], "note": case["note"],
            "size": meta.get("size"), "overflow": meta.get("overflow"),
            "fitlog": (meta.get("fitlog") or ""), "seconds": meta.get("build_s"),
        })
        if meta.get("overflow"):
            failures.append(f"edge {case['out']}: 文本溢出 {meta['overflow']}")
        if not (meta.get("size") or [0])[0] == case["width"]:
            failures.append(f"edge {case['out']}: 宽度不是 {case['width']}")

    # ---- 4) lead 真机回归：flow / steps 在 880 / 925 / 1060 / 1240 四个宽度的字号
    lead_results: list[dict] = []
    for tpl in ("flow", "steps"):
        for w in (880, 925, 1060, 1240):
            out = SELFTEST_DIR / f"_{tpl}-w{w}.png"
            path, meta = render_card_info(tpl, _LEAD_FLOW, width=w, style_key="knowledge", out_path=str(out))
            fitlog = (meta.get("fitlog") or "").split(",")
            lead_results.append({
                "tpl": tpl, "width": w, "size": meta.get("size"), "overflow": meta.get("overflow"),
                "body_px": float(fitlog[0]) if fitlog and fitlog[0] else None,
                "seconds": meta.get("build_s"), "path": str(out.relative_to(config.ROOT)),
            })
            if meta.get("overflow"):
                failures.append(f"lead {tpl} w={w}: 文本溢出 {meta['overflow']}")
            if (meta.get("size") or [0])[1] < int(w * 0.5):
                failures.append(f"lead {tpl} w={w}: 卡片太扁 {meta.get('size')}（正文没撑起来）")
    path, meta = render_card_info("metric", _LEAD_METRIC, width=880, style_key="knowledge",
                                  out_path=str(SELFTEST_DIR / "_metric-cn.png"))
    lead_metric = {"size": meta.get("size"), "overflow": meta.get("overflow"),
                   "fitlog": meta.get("fitlog"), "path": "_selftest/cards/_metric-cn.png"}
    if meta.get("overflow"):
        failures.append(f"lead metric 中文数字: 文本溢出 {meta['overflow']}")

    # ---- 5) 宽度扫描：880 / 900 / 1060 / 1240，找出最容易溢出的模板
    def _cell(r: dict) -> dict:
        size = r["alpha"]["size"]
        return {"size": size, "overflow": r["meta"].get("overflow") or [],
                "squeeze": round(r["meta"].get("squeeze", 1.0), 3), "seconds": r["seconds"],
                "h_ratio": round(size[1] / max(1, size[0]), 3)}

    sweep: dict[tuple[str, int], dict] = {}
    for tpl in templates:
        sweep[(tpl, 880)] = _cell(by_key[(tpl, "glass")])
    sweep_jobs = [{
        "tpl": tpl, "theme": "glass", "style": "knowledge",
        "data": TEMPLATES[tpl]["sample"], "width": w,
        "path": SELFTEST_DIR / f"_sweep_{tpl}_{w}.png",
    } for w in SWEEP_WIDTHS[1:] for tpl in templates]
    sweep_results: list[dict] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        for res in pool.map(_render_one, sweep_jobs):
            sweep_results.append(res)
    # _render_one 的结果里没带 width，从出图尺寸反推
    for r in sweep_results:
        w = int(Image.open(r["path"]).width)
        sweep[(r["tpl"], w)] = _cell(r)
        if r["meta"].get("overflow"):
            failures.append(f"sweep {r['tpl']} w={w}: 文本溢出 {r['meta']['overflow']}")
    risk = []
    for tpl in templates:
        cells = [sweep[(tpl, w)] for w in SWEEP_WIDTHS if (tpl, w) in sweep]
        over = sum(1 for c in cells if c["overflow"])
        min_sq = min([c["squeeze"] for c in cells] or [1.0])
        risk.append({"tpl": tpl, "overflow_widths": over, "min_squeeze": round(min_sq, 3),
                     "worst": [w for w in SWEEP_WIDTHS if (tpl, w) in sweep
                               and (sweep[(tpl, w)]["overflow"] or sweep[(tpl, w)]["squeeze"] < 0.9)]})
    risk.sort(key=lambda r: (-r["overflow_widths"], r["min_squeeze"]))
    sweep_rows = [{"tpl": tpl, "width": w, **sweep[(tpl, w)]}
                  for tpl in templates for w in SWEEP_WIDTHS if (tpl, w) in sweep]
    # 高度吃紧榜：卡片高度 / 宽度（越大越可能顶到竖屏安全区）
    tall = sorted({r["tpl"] for r in sweep_rows},
                  key=lambda t: -max(sweep[(t, w)]["h_ratio"] for w in SWEEP_WIDTHS if (t, w) in sweep))[:5]
    tall_rows = [{"tpl": t, "h_ratio": {w: sweep[(t, w)]["h_ratio"] for w in SWEEP_WIDTHS if (t, w) in sweep}}
                 for t in tall]

    # ---- 6) 联系表（20×4）+ 分节版（_contact2）
    contact = _build_contact_sheet(
        results, SELFTEST_DIR / "_contact.png", width=360,
        title="口播工坊 · 卡片视觉库",
        subtitle=f"{len(templates)} 模板 × {len(themes)} 材质 · 透明 PNG · 设计宽度 880 铺满 880/1060/1240 · 叠在视频上用",
    )
    contact2 = _build_contact_sheet(
        results, SELFTEST_DIR / "_contact2.png", width=400, groups=TEMPLATE_GROUPS, annotate=True,
        title="口播工坊 · 卡片视觉库 v2",
        subtitle=(f"{len(templates)} 模板（v1 12 + v2 8）× {len(themes)} 材质 · 880 出图 · "
                  "缩略图下面的小字是实测尺寸 / 单张耗时（⚠︎ = 有溢出或字号被压 <90%）"),
    )

    # ---- 7) 叠加演示：同一张卡 × 深色渐变底 / 素材图底，各 3 张
    onbg_specs = [
        ("metric", "glass", "knowledge · glass · metric", "grad"),
        ("metric", "glass", "knowledge · glass · metric", "material"),
        ("timeline", "paper", "minimal · paper · timeline", "grad"),
        ("timeline", "paper", "minimal · paper · timeline", "material"),
        ("chapter", "neon", "news · neon · chapter", "grad"),
        ("chapter", "neon", "news · neon · chapter", "material"),
    ]
    onbg_paths = []
    for i, (tpl, theme, cap, base) in enumerate(onbg_specs, start=1):
        src = SELFTEST_DIR / f"{tpl}__{theme}.png"
        if src.exists():
            onbg_paths.append(_build_onbg(src, SELFTEST_DIR / f"_onbg2-{i}.png",
                                          f"{cap} · {'素材图底' if base == 'material' else '深色渐变底'}",
                                          base=base))

    # ---- 7.5) 动效中间态：逐条点亮（data.active）+ 数字滚动（data.partial）
    import hashlib
    import shutil

    anim_dir = SELFTEST_DIR / "anim"
    if anim_dir.exists():
        shutil.rmtree(anim_dir)
    anim_dir.mkdir(parents=True, exist_ok=True)

    anim_active: list[dict] = []
    anim_rows: list[tuple[str, str, list[tuple[str, str]]]] = []
    for case in _ANIM_ACTIVE_CASES:
        tpl, data, slug = case["tpl"], case["data"], case["slug"]
        n = _anim_item_count(tpl, data)
        variants = [{}] + [{"active": i} for i in range(n)]
        paths = render_frames(tpl, data, width=DEFAULT_WIDTH, style_key="knowledge",
                              out_dir=str(anim_dir), variants=variants, prefix=f"{slug}-")
        metas = last_frames_meta()
        imgs = [Image.open(p).convert("RGBA") for p in paths]
        sizes = [im.size for im in imgs]
        row: dict[str, Any] = {
            "tpl": tpl, "slug": slug, "note": case["note"], "items": n, "frames": len(paths),
            "sizes": sorted({f"{w}x{h}" for w, h in sizes}),
            "frame_s": [m.get("build_s") for m in metas],
            "geoms": [],
        }
        if len(set(sizes)) > 1:
            failures.append(f"anim {slug}: 帧尺寸不一致 {sizes}")
        if (DEFAULT_WIDTH, imgs[0].height) != sizes[0]:
            failures.append(f"anim {slug}: 宽度不是 {DEFAULT_WIDTH}")

        # 1) 非透明像素 bbox 中心不漂移（< 2px）
        centers = [_alpha_center(im)[0] for im in imgs]
        x_span = max(c[0] for c in centers) - min(c[0] for c in centers)
        y_span = max(c[1] for c in centers) - min(c[1] for c in centers)
        row["bbox_center_span"] = [round(x_span, 2), round(y_span, 2)]
        if x_span >= 2:
            failures.append(f"anim {slug}: 非透明像素 x 中心漂移 {x_span:.2f}px ≥ 2px")

        # 2) 布局不因 active 变化而移动（cards.js 几何探针；offsetLeft/Top 不含 transform）
        geoms = [geom_of(m).get("rows") or [] for m in metas]
        row["geoms"] = [len(g) for g in geoms]
        if any(len(g) != n for g in geoms):
            failures.append(f"anim {slug}: 几何探针行数 {[len(g) for g in geoms]} != {n}")
        deltas = []
        for g in geoms[1:]:
            if len(g) != len(geoms[0]):
                continue
            for a, b in zip(geoms[0], g):
                deltas += [abs(float(a[k]) - float(b[k])) for k in ("x", "y", "w", "h")]
        row["layout_max_delta_px"] = round(max(deltas), 2) if deltas else 0.0
        if deltas and max(deltas) > 0.5:
            failures.append(f"anim {slug}: active 变化让行布局移动了 {max(deltas):.2f}px（多帧叠加会抖）")

        # 3) 真的点亮了：当前行 vs 相邻行 平均亮度差 ≥ 12
        lums = []
        for i in range(1, len(imgs)):
            rows_i = geoms[i]
            if len(rows_i) != n:
                continue
            on_idx = i - 1
            adj_idx = on_idx + 1 if on_idx + 1 < n else on_idx - 1
            box = metas[i]["box"]
            lum_on = _lum_mean(imgs[i], _frame_rect(rows_i[on_idx], box, DEFAULT_WIDTH))
            lum_adj = _lum_mean(imgs[i], _frame_rect(rows_i[adj_idx], box, DEFAULT_WIDTH))
            diff = lum_on - lum_adj
            lums.append({"active": on_idx, "on": round(lum_on, 1),
                         "adj": round(lum_adj, 1), "diff": round(diff, 1)})
            # 「点亮」= 当前行与相邻行有足够亮度差，**方向随材质**：
            # 深色卡（glass / neon / bold 墨底）上当前行更亮；浅色卡（paper）上
            # 当前行是"更实的墨 + 强调色水洗"，反而更暗。所以这里校验 |Δ|，
            # 方向只在同一组帧内要求一致（不许动画中途翻转）。
            if abs(diff) < 12:
                failures.append(
                    f"anim {slug}: active={on_idx} 当前行与相邻行亮度差 {diff:.1f} < 12（没点亮）")
        signs = {1 if x["diff"] > 0 else -1 for x in lums}
        row["luminance_sign"] = ("+" if signs == {1} else ("-" if signs == {-1} else "mixed"))
        if len(signs) > 1:
            failures.append(
                f"anim {slug}: 点亮方向在帧之间翻转（{row['luminance_sign']}），材质/层级不一致")
        row["luminance"] = lums
        anim_active.append(row)

        labels = ["active=-1（最终态）"] + [f"active={i}" for i in range(n)]
        anim_rows.append((tpl, case["note"], list(zip(paths, labels))))

    # ---- 7.6) 数字滚动（stat / metric）
    anim_count: list[dict] = []
    anim_rows2: list[tuple[str, str, list[tuple[str, str]]]] = []
    for case in _ANIM_COUNT_CASES:
        tpl, data, slug = case["tpl"], case["data"], case["slug"]
        variants = [{"partial": p} for p in ANIM_PARTIALS]
        paths = render_frames(tpl, data, width=DEFAULT_WIDTH, style_key="knowledge",
                              out_dir=str(anim_dir), variants=variants, prefix=f"{slug}-")
        metas = last_frames_meta()
        imgs = [Image.open(p).convert("RGBA") for p in paths]
        sizes = [im.size for im in imgs]
        ref = anim_dir / f"{slug}-nopartial.png"
        render_card(tpl, data, width=DEFAULT_WIDTH, style_key="knowledge", out_path=str(ref))
        digest = {p: hashlib.md5(Path(p).read_bytes()).hexdigest() for p in paths + [str(ref)]}
        identical = digest[paths[-1]] == digest[str(ref)]
        row = {
            "tpl": tpl, "slug": slug, "note": case["note"], "frames": len(paths),
            "sizes": sorted({f"{w}x{h}" for w, h in sizes}),
            "frame_s": [m.get("build_s") for m in metas],
            "partial1_bytes_identical": identical,
            "digits": {f"{p:g}": [scale_num(v, p) for v in case["values"]] for p in ANIM_PARTIALS},
        }
        if len(set(sizes)) > 1:
            failures.append(f"count {slug}: 帧尺寸不一致 {sizes}")
        if not identical:
            failures.append(f"count {slug}: partial=1 与不带 partial 的输出不是逐字节一致")

        # 数字槽位不漂：每帧自己的几何 → 槽内墨迹 bbox 的水平中心
        geoms = [geom_of(m).get("rows") or [] for m in metas]
        rect_deltas = []
        for g in geoms[1:]:
            if len(g) != len(geoms[0]):
                continue
            for a, b in zip(geoms[0], g):
                rect_deltas += [abs(float(a[k]) - float(b[k])) for k in ("x", "y", "w", "h")]
        row["slot_max_delta_px"] = round(max(rect_deltas), 2) if rect_deltas else 0.0
        if rect_deltas and max(rect_deltas) > 0.5:
            failures.append(f"count {slug}: 数字槽位随 partial 移动了 {max(rect_deltas):.2f}px")
        # 数字区域不漂 —— 两个层次分开量：
        #  a) 数字的「渲染文本框」（浏览器 Range 实测 → 同一裁切/缩放链换算到帧像素）：
        #     这才是播放时肉眼会看到"左右跳"的东西，要求 < 2px；
        #  b) 槽内「墨迹 bbox」中心：字形侧边距天生不同（"1" 的墨比 "0" 窄一半），
        #     换数字必然有几 px 差异，所以只当回归闸门（< 20px：真把槽位改成左对齐/挪位会直接飙到 100px+）。
        tb_drifts: list[float] = []
        ink_drifts: list[float] = []
        spill_max = 0.0
        for ni, css_rect in enumerate(geoms[-1]):
            tb_xs, ink_xs = [], []
            for im, m in zip(imgs, metas):
                box = m["box"]
                rect = _frame_rect(css_rect, box, DEFAULT_WIDTH)
                tb = css_rect.get("tb")
                if tb:
                    tb_rect = _frame_rect(tb, box, DEFAULT_WIDTH)
                    tb_xs.append((tb_rect[0] + tb_rect[2]) / 2.0)
                ink = _ink_bbox(im, rect)
                if ink:
                    ink_xs.append((ink[0] + ink[2]) / 2.0)
                    spill_max = max(spill_max, rect[0] - ink[0], ink[2] - rect[2])
            if len(tb_xs) >= 2:
                drift = max(tb_xs) - min(tb_xs)
                tb_drifts.append(round(drift, 2))
                if drift >= 2:
                    failures.append(
                        f"count {slug}: 第 {ni + 1} 个数字文本框水平中心漂移 {drift:.2f}px ≥ 2px")
            if len(ink_xs) >= 2:
                drift = max(ink_xs) - min(ink_xs)
                ink_drifts.append(round(drift, 2))
                # 字形侧边距是**随字号线性放大**的（"4" 的左边距是 "0" 的好几倍）：
                # 232px 的 metric 容忍 20px，460px 的 number-hero 就得按比例放宽，
                # 否则量的是字形而不是槽位。真把槽位改歪会直接飙到 100px+。
                _r = _frame_rect(css_rect, metas[-1]["box"], DEFAULT_WIDTH)
                row_h = max(1.0, _r[3] - _r[1])
                tol = max(20.0, 0.10 * row_h)
                if drift >= tol:
                    failures.append(
                        f"count {slug}: 第 {ni + 1} 个数字墨迹 bbox 水平漂移 {drift:.2f}px ≥ {tol:.1f}px"
                        "（字形侧边距解释不了这么多，槽位多半真挪了）")
        row["num_text_center_drift_px"] = tb_drifts
        row["num_ink_center_drift_px"] = ink_drifts
        row["ink_spill_px"] = round(spill_max, 2)
        if spill_max > 2:
            failures.append(f"count {slug}: 数字墨迹越出槽位 {spill_max:.2f}px（会压到单位/相邻列）")
        # 真滚了：相邻帧必须有像素差异
        moved = []
        for a, b in zip(imgs, imgs[1:]):
            diff_box = ImageChops.difference(a.convert("RGB"), b.convert("RGB")).getbbox()
            moved.append(bool(diff_box))
        row["digits_changed"] = moved
        if not all(moved):
            failures.append(f"count {slug}: 部分 partial 之间像素完全没变（数字没滚）")
        anim_count.append(row)

        labels = [f"partial={p:g}" for p in ANIM_PARTIALS]
        anim_rows2.append((tpl, case["note"], list(zip(paths, labels))))

    # ---- 7.7) 兜底：active 越界/脏值、partial 脏值 都不许炸，也不许渲出"全灭"的卡
    fb_dir = anim_dir / "fallback"
    fb_dir.mkdir(parents=True, exist_ok=True)

    def _digest(tpl: str, data: dict, tag: str) -> str:
        out = fb_dir / f"{tpl}-{tag}.png"
        render_card(tpl, data, width=DEFAULT_WIDTH, style_key="knowledge", out_path=str(out))
        return hashlib.md5(out.read_bytes()).hexdigest()

    anim_fallback: list[dict] = []
    steps_data = _ANIM_ACTIVE_CASES[0]["data"]
    n_steps = _anim_item_count("steps", steps_data)
    expect_clamp = _digest("steps", {**steps_data, "active": n_steps - 1}, "last")
    expect_final = _digest("steps", steps_data, "final")
    for tag, patch, expect, label in (
        ("active-99", {"active": 99}, expect_clamp, "active=99 越界 → 夹到末条"),
        ("active-x", {"active": "不是数字"}, expect_final, "active 非数字 → 不点亮（最终态）"),
        ("active-none", {"active": None}, expect_final, "active=None → 不点亮"),
        ("active-neg", {"active": -3}, expect_final, "active=-3 → 不点亮"),
    ):
        ok = _digest("steps", {**steps_data, **patch}, tag) == expect
        anim_fallback.append({"case": tag, "label": label, "ok": ok})
        if not ok:
            failures.append(f"fallback {tag}: 兜底输出不等于期望（{label}）")

    metric_data = _ANIM_COUNT_CASES[1]["data"]
    expect_final_num = _digest("metric", metric_data, "final")
    expect_zero = _digest("metric", {**metric_data, "partial": 0}, "zero")
    for tag, patch, expect, label in (
        ("partial-2", {"partial": 2}, expect_final_num, "partial=2 越界 → 夹到 1（最终值）"),
        ("partial-x", {"partial": "算不出来"}, expect_final_num, "partial 脏值 → 按 1（最终值）"),
        ("partial-neg", {"partial": -0.5}, expect_zero, "partial=-0.5 → 夹到 0"),
    ):
        ok = _digest("metric", {**metric_data, **patch}, tag) == expect
        anim_fallback.append({"case": tag, "label": label, "ok": ok})
        if not ok:
            failures.append(f"fallback {tag}: 兜底输出不等于期望（{label}）")

    strip_steps = _build_anim_sheet(
        anim_rows, SELFTEST_DIR / "_anim-steps.png",
        title="动效中间态 ① · 逐条点亮（data.active）",
        subtitle=("同一张卡渲多帧 → ffmpeg 按时间切帧叠加。当前条：强调色序号 + 全不透明 + 高亮背景条 + 轻微位移；"
                  "未到 opacity .42 + 序号变灰；已过 .78 + 强调色描边序号。\n"
                  "每行帧的 PNG 尺寸、行位置逐帧完全一致（卡片不会因为 active 变化而移动）。"),
    )
    strip_count = _build_anim_sheet(
        anim_rows2, SELFTEST_DIR / "_anim-count.png",
        title="动效中间态 ② · 数字滚动（data.partial）",
        subtitle=("整数按 round(target×partial) 滚，千分位/小数位/单位风格不变；最终值做隐形宽度尺把槽位撑住，"
                  "中间值在槽内居中 → 数字 bbox 中心、单位、label、note 一动不动。partial=1 与不带参数的输出逐字节一致。"),
    )

    # ---- 8) 报告
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "backend": getattr(_renderer(), "backend", "?"),
        "templates": templates,
        "groups": {g: tpls for g, tpls in TEMPLATE_GROUPS},
        "themes": themes,
        "anim_safe": {tpl: ANIM_SAFE.get(tpl, True) for tpl in templates},
        "cards": [{
            "tpl": r["tpl"], "theme": r["theme"], "style": r["style"],
            "path": str(Path(r["path"]).relative_to(config.ROOT)),
            "size": r["alpha"]["size"], "seconds": r["seconds"],
            "transparent_ratio": r["alpha"]["transparent_ratio"],
            "solid_margin": r["alpha"]["solid_margin"], "raw_margin": r["raw_margin"],
            "ready": r["ready"],
            "ratio_text": r.get("ratio_text"), "ratio_text2": r.get("ratio_text2"),
            "overflow": r["meta"].get("overflow") or [],
            "squeeze": round(r["meta"].get("squeeze", 1.0), 3),
            "anim_safe": r["meta"].get("anim_safe"), "full_bleed": r["meta"].get("full_bleed"),
        } for r in results],
        "stress": [{"tpl": r["tpl"], "size": r["alpha"]["size"], "overflow": r["meta"].get("overflow") or [],
                    "seconds": r["seconds"], "squeeze": round(r["meta"].get("squeeze", 1.0), 3)}
                   for r in stress_results],
        "edge": edge_results,
        "lead_regression": {"flow_and_steps": lead_results, "metric_cn": lead_metric},
        "sweep": {"widths": list(SWEEP_WIDTHS), "rows": sweep_rows, "risk": risk, "tallest": tall_rows},
        "timing": {
            "count": len(times),
            "avg_s": round(sum(times) / max(1, len(times)), 3),
            "p50_s": round(times[len(times) // 2], 3),
            "max_s": round(times[-1], 3),
            "total_s": round(time.time() - t_all, 2),
            "cold_start_s": round(max(warm_seconds) if warm_seconds else 0.0, 2),
        },
        "design_audit": {
            "theme_plan": theme_mix(),
            "default_theme_counts": theme_counts,
            "glass_ratio": glass_ratio,
            "kicker_ratio": kicker_ratio,
            "default_rows": plan_rows,
            "whitespace_min": min([r["whitespace"] for r in plan_rows
                                   if r["whitespace"] is not None] or [None]) if plan_rows else None,
            "contrast_floor": {
                "text": min([r.get("ratio_text") or 99 for r in results] or [99]),
                "text2": min([r.get("ratio_text2") or 99 for r in results] or [99]),
            },
        },
        "artifacts": {"contact": str(contact.relative_to(config.ROOT)),
                      "contact2": str(contact2.relative_to(config.ROOT)),
                      "plan_sheet": str(plan_sheet.relative_to(config.ROOT)),
                      "onbg2": [str(p.relative_to(config.ROOT)) for p in onbg_paths],
                      "anim_steps": str(strip_steps.relative_to(config.ROOT)),
                      "anim_count": str(strip_count.relative_to(config.ROOT))},
        "anim": {
            "active": {"field": "active", "values": "[-1, 0, 1, … n-1]", "cases": anim_active},
            "count": {"field": "partial", "values": list(ANIM_PARTIALS), "cases": anim_count},
            "fallback": anim_fallback,
        },
        "failures": failures,
        "warnings": warnings(),
    }
    (SELFTEST_DIR / "_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------------- 打印
    try:
        load = os.getloadavg()[0]
    except Exception:
        load = 0.0
    print(f"\n口播工坊 · 卡片自检  ({len(templates)} 模板 × {len(themes)} 材质 = {len(results)} 张"
          f" + 压力 {len(stress_results)} + 边界 {len(edge_results)} + 宽度扫描 {len(sweep_results)})")
    print(f"输出目录: {SELFTEST_DIR}")
    print(f"后端: {report['backend']}   单张耗时: 平均 {report['timing']['avg_s']}s / p50 {report['timing']['p50_s']}s / "
          f"最慢 {report['timing']['max_s']}s   （浏览器冷启动 {report['timing'].get('cold_start_s')}s，不计入单张）")
    print(f"总计 {report['timing']['total_s']}s   机器负载 {load:.1f}\n")

    head = f"{'模板':<14}{'材质':<7}{'尺寸':<12}{'透明':<8}{'留边':<7}{'对比度(主/次)':<16}{'压缩':<7}{'耗时':<7}"
    print(head)
    print("-" * 96)
    for theme in themes:
        for tpl in templates:
            r = by_key[(tpl, theme)]
            a = r["alpha"]
            over = r["meta"].get("overflow") or []
            print(f"{tpl:<14}{theme:<7}{str(a['size']):<12}{a['transparent_ratio']:<8.3f}"
                  f"{str(r['raw_margin']):<7}{str(r.get('ratio_text')) + '/' + str(r.get('ratio_text2')):<16}"
                  f"{r['meta'].get('squeeze', 1.0):<7.2f}{r['seconds']:<7.2f}"
                  + ("  溢出:" + ",".join(over) if over else ""))

    print("\n压力测试（超长文本 / 5 项 / 中英混排 / 数字带单位）:")
    for r in stress_results:
        print(f"  {r['tpl']:<14} {str(r['alpha']['size']):<12} 压缩={r['meta'].get('squeeze', 1.0):<5.2f} "
              f"溢出={r['meta'].get('overflow') or '无'}  {r['seconds']:.2f}s")

    print("\n边界用例（1 项 / 5 项 / 中英混排 / 中文数字 / accent 回退）:")
    for e in edge_results:
        print(f"  {e['out']:<28} {str(e['size']):<12} 溢出={e['overflow'] or '无':<12} {e['note']}")

    print("\nlead 真机回归 · flow / steps 字号随宽度（同一组 3 条长文案）:")
    for r in lead_results:
        body = f"{r['body_px']:.1f}px" if r["body_px"] else "?"
        print(f"  {r['tpl']:<6} w={r['width']:<5} {str(r['size']):<12} 正文字号={body:<8} "
              f"溢出={r['overflow'] or '无'}  {r['seconds']}s")
    print(f"  metric  中文数字（二十分钟）      {str(lead_metric['size']):<12} 溢出={lead_metric['overflow'] or '无'}")

    print("\n宽度扫描（880/900/1060/1240）· 最容易溢出 / 字号被压最狠的模板（前 5）:")
    for r in risk[:5]:
        print(f"  {r['tpl']:<14} 溢出宽度数={r['overflow_widths']}  最小压缩={r['min_squeeze']:.2f}  "
              f"吃紧的宽度={r['worst'] or '无'}")
    print("高度吃紧榜（卡高/卡宽，越大越容易顶竖屏安全区）:")
    for r in tall_rows:
        print(f"  {r['tpl']:<14} " + "  ".join(f"{w}:{v:.2f}" for w, v in r["h_ratio"].items()))

    print("\n动效安全区:")
    print("  " + "  ".join(f"{tpl}={'缩放 OK' if ANIM_SAFE.get(tpl, True) else '别缩放'}" for tpl in templates))
    print(f"  bold 材质是整块实底（full_bleed=True），动效层见 animation_flags()")

    print("\n动效中间态 ① 逐条点亮（data.active）：active=-1 ↔ 0..n-1 多帧")
    for r in anim_active:
        lum = "  ".join(f"[{x['active']}] 当前{x['on']:.0f} vs 邻{x['adj']:.0f} (Δ{x['diff']:+.1f})"
                        for x in r["luminance"])
        print(f"  {r['slug']:<10} {r['items']} 条 · {r['frames']} 帧 · 尺寸 {','.join(r['sizes'])} · "
              f"bbox 中心漂移 {r['bbox_center_span'][0]:.2f}px · 行布局位移 {r['layout_max_delta_px']:.2f}px")
        print(f"             {lum}")
    print("\n动效中间态 ② 数字滚动（data.partial = 0/0.25/0.5/0.75/1）：")
    for r in anim_count:
        seq = " → ".join(" ".join(v) for v in r["digits"].values())
        print(f"  {r['slug']:<10} {r['frames']} 帧 · 尺寸 {','.join(r['sizes'])} · "
              f"槽位位移 {r['slot_max_delta_px']:.2f}px · 文本框中心漂移 {r['num_text_center_drift_px']}px · "
              f"墨迹中心漂移 {r['num_ink_center_drift_px']}px · 溢出槽位 {r['ink_spill_px']}px · "
              f"partial=1 逐字节一致={r['partial1_bytes_identical']}")
        print(f"             {seq}")

    if anim_fallback:
        bad_fb = [x for x in anim_fallback if not x["ok"]]
        print(f"\n兜底（越界/脏值）：{len(anim_fallback) - len(bad_fb)}/{len(anim_fallback)} 通过  "
              + "  ".join(f"{x['case']}={'✓' if x['ok'] else '✗'}" for x in anim_fallback))

    print("\n默认材质配比（不写 @theme，按 THEME_PLAN）：")
    print("  " + "  ".join(f"{THEME_CN.get(k, k)}={v}" for k, v in theme_counts.items())
          + f"   glass 占比 {glass_ratio:.1%}（≤40%）  带 kicker {kicker_ratio:.1%}（≤33.3%）")
    for r in plan_rows:
        ws = f"{r['whitespace']:.0%}" if isinstance(r["whitespace"], (int, float)) else "?"
        print(f"  {r['tpl']:<14}{r['theme']:<7}{str(r['size']):<12}留白 {ws:<6}"
              + ("眉标 " if r["kicker"] else "     ")
              + ("  溢出:" + ",".join(r["overflow"]) if r["overflow"] else ""))

    print(f"\n默认材质配比表: {plan_sheet}")
    print(f"\nContact sheet: {contact}")
    print(f"分节联系表:   {contact2}")
    for p in onbg_paths:
        print(f"叠加演示:     {p}")
    print(f"动画条带:     {strip_steps}")
    print(f"动画条带:     {strip_count}")
    if failures:
        print(f"\n❌ 自检未通过（{len(failures)} 项）:")
        for f in failures:
            print("  -", f)
        return 1
    print("\n✅ 自检全部通过：尺寸/透明/留边(≥40px)/对比度/无溢出/耗时 均达标")
    if warnings():
        print("提示:")
        for w in warnings():
            print("  -", w)
    return 0


# ---------------------------------------------------------------- CLI

def _cli(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m koubo.cards", description="口播工坊卡片渲染")
    ap.add_argument("--selftest", action="store_true", help="渲染 12 模板 × 4 材质并自检")
    ap.add_argument("--list", action="store_true", help="列出模板")
    ap.add_argument("--schema", metavar="TPL", help="打印模板 schema（JSON）")
    ap.add_argument("--render", metavar="TPL", help="渲染单张卡片")
    ap.add_argument("--data", default="{}", help="JSON 字符串或 JSON 文件路径")
    ap.add_argument("--style", default="knowledge", help="风格 key，可写 knowledge@neon 强制材质")
    ap.add_argument("--width", type=int, default=DEFAULT_WIDTH, help="输出宽度（880 竖屏 / 1240 横屏）")
    ap.add_argument("--out", default="card.png", help="输出 PNG 路径")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
    if args.list:
        for tpl in list_templates():
            print(f"{tpl:<14}{TEMPLATES[tpl]['cn']}")
        return 0
    if args.schema:
        print(json.dumps(template_schema(args.schema), ensure_ascii=False, indent=2))
        return 0
    if args.render:
        raw = args.data
        if Path(raw).exists():
            raw = Path(raw).read_text(encoding="utf-8")
        data = json.loads(raw)
        path = render_card(args.render, data, width=args.width, style_key=args.style, out_path=args.out)
        meta = last_meta()
        print(f"{path}  {meta.get('size')}  {meta.get('build_s')}s  theme={meta.get('theme')}")
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
