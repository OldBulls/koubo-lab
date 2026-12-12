"""口播工坊 —— 字幕引擎：Plan.lines(词级时间) → ASS，并烧进视频。

一、为什么是"整行文本 + 内联换色"而不是"逐词绝对定位"
------------------------------------------------------------------
libass 的行内起点/advance、字体回退、禁则都只在它自己排版时才对得上；任何我们
自己算的 \\pos(x,y) 只要和 libass 的字体度量差一点，词与词之间就会出现空洞、
高亮字形错位。所以这里只做一件事：

    **一条字幕 = 一串按词时间切分的事件，每条事件的 Text 都是整行完整文本，
      只给"当前词"套上颜色/缩放标签，其它词保持正文色。**

排版由 libass 算一次，所有事件共用同一份布局 —— 不可能错位、不可能重影；
换行由我们决定（\\N），位置由 \\an2 + MarginV 决定。

二、其它要点
------------------------------------------------------------------
1. 断行：标点 > 词边界 > 字；每行同时受 ``style.sub_max_chars`` 与实测像素宽度约束
   （宽度用 PIL 按真实字体量，留 4% 余量），绝不在 TTS 词内部断开。
2. 翻页优先落在标点上，但只在标点过了本页容量 70% 时才提前切，避免碎页。
3. 位置：PlayRes = plan 画幅；MarginV = platform.safe_bottom 按画幅换算 + 呼吸位，
   竖屏字幕底边落在画幅 ~72%，一页 1 行 / 2 行都从同一条底线往上长，不跳动。
4. 四种风格（style.sub_style）：pop / karaoke / plain / box；字号、描边、阴影、
   字体全部取自 config.STYLES；描边色/阴影色/底板色由 bg_from / text 推导
   （config 没有这两个字段，见 docs/reports/subs.md）。
5. 关键词 line.emph：常驻主色（karaoke 用主色描边），和"当前词"高亮不冲突。
6. 入场 \\fad 淡入、句尾淡出；弹跳用 \\t 收在 110ms 内（停顿后回到 100%，
   所以静止状态每条事件布局完全一致，不会因为高亮而整行抖）。
7. 边界：空行跳过；words 缺失按字符数均分；words 与 text 不一致时以 text 为准并告警。
8. 字体：优先 assets/fonts 里的自带字体（MiSans 用 Semibold/Heavy 等真实字重，
   不合成粗体），没有才退回系统字体；ASS 里写明实际字体，烧制时带 fontsdir。
"""
from __future__ import annotations

import argparse
import copy
import unicodedata
import json
import math
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from . import config as C
from .models import Line, Plan, Word

# ------------------------------------------------------------------ 常量

#: 配置字体在本机缺失时按这个顺序找替代（黑体、够粗、字形干净）
FONT_FALLBACKS: tuple[str, ...] = (
    "Source Han Sans SC",
    "Noto Sans CJK SC",
    "Hiragino Sans GB",
    "Heiti SC",
    "STHeiti",
    "Lantinghei SC",
    "Songti SC",
    "Arial Unicode MS",
)

#: 自带字体里挑字重的偏好：粗体（sub_bold=True）优先 Semibold，其次 Heavy/Medium
WEIGHT_PREF_BOLD: tuple[str, ...] = ("Semibold", "SemiBold", "Medium", "Bold", "Heavy", "Regular")
WEIGHT_PREF_REGULAR: tuple[str, ...] = ("Regular", "Medium", "Light", "Book")

#: 入场/退场淡入淡出（毫秒）。句首不要"啪"地跳出来。
FADE_IN_MS = 140
FADE_OUT_MS = 90

#: 每行字数上限的容差（真正硬约束是实测像素宽度；这里只防止行太挤）
CHARS_TOLERANCE = 0.9

#: 一次最多显示几行（box 风格用单行"卡片"，两行底板会互相压边）
MAX_ROWS = 2
MAX_ROWS_BY_STYLE = {"box": 1}

#: 弹跳峰值与时长（ms）；峰值 1.10 ≈ 主创要求的 1.08~1.12
POP_SCALE = {"pop": 1.10, "plain": 1.07, "box": 1.10, "karaoke": 1.0}
POP_MS = 110

PUNCT_STRONG = "。？！?!…"
PUNCT_WEAK = "，、；：,;:"
PUNCT_ALL = PUNCT_STRONG + PUNCT_WEAK
CLOSERS = "。，、；：？！）」』】》”’…·"
OPENERS = "（「『【《“‘"

#: 中西文混排间距（用字体里的 thin space，0.2em；字体没有就退回 \\h）
THIN_SPACE = "\u2009"

#: 最近一次 build_ass 的报告
LAST_REPORT: dict[str, Any] = {}


# ------------------------------------------------------------------ 颜色 / 时间

def _hex_rgb(value: str, default: str = "#FFFFFF") -> tuple[int, int, int]:
    base = default or "#FFFFFF"
    s = (value or "").strip() or base
    if not s.startswith("#"):
        s = "#" + s
    if len(s) == 4:
        s = "#" + "".join(ch * 2 for ch in s[1:])
    try:
        return (int(s[1:3], 16), int(s[3:5], 16), int(s[5:7], 16))
    except Exception:
        return _hex_rgb(base, "#FFFFFF") if s != base else (255, 255, 255)


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))  # type: ignore[return-value]


def _luma(rgb: tuple[int, int, int]) -> float:
    r, g, b = rgb
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0


def _ass_color(rgb: tuple[int, int, int], alpha: int = 0) -> str:
    r, g, b = rgb
    return f"&H{alpha & 0xFF:02X}{b & 0xFF:02X}{g & 0xFF:02X}{r & 0xFF:02X}"


def _ass_c(rgb: tuple[int, int, int]) -> str:
    r, g, b = rgb
    return f"&H{b:02X}{g:02X}{r:02X}&"


def _cs(t: float) -> int:
    """秒 → 百分秒（整数）。所有时间都走这里，相邻事件首尾严格相等，不闪。"""
    if t is None or not math.isfinite(t):
        return 0
    return max(0, int(round(float(t) * 100)))


def _ass_time(cs: int) -> str:
    cs = max(0, int(cs))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, c = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def _esc(text: str) -> str:
    """转义 ASS 控制符（顺序不能反）。"""
    return (
        (text or "")
        .replace("\\", "\\\\")
        .replace("{", "\\{")
        .replace("}", "\\}")
        .replace("\n", " ")
        .replace("\r", "")
    )


# ------------------------------------------------------------------ 字体

@dataclass
class FontInfo:
    """最终写进 ASS 的 Fontname + 用来量宽度的字体文件。"""
    family: str                 # 写进 ASS 的名字（可能是 PostScript 名，如 MiSans-Semibold）
    path: str | None = None     # 用来量宽度的字体文件
    index: int = 0
    real_family: str = ""       # 人类可读的家族名
    weight: str = ""            # Regular / Semibold / Heavy ...
    needs_fontsdir: bool = False
    fallback_from: str = ""
    note: str = ""
    has_thin_space: bool = False
    _pil: Any = field(default=None, repr=False)

    def measure(self, text: str, size: int) -> float:
        if not text:
            return 0.0
        if self.path:
            try:
                from PIL import ImageFont

                if self._pil is None or getattr(self._pil, "size", None) != size:
                    self._pil = ImageFont.truetype(self.path, size, index=self.index)
                return float(self._pil.getlength(text))
            except Exception:
                pass
        w = 0.0
        for ch in text:
            if _is_cjk(ch) or ch in CLOSERS or ch in OPENERS:
                w += 1.0
            elif ch.isspace():
                w += 0.28
            elif ch.isdigit():
                w += 0.56
            elif ch.isupper():
                w += 0.66
            else:
                w += 0.52
        return w * size


def _fc(args: Sequence[str]) -> str:
    fc = shutil.which("fc-match")
    if not fc:
        return ""
    try:
        r = subprocess.run([fc, *args], capture_output=True, text=True, timeout=10)
        return r.stdout.strip()
    except Exception:
        return ""


def _fc_families(name: str) -> list[str]:
    return [p.strip() for p in _fc(["-f", "%{family}", name]).split(",") if p.strip()]


def _fc_file(name: str, bold: bool) -> tuple[str | None, int]:
    pattern = name + (":weight=bold" if bold else "")
    parts = _fc(["-f", "%{file}\n%{index}", pattern]).splitlines()
    path = parts[0].strip() if parts and parts[0].strip() else None
    index = 0
    if len(parts) > 1:
        try:
            index = int(parts[1].strip())
        except Exception:
            index = 0
    return path, index


