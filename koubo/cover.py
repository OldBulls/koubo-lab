"""口播工坊 —— 封面生成（决定点击率的那张图）。

流程：
    1. 规则排版：主标题断行（每行 <= 8 字、词组优先）、超长自动降字号、副标题一行小字；
    2. 拼 HTML：配色 / card_theme 全部取自 config.STYLES，背景做层次（渐变 + 光斑 + 网格 + 噪点），
       可选人物图（PIL 先做 cover 裁切 + 暗角 + 渐变蒙版，再交给 Chrome 合成）；
    3. headless Chrome 截图（config.CHROME，window-size = 画幅，dsf=1，无滚动条）；
    4. PIL 后处理：暗角、胶片颗粒、可选终裁到精确尺寸。

三版尺寸（平台直传可用）：
    cover_3x4.png    1080x1440   小红书
    cover_9x16.png   1080x1920   抖音 / 视频号 / 快手 / Shorts
    cover_16x9.png   1920x1080   B站横版

对外：
    make_covers(title, subtitle, style_key, out_dir, image=None, brand="") -> list[str]
    layout_title(title, ...) -> list[str]           # 纯函数，便于自检/前端预览
    inspect_cover(path) -> dict                      # 尺寸 / 方差 / 色彩数
    text_bbox(with_text, without_text) -> bbox       # 文字实际占用框（边缘安全区自检）
    contact_sheet(paths, out_path, height=720)       # 三版拼图
"""
from __future__ import annotations

import html as _html
import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageStat

from . import config

# ---------------------------------------------------------------- 常量

COVER_ASPECTS: dict[str, tuple[int, int]] = {
    "3x4": (1080, 1440),
    "9x16": (1080, 1920),
    "16x9": (1920, 1080),
}
COVER_ORDER = ("3x4", "9x16", "16x9")
COVER_NAMES = {k: f"cover_{k}.png" for k in COVER_ORDER}

# 系统里可用的中文字体（PingFang SC 优先，macOS 自带）
FONT_STACK = (
    '"PingFang SC", "Hiragino Sans GB", "Heiti SC", '
    '"Hiragino Sans", "STHeiti", "Noto Sans CJK SC", sans-serif'
)
FONT_HEAVY_STACK = (
    '"PingFang SC", "Hiragino Sans GB", "Heiti SC", '
    '"Hiragino Sans", "STHeiti", sans-serif'
)

_EDGE_SAFE = 32          # 自检：文字不许进入画幅边缘 32px


class CoverError(RuntimeError):
    pass


# ---------------------------------------------------------------- 颜色工具

def _rgb(hex_color: str) -> tuple[int, int, int]:
    h = (hex_color or "#000000").strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) < 6:
        return (0, 0, 0)
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _hex(rgb: tuple[float, float, float] | tuple[int, int, int]) -> str:
    return "#" + "".join(f"{max(0, min(255, int(round(c)))):02x}" for c in rgb)


def _mix(c1: str, c2: str, t: float) -> str:
    a, b = _rgb(c1), _rgb(c2)
    return _hex(tuple(a[i] + (b[i] - a[i]) * t for i in range(3)))


def _lighten(c: str, t: float) -> str:
    return _mix(c, "#ffffff", t)


def _darken(c: str, t: float) -> str:
    return _mix(c, "#000000", t)


def _rgba(c: str, a: float) -> str:
    r, g, b = _rgb(c)
    return f"rgba({r},{g},{b},{max(0.0, min(1.0, a)):.3f})"


def _luma(c: str) -> float:
    r, g, b = _rgb(c)
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0


# ---------------------------------------------------------------- 标题断行

# 断在这些字符「之后」最自然
BREAK_AFTER = set("，。！？；：、,.!?;:…—|/·)）】」』》 \t")
# 这些字结尾/开头时切开，读起来会断气
DANGLING_TAIL = set("的了吗呢吧啊着过地得和与及或而但就都很最更还也又再把被让给对向往从为以于跟同是在有没")
# 只有语气/结构助词不能起行；"把/被/所以/在"这些起行其实很自然
DANGLING_HEAD = set("的了吗呢吧啊着过地得")
# 常见词组前缀：在这里开头更像一个语义单元
PHRASE_HEADS = (
    "为什么", "怎么", "如何", "什么", "哪些", "第一", "第二", "第三", "一个", "一种",
    "这个", "那个", "这些", "那些", "我们", "你们", "他们", "自己", "其实", "真正",
    "别再", "不要", "千万", "只要", "如果", "因为", "所以", "但是", "而且", "然后",
)
PUNCT_ALL = "，。！？；：、,.!?;:…—·|/ \t\"'“”‘’()（）【】[]《》"

_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _char_em(ch: str) -> float:
    """粗略字宽（em）：中文 1.0，数字/字母 0.58，空格 0.32。"""
    if ch.isspace():
        return 0.32
    if _CJK_RE.match(ch):
        return 1.0
    if ch.isdigit():
        return 0.56
    if ch.isalpha():
        return 0.56
    return 0.42


def _em_width(text: str) -> float:
    return sum(_char_em(c) for c in text)


def _clean_title(title: str) -> str:
    t = re.sub(r"\s+", " ", (title or "")).strip()
    t = re.sub(r"\s*([，。！？；：、,.!?;:])\s*", r"\1", t)
    return t


def _trim_edges(line: str, *, keep_tail: bool) -> str:
    s = line.strip()
    s = s.lstrip(PUNCT_ALL)
    if keep_tail:
        return s
    while s and s[-1] in PUNCT_ALL and s[-1] not in "？！!?…":
        s = s[:-1]
    return s


def _split_cost(text: str, a: int, b: int, target: float, width: int) -> float:
    """切出 text[a:b] 作为一行时的代价，越小越自然。"""
    seg = text[a:b]
    seg_eff = _trim_edges(seg, keep_tail=False)     # 标点不算"字数"
    n = len(seg_eff)
    if n == 0:
        return 1e9
    cost = (n - target) ** 2 * 0.55          # 各行长度尽量均衡
    if n == 1:
        cost += 40                            # 单字成行很难看
    hard = max(_MAX_CHARS_HARD, width)
    if n > hard:
        cost += (n - hard) ** 2 * 4.0
    prev = text[a - 1] if a > 0 else ""
    nxt = text[b] if b < len(text) else ""
    if prev and prev in BREAK_AFTER:
        cost -= 14                            # 标点后断行：最自然
    if nxt and nxt in BREAK_AFTER:
        cost -= 10
    if seg[-1] in DANGLING_TAIL:
        cost += 22                            # 行尾是"的/了/和"…
    if seg[0] in DANGLING_HEAD:
        cost += 20                            # 行首是虚词
    if nxt and nxt.isdigit() and seg[-1].isdigit():
        cost += 45                            # 不切开数字串
    if seg[-1].isdigit() and nxt.isdigit():
        cost += 45
    if nxt.isalpha() and ascii_only(seg[-1]):
        cost += 40                            # 不切开英文单词
    if seg.startswith(tuple(PHRASE_HEADS)):
        cost -= 12
    if any(seg.startswith(h) for h in PHRASE_HEADS):
        cost -= 6
    return cost


_MAX_CHARS_HARD = 8       # 单行硬上限（字），正常标题按此断行

# 常见词表：断行不许把这些词切成两半（词组优先，不求完美分词）
_WORDS = """
一个 一种 一次 一下 一样 一直 一般 一边 一起 一切 一定 一旦 一条 一件 一点 一些 一样
我们 你们 他们 她们 它们 自己 大家 别人 有人 什么 怎么 怎样 如何 多少 哪里 哪些
这个 那个 这些 那些 这样 那样 这种 那种 这里 那里 这么 那么 因为 所以 但是 而且
如果 虽然 只是 不过 就是 还是 也是 不是 没有 可以 能够 应该 必须 需要 想要 觉得
知道 认为 发现 看到 听到 做到 变成 成为 开始 结束 继续 坚持 放弃 选择 决定 改变
时间 碎片 通勤 效率 效果 方法 方式 步骤 动作 细节 习惯 目标 计划 执行 复盘 系统
工作 职场 上班 下班 加班 老板 同事 团队 项目 汇报 沟通 表达 逻辑 结构 重点 结论
学习 读书 笔记 知识 技能 能力 经验 认知 思维 模型 框架 案例 模板 清单 工具 软件
产品 用户 需求 价值 问题 答案 原因 结果 过程 影响 变化 趋势 机会 资源 成本 收益
内容 创作 视频 剪辑 拍摄 封面 标题 文案 账号 运营 流量 粉丝 数据 算法 推荐 曝光
剪映 字幕 口播 配音 卡点 成片 工作台 抠字幕 逐词 高亮 素材 背景 命令 平台 三版
低估 高估 涨粉 偷走 带走 三年的 判断力 掉粉 反常识 常识 做法 方式 判断 判断力 睡眠 熬夜 严重 场景 逻辑 表达
结论 观点 立场 说服 谈判 开会 会议 汇报 简历 面试 跳槽 副业 变现 转化 成交 信任 招牌
收入 赚钱 副业 工资 存款 理财 投资 消费 价格 便宜 免费 付费 成本 预算 账单
生活 健康 睡眠 运动 情绪 关系 家庭 教育 孩子 父母 朋友 恋爱 焦虑 压力 幸福
第一 第二 第三 最后 其实 真正 简单 容易 复杂 困难 重要 关键 核心 普通 特别
每天 每年 每月 每周 小时 分钟 星期 周末 早上 晚上 白天 深夜 今天 明天 昨天
"""


COMMON_WORDS = frozenset(w for w in _WORDS.split() if len(w) >= 2)


def _word_cuts(text: str) -> set[int]:
    """返回不能下刀的位置：词中间、数字与单位之间、空格两侧。"""
    bad: set[int] = set()
    words = COMMON_WORDS
    for i in range(len(text)):
        for L in (4, 3, 2):
            if text[i:i + L] in words:
                for p in range(i + 1, i + L):
                    bad.add(p)
    units = set("个天年月日次倍成元块条份张位人本件只杯碗步秒分点号层遍轮种样类")
    nums = set("一二三四五六七八九十两几半百千万")
    for i in range(len(text) - 1):
        # "30 天" / "5个" / "三年" 不拆
        if text[i].isdigit() and (text[i + 1].isdigit() or text[i + 1] in units):
            bad.add(i + 1)
        if text[i] in nums and text[i + 1] in units:
            bad.add(i + 1)
        if text[i] == " ":
            bad.add(i)
            bad.add(i + 1)
    # 量词后面紧跟名词："3 个|动作" 不拆
    for i in range(1, len(text) - 1):
        if text[i] in units and (text[i - 1].isdigit() or text[i - 1] in nums):
            bad.add(i + 1)
    return bad


def _clauses(text: str) -> list[str]:
    out, buf = [], ""
    for ch in text:
        buf += ch
        if ch in "，。！？；：、,.!?;:":
            out.append(buf)
            buf = ""
    if buf:
        out.append(buf)
    return [c for c in out if _trim_edges(c, keep_tail=True)]