def _ps_name(path: str, fallback_family: str, style: str) -> str:
    """字体的 PostScript 名（libass 的 coretext provider 认它，能精确指定字重）。"""
    fs = shutil.which("fc-scan")
    if fs:
        try:
            r = subprocess.run([fs, "--format", "%{postscriptname}", path],
                               capture_output=True, text=True, timeout=10)
            name = r.stdout.strip()
            if name:
                return name
        except Exception:
            pass
    fam = fallback_family.replace(" ", "")
    return f"{fam}-{style.replace(' ', '')}" if style else fam


_CHARSET_CACHE: dict[str, bool] = {}


def _has_char(path: str, cp: int) -> bool:
    if not path:
        return False
    if path in _CHARSET_CACHE:
        return _CHARSET_CACHE[path]
    ok = False
    fs = shutil.which("fc-scan")
    if fs:
        try:
            r = subprocess.run([fs, "--format", "%{charset}", path],
                               capture_output=True, text=True, timeout=15)
            lo, hi = cp, cp
            for token in r.stdout.split():
                if "-" in token:
                    a, _, b = token.partition("-")
                    try:
                        a_i, b_i = int(a, 16), int(b, 16)
                    except ValueError:
                        continue
                    if a_i <= cp <= b_i:
                        ok = True
                        break
                else:
                    try:
                        if int(token, 16) == cp:
                            ok = True
                            break
                    except ValueError:
                        continue
        except Exception:
            ok = False
    _CHARSET_CACHE[path] = ok
    return ok


def _font_in_assets() -> list[dict[str, Any]]:
    """assets/fonts 下自带的字体（lead 放进来就能自动用上，不用装系统）。"""
    found: list[dict[str, Any]] = []
    try:
        files = sorted(C.FONTS.glob("*"))
    except Exception:
        return found
    for p in files:
        if p.suffix.lower() not in {".ttf", ".otf", ".ttc", ".otc"}:
            continue
        try:
            from PIL import ImageFont
        except Exception:
            break
        total = 4 if p.suffix.lower() in {".ttc", ".otc"} else 1
        for idx in range(total):
            try:
                f = ImageFont.truetype(str(p), 40, index=idx)
            except Exception:
                break
            fam, style = f.getname()
            found.append({"family": fam, "style": style or "", "path": str(p), "index": idx,
                          "ps": _ps_name(str(p), fam, style or "")})
    return found


_FONT_CACHE: dict[tuple[str, bool], FontInfo] = {}


def resolve_font(style: C.Style) -> FontInfo:
    """选字体：assets/fonts 自带 > 系统已安装 > FONT_FALLBACKS。

    libass（coretext provider）对 Bold 标志不换字重，只会合成粗体；所以自带字体
    一律用**具体字重的 PostScript 名**写进 ASS（MiSans-Semibold），Bold 保持 0。
    """
    want = (style.sub_font or "").strip()
    bold = bool(style.sub_bold)
    key = (want, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]

    assets = _font_in_assets()

    def _pick_from_assets(family: str) -> FontInfo | None:
        cands = [f for f in assets if f["family"].lower() == family.lower()]
        if not cands:
            return None
        pref = WEIGHT_PREF_BOLD if bold else WEIGHT_PREF_REGULAR
        chosen = None
        for w in pref:
            for f in cands:
                if f["style"].lower() == w.lower():
                    chosen = f
                    break
            if chosen:
                break
        if chosen is None:
            chosen = cands[0]
        info = FontInfo(family=chosen["ps"] or chosen["family"], path=chosen["path"],
                        index=chosen["index"], real_family=chosen["family"],
                        weight=chosen["style"], needs_fontsdir=True)
        info.has_thin_space = _has_char(chosen["path"], 0x2009)
        return info

    def _from_system(family: str) -> FontInfo | None:
        fams = [f.lower() for f in _fc_families(family)]
        if family.lower() not in fams:
            return None
        path, index = _fc_file(family, bold)
        info = FontInfo(family=family, path=path, index=index, real_family=family,
                        weight="bold" if bold else "regular")
        info.has_thin_space = _has_char(path or "", 0x2009)
        return info

    if want:
        hit = _pick_from_assets(want) or _from_system(want)
        if hit:
            _FONT_CACHE[key] = hit
            return hit

    for fam in FONT_FALLBACKS:
        hit = _pick_from_assets(fam) or _from_system(fam)
        if hit:
            hit.fallback_from = want
            hit.note = (f"配置字体 {want!r} 不可用，回退到 {hit.real_family} {hit.weight}".strip()
                        if want else f"未配置字体，使用 {hit.real_family}")
            _FONT_CACHE[key] = hit
            return hit

    info = FontInfo(family=want or "sans-serif", real_family=want or "sans-serif",
                    note="没有可用中文字体，交给 libass 兜底（可能出现豆腐块）")
    _FONT_CACHE[key] = info
    return info


# ------------------------------------------------------------------ 文本分析

def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return (
        0x2E80 <= o <= 0x9FFF
        or 0x3040 <= o <= 0x30FF
        or 0x3400 <= o <= 0x4DBF
        or 0xF900 <= o <= 0xFAFF
        or 0x3000 <= o <= 0x303F
        or 0xFF00 <= o <= 0xFFEF
        or 0x20000 <= o <= 0x2FA1F
    )


def _is_punct_char(ch: str) -> bool:
    if not ch:
        return False
    if ch in PUNCT_ALL or ch in CLOSERS or ch in OPENERS:
        return True
    return unicodedata.category(ch).startswith("P")


def _kind(ch: str) -> str:
    if ch.isspace():
        return "space"
    if _is_punct_char(ch):
        return "punct"
    if _is_cjk(ch):
        return "cjk"
    if ch.isalnum():
        return "latin"
    return "punct"


def _starts_with_closer(text: str) -> bool:
    return bool(text) and text[0] in CLOSERS


def _ends_with_opener(text: str) -> bool:
    return bool(text) and text[-1] in OPENERS


def _visual_chars(text: str) -> float:
    """字幕"字数"：CJK 记 1，拉丁/数字记 0.55。"""
    return sum(1.0 if _kind(ch) == "cjk" else 0.55 for ch in text)


@dataclass
class _Unit:
    """一个可高亮的单位（通常 = 一个 TTS 词，标点挂在前一个词上）。"""
    text: str
    start: float
    end: float
    c0: int = 0
    c1: int = 0
    emph: bool = False
    width: float = 0.0
    ws: int = 0                # 高亮窗口（百分秒）
    we: int = 0
    hard_split: bool = False
    merged: bool = False       # 由"单字合并"合成出来的单位（不再二次合并）
    lead_space: str = ""       # 与前一个词之间补的 thin space（中西文混排）
    lead_w: float = 0.0
    line_idx: int = 0


@dataclass
class _Row:
    units: list[_Unit]
    width: float = 0.0

    @property
    def chars(self) -> float:
        return sum(_visual_chars(u.text) for u in self.units)

    @property
    def text(self) -> str:
        return "".join(u.lead_space + u.text for u in self.units)


@dataclass
class _Page:
    rows: list[_Row]
    start: int = 0
    end: int = 0
    line_idx: int = 0
    index: int = 0

    @property
    def units(self) -> list[_Unit]:
        return [u for r in self.rows for u in r.units]


# ------------------------------------------------------------------ words ↔ text 对齐

def _find_phrase(text: str, phrase: str) -> list[tuple[int, int]]:
    """在 text 里找 phrase，容忍大小写/空白差异。"""
    hits: list[tuple[int, int]] = []
    p = (phrase or "").strip()
    if not p or not text:
        return hits
    start = 0
    while True:
        i = text.find(p, start)
        if i < 0:
            break
        hits.append((i, i + len(p)))
        start = i + len(p)
    if hits:
        return hits
    norm = [(i, ch) for i, ch in enumerate(text) if not ch.isspace()]
    flat = "".join(ch for _, ch in norm).lower()
    needle = "".join(ch for ch in p if not ch.isspace()).lower()
    if not needle:
        return hits
    start = 0
    while True:
        i = flat.find(needle, start)
        if i < 0:
            break
        hits.append((norm[i][0], norm[i + len(needle) - 1][0] + 1))
        start = i + len(needle)
    return hits


def _even_units(text: str, start: float, end: float) -> list[_Unit]:
    """words 缺失：按字符数均分时间（标点跟前面的字一起）。"""
    chars: list[tuple[str, int, int]] = []
    for i, ch in enumerate(text):
        if _kind(ch) == "punct" and chars:
            t, a, _b = chars[-1]
            chars[-1] = (t + ch, a, i + 1)
        else:
            chars.append((ch, i, i + 1))
    n = max(1, len(chars))
    span = max(0.0, end - start)
    return [_Unit(text=t, start=start + span * k / n, end=start + span * (k + 1) / n, c0=a, c1=b)
            for k, (t, a, b) in enumerate(chars)]