def _split_cost(text: str, a: int, b: int, target: float, width: int,
                bad_cuts: set[int]) -> float:
    """切出 text[a:b] 作为一行时的代价，越小越自然。"""
    seg = text[a:b]
    seg_eff = _trim_edges(seg, keep_tail=False)     # 标点不算"字数"
    n = len(seg_eff)
    if n == 0:
        return 1e9
    cost = (n - target) ** 2 * 0.55          # 各行长度尽量均衡
    if n == 1:
        cost += 40                            # 单字成行很难看
    hard = max(_MAX_CHARS_HARD, width)
    if n > hard:
        cost += (n - hard) ** 2 * 4.0
    prev = text[a - 1] if a > 0 else ""
    nxt = text[b] if b < len(text) else ""
    if a in bad_cuts or (b < len(text) and b in bad_cuts):
        cost += 26                            # 不许把词/数字+单位切开（行首行尾都算）
    if prev and prev in BREAK_AFTER:
        cost -= 16                            # 标点后断行：最自然
    if nxt and nxt in BREAK_AFTER:
        cost -= 8
    if seg_eff[-1] in DANGLING_TAIL:
        cost += 20                            # 行尾是"的/了/很"…
    if seg_eff[0] in DANGLING_HEAD:
        cost += 22                            # 行首是"的/了"…
    if nxt and nxt.isdigit() and seg[-1].isdigit():
        cost += 45                            # 不切开数字串
    if nxt.isalpha() and ascii_only(seg[-1]):
        cost += 40                            # 不切开英文单词
    if seg.startswith(tuple(PHRASE_HEADS)):
        cost -= 10
    return cost


def ascii_only(s: str) -> bool:
    return bool(s) and all(ord(c) < 128 for c in s)


def layout_title(title: str, *, max_chars: int = 8, max_lines: int = 3) -> list[str]:
    """把主标题切成 1..max_lines 行，每行尽量 <= max_chars 字。

    行数取"读起来舒服"的密度（每行约 6 字），标点优先、词组优先；
    超长（len > max_chars*max_lines）时保住行数、行宽放开 → 调用方降字号。
    """
    t = _clean_title(title)
    if not t:
        return [""]
    n_char = len(t)
    if n_char <= max_chars:
        return [t]

    clauses = _clauses(t)
    clause_min = sum(max(1, math.ceil(len(c) / max_chars)) for c in clauses)
    target_lines = max(1, math.ceil(n_char / 6.0))      # 每行约 6 字最耐看
    n_lines = max(clause_min, target_lines)
    n_lines = max(1, min(n_lines, max_lines))

    width = max(2, math.ceil(n_char / n_lines) + 1)
    width = min(width, n_char)
    # 允许略宽于"平均行宽"，否则被词表卡死时会切出 1~2 字的碎行
    limit = max(width, _MAX_CHARS_HARD)

    bad_cuts = _word_cuts(t)
    target = n_char / n_lines

    INF = 1e18
    dp = [[INF] * (n_char + 1) for _ in range(n_lines + 1)]
    back = [[0] * (n_char + 1) for _ in range(n_lines + 1)]
    dp[0][0] = 0.0
    for k in range(1, n_lines + 1):
        for i in range(1, n_char + 1):
            for a in range(max(0, i - limit), i):
                if dp[k - 1][a] >= INF:
                    continue
                c = dp[k - 1][a] + _split_cost(t, a, i, target, limit, bad_cuts)
                if c < dp[k][i]:
                    dp[k][i] = c
                    back[k][i] = a
    if dp[n_lines][n_char] >= INF:
        return [t[i:i + limit] for i in range(0, n_char, limit)][:max_lines]
    cuts = []
    i = n_char
    for k in range(n_lines, 0, -1):
        a = back[k][i]
        cuts.append((a, i))
        i = a
    cuts.reverse()
    lines = []
    for idx, (a, b) in enumerate(cuts):
        lines.append(_trim_edges(t[a:b], keep_tail=(idx == len(cuts) - 1)))
    lines = [l for l in lines if l] or [t]
    return _merge_orphans(lines, limit)


def _merge_orphans(lines: list[str], limit: int) -> list[str]:
    """把 1~2 字的碎行并进邻行，别让封面出现孤零零的字。"""
    out = list(lines)
    i = 0
    while i < len(out) and len(out) > 1:
        if len(out[i]) <= 2:
            prev, nxt = (out[i - 1] if i > 0 else None), (out[i + 1] if i + 1 < len(out) else None)
            cand = None
            if prev is not None and len(_trim_edges(prev + out[i], keep_tail=False)) <= limit + 1:
                cand = "prev"
            elif nxt is not None and len(_trim_edges(out[i] + nxt, keep_tail=False)) <= limit + 1:
                cand = "next"
            elif prev is not None and nxt is None:
                cand = "prev"
            elif nxt is not None and prev is None:
                cand = "next"
            if cand == "prev":
                out[i - 1] = _trim_edges(prev + out[i], keep_tail=False)
                out.pop(i)
                i = max(0, i - 1)
                continue
            if cand == "next":
                out[i] = _trim_edges(out[i] + nxt, keep_tail=False)
                out.pop(i + 1)
                continue
        i += 1
    return out


def _fit_font(lines: list[str], avail_w: float, avail_h: float, base: int,
              min_size: int, line_height: float = 1.12) -> int:
    """在给定宽高里求最大可用字号（每行 <= avail_w，总高 <= avail_h）。"""
    wmax = max(_em_width(l) for l in lines) if lines else 1.0
    size = base
    # 留 3% 余量：中文字宽是 1em，字号刚好等于可用宽时会因为面板内边距折行
    while size > min_size:
        if (wmax * size <= avail_w * 0.97
                and len(lines) * size * line_height <= avail_h * 0.98):
            break
        size -= 1
    return max(min_size, min(size, base))


def _fit_line(text: str, avail_w: float, font_size: int) -> str:
    """单行文字按宽度截断（中文加省略号）。"""
    if not text:
        return ""
    limit = avail_w / max(1, font_size)
    if _em_width(text) <= limit:
        return text
    out = ""
    for ch in text:
        if _em_width(out + ch) > limit - 0.6:
            break
        out += ch
    return (out.rstrip(PUNCT_ALL) or text[:1]) + "…"


# ---------------------------------------------------------------- 版式规格

@dataclass
class CoverSpec:
    key: str
    w: int
    h: int
    pad_l: int
    pad_r: int
    pad_t: int
    pad_b: int
    title_base: int
    title_min: int
    max_chars: int
    max_lines: int
    sub_size: int
    kicker_size: int
    brand_size: int
    panel_pad: int
    align: str = "left"
    # 人物图相对位置 (left%, top%, width%, height%)
    img_box: tuple[float, float, float, float] | None = None
    scrim: str = "left"        # 文字侧压暗方向 left | bottom
    space_top: float = 1.0     # 标题上方留白权重
    space_bottom: float = 0.0  # 标题下方留白权重
    brand_pos: str = "bottom"  # bottom | top（竖屏放右上，避开平台底部 UI）


def _spec(key: str) -> CoverSpec:
    if key == "3x4":
        return CoverSpec(key, 1080, 1440, 92, 92, 132, 120, 176, 92, 8, 3,
                         44, 30, 34, 48, "left", (30, 4, 86, 66), "left",
                         space_top=1.25, space_bottom=0.0)
    if key == "9x16":
        return CoverSpec(key, 1080, 1920, 96, 96, 168, 300, 196, 96, 8, 4,
                         46, 31, 35, 48, "left", (16, 2, 96, 58), "left",
                         space_top=1.15, space_bottom=0.0, brand_pos="top")
    return CoverSpec("16x9", 1920, 1080, 132, 132, 104, 104, 172, 84, 9, 3,
                     42, 28, 34, 46, "left", (50, 0, 62, 100), "left",
                     space_top=0.55, space_bottom=0.55)


# ---------------------------------------------------------------- HTML

def _noise_uri() -> str:
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' width='160' height='160'>"
        "<filter id='n'><feTurbulence type='fractalNoise' baseFrequency='0.86' "
        "numOctaves='2' stitchTiles='stitch'/></filter>"
        "<rect width='160' height='160' filter='url(%23n)' opacity='0.6'/></svg>"
    )
    return "url(\"data:image/svg+xml;utf8," + svg.replace("#", "%23") + "\")"


def _theme_css(theme: str, st: config.Style, pad: int, light: bool = False) -> str:
    accent, radius = st.accent, max(8, st.card_radius)
    if theme == "glass":
        if light:
            return (
                f".panel{{background:linear-gradient(150deg,{_rgba('#ffffff', 0.78)},"
                f"{_rgba('#ffffff', 0.55)});border:1px solid {_rgba('#000000', 0.09)};"
                f"border-radius:{radius}px;padding:{pad}px {pad}px {max(18, pad - 10)}px {pad}px;"
                "box-shadow:0 30px 60px rgba(0,0,0,.14), inset 0 1px 0 rgba(255,255,255,.9);"
                "backdrop-filter:blur(12px);}"
            )
        return (
            f".panel{{background:linear-gradient(150deg,{_rgba('#ffffff', 0.10)},"
            f"{_rgba('#ffffff', 0.028)});border:1px solid {_rgba('#ffffff', 0.16)};"
            f"border-radius:{radius}px;padding:{pad}px {pad}px {max(18, pad - 10)}px {pad}px;"
            f"box-shadow:0 42px 90px rgba(0,0,0,.42), inset 0 1px 0 {_rgba('#ffffff', 0.16)};"
            f"backdrop-filter:blur(18px) saturate(1.15);}}"
        )
    if theme == "neon":
        return (
            f".panel{{padding:{pad}px {pad}px {pad}px {max(20, pad - 14)}px;"
            f"border-left:7px solid {accent};"
            f"background:linear-gradient(90deg,{_rgba(accent, 0.13)},transparent 78%);"
            f"border-radius:0 {radius}px {radius}px 0;}}"
            f".tl{{text-shadow:0 0 30px {_rgba(accent, 0.45)},0 3px 26px rgba(0,0,0,.45);}}"
        )
    if theme == "bold":
        return (
            f".panel{{padding:{pad}px {pad}px {pad}px {max(22, pad - 12)}px;"
            f"border-left:18px solid {accent};"
            f"background:linear-gradient(90deg,{_rgba(accent, 0.16)},transparent 62%);}}"
            f".tl.hl{{color:{_lighten(accent, 0.06)};}}"
        )
    # paper
    return (
        f".panel{{background:rgba(255,255,255,{0.80 if light else 0.50});"
        "border:1px solid rgba(0,0,0,.10);"
        f"border-radius:{min(radius, 24)}px;padding:{pad}px {pad}px {max(18, pad - 10)}px {pad}px;"
        "box-shadow:0 18px 44px rgba(0,0,0,.10);}"
        ".tl{border-top:1px solid rgba(0,0,0,.12);padding-top:22px;margin-top:0;}"
        ".tl:first-child{border-top:none;padding-top:0;}"
    )