def _reconcile(line: Line, text: str, warns: list[str]) -> list[_Unit]:
    """把 line.words 对齐到 line.text。以 text 为准；对不上就均分 + 告警。"""
    words = [w for w in (line.words or []) if (w.text or "").strip()]
    if not words:
        if text:
            warns.append(f"words 缺失，按字符数均分时间：{text[:14]}")
        return _even_units(text, line.start, line.end)

    units: list[_Unit] = []
    cur = 0
    for w in words:
        wt = (w.text or "").strip()
        if not wt:
            continue
        i = text.find(wt, cur)
        if i < 0:
            warns.append(f"words 与 text 不一致（找不到 {wt!r}），整行改为按字符均分：{text[:14]}")
            return _even_units(text, line.start, line.end)
        if i > cur:
            if units:  # 词间标点/空格挂到前一个词，跟着它一起高亮
                units[-1].text += text[cur:i]
                units[-1].c1 = i
            else:
                units.append(_Unit(text=text[cur:i], start=float(w.start), end=float(w.start),
                                   c0=cur, c1=i))
        u = _Unit(text=wt, start=float(w.start), end=float(w.end), c0=i, c1=i + len(wt))
        if u.end < u.start:
            u.end = u.start
        u.end = max(u.end, u.start + 0.02)
        units.append(u)
        cur = i + len(wt)

    if cur < len(text):
        if units:
            units[-1].text += text[cur:]
            units[-1].c1 = len(text)
        else:
            units.append(_Unit(text=text[cur:], start=line.start, end=line.end,
                               c0=cur, c1=len(text)))

    covered = set()
    for u in units:
        covered.update(k for k in range(u.c0, u.c1) if text[k].strip())
    missing = [i for i, ch in enumerate(text) if ch.strip() and i not in covered]
    if missing:
        warns.append(f"words 覆盖不全（漏 {len(missing)} 字），整行改为按字符均分：{text[:14]}")
        return _even_units(text, line.start, line.end)
    return units


def _merge_punct_units(units: list[_Unit]) -> list[_Unit]:
    out: list[_Unit] = []
    for u in units:
        if out and u.text and _kind(u.text[0]) == "punct":
            out[-1].text += u.text
            out[-1].c1 = u.c1
            out[-1].end = max(out[-1].end, u.end)
            continue
        out.append(u)
    return out


def _hanzi(text: str) -> int:
    return sum(1 for ch in text if ch.isalnum() and _kind(ch) == "cjk")


def _merge_thin_units(units: list[_Unit]) -> list[_Unit]:
    """把"单字单位"并进邻居。

    TTS 有时把词切成单字（"配素"+"材"、"就"+"用"+"代码生"），只要边界落在这种
    单字上，字幕就会把一个词切到两行。合并规则有上限（合并后 ≤3 个汉字），
    既消掉单字，又不会把高亮颗粒度拉得太粗。
    """
    out: list[_Unit] = []
    i = 0
    n = len(units)
    while i < n:
        u = units[i]
        if not _is_thin_unit(u):
            out.append(u)
            i += 1
            continue
        prev = out[-1] if out else None
        nxt = units[i + 1] if i + 1 < n else None
        merged = False
        # 两个相邻单字都不合并：合并会造出"的终""剪辑太"这种假词，交给 widow 规则
        # （断点两侧不许是单字）反而更稳
        if nxt is not None and _is_thin_unit(nxt) and not nxt.merged:
            out.append(u)
            i += 1
            continue
        if prev is not None and _is_thin_unit(prev) and not prev.merged:
            # 前一个也是单字：两个都别动（合成"条抠"这种假词比留着更难救）
            out.append(u)
            i += 1
            continue
        if prev is not None and not prev.merged and prev.text[-1:] not in PUNCT_ALL \
                and _hanzi(prev.text) <= 3:
            prev.text += u.text
            prev.c1 = u.c1
            prev.end = max(prev.end, u.end)
            prev.merged = True
            merged = True
        # 3) 再不行往后并（"用"+"代码生"）
        elif nxt is not None and not nxt.merged and _hanzi(nxt.text) <= 3:
            u.text += nxt.text
            u.c1 = nxt.c1
            u.end = max(u.end, nxt.end)
            u.merged = True
            out.append(u)
            i += 1
            merged = True
        if not merged:
            out.append(u)
        i += 1
    return out


def _mark_emph(units: list[_Unit], text: str, emph: Sequence[str], warns: list[str]) -> None:
    spans: list[tuple[int, int]] = []
    for phrase in emph or []:
        if not (phrase or "").strip():
            continue
        hits = _find_phrase(text, phrase)
        if not hits:
            warns.append(f"emph 未命中：{phrase!r}")
            continue
        spans.extend(hits)
    if not spans:
        return
    for u in units:
        if any(u.c1 > s and u.c0 < e for s, e in spans):
            u.emph = True


# ------------------------------------------------------------------ 排版预算

def _layout_metrics(plan: Plan, style: C.Style, plat: C.Platform) -> dict[str, Any]:
    W = int(plan.width or plat.width)
    H = int(plan.height or plat.height)
    size = int(style.sub_size)
    pad_side = max(int(plat.safe_side), int(round(W * 0.04)))
    usable = W - 2 * pad_side
    cap = max(4, min(int(style.sub_max_chars), int(math.floor(usable / max(1, size) / 1.04))))
    # 容差不能越过后台配置的 sub_max_chars（横屏 1920 宽时 cap 正好等于它）
    char_limit = min(float(style.sub_max_chars), cap + CHARS_TOLERANCE)
    pad = int(min(max(round(H * 0.032), 24), 78))
    margin = int(round(plat.safe_bottom * H / max(1, plat.height))) + pad
    if H > W:                      # 竖屏：字幕底边不低于画幅 ~74%，各平台观感一致
        margin = max(margin, int(round(H * 0.26)))
    baseline = H - margin
    pitch = int(round(size * 1.24))     # 两行之间的行距（libass 默认 1em 太挤）
    return {"W": W, "H": H, "size": size, "pad_side": pad_side, "usable": usable,
            "cap": cap, "char_limit": char_limit, "margin": margin, "baseline": baseline,
            "pitch": pitch, "bottom_ratio": baseline / float(H)}


def _style_colors(style: C.Style) -> dict[str, tuple[int, int, int]]:
    bg = _hex_rgb(style.bg_from, "#0B1120")
    text = _hex_rgb(style.text, "#FFFFFF")
    accent = _hex_rgb(style.accent, "#FFD166")
    hl_raw = (style.sub_highlight_color or "").strip()
    highlight = _hex_rgb(hl_raw, "#FFD166") if hl_raw else accent
    if style.sub_highlight == "white":
        highlight = text
    box = _mix(_hex_rgb(style.bg_from, "#F5F3EE"), (255, 255, 255), 0.72)
    if style.sub_style == "box":
        outline = box
    elif _luma(text) > 0.5:
        outline = bg
    else:
        outline = _mix(text, (255, 255, 255), 0.6)
    if style.sub_style == "box":
        shadow, shadow_alpha = _mix((0, 0, 0), bg, 0.10), 0x78
    else:
        shadow, shadow_alpha = _mix(outline, (0, 0, 0), 0.30), 0x50
    return {"bg": bg, "text": text, "accent": accent, "highlight": highlight,
            "box": box, "outline": outline, "shadow": shadow,
            "shadow_alpha": shadow_alpha}


def _measure_rows(rows: Sequence[_Row], font: FontInfo, size: int) -> None:
    """量每个词的宽度，并给"中文↔拉丁"边界补 thin space（视觉宽度一并算进预算）。"""
    thin_w = font.measure(THIN_SPACE, size) if font.has_thin_space else size * 0.18
    for row in rows:
        row.width = 0.0
        last = ""
        for i, u in enumerate(row.units):
            if i == len(row.units) - 1:
                u.text = u.text.rstrip()      # 行尾空格会让居中偏掉
            u.width = font.measure(u.text, size)
            u.lead_space = ""
            u.lead_w = 0.0
            first = u.text[:1]
            if i and last and first and not last.isspace():
                ka, kb = _kind(last), _kind(first)
                if (ka == "cjk") != (kb == "cjk") and "punct" not in (ka, kb):
                    if font.has_thin_space:
                        u.lead_space = THIN_SPACE
                    u.lead_w = thin_w
            row.width += u.width + u.lead_w
            last = u.text[-1:] or last


# ------------------------------------------------------------------ 断行

def _fill_rows(units: Sequence[_Unit], start: int, *, max_rows: int, max_chars: float,
               max_width: float) -> tuple[int, list[_Row]]:
    i, n = start, len(units)
    rows: list[_Row] = []
    while len(rows) < max_rows and i < n:
        row = _Row(units=[])
        while i < n:
            u = units[i]
            if row.units and (row.chars + _visual_chars(u.text) > max_chars + 1e-6
                              or row.width + u.lead_w + u.width > max_width + 0.5):
                break
            row.units.append(u)
            row.width += u.lead_w + u.width
            i += 1
        rows.append(row)
    return i, [r for r in rows if r.units]


def _split_rows(units: Sequence[_Unit], *, max_chars: float, max_width: float,
                max_rows: int) -> list[_Row]:
    if not units:
        return []
    end, rows = _fill_rows(units, 0, max_rows=max_rows, max_chars=max_chars,
                           max_width=max_width)
    if end < len(units):  # 兜底：剩下的并到最后一行的后面（宽度已由分页保证）
        rows[-1].units.extend(units[end:])
        rows[-1].width = sum(u.width for u in rows[-1].units)
    if len(rows) == 2:
        rows = _balance(rows, max_chars, max_width)
    return rows


def _is_thin_unit(u: _Unit) -> bool:
    """去掉标点后只剩一个汉字/一个字母的单位（TTS 常把词切成单字，两侧都不许断行）。"""
    t = "".join(ch for ch in (u.text or "") if ch.isalnum())
    if not t:
        return False
    return len(t) <= 1 and _kind(t[0]) == "cjk"


def _break_cost(units: Sequence[_Unit], k: int, total: float, prefix: float) -> float:
    """断在第 k 个词之前（第 k-1 个词之后）的代价，越小越好。"""
    a, b = units[k - 1], units[k]
    cost = abs(prefix - total / 2.0)
    if a.text[-1:] in PUNCT_ALL:          # 标点后断更自然
        cost -= total * 0.20
    if _starts_with_closer(b.text):       # 下一行以"，。？！"开头：禁止
        cost += total * 0.95
    if _ends_with_opener(a.text):         # 本行以"（「《"结尾：禁止
        cost += total * 0.60
    thin_a, thin_b = _is_thin_unit(a), _is_thin_unit(b)
    if thin_b:                            # 下一行以单字开头：禁止
        cost += total * 0.70
    if thin_a:                            # 本行以单字结尾（widow）：禁止
        cost += total * 0.55
    if thin_a and thin_b:                 # 两个单字之间：几乎肯定是在切词
        cost += total * 1.10
    return cost


def _balance(rows: list[_Row], max_chars: float, max_width: float) -> list[_Row]:
    """两行平衡：避免孤儿行，尽量在标点后断，且绝不把两字词切开。"""
    units = rows[0].units + rows[1].units
    n = len(units)
    if n < 3:
        return rows
    total = sum(u.width for u in units)
    prefix = 0.0
    prefix_w: list[float] = []
    for u in units:
        prefix += u.width
        prefix_w.append(prefix)
    best_k, best_cost = None, float("inf")
    lo = max(1, len(rows[0].units) - 5)
    hi = min(n - 1, len(rows[0].units) + 5)
    for k in range(lo, hi + 1):
        first, second = prefix_w[k - 1], total - prefix_w[k - 1]
        if first > max_width + 0.5 or second > max_width + 0.5:
            continue
        if sum(_visual_chars(u.text) for u in units[:k]) > max_chars + 1e-6:
            continue
        if sum(_visual_chars(u.text) for u in units[k:]) > max_chars + 1e-6:
            continue
        cost = _break_cost(units, k, total, first)
        if cost < best_cost:
            best_cost, best_k = cost, k
    if best_k is None or best_k == len(rows[0].units):
        return rows
    return [_Row(units=units[:best_k], width=prefix_w[best_k - 1]),
            _Row(units=units[best_k:], width=total - prefix_w[best_k - 1])]


def _rows_ok(rows: Sequence[_Row], max_chars: float, max_width: float) -> bool:
    return all(r.width <= max_width + 0.5 and r.chars <= max_chars + 1e-6 for r in rows)


def _boundary_penalty(a: _Unit, b: _Unit | None) -> int:
    """翻页/断行边界的"难看程度"：3=在两个单字之间（等于切词），1=贴着一个单字，0=干净。"""
    if b is None:
        return 0
    ta, tb = _is_thin_unit(a), _is_thin_unit(b)
    if ta and tb:
        return 3
    if ta or tb:
        return 1
    if _starts_with_closer(b.text) or _ends_with_opener(a.text):
        return 2
    return 0


def _break_pages(units: list[_Unit], *, max_chars: float, max_width: float,
                 max_rows: int, line_idx: int, warns: list[str]) -> list[_Page]:
    """units 连续序列 → 每页 ≤ max_rows 行、每行 ≤ max_chars 字且宽度 ≤ max_width。

    翻页优先落在标点上（“最难的…拍摄，”之后换页），但只在标点过了本页容量 70%
    时才提前切，避免切出一堆碎页。
    """
    if not units:
        return []
    pages: list[_Page] = []
    i, n = 0, len(units)
    page_no = 0
    while i < n:
        end, rows = _fill_rows(units, i, max_rows=max_rows, max_chars=max_chars,
                               max_width=max_width)
        if len(rows) == 2:
            rows = _balance(rows, max_chars, max_width)
        if end < n:
            cap_chars = sum(_visual_chars(u.text) for u in units[i:end])
            need = cap_chars * 0.70
            acc = 0.0
            cut = None
            for k in range(i + 1, end + 1):
                acc += _visual_chars(units[k - 1].text)
                if acc >= need and units[k - 1].text[-1:] in PUNCT_ALL:
                    cut = k
            if cut is not None and cut - i >= 2:
                end = cut
                rows = _split_rows(units[i:end], max_chars=max_chars,
                                   max_width=max_width, max_rows=max_rows)
        # 翻页边界微调：两个单字之间（=切词）最难看，其次行首标点 / 行尾开引号
        if end < n and _boundary_penalty(units[end - 1], units[end]) > 0:
            best = (_boundary_penalty(units[end - 1], units[end]), 0, end, rows)
            for cand in (end - 2, end - 1, end + 1, end + 2):
                if cand <= i or cand > n:
                    continue
                trial = _split_rows(units[i:cand], max_chars=max_chars,
                                    max_width=max_width, max_rows=max_rows)
                if not _rows_ok(trial, max_chars, max_width):
                    continue
                pen = _boundary_penalty(units[cand - 1], units[cand] if cand < n else None)
                cand_score = (pen, abs(cand - end), cand, trial)
                if cand_score[:2] < best[:2]:
                    best = cand_score
            end, rows = best[2], best[3]
        pages.append(_Page(rows=rows, line_idx=line_idx, index=page_no))
        page_no += 1
        i = max(end, i + 1)
    return pages


# ------------------------------------------------------------------ ASS