def _build_html(*, spec: CoverSpec, style: config.Style, title: str, subtitle: str,
                brand: str, image_uri: str | None, show_text: bool) -> str:
    pad_x = spec.pad_l + spec.pad_r
    pad_y = spec.pad_t + spec.pad_b
    avail_w = spec.w - pad_x
    avail_h = spec.h - pad_y

    lines = layout_title(title, max_chars=spec.max_chars, max_lines=spec.max_lines)
    # 面板内边距占掉的空间也要算进可用宽高
    inner_w = avail_w - spec.panel_pad * 2
    # 竖向：标题 + 副标题 + 品牌行
    reserve_h = spec.sub_size * 2.2 + spec.brand_size * 2.0 + 24
    title_h = max(1, avail_h - reserve_h)
    size = _fit_font(lines, inner_w, title_h, spec.title_base, spec.title_min)

    bar_w = max(38, spec.sub_size)
    # 字距 letter-spacing .03em + 省略号，实际宽度比 em 估算宽约 6%
    sub_avail = (inner_w - bar_w - 18) * 0.94
    sub = _fit_line(subtitle.strip(), sub_avail, spec.sub_size)
    kicker = (style.logo_text or f"口播工坊 · {style.name}").strip()
    kicker = _fit_line(kicker, avail_w * 0.6, spec.kicker_size)
    brand_text = _fit_line((brand or "口播工坊").strip(), avail_w * 0.45, spec.brand_size)

    light = _luma(style.bg_from) > 0.55 or _luma(style.bg_to) > 0.55
    bg_mid = _mix(style.bg_from, style.bg_to, 0.55)
    accent = style.accent
    # 浅色风格的 accent 往往是"墨色"，直接用会糊成一团黑：高亮改用醒目色，光斑改浅
    hl_color = style.accent
    if light and style.sub_highlight_color:
        hl_color = style.sub_highlight_color
    glow_col = accent if not light else _mix(accent, "#ffffff", 0.55)
    accent2 = _lighten(glow_col, 0.35)
    text = style.text or "#FFFFFF"
    text_dim = _rgba(text, 0.74)
    on_light = light

    theme_css = _theme_css(style.card_theme, style, spec.panel_pad, light)

    # ---- 背景层（多层叠加，最上面的是纹理，最下面是基底渐变）----
    bg_images: list[str] = []
    bg_sizes: list[str] = []
    if style.bg_kind == "paper":
        bg_images.append(
            f"radial-gradient(120% 80% at 18% 0%,{_rgba('#ffffff', 0.55)},transparent 62%)")
        bg_sizes.append("100% 100%")
        bg_images.append("linear-gradient(rgba(0,0,0,.032) 0 1px,transparent 1px)")
        bg_sizes.append("100% 6px")
    elif style.bg_kind == "grid":
        bg_images.append("linear-gradient(rgba(255,255,255,.055) 0 1px,transparent 1px)")
        bg_sizes.append("100% 92px")
        bg_images.append("linear-gradient(90deg,rgba(255,255,255,.055) 0 1px,transparent 1px)")
        bg_sizes.append("92px 100%")
    bg_images.append(
        f"linear-gradient(158deg,{style.bg_from} 0%,{bg_mid} 46%,{style.bg_to} 100%)")
    bg_sizes.append("100% 100%")
    body_bg = (
        f"background-color:{style.bg_from};"
        f"background-image:{','.join(bg_images)};"
        f"background-size:{','.join(bg_sizes)};"
    )

    grid_fade = (
        "mask-image:radial-gradient(ellipse 78% 70% at 62% 26%,rgba(0,0,0,.95),transparent 74%);"
        "-webkit-mask-image:radial-gradient(ellipse 78% 70% at 62% 26%,rgba(0,0,0,.95),transparent 74%);"
    )

    # 光斑
    glow1 = (
        f"position:absolute;left:{48 if spec.key != '16x9' else 54}%;top:-30%;"
        f"width:{92 if spec.key != '16x9' else 82}%;height:{84 if spec.key != '16x9' else 110}%;"
        f"background:radial-gradient(circle at 50% 50%,{_rgba(glow_col, 0.58 if not light else 0.22)} 0%,"
        f"{_rgba(accent2, 0.20)} 40%,transparent 70%);filter:blur(34px);"
    )
    glow2 = (
        f"position:absolute;left:-26%;bottom:-34%;width:84%;height:76%;"
        f"background:radial-gradient(circle at 50% 50%,{_rgba(_mix(glow_col, style.bg_to, 0.45), 0.40 if not light else 0.16)} 0%,"
        f"{_rgba(glow_col, 0.10)} 52%,transparent 72%);"
        "filter:blur(26px);"
    )
    glow3 = (
        f"position:absolute;right:-14%;bottom:-18%;width:52%;height:46%;"
        f"background:radial-gradient(circle at 50% 50%,{_rgba(_lighten(glow_col, 0.15), 0.22 if not light else 0.12)} 0%,transparent 66%);"
        "filter:blur(20px);"
    )
    streak = (
        "position:absolute;inset:0;background:linear-gradient(107deg,transparent 30%,"
        f"{_rgba('#ffffff', 0.10)} 46%,{_rgba('#ffffff', 0.03)} 52%,transparent 60%);"
    )
    topline = (
        "position:absolute;left:0;right:0;top:0;height:2px;"
        f"background:linear-gradient(90deg,{_rgba(hl_color, 0.0)},"
        f"{_rgba(hl_color, 0.75)} 38%,{_rgba('#ffffff', 0.35)} 62%,{_rgba(hl_color, 0.0)});"
    )
    # 底部渐隐，托住文字
    scrim = (
        "position:absolute;inset:0;background:linear-gradient(90deg,"
        f"{_rgba(style.bg_from, 0.92)} 0%,{_rgba(style.bg_from, 0.62)} 34%,"
        f"{_rgba(style.bg_from, 0.06)} 64%,transparent 82%);"
        if spec.scrim == "left" else
        "position:absolute;inset:0;background:linear-gradient(0deg,"
        f"{_rgba(style.bg_from, 0.9)} 0%,{_rgba(style.bg_from, 0.5)} 38%,transparent 70%);"
    )

    person = ""
    if image_uri:
        l, t, w, h = spec.img_box or (40, 0, 60, 100)
        person = (
            f'<img class="person" src="{image_uri}" style="left:{l}%;top:{t}%;'
            f'width:{w}%;height:{h}%;">'
        )

    # ---- 字体层 ----
    tl_html = []
    for i, line in enumerate(lines):
        cls = "tl"
        if i == len(lines) - 1 and len(lines) > 1:
            cls += " hl"
        tl_html.append(f'<div class="{cls}">{_html.escape(line)}</div>')
    title_html = "".join(tl_html)

    shadow = ("0 2px 26px rgba(0,0,0,.16)" if on_light
              else "0 3px 34px rgba(0,0,0,.46)")
    hl_extra = ("0 0 30px " + _rgba(hl_color, 0.32) if on_light
                else "0 0 46px " + _rgba(hl_color, 0.55) + ", 0 4px 30px rgba(0,0,0,.5)")

    sub_bar = f"background:{accent};" if not on_light else f"background:{accent};"
    kicker_color = accent if not on_light else _darken(accent, 0.15)
    brand_color = _rgba(text, 0.42) if not on_light else _rgba(text, 0.45)
    panel_extra = ""
    if on_light and style.card_theme == "glass":
        panel_extra = "background:rgba(255,255,255,.62);border-color:rgba(0,0,0,.08);"

    align_css = "align-items:flex-start;text-align:" + ("left" if spec.align == "left" else "center")
    kicker_html = (
        f'<div class="kicker"><i></i><span>{_html.escape(kicker)}</span></div>'
        if kicker else ""
    )
    sub_html = (
        f'<div class="sub"><span class="bar"></span><span class="subtxt">{_html.escape(sub)}</span></div>'
        if sub else ""
    )
    brand_html = (
        f'<div class="brand"><b></b><span>{_html.escape(brand_text)}</span></div>'
    )
    foot_html = "" if spec.brand_pos == "top" else f'<div class="foot">{brand_html}</div>'
    top_brand = brand_html if spec.brand_pos == "top" else ""

    type_block = (
        f'<div class="type">'
        f'{kicker_html}'
        f'<div class="spacer" style="flex-grow:{spec.space_top};"></div>'
        f'<div class="panel" style="{panel_extra}">'
        f'<div class="title" style="font-size:{size}px;line-height:1.12;">{title_html}</div>'
        f'{sub_html}'
        f'</div>'
        f'<div class="spacer" style="flex-grow:{spec.space_bottom};"></div>'
        f'{foot_html}'
        f'</div>'
    ) if show_text else ""

    css = f"""
*{{box-sizing:border-box;margin:0;padding:0}}
html,body{{width:100%;height:100%;overflow:hidden;background:#000}}
body{{font-family:{FONT_STACK};color:{text};-webkit-font-smoothing:antialiased;
      text-rendering:geometricPrecision;}}
.stage{{position:relative;width:{spec.w}px;height:{spec.h}px;overflow:hidden;isolation:isolate;
        {body_bg}}}
.layer{{position:absolute;inset:0;pointer-events:none}}
.glow1{{{glow1}}}
.glow2{{{glow2}}}
.streak{{{streak}}}
.grid{{{grid_fade}background-image:linear-gradient(rgba(255,255,255,.05) 1px,transparent 1px),
       linear-gradient(90deg,rgba(255,255,255,.05) 1px,transparent 1px);
       background-size:92px 92px;}}
.noise{{background-image:{_noise_uri()};opacity:.085;mix-blend-mode:overlay;
        background-size:160px 160px;}}
.person{{position:absolute;object-fit:cover;object-position:center top;z-index:1;
         filter:saturate(1.02) contrast(1.03);}}
.scrim{{z-index:2;{scrim}}}
.type{{position:relative;z-index:5;display:flex;flex-direction:column;height:100%;
       padding:{spec.pad_t}px {spec.pad_r}px {spec.pad_b}px {spec.pad_l}px;
       {align_css};}}
.spacer{{flex:0 1 auto;min-height:18px}}
.toprow{{display:flex;align-items:center;justify-content:space-between;width:100%;}}
.kicker{{display:flex;align-items:center;gap:15px;font-size:{spec.kicker_size}px;
         font-weight:600;letter-spacing:.30em;color:{kicker_color};
         text-transform:uppercase;margin-top:2px;}}
.kicker i{{display:block;width:13px;height:13px;background:{accent};transform:rotate(45deg);
           box-shadow:0 0 20px {_rgba(accent, 0.85)};}}
.kicker span{{opacity:.94}}
.panel{{max-width:100%;}}
.title{{font-family:{FONT_HEAVY_STACK};font-weight:900;letter-spacing:-.022em;
        color:{text};}}
.tl{{text-shadow:{shadow};white-space:nowrap;}}
.tl.hl{{color:{hl_color};text-shadow:{hl_extra};}}
.sub{{display:flex;align-items:center;gap:18px;margin-top:{max(20, spec.sub_size * 0.72)}px;
      white-space:nowrap;overflow:hidden;
      font-size:{spec.sub_size}px;font-weight:300;letter-spacing:.03em;color:{text_dim};}}
.sub .bar{{display:block;flex:0 0 auto;width:{max(38, spec.sub_size)}px;height:3px;
           border-radius:2px;{sub_bar}opacity:.9;}}
.subtxt{{opacity:.95}}
.foot{{display:flex;align-items:center;justify-content:flex-end;width:100%;
       margin-top:{max(22, spec.brand_size * 0.9)}px;}}
.brand{{display:flex;align-items:center;gap:11px;font-size:{spec.brand_size}px;
        font-weight:500;letter-spacing:.24em;color:{brand_color};}}
.brand b{{display:block;width:9px;height:9px;border-radius:50%;background:{accent};
          opacity:.75;box-shadow:0 0 14px {_rgba(accent, 0.6)};}}
{theme_css}
"""
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        f"<title>cover {spec.key}</title><style>{css}</style></head><body>"
        f'<div class="stage">'
        f'<div class="layer glow1"></div><div class="layer glow2"></div>'
        f'<div class="layer grid"></div><div class="layer streak"></div>'
        f'{person}<div class="layer scrim"></div><div class="layer noise"></div>'
        f'{type_block}'
        f'</div></body></html>'
    )


# ---------------------------------------------------------------- Chrome 截图

_CHROME_TMP: list[Path] = []


def _chrome_bin() -> str:
    chrome = config.CHROME
    if not chrome or not os.path.exists(chrome):
        raise CoverError("找不到 Chrome（config.CHROME 为空），无法生成封面")
    return chrome


def _shoot(html_text: str, out_png: Path, w: int, h: int) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="koubo-cover-"))
    _CHROME_TMP.append(tmp)
    html_path = tmp / "cover.html"
    html_path.write_text(html_text, encoding="utf-8")
    out_png.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _chrome_bin(), "--headless", "--disable-gpu", "--hide-scrollbars",
        "--force-device-scale-factor=1", f"--window-size={w},{h}",
        f"--screenshot={out_png}", f"--user-data-dir={tmp / 'profile'}",
        "--no-first-run", "--no-default-browser-check", "--disable-extensions",
        "--disable-background-networking", "--disable-sync", "--no-sandbox",
        "--run-all-compositor-stages-before-draw", "--virtual-time-budget=2500",
        "--allow-file-access-from-files", "--font-render-hinting=none",
        html_path.as_uri(),
    ]
    last = ""
    for _ in range(2):
        if out_png.exists():
            out_png.unlink()
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=90)
            last = (p.stderr or b"").decode("utf-8", "ignore")[-400:]
        except subprocess.TimeoutExpired:
            last = "chrome timeout"
        if out_png.exists() and out_png.stat().st_size > 2000:
            break
    if not out_png.exists() or out_png.stat().st_size <= 2000:
        raise CoverError(f"Chrome 截图失败: {spec_msg(out_png)} {last}")
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        _CHROME_TMP.remove(tmp)
    except ValueError:
        pass
    return out_png