_HDR = """[Script Info]
; 口播工坊 koubo.subtitles 自动生成 —— 请勿手改
; 风格 {style_name} ({style_key}) / 平台 {plat_name} ({plat_key})
; 画幅 {W}x{H} / 字号 {size} / 每行 ≤{cap} 字 / 底线 y={baseline} ({ratio:.1%})
; 字体 {font} ({weight}){font_note}
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,{font},{size},{primary},{secondary},{outline},{back},0,0,0,0,100,100,0,0,{border},{ol},{sh},2,{ml},{mr},{mv},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _event(start: int, end: int, text: str, mv: int = 0) -> str:
    """一行一条事件；MarginV 逐事件给，用来精确控制两行行距（比内联换行可控）。"""
    return f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Main,,0,0,{int(mv)},,{text}"


def _fade_tag(page_start: int, page_end: int, s: int, e: int) -> str:
    fi = FADE_IN_MS if s <= page_start else 0
    fo = FADE_OUT_MS if e >= page_end else 0
    span = max(1, e - s)
    if fi:
        fi = min(fi, max(50, span * 8 // 10))   # 淡入必须在当前词读完之前结束
    if fo:
        fo = min(fo, max(40, span * 7 // 10))
    return f"\\fad({fi},{fo})" if (fi or fo) else ""


def _unit_tags(u: _Unit, *, is_cur: bool, read: bool, emph: bool, colors,
               style_key: str, pop: float, dur_ms: int) -> str:
    if is_cur or emph:
        color = colors["highlight"]
    elif style_key == "karaoke" and read:
        color = colors["accent"]
    else:
        color = colors["text"]
    tags = [f"\\c{_ass_c(color)}", "\\fscx100\\fscy100"]
    if is_cur:
        if pop > 1.0:
            peak = int(round(pop * 100))
            tags.append(f"\\fscx{peak}\\fscy{peak}")
            tags.append(f"\\t(0,{max(60, min(POP_MS, dur_ms))},\\fscx100\\fscy100)")
    return "".join(tags)


def _row_markup(row: _Row, *, cur_local: int | None, read_before: int, style: C.Style,
                colors, pop: float, karaoke_cut: int | None = None) -> str:
    """一行字幕的完整文本，只把"当前词"套上颜色/缩放标签；排版全部交给 libass。"""
    out: list[str] = []
    for j, u in enumerate(row.units):
        is_cur = cur_local is not None and j == cur_local
        dur_ms = max(60, (u.we - u.ws) * 10)
        head = _unit_tags(u, is_cur=is_cur, read=(read_before + j) < (read_before + (cur_local or 0)),
                          emph=u.emph, colors=colors, style_key=style.sub_style,
                          pop=pop, dur_ms=dur_ms)
        if is_cur and karaoke_cut is not None and 0 < karaoke_cut < len(u.text):
            out.append(f"{{{head}}}{_esc(u.lead_space + u.text[:karaoke_cut])}"
                       f"{{\\c{_ass_c(colors['text'])}}}{_esc(u.text[karaoke_cut:])}")
        else:
            out.append(f"{{{head}}}{_esc(u.lead_space + u.text)}")
    return "".join(out)


def _karaoke_substates(page: _Page, cur: int) -> list[tuple[int, int, int | None]]:
    """karaoke 的逐字扫色：把一个词的时间窗按字切成 1~3 段。"""
    units = page.units
    u = units[cur]
    ws, we = u.ws, u.we
    k = len(u.text)
    steps = max(1, min(k, 3))
    if steps == 1 or k <= 1:
        return [(ws, we, None)]
    out: list[tuple[int, int, int | None]] = []
    d = we - ws
    for j in range(steps):
        a = ws + round(d * j / steps)
        b = ws + round(d * (j + 1) / steps) if j + 1 < steps else we
        cut = round(k * (j + 1) / steps)
        out.append((int(a), int(b), int(cut)))
    return out


def build_ass(plan: Plan, *, out_path: str, platform_key: str | None = None,
              report: dict[str, Any] | None = None) -> str:
    """把 Plan.lines 导出成 ASS 文件，返回路径。"""
    style = C.resolve_style(plan.style)
    plat = C.resolve_platform(platform_key or plan.platform)
    m = _layout_metrics(plan, style, plat)
    colors = _style_colors(style)
    font = resolve_font(style)
    max_rows = MAX_ROWS_BY_STYLE.get(style.sub_style, MAX_ROWS)
    pop = POP_SCALE.get(style.sub_style, 1.10)

    warns: list[str] = []
    if font.note:
        warns.append(font.note)
    size, cap, usable = m["size"], m["cap"], m["usable"]

    # ---------- 1. 布局（可重入：行宽超安全区就缩字号重排）
    MIN_SIZE = 80

    def _layout(size: int, cap: float) -> tuple[list[_Page], dict[int, dict[str, Any]]]:
        char_limit = min(float(style.sub_max_chars), cap + CHARS_TOLERANCE)
        pages_all: list[_Page] = []
        meta: dict[int, dict[str, Any]] = {}
        for li, line in enumerate(plan.lines or []):
            raw = line
            text = (raw.text or "").strip()
            if not text:
                continue
            if raw.end is not None and raw.start is not None and raw.end < raw.start:
                raw = copy.copy(raw)
                raw.start, raw.end = raw.end, raw.start
            units = _merge_thin_units(_merge_punct_units(_reconcile(raw, text, warns)))
            _mark_emph(units, text, raw.emph, warns)
            _measure_rows([_Row(units=units)], font, size)
            for u in units:
                u.line_idx = li
            prepared: list[_Unit] = []
            for u in units:
                if u.width <= usable and _visual_chars(u.text) <= cap:
                    prepared.append(u)
                else:
                    prepared.extend(_hard_split(u, cap, usable, font, size, warns))
            pages = _break_pages(prepared, max_chars=char_limit, max_width=usable,
                                 max_rows=max_rows, line_idx=li, warns=warns)
            if not pages:
                continue
            for pg in pages:
                _measure_rows(pg.rows, font, size)
            flat = [u for pg in pages for u in pg.units]
            line_start_s = max(0.0, float(raw.start or 0.0))
            line_end_s = max(float(raw.end or 0.0), flat[-1].end)
            for u in flat:
                u.ws = _cs(min(max(u.start, line_start_s), line_end_s))
            for a, b in zip(flat, flat[1:]):
                if b.ws <= a.ws:
                    b.ws = a.ws + 3
            meta[li] = {"end": _cs(line_end_s)}
            pages_all.extend(pages)
        return pages_all, meta

    try_size, try_cap = size, cap
    all_pages: list[_Page] = []
    line_meta: dict[int, dict[str, Any]] = {}
    for _attempt in range(4):
        all_pages, line_meta = _layout(try_size, try_cap)
        widest = max((r.width for pg in all_pages for r in pg.rows), default=0.0)
        if widest <= usable + 1 or try_size <= MIN_SIZE:
            break
        smaller = max(MIN_SIZE, int(math.floor(try_size * 0.92)))
        if smaller >= try_size:
            break
        warns.append(f"行宽 {widest:.0f}px 超过安全宽 {usable}px，字号 {try_size}→{smaller}")
        try_size = smaller
        try_cap = max(4, min(int(style.sub_max_chars),
                             int(math.floor(usable / max(1, try_size) / 1.04))))
    size, cap = try_size, try_cap
    char_limit = min(float(style.sub_max_chars), cap + CHARS_TOLERANCE)

    # ---------- 2. 页时间：同一行内相邻页严格首尾相接；换行之间允许留白
    for k, page in enumerate(all_pages):
        nxt = all_pages[k + 1].units[0].ws if k + 1 < len(all_pages) else None
        last_of_line = (k + 1 >= len(all_pages)) or (all_pages[k + 1].line_idx != page.line_idx)
        units = page.units
        page.start = units[0].ws
        if not last_of_line and nxt is not None:
            page.end = nxt
        else:
            end = max(line_meta[page.line_idx]["end"], units[-1].ws + 20)
            if nxt is not None:
                end = min(end, nxt)  # 下一行已经开始 → 截断，绝不两行字幕叠在一起
            page.end = max(units[-1].ws + 8, end)
        for j, u in enumerate(units):
            u.ws = max(u.ws, page.start)
            u.we = units[j + 1].ws if j + 1 < len(units) else page.end
            if u.we <= u.ws:
                u.we = u.ws + 6
        page.end = max(page.end, units[-1].we)

    # ---------- 4. 写事件：一条 = 一整页文本 + 当前词标签
    border = 4 if style.sub_style == "box" else 1
    # BorderStyle=4：底板 = 文字 bbox + Outline 内边距；BackColour 还会在外圈多画一圈，
    # 所以 box 风格把 BackColour 也设成底板色，不然会出现"深色外框"。
    ol = int(round(size * 0.16)) if style.sub_style == "box" else max(0, int(style.sub_outline))
    # BorderStyle=4 的投影是"整块底板再画一遍"，会变成双层底板 → box 风格不用投影
    sh = 0 if style.sub_style == "box" else max(0, int(style.sub_shadow))
    head = _HDR.format(
        style_name=style.name, style_key=style.key, plat_name=plat.name, plat_key=plat.key,
        W=m["W"], H=m["H"], size=size, cap=cap, baseline=m["baseline"],
        ratio=m["bottom_ratio"], font=font.family, weight=font.weight or "default",
        font_note=("（配置字体缺失，已回退）" if font.fallback_from else ""),
        primary=_ass_color(colors["text"]), secondary=_ass_color(colors["text"]),
        outline=_ass_color(colors["box"] if style.sub_style == "box" else colors["outline"]),
        back=(_ass_color(colors["box"]) if style.sub_style == "box"
              else _ass_color(colors["shadow"], alpha=colors["shadow_alpha"])),
        border=border, ol=ol, sh=sh, ml=m["pad_side"], mr=m["pad_side"], mv=m["margin"],
    )

    events: list[str] = []
    timeline: list[dict[str, Any]] = []
    for page in all_pages:
        ps, pe = page.start, page.end
        if pe <= ps:
            continue
        units = page.units
        timeline.append({"t": [round(ps / 100.0, 2), round(pe / 100.0, 2)],
                         "rows": [r.text for r in page.rows], "line": page.line_idx})
        # 每行一条事件：行距用事件级 MarginV（libass 内联换行固定 1em，太挤）
        row_start: list[int] = []
        acc = 0
        for row in page.rows:
            row_start.append(acc)
            acc += len(row.units)
        n_rows = len(page.rows)
        for i, u in enumerate(units):
            ws, we = u.ws, u.we
            if we <= ws:
                continue
            fade = _fade_tag(ps, pe, ws, we)
            states = (_karaoke_substates(page, i) if style.sub_style == "karaoke"
                      else [(ws, we, None)])
            for a, b, cut in states:
                if b <= a:
                    continue
                for ri, row in enumerate(page.rows):
                    base = row_start[ri]
                    cur_local = (i - base) if 0 <= (i - base) < len(row.units) else None
                    body = _row_markup(row, cur_local=cur_local, read_before=base,
                                       style=style, colors=colors, pop=pop,
                                       karaoke_cut=cut)
                    mv = m["margin"] + (n_rows - 1 - ri) * m["pitch"]
                    events.append(_event(a, b, (f"{{{fade}}}" if fade else "") + body, mv))

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(events)
    with open(out, "w", encoding="utf-8") as f:
        f.write(head + body + ("\n" if body else ""))

    stats: dict[str, Any] = {
        "out_path": str(out), "style": style.key, "platform": plat.key,
        "width": m["W"], "height": m["H"], "font": font.family,
        "font_real": f"{font.real_family} {font.weight}".strip(),
        "font_fallback": bool(font.fallback_from), "size": size, "cap": cap,
        "baseline": m["baseline"], "bottom_ratio": round(m["bottom_ratio"], 4),
        "margin": m["margin"], "pitch": m["pitch"], "max_rows": max_rows,
        "events": len(events), "lines_written": len(body.splitlines()) if body else 0,
        "pages": len(timeline), "rows": sum(len(p.rows) for p in all_pages),
        "units": sum(len(p.units) for p in all_pages),
        "timeline": timeline, "warnings": warns,
    }
    stats.update(audit(all_pages, style, m, max_rows))
    if report is not None:
        report.update(stats)
    LAST_REPORT.clear()
    LAST_REPORT.update(stats)
    for w in warns:
        print(f"[subtitles] warn: {w}", file=sys.stderr)
    return str(out)


def _hard_split(u: _Unit, max_chars: float, max_width: float, font: FontInfo, size: int,
                warns: list[str]) -> list[_Unit]:
    warns.append(f"词过长，按字强制断行：{u.text!r}")
    pieces: list[str] = []
    cur = ""
    for ch in u.text:
        cand = cur + ch
        if cur and (font.measure(cand, size) > max_width
                    or _visual_chars(cand) > max_chars):
            pieces.append(cur)
            cur = ch
        else:
            cur = cand
    if cur:
        pieces.append(cur)
    span = max(0.02, u.end - u.start)
    total = max(1, sum(len(p) for p in pieces))
    out: list[_Unit] = []
    acc = 0
    for p in pieces:
        a = u.start + span * acc / total
        acc += len(p)
        b = u.start + span * acc / total
        out.append(_Unit(text=p, start=a, end=b, c0=u.c0, c1=u.c1, emph=u.emph,
                         hard_split=True, line_idx=u.line_idx))
    return out


def audit(pages: Sequence[_Page], style: C.Style, m: dict[str, Any],
          max_rows: int = MAX_ROWS) -> dict[str, Any]:
    """结构自检：行数/字数/宽度/时间窗连续/安全区。"""
    issues: list[str] = []
    max_chars = 0.0
    max_w = 0.0
    rows_seen = 0
    for pi, page in enumerate(pages):
        rows_seen = max(rows_seen, len(page.rows))
        if len(page.rows) > max_rows:
            issues.append(f"第 {pi + 1} 页 {len(page.rows)} 行（上限 {max_rows}）")
        for row in page.rows:
            max_chars = max(max_chars, row.chars)
            max_w = max(max_w, row.width)
            if row.chars > style.sub_max_chars + 1e-6:
                issues.append(f"第 {pi + 1} 页某行 {row.chars:g} 字 > sub_max_chars={style.sub_max_chars}")
            if row.width > m["usable"] + 1:
                issues.append(f"第 {pi + 1} 页某行 {row.width:.0f}px > 安全宽 {m['usable']}px")
            for u in row.units:
                if u.hard_split:
                    issues.append(f"词被拆行：{u.text!r}")
        units = page.units
        for a, b in zip(units, units[1:]):
            if a.we != b.ws:
                issues.append(f"第 {pi + 1} 页高亮窗口不连续：{a.text!r}→{b.text!r}")
        if page.end <= page.start:
            issues.append(f"第 {pi + 1} 页时长为 0")
    return {"audit_ok": not issues, "audit_issues": issues, "max_rows_seen": rows_seen,
            "max_chars": round(max_chars, 2), "max_row_width": round(max_w, 1),
            "usable_width": m["usable"]}


# ------------------------------------------------------------------ 烧制

def _ff_path_arg(path: str) -> str:
    p = str(Path(path).resolve())
    return p.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _fontsdir_arg() -> str:
    try:
        if any(C.FONTS.glob("*.tt[fc]")) or any(C.FONTS.glob("*.otf")):
            return ":fontsdir='" + _ff_path_arg(str(C.FONTS)) + "'"
    except Exception:
        pass
    return ""


def burn(video_in: str, ass_path: str, video_out: str, *, crf: int = 20,
         preset: str = "medium", ffmpeg: str | None = None) -> str:
    """把 ASS 烧进视频（重编码视频轨，音频 copy）。"""
    src = Path(video_in).resolve()
    ass = Path(ass_path).resolve()
    dst = Path(video_out).resolve()
    if not src.exists():
        raise FileNotFoundError(f"输入视频不存在：{src}")
    if not ass.exists():
        raise FileNotFoundError(f"字幕文件不存在：{ass}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    exe = ffmpeg or shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    vf = f"ass={ass.name}{_fontsdir_arg()}"   # 在 ass 目录里跑，省掉路径转义
    cmd = [exe, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-vf", vf,
           "-c:v", "libx264", "-preset", preset, "-crf", str(int(crf)),
           "-pix_fmt", "yuv420p", "-movflags", "+faststart",
           "-map", "0:v:0", "-map", "0:a?", "-c:a", "copy", str(dst)]
    r = subprocess.run(cmd, cwd=str(ass.parent), capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg 烧字幕失败：{r.stderr.strip()[-800:]}")
    if not dst.exists() or dst.stat().st_size == 0:
        raise RuntimeError(f"输出视频为空：{dst}")
    return str(dst)


# ------------------------------------------------------------------ 自检

_LEXICON = (
    "很多人 以为 口播 视频 最难的 拍摄 其实 真正 拖垮 你的 剪辑 字幕 封面 三件事 "
    "为什么 一条 四个 小时 流程 拆成 写稿 配音 出片 关注 下条 怎么 批量 手动 倍数 "
    "不对 这是 一件 事情 时间 观众 开头 结尾 节奏 语速 停顿 重点 关键词 完播率 "
    "做 用 比 快 倍 这 不 和 的 是 你 我 把 讲 要 花 剪 步 条 个 说 看 想"
).split()


def _seg_words(text: str) -> list[str]:
    """把一句话切成"词"（拉丁/数字串整体保留）——模拟 edge-tts 的词边界。"""
    words: list[str] = []
    i, n = 0, len(text)
    lex = sorted(_LEXICON, key=len, reverse=True)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if _kind(ch) == "punct":
            words.append(ch)
            i += 1
            continue
        if _kind(ch) == "latin":
            j = i
            while j < n and _kind(text[j]) == "latin":
                j += 1
            words.append(text[i:j])
            i = j
            continue
        hit = next((w for w in lex if text.startswith(w, i) and _kind(w[0]) == "cjk"), None)
        words.append(hit or ch)
        i += len(hit or ch)
    return [w for w in words if w]


def _fake_words(text: str, start: float, *, seed: int = 0, char_sec: float = 0.21) -> tuple[list[Word], float]:
    words: list[Word] = []
    t = start
    rnd = seed
    for w in _seg_words(text):
        if _kind(w[0]) == "punct":
            t += 0.16 if w[0] in PUNCT_STRONG else 0.10
            continue
        dur = 0.0
        for _ch in w:
            rnd = (rnd * 1103515245 + 12345) & 0x7FFFFFFF
            dur += char_sec * (0.86 + (rnd % 1000) / 1000.0 * 0.28)
        words.append(Word(w, round(t, 3), round(t + dur, 3)))
        t += dur
    return words, t + 0.30


def _selftest_lines() -> tuple[list[Line], float]:
    specs = [
        ("用 AI 做字幕，比手动快 10 倍。", ["AI", "10 倍"], "hook"),
        ("很多人以为口播视频最难的是拍摄，其实真正拖垮你的是剪辑、字幕、封面这三件事。", ["剪辑", "字幕"], "body"),
        ("这不对。", [], "body"),
        ("为什么你剪一条视频要花四个小时？", ["四个小时"], "body"),
        ("我把流程拆成 3 步：写稿、配音、出片。", ["3 步"], "body"),
        ("关注我，下条讲怎么批量出片。", ["批量出片"], "cta"),
    ]
    lines: list[Line] = []
    t = 0.4
    for i, (text, emph, kind) in enumerate(specs):
        words, end = _fake_words(text, t, seed=i + 7)
        lines.append(Line(text=text, start=round(t, 3), end=round(end, 3), words=words,
                          emph=list(emph), kind=kind, pause_after=0.28))
        t = end + 0.30
    return lines, round(t + 0.2, 3)


def _run(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    r = subprocess.run(list(cmd), capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"命令失败：{' '.join(cmd[:4])}…\n{r.stderr[-600:]}")
    return r


def _make_bg(out: Path, *, w: int, h: int, dur: float, fps: int = 30) -> Path:
    """深色动态渐变底片（带轻微噪点）。"""
    ff = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    grads = (f"gradients=s={w}x{h}:c0=0x0B1120:c1=0x24406B:c2=0x14304F:"
             f"x0={int(w*0.08)}:y0={int(h*0.04)}:x1={int(w*0.96)}:y1={int(h*0.74)}:"
             f"d={dur:.2f}:speed=0.045:type=radial:rate={fps}")
    _run([ff, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", grads,
          "-vf", "format=yuv420p", "-t", f"{dur:.2f}", "-r", str(fps),
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", str(out)])
    return out


def _grab(video: Path, t: float, out: Path) -> Path:
    ff = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    _run([ff, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{max(0.0, t):.2f}",
          "-i", str(video), "-frames:v", "1", str(out)])
    return out


def _analyze(shot: Path, bg: Path | None) -> dict[str, Any] | None:
    """字幕像素包围盒 + 行内最大空白（空洞检测）。"""
    try:
        from PIL import Image
    except Exception:
        return None
    import numpy as np

    a = np.asarray(Image.open(shot).convert("RGB")).astype(int)
    if bg is not None and Path(bg).exists():
        b = np.asarray(Image.open(bg).convert("RGB")).astype(int)
        mask = np.abs(a - b).sum(axis=2) > 46 if a.shape == b.shape else None
    else:
        mask = None
    if mask is None:
        lum = a.mean(axis=2)
        mask = lum > 200
    ys, xs = np.where(mask)
    if len(xs) == 0:
        return None
    x0, x1, y0, y1 = int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max())
    # 按墨迹行分带，算每行内部最大空白（正常中文排版不该出现 > 0.75em 的空洞）
    rows_ink = mask[y0:y1 + 1].any(axis=1)
    bands, cur = [], None
    for i, v in enumerate(rows_ink):
        if v and cur is None:
            cur = i
        elif not v and cur is not None:
            bands.append((cur, i - 1))
            cur = None
    if cur is not None:
        bands.append((cur, len(rows_ink) - 1))
    max_gap = 0
    for (a0, a1) in bands:
        cols = mask[y0 + a0:y0 + a1 + 1].any(axis=0)
        idx = np.where(cols)[0]
        if len(idx) < 2:
            continue
        gaps = np.diff(idx)
        if len(gaps):
            max_gap = max(max_gap, int(gaps.max()) - 1)
    return {"bbox": [x0, y0, x1, y1], "w": x1 - x0 + 1, "h": y1 - y0 + 1,
            "bands": len(bands), "max_gap": max_gap}


def _check_frame(shot: Path, bg: Path | None, t: float, label: str, rows: list[str] | None,
                 *, w: int, h: int, safe_bottom: int, safe_side: int, size: int) -> dict[str, Any]:
    info = _analyze(shot, bg) or {}
    safe_top = h - safe_bottom
    ok, detail = False, "没检测到字幕像素"
    if info:
        x0, y0, x1, y1 = info["bbox"]
        ok_h = y1 <= safe_top
        ok_side = x0 >= safe_side - 2 and x1 <= w - safe_side + 2
        ok_gap = info["max_gap"] <= size * 0.80
        ok = bool(ok_h and ok_side and ok_gap)
        detail = (f"x[{x0},{x1}] y[{y0},{y1}] {info['w']}x{info['h']} 行带{info['bands']} "
                  f"最大空洞{info['max_gap']}px(≤{int(size*0.8)}) "
                  f"底边{y1/h:.1%}(安全线{safe_top}) "
                  f"{'底边OK' if ok_h else '底边越界'} {'左右OK' if ok_side else '左右越界'} "
                  f"{'间距OK' if ok_gap else '有空洞!'}")
    return {"file": str(shot), "t": t, "label": label, "rows": rows,
            "bbox": info.get("bbox"), "max_gap": info.get("max_gap"),
            "in_safe": ok, "detail": detail}


def _pick_times(timeline: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """挑 4 个互不重复、覆盖不同情况的时刻：短句 / 疑问 / 中英混排 / 数字。"""
    picks: list[dict[str, Any]] = []

    def add(pred, label: str) -> None:
        for item in timeline:
            rows = item.get("rows", [])
            t = round((item["t"][0] + item["t"][1]) / 2.0, 2)
            if not pred(rows):
                continue
            if any(abs(t - p["t"]) < 1.0 for p in picks):
                continue
            picks.append({"t": t, "label": label, "rows": rows, "range": item["t"]})
            return

    add(lambda r: any("这不对" in x for x in r), "短句")
    add(lambda r: any("为什么" in x for x in r), "疑问句")
    add(lambda r: any("AI" in x for x in r), "中英混排")
    add(lambda r: any(("10" in x) or ("3 步" in x) or ("15" in x) for x in r), "数字")
    add(lambda r: len(r) == 2 and sum(len(x) for x in r) >= 12, "两行长句")
    for item in timeline:  # 补足 4 张
        if len(picks) >= 4:
            break
        t = round((item["t"][0] + item["t"][1]) / 2.0, 2)
        if any(abs(t - p["t"]) < 1.0 for p in picks):
            continue
        picks.append({"t": t, "label": "补样", "rows": item["rows"], "range": item["t"]})
    return sorted(picks[:4], key=lambda p: p["t"])


def _slim(rep: dict[str, Any]) -> dict[str, Any]:
    keep = ("style", "platform", "width", "height", "font", "font_real", "font_fallback",
            "size", "cap", "baseline", "bottom_ratio", "margin", "max_rows", "events",
            "lines_written", "pages", "rows", "units", "audit_ok", "audit_issues",
            "max_rows_seen", "max_chars", "max_row_width", "usable_width", "warnings")
    return {k: rep.get(k) for k in keep}


def _print_style(name: str, rep: dict[str, Any], frames: Sequence[dict[str, Any]]) -> None:
    print(f"\n--- {name}  {rep.get('width')}x{rep.get('height')}  font={rep.get('font')}"
          f" ({rep.get('font_real')}){' 回退' if rep.get('font_fallback') else ''}"
          f"  size={rep.get('size')}  每行≤{rep.get('cap')}字")
    print(f"    ASS 行数={rep.get('lines_written')} 事件数={rep.get('events')} "
          f"页数={rep.get('pages')} 行块数={rep.get('rows')} 词块数={rep.get('units')} "
          f"最多行数={rep.get('max_rows_seen')}")
    print(f"    底线 y={rep.get('baseline')} ({rep.get('bottom_ratio'):.1%}) "
          f"边距={rep.get('margin')}px 安全宽={rep.get('usable_width')}px "
          f"最长行={rep.get('max_chars')}字/{rep.get('max_row_width')}px")
    print(f"    结构自检：{'OK' if rep.get('audit_ok') else 'FAIL'}")
    for issue in rep.get("audit_issues") or []:
        print(f"      ! {issue}")
    for w in rep.get("warnings") or []:
        print(f"      ~ {w}")
    for fr in frames:
        print(f"    帧 t={fr['t']:.2f}s [{fr['label']}] {fr['rows']}")
        print(f"      {fr['detail']} → {'安全' if fr['in_safe'] else '不合格'}")


def selftest(out_dir: str | None = None) -> dict[str, Any]:
    """端到端自检：6 句 × 4 风格 → ASS → 烧片 → 抽帧 → 像素验位。"""
    root = Path(out_dir or (C.ROOT / "projects" / "_selftest" / "subs")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    for stale in list(root.glob("*_f*.png")) + list(root.glob("_bg_*.png")) + list(root.glob("sheet_*.png")):
        stale.unlink(missing_ok=True)
    lines, total = _selftest_lines()
    result: dict[str, Any] = {"dir": str(root), "styles": {}, "landscape": {}}
    print(f"\n=== 字幕自检 → {root}")
    print(f"样品：{len(lines)} 句 / {total:.2f}s / 4 种风格")
    for l in lines:
        print(f"  · [{l.kind:4}] {l.text}  words={len(l.words)} emph={l.emph}")

    bg_portrait = _make_bg(root / "bg_1080x1920.mp4", w=1080, h=1920, dur=total)
    for style_key in ("knowledge", "story", "news", "minimal"):
        plan = Plan(title="字幕自检", lines=copy.deepcopy(lines), style=style_key,
                    platform="douyin", width=1080, height=1920, fps=30, duration=total)
        rep: dict[str, Any] = {}
        ass = root / f"{style_key}.ass"
        build_ass(plan, out_path=str(ass), report=rep)
        vid = burn(bg_portrait, str(ass), root / f"{style_key}.mp4", crf=22, preset="veryfast")
        frames: list[dict[str, Any]] = []
        for i, pk in enumerate(_pick_times(rep.get("timeline", []))):
            shot = _grab(Path(vid), pk["t"], root / f"{style_key}_f{i + 1}_{pk['label']}.png")
            bgf = _grab(bg_portrait, pk["t"], root / f"_bg_{pk['t']}.png")
            frames.append(_check_frame(shot, bgf, pk["t"], pk["label"], pk["rows"],
                                       w=1080, h=1920, safe_bottom=470, safe_side=72,
                                       size=rep["size"]))
        result["styles"][style_key] = {"ass": str(ass), "video": vid,
                                       "report": _slim(rep), "frames": frames}
        _print_style(style_key, rep, frames)

    # ---------- 3:4（小红书 1080x1440）
    q_lines, q_total = _selftest_lines()
    plan_q = Plan(title="字幕自检-3:4", lines=q_lines, style="knowledge", platform="xiaohongshu",
                  width=1080, height=1440, fps=30, duration=q_total)
    bg_q = _make_bg(root / "bg_1080x1440.mp4", w=1080, h=1440, dur=q_total)
    rep_q: dict[str, Any] = {}
    ass_q = root / "portrait_3x4_knowledge.ass"
    build_ass(plan_q, out_path=str(ass_q), report=rep_q)
    vid_q = burn(bg_q, str(ass_q), root / "portrait_3x4_knowledge.mp4", crf=22, preset="veryfast")
    frames_q: list[dict[str, Any]] = []
    for i, pk in enumerate(_pick_times(rep_q.get("timeline", []))[:2]):
        shot = _grab(Path(vid_q), pk["t"], root / f"portrait_3x4_f{i + 1}_{pk['label']}.png")
        bgf = _grab(bg_q, pk["t"], root / f"_bg_q_{pk['t']}.png")
        frames_q.append(_check_frame(shot, bgf, pk["t"], pk["label"], pk["rows"],
                                     w=1080, h=1440, safe_bottom=380, safe_side=72,
                                     size=rep_q["size"]))
    result["portrait_3x4"] = {"ass": str(ass_q), "video": vid_q, "report": _slim(rep_q),
                              "frames": frames_q}
    _print_style("portrait/3:4 xiaohongshu", rep_q, frames_q)

    l_lines, l_total = _selftest_lines()
    plan_l = Plan(title="字幕自检-横屏", lines=l_lines, style="news", platform="bilibili",
                  width=1920, height=1080, fps=30, duration=l_total)
    bg_land = _make_bg(root / "bg_1920x1080.mp4", w=1920, h=1080, dur=l_total)
    rep_l: dict[str, Any] = {}
    ass_l = root / "landscape_news.ass"
    build_ass(plan_l, out_path=str(ass_l), report=rep_l)
    vid_l = burn(bg_land, str(ass_l), root / "landscape_news.mp4", crf=22, preset="veryfast")
    frames_l: list[dict[str, Any]] = []
    for i, pk in enumerate(_pick_times(rep_l.get("timeline", []))[:2]):
        shot = _grab(Path(vid_l), pk["t"], root / f"landscape_f{i + 1}_{pk['label']}.png")
        bgf = _grab(bg_land, pk["t"], root / f"_bg_l_{pk['t']}.png")
        frames_l.append(_check_frame(shot, bgf, pk["t"], pk["label"], pk["rows"],
                                     w=1920, h=1080, safe_bottom=110, safe_side=96,
                                     size=rep_l["size"]))
    result["landscape"] = {"ass": str(ass_l), "video": vid_l, "report": _slim(rep_l),
                           "frames": frames_l}
    _print_style("landscape/news", rep_l, frames_l)

    result["ok"] = (all(f["in_safe"] for s in result["styles"].values() for f in s["frames"])
                    and all(f["in_safe"] for f in frames_l)
                    and all(f["in_safe"] for f in frames_q)
                    and all(s["report"]["audit_ok"] for s in result["styles"].values())
                    and result["landscape"]["report"]["audit_ok"]
                    and result["portrait_3x4"]["report"]["audit_ok"])
    print(f"\n=== 结论：{'PASS' if result['ok'] else 'FAIL'}   截图 {root}")
    return result


def check_real_plan(plan_path: str, base_video: str, out_dir: str | None = None,
                    times: Sequence[float] = (0.5, 1.5, 4.5, 7.0), duration: float = 8.0) -> dict[str, Any]:
    """拿真实 plan + 真实底片烧一段，抽帧验位（验收用）。"""
    root = Path(out_dir or (C.ROOT / "projects" / "_selftest" / "subs" / "real")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    plan = Plan.load(plan_path)
    rep: dict[str, Any] = {}
    ass = root / "real.ass"
    build_ass(plan, out_path=str(ass), report=rep)
    vid = burn(base_video, str(ass), root / "real_burn.mp4", crf=20, preset="veryfast")
    clip = root / "real_clip.mp4"
    ff = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    _run([ff, "-y", "-hide_banner", "-loglevel", "error", "-i", vid, "-t", f"{duration}",
          "-c", "copy", str(clip)])
    bg = root / "real_base_clip.mp4"
    _run([ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(Path(base_video).resolve()),
          "-t", f"{duration}", "-c", "copy", str(bg)])
    plat = C.resolve_platform(plan.platform)
    frames: list[dict[str, Any]] = []
    for i, t in enumerate(times):
        shot = _grab(clip, t, root / f"real_{t:.1f}s.png")
        bgf = _grab(bg, t, root / f"_real_bg_{t:.1f}s.png")
        fr = _check_frame(shot, bgf, t, f"真实plan@{t}s", None, w=plan.width, h=plan.height,
                          safe_bottom=plat.safe_bottom, safe_side=plat.safe_side,
                          size=rep["size"])
        frames.append(fr)
    _print_style("real-plan", rep, frames)
    return {"dir": str(root), "ass": str(ass), "video": str(clip), "report": _slim(rep),
            "frames": frames, "ok": all(f["in_safe"] for f in frames) and rep["audit_ok"]}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m koubo.subtitles",
                                 description="口播工坊字幕引擎（ASS 生成 + 烧制 + 自检）")
    ap.add_argument("--selftest", action="store_true", help="端到端自检（建 ASS、烧片、抽帧验位）")
    ap.add_argument("--real", default=None, help="真实 plan.json 路径（配合 --base 做验收烧片）")
    ap.add_argument("--base", default=None, help="真实底片 mp4（默认项目 out/base.mp4）")
    ap.add_argument("--times", default="0.5,1.5,4.5,7.0", help="抽帧时间点（秒，逗号分隔）")
    ap.add_argument("--out-dir", default=None, help="产物目录")
    ap.add_argument("--plan", default=None, help="只把 plan.json 转成 ASS")
    ap.add_argument("--ass", default=None, help="配合 --plan 的输出 ASS 路径")
    ap.add_argument("--platform", default=None, help="平台 key（默认 plan.platform）")
    ap.add_argument("--json", action="store_true", help="结果以 JSON 打印")
    args = ap.parse_args(argv)

    if args.selftest:
        res = selftest(args.out_dir)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if args.plan and args.ass:
        plan = Plan.load(args.plan)
        build_ass(plan, out_path=args.ass, platform_key=args.platform)
        print(f"ASS 已生成：{args.ass}")
        return 0

    if args.real:
        times = tuple(float(x) for x in args.times.split(",") if x.strip())
        base = args.base or str(Path(args.real).parent / "out" / "base.mp4")
        res = check_real_plan(args.real, base, args.out_dir, times)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