def spec_msg(p: Path) -> str:
    return f"{p}({p.stat().st_size if p.exists() else 'missing'})"


# ---------------------------------------------------------------- 人物图预处理

def _prep_image(src: str, w: int, h: int, style: config.Style, work: Path) -> Path:
    """人物图：cover 裁切 → 调色 → 左/下渐变蒙版（PNG 带 alpha）。"""
    im = Image.open(src).convert("RGBA")
    src_w, src_h = im.size
    scale = max(w / src_w, h / src_h)
    nw, nh = max(w, int(src_w * scale + 0.5)), max(h, int(src_h * scale + 0.5))
    im = im.resize((nw, nh), Image.LANCZOS)
    left = (nw - w) // 2
    top = int((nh - h) * 0.18)        # 稍微偏上，人物头肩更稳
    im = im.crop((left, top, left + w, top + h))

    im = ImageEnhance.Color(im).enhance(1.05)
    im = ImageEnhance.Contrast(im).enhance(1.04)
    tint = Image.new("RGBA", im.size, _rgb(style.bg_to) + (255,))
    im = Image.blend(im, tint, 0.10)                       # 跟背景同色温
    im.putalpha(255)
    im = Image.alpha_composite(Image.new("RGBA", im.size, (0, 0, 0, 0)), im)

    # 渐变蒙版：向左淡出 + 上下轻微淡出（先在小图上算，再放大，避免百万像素 Python 循环）
    sw, sh = max(2, w // 12), max(2, h // 12)
    small = Image.new("L", (sw, sh), 0)
    spx = small.load()
    fade_w = 0.46
    top_fade, bottom_fade = 0.16, 0.30
    for sy in range(sh):
        fy = (sy / sh) / top_fade if (sy / sh) < top_fade else (
            (1.0 - sy / sh) / bottom_fade if (sy / sh) > 1.0 - bottom_fade else 1.0)
        fy = max(0.0, min(1.0, fy))
        for sx in range(sw):
            fx = 1.0 if (sx / sw) >= fade_w else ((sx / sw) / fade_w) ** 0.85
            spx[sx, sy] = int(255 * fx * fy)
    mask = small.resize((w, h), Image.BICUBIC)
    mask = mask.filter(ImageFilter.GaussianBlur(max(6, w // 90)))
    im.putalpha(mask)
    out = work / f"person_{w}x{h}.png"
    im.save(out, "PNG")
    return out


# ---------------------------------------------------------------- PIL 后处理

def _vignette(img: Image.Image, strength: float = 0.34) -> Image.Image:
    w, h = img.size
    m = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(m)
    d.ellipse([-int(w * 0.30), -int(h * 0.32), int(w * 1.30), int(h * 1.32)], fill=255)
    m = m.filter(ImageFilter.GaussianBlur(max(24, int(max(w, h) * 0.10))))
    m = m.point(lambda v: int(255 - (255 - v) * strength))
    dark = Image.merge("RGB", (m, m, m))
    return ImageChops.multiply(img, dark)


def _grain(img: Image.Image, amount: float = 0.05) -> Image.Image:
    noise = Image.effect_noise(img.size, 26).convert("L")
    noise = noise.filter(ImageFilter.GaussianBlur(0.4))
    noise_rgb = Image.merge("RGB", (noise, noise, noise))
    over = ImageChops.overlay(img, noise_rgb)
    return Image.blend(img, over, amount)


def _postprocess(path: Path, style: config.Style, w: int, h: int) -> None:
    img = Image.open(path).convert("RGB")
    if img.size != (w, h):
        img = img.resize((w, h), Image.LANCZOS)
    light = _luma(style.bg_from) > 0.55 or _luma(style.bg_to) > 0.55
    img = _vignette(img, 0.10 if light else 0.38)
    img = _grain(img, 0.045)
    img.save(path, "PNG", optimize=True)


# ---------------------------------------------------------------- 主流程

def make_covers(*, title: str, subtitle: str = "", style_key: str = "knowledge",
                out_dir: str, image: str | None = None, brand: str = "") -> list[str]:
    """生成三版封面，返回 [3x4, 9x16, 16x9] 的 PNG 路径。"""
    style = config.resolve_style(style_key)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    if not _clean_title(title):
        raise CoverError("标题为空，无法生成封面")

    work = Path(tempfile.mkdtemp(prefix="koubo-cover-work-"))
    images: dict[str, str] = {}
    if image and os.path.exists(image):
        try:
            for key in COVER_ORDER:
                spec = _spec(key)
                # 人物图给 1.4 倍尺寸，Chrome 里缩放更干净
                pw = int(spec.w * 1.4)
                ph = int(spec.h * 1.4)
                images[key] = _prep_image(image, pw, ph, style, work).as_uri()
        except Exception:
            images = {}
    elif image:
        # 指定了图但文件不存在：不阻塞出片，退化成纯设计封面
        images = {}

    paths: list[str] = []
    try:
        for key in COVER_ORDER:
            spec = _spec(key)
            target = out / COVER_NAMES[key]
            html_text = _build_html(spec=spec, style=style, title=title,
                                    subtitle=subtitle, brand=brand,
                                    image_uri=images.get(key), show_text=True)
            _shoot(html_text, target, spec.w, spec.h)
            _postprocess(target, style, spec.w, spec.h)
            paths.append(str(target))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return paths


# ---------------------------------------------------------------- 自检工具

def inspect_cover(path: str | Path) -> dict[str, Any]:
    """尺寸 / 像素方差 / 色彩数 —— 用来证明"不是纯色块"。"""
    p = Path(path)
    img = Image.open(p).convert("RGB")
    stat = ImageStat.Stat(img)
    w, h = img.size
    small = img.resize((max(1, w // 3), max(1, h // 3)), Image.BILINEAR)
    colors = small.getcolors(maxcolors=1 << 20) or []
    return {
        "path": str(p),
        "size": [w, h],
        "mean": [round(v, 1) for v in stat.mean],
        "stddev": [round(v, 1) for v in stat.stddev],
        "variance": round(sum(v * v for v in stat.stddev) / 3, 1),
        "colors": len(colors),
        "nonflat": (sum(stat.stddev) / 3.0) >= 8.0 and len(colors) >= 2000,
        "bytes": p.stat().st_size,
    }


def text_bbox(with_text: str | Path, without_text: str | Path, threshold: int = 24) -> list[int] | None:
    """两张图（有文字 / 无文字）相减，返回文字实际占用框 [l,t,r,b]。"""
    a = Image.open(with_text).convert("RGB")
    b = Image.open(without_text).convert("RGB")
    if a.size != b.size:
        b = b.resize(a.size, Image.NEAREST)
    diff = ImageChops.difference(a, b).convert("L")
    mask = diff.point(lambda v: 255 if v > threshold else 0)
    return list(mask.getbbox()) if mask.getbbox() else None


def render_layers(*, title: str, subtitle: str, style_key: str, out_dir: str,
                  image: str | None = None, brand: str = "",
                  with_text: bool = False) -> list[str]:
    """按指定版式出图但不做 PIL 后处理（自检文字边缘安全区用，不对外承诺）。

    with_text=False 时只有背景层，与 with_text=True 的图逐像素相减即可得到文字占位框。
    """
    style = config.resolve_style(style_key)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="koubo-cover-bare-"))
    images: dict[str, str] = {}
    if image and os.path.exists(image):
        for key in COVER_ORDER:
            spec = _spec(key)
            images[key] = _prep_image(image, int(spec.w * 1.4), int(spec.h * 1.4),
                                      style, work).as_uri()
    paths = []
    try:
        for key in COVER_ORDER:
            spec = _spec(key)
            target = out / f"{'text' if with_text else 'bare'}_{key}.png"
            html_text = _build_html(spec=spec, style=style, title=title,
                                    subtitle=subtitle, brand=brand,
                                    image_uri=images.get(key), show_text=with_text)
            _shoot(html_text, target, spec.w, spec.h)
            paths.append(str(target))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return paths


def render_bare(**kw: Any) -> list[str]:
    """只画背景的三版图（文字安全区自检用）。"""
    kw["with_text"] = False
    return render_layers(**kw)


def render_raw(**kw: Any) -> list[str]:
    """画了文字但不做后处理的三版图（与 render_bare 配对做像素差）。"""
    kw["with_text"] = True
    return render_layers(**kw)


def contact_sheet(paths: list[str], out_path: str | Path, *, height: int = 720,
                  gap: int = 28, bg: str = "#0d1117") -> str:
    """把多版封面拼成一张联系表（自检产物）。"""
    imgs = [Image.open(p).convert("RGB") for p in paths]
    scaled = []
    for im in imgs:
        w = max(1, int(im.width * height / im.height))
        scaled.append(im.resize((w, height), Image.LANCZOS))
    label_h = 48
    total_w = sum(i.width for i in scaled) + gap * (len(scaled) + 1)
    total_h = height + label_h + gap * 2
    sheet = Image.new("RGB", (total_w, total_h), _rgb(bg))
    d = ImageDraw.Draw(sheet)
    font = _label_font(26)
    x = gap
    for im in scaled:
        sheet.paste(im, (x, gap))
        d.rectangle([x - 1, gap - 1, x + im.width, gap + height], outline=(60, 70, 85))
        d.text((x + 4, gap + height + 12), f"{im.width}x{im.height}", fill=(150, 165, 185), font=font)
        x += im.width + gap
    outp = Path(out_path)
    outp.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(outp, "PNG", optimize=True)
    return str(outp)


def _label_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for p in ("/System/Library/Fonts/Supplemental/Arial.ttf",
              "/System/Library/Fonts/Helvetica.ttc",
              "/System/Library/Fonts/SFNSMono.ttf"):
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    return ImageFont.load_default()


# ---------------------------------------------------------------- CLI

def _main(argv: list[str]) -> int:
    import argparse
    import json

    ap = argparse.ArgumentParser(prog="koubo.cover", description="封面生成")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--title", default="3 个动作，把碎片时间变成作品")
    ap.add_argument("--subtitle", default="口播工坊 · 每天一个能落地的效率方法")
    ap.add_argument("--style", default="knowledge")
    ap.add_argument("--image", default=None)
    ap.add_argument("--brand", default="")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    if not args.selftest:
        ap.print_help()
        return 2

    base = config.WORKSPACE / "_selftest" / "cover_cli"
    if base.exists():
        shutil.rmtree(base)
    paths = make_covers(title=args.title, subtitle=args.subtitle,
                        style_key=args.style, out_dir=str(base),
                        image=args.image, brand=args.brand)
    print("封面：")
    for p in paths:
        print("  ", p, json.dumps(inspect_cover(p), ensure_ascii=False))
    print("断行：", layout_title(args.title))
    print("联系表：", contact_sheet(paths, base / "_contact.png"))
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))
