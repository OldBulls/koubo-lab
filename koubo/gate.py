"""画面门禁（gate）：候选打分 → 比较记录 → 成片前拦截。

为什么需要这一层：

    ``visuals.pick_card`` 原来是一串 if/elif，直接返回一个模板 —— 能出卡，但
    "为什么是这张卡"没有留下任何痕迹，也没得比较。FredTalk 的做法是每句话先按
    "看得见的对象和动作"检索出候选、逐个看、前几个记录 ``selected/rejected`` 和具体
    理由，最后由 ``library_gate.py`` 重算一遍把"漏比较""退成大字页"拦下来。

这个模块把那条链路搬过来，落成三件事：

    1. ``candidates(ln)``  一句话 → 最多 5 个候选模板，每个都带 **可解释的分数**：
       每条规则加了多少分、减了多少分，全部写进 ``why``，总分 == 规则之和。
    2. ``pick(ln)``        选分数最高的那个，把 **前 3 名（含被拒的）** 连同理由写进
       ``ln.hints["card_plan"]``；候选不足 ``MIN_CANDIDATES`` 时返回 None（没得比就不出卡）。
    3. ``check_overlays(plan)``  成片前重算并拦截：漏比较 / 理由空泛 / 大字页退化 /
       同模板重复过度。每条问题都能定位到"第几句、哪张卡、为什么"。

命令行::

    python -m koubo.gate <项目id>              # 审已有 plan.json（改造前的 plan 会因"漏比较"失败）
    python -m koubo.gate <项目id> --replan     # 用新候选现场重算（只在内存里，不写回项目）
    python -m koubo.gate <项目id> --json       # 机器可读
    python -m koubo.gate --selftest            # 20 条构造句：候选 / 选择 / 理由全打印

判据是硬的：``ok = 没有任何 problem``（warn 也拦），不因为"想让它过"而放宽。

打分维度（每句都算一遍，见 ``features``）：
    句子角色 / 句长 / 是否枚举 / 枚举条目数与长度 / 数字个数与类型（时长、价格、
    数量、倍数、百分比、金额）/ 对比词 / 警告词 / 负面前提 / 引语 / 疑问 / 强调词及
    位置 / 是否"一句一数字" / 是否带素材（图片路径）/ 跨句枚举串 / 语气词（清单、
    误区、定义、流程）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import script as script_mod
from . import visuals as _V
from .config import WORKSPACE, resolve_platform, resolve_style
from .models import Line, Plan

# ---------------------------------------------------------------- 常量

MIN_CANDIDATES = 3          # 少于这个数就不出卡（"没得比不硬凑"）
MAX_CANDIDATES = 5          # 记录/展示上限
SELFTEST_DIR = WORKSPACE / "_selftest" / "gate"

# 纯文字卡：全片连续 ≥3 张 = 退成"大字页"（FredTalk 明确禁止的退化）
TEXT_ONLY_TEMPLATES = {
    "keypoint", "bullets", "checklist", "quote", "quote-card",
    "warning", "myth", "definition",
}
# 结构/框架卡：不参与"大字页连续"判定，也不算同模板重复率
FRAMING_TEMPLATES = {"title", "chapter", "lower-third"}

# 分数相同时的优先级：越"有结构/有数据"的模板越靠前，纯文字卡垫底
TEMPLATE_PRIORITY = [
    "stat-pair", "compare", "myth", "warning", "quote-card", "quote",
    "definition", "number-hero", "stat", "metric",
    "checklist", "ticker", "tagcloud", "bullets", "flow", "steps",
    "split-media", "keypoint", "cta", "title",
]
_PRIORITY = {t: i for i, t in enumerate(TEMPLATE_PRIORITY)}

STRONG_TYPES = {"duration", "price", "multiple", "percent"}

# 数字：带单位的（中英文都行）+ 纯数字 + 无单位的中文数字串（价格常这么写）
_CN = "零一二两三四五六七八九十百千万亿半点"
_UNIT_LONG = ("分钟|小时|个月|块钱|个点|秒钟|%|％|倍|万|亿|元|块|天|秒|个|次|条|单"
              "|年|月|人|版|步|页|集|期|分")
NUM_RE = re.compile(rf"(?:\d+(?:\.\d+)?(?:{_UNIT_LONG})?|[{_CN}]{{1,6}}(?:{_UNIT_LONG}))")
CN_RUN_RE = re.compile(rf"[{_CN}]{{2,6}}")
_UNIT_TAIL_RE = re.compile(rf"({_UNIT_LONG})$")
COUNTER_UNITS = {"个", "条", "次", "单", "人", "版", "步", "页", "集", "期"}
DURATION_UNITS = {"分钟", "小时", "个月", "秒钟", "秒", "天", "年", "月", "分"}
PRICE_UNITS = {"元", "块", "块钱"}
_ARTICLE_UNITS = {"个", "条", "件", "种", "句", "点", "位", "名"}
# 量词里的"一"不算数据（"一个口播""一条片子"）
GENERIC_ONE_NOUNS = ("口播", "视频", "片子", "朋友", "事", "话", "东西", "声音", "句子",
                     "人", "遍", "阵", "堆", "点点")
# 无单位中文数字里这些是副词/成语，不是数据
CN_STOP_TOKENS = {"千万", "百万", "万万", "一半", "半点", "十分", "百分", "万一", "再三"}

EXTRA_CONTENT = (
    "口播", "剪辑", "字幕", "配音", "封面", "标题", "文案", "素材", "发布", "流程",
    "镜头", "卡片", "模板", "账号", "流量", "价格", "成本", "效率", "门槛", "库存",
    "枕头", "睡眠", "平台", "视频", "片子", "命令", "步骤", "结论", "观众", "数据",
    "时间", "钱", "东西", "功能", "细节", "质量", "节奏", "开头", "结尾", "体验",
    "完播率", "播放量", "转化率", "点赞", "粉丝", "销量", "单价", "内存", "续航",
)

PRICE_CTX_RE = re.compile(r"(价格|价钱|价|元|块|卖|买|收费|花销|成本|只要|现价|原价"
                          r"|日常|平时|降到|优惠|便宜|贵)")
WARN_RE = re.compile(r"(千万别|别再|不要再|不要|别买|别用|别做|别看|别急着|必须|一定要"
                     r"|小心|避坑|坑|注意|误区|漏掉|踩雷)")
OUTCOME_RE = re.compile(r"(后悔|翻车|亏|浪费|白干|麻烦|报废|过时|落后|掉粉|限流|违规"
                        r"|睡过头|伤|坏|涨不起|砸手里)")
CHECKLIST_RE = re.compile(r"(做完|要做|别忘|检查|清单|记得|这几件|四件事|发布前|照着做"
                          r"|一件件|逐条|待办|勾选)")
MYTH_RE = re.compile(r"(以为|误区|其实不是|并不是|真相是|本质不是|不是.{0,14}?而是)")
DEF_RE = re.compile(r"(.{2,14}?)(?:是指|指的是|意思是|就是|叫做|叫作|所谓的|本质是|定义是)(.{2,30})")
FLOW_RE = re.compile(r"(首先|第一步|第一步是|一开始|先.{0,12}?再|然后|接着|最后一步)")
ORDINAL_LEAD_RE = re.compile(r"^第[一二三四五六七八九十\d]{1,3}[，,、.．:：\s]")
ITEM_SPLIT_RE = re.compile(r"[、，,；;]")
TRIM_JUNK = " 　，,。！？、；;：:\"'“”‘’"


# ---------------------------------------------------------------- 工具

def _clean(text: str) -> str:
    return (text or "").strip()


def _body(text: str) -> str:
    return _clean(text).rstrip("。！？?!")


def _chars(text: str) -> int:
    return len(re.sub(r"\s", "", text or ""))


def _trim(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _cn_int(s: str) -> int | float | None:
    """三 / 二十 / 一百四十九 / 三点二 这类中文数字 → 数值（够用就行）。"""
    if not s or s.strip("点") == "":
        return None
    if s.isdigit():
        return int(s)
    dig = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9}
    if "点" in s:                       # 三点二 → 3.2
        whole, _, frac = s.partition("点")
        if not whole:
            return None
        iv = _cn_int(whole) if whole else 0
        if iv is None:
            return None
        digits = "".join(str(dig[c]) for c in frac if c in dig)
        return (iv or 0) + (float("0." + digits) if digits else 0.0)
    total = section = num = 0
    for ch in s:
        if ch in dig:
            num = dig[ch]
        elif ch == "十":
            section += (num or 1) * 10
            num = 0
        elif ch == "百":
            section += (num or 1) * 100
            num = 0
        elif ch == "千":
            section += (num or 1) * 1000
            num = 0
        elif ch == "万":
            total += (section + num) * 10000
            section = num = 0
        elif ch == "亿":
            total += (section + num) * 100000000
            section = num = 0
        elif ch == "半":
            num = 0
        else:
            return None
    return total + section + num


def _fmt_val(v: float | int | None, raw: str) -> str:
    if v is None:
        return raw
    if isinstance(v, float) and abs(v - round(v)) < 1e-9:
        v = int(round(v))
    return str(v)


# ---------------------------------------------------------------- 一句话的特征

@dataclass
class Feat:
    """一句话的判别特征：candidates() 的每一条打分规则都从这里取数。"""
    text: str = ""
    body: str = ""
    n: int = 0
    role: str = "body"
    emph: list[str] = field(default_factory=list)
    emph_pos: str = ""
    nums: list[dict] = field(default_factory=list)
    types: set[str] = field(default_factory=set)
    items: list[str] = field(default_factory=list)
    list_shape: str = "none"          # enum | pair | none
    has_price: bool = False
    has_contrast: bool = False
    compare_pair: tuple[str, str] = ("", "")
    has_warn: bool = False
    warn_word: str = ""
    outcome_word: str = ""
    quote: str = ""
    question: bool = False
    material: dict | None = None
    series: list[str] = field(default_factory=list)
    ordinal_lead: bool = False
    flow_tone: bool = False
    checklist_tone: bool = False
    myth_tone: bool = False
    def_tone: bool = False
    price_pair: dict | None = None
    key_word: str = ""               # 句内可信关键词（keypoint 的强调词来源）

    @property
    def n_nums(self) -> int:
        return len(self.nums)

    @property
    def n_items(self) -> int:
        return len(self.items)


def _num_context(text: str, tok: str, *, end: int | None = None) -> str:
    """离数字最近的内容名词（"三分钟的口播" → 口播；"一条命令出九个平台" → 命令/平台）。

    先看数字后面 8 个字（"条命令""个平台"这种量词结构），没有再看前面 8 个字。
    只在这两段里找，不做整句搜索——否则"四十分钟"的语境词会被写成"字幕"。
    """
    pos = text.find(tok)
    if pos < 0:
        pos, stop = 0, len(tok)
    else:
        stop = end if end is not None else pos + len(tok)
    words = sorted(EXTRA_CONTENT, key=len, reverse=True)

    def nearest(seg: str, *, forward: bool) -> str:
        best_w, best_d = "", 10 ** 6
        for w in words:
            i = seg.find(w) if forward else seg.rfind(w)
            if i < 0:
                continue
            dist = i if forward else len(seg) - i - len(w)
            if dist < best_d or (dist == best_d and len(w) > len(best_w)):
                best_w, best_d = w, dist
        return best_w

    tail = text[stop: stop + 8]
    w = nearest(tail, forward=True)
    if w:
        return w
    return nearest(text[max(0, pos - 8): pos], forward=False)


def _num_label(text: str, num: dict) -> str:
    """数字卡的 label：单位 + 语境词（"分钟 · 字幕" / "条命令" / "平台"）。"""
    tok, unit, ntype = num["tok"], num["unit"], num["type"]
    ctx = _num_context(text, tok)
    if unit in COUNTER_UNITS:
        return (unit + ctx)[:14] if ctx else {"count": "数量"}.get(ntype, "数量")
    parts = [p for p in (unit, ctx) if p]
    if parts:
        return " · ".join(parts)[:14]
    return {"duration": "耗时", "price": "价格", "multiple": "倍数",
            "percent": "占比", "amount": "规模"}.get(ntype, "数量")[:14]


def _hero_label(f: Feat, num: dict) -> str:
    """单数字卡的说明文字：价格/占比看语境词，其余去掉数字和连接词。"""
    tok, ntype = num["tok"], num["type"]
    if ntype == "price":
        if re.search(r"(日常|平时|原价|原来|之前)", f.body):
            return "日常价"
        if re.search(r"(今天|现在|只要|降到|现价)", f.body):
            return "现价"
        return "价格"
    if ntype == "percent":
        return _num_context(f.body, tok) or "占比"
    if ntype == "count":
        after = f.body[int(num.get("end") or 0): int(num.get("end") or 0) + 6]
        for w in sorted(EXTRA_CONTENT, key=len, reverse=True):
            if after.startswith(w):
                return w
        return _num_context(f.body, tok) or _num_label(f.body, num)
    rest = _V._hero_label(f.body, tok)
    others = [n["tok"] for n in f.nums if n["tok"] != tok]
    if not rest or any(o in rest for o in others):
        # 说明里还混着别的数字（"一个三分钟的口播，剪字幕"）→ 退回语境词
        return _num_context(f.body, tok, end=num.get("end")) or rest or _num_label(f.body, num)
    return rest


def _num_type(tok: str, unit: str, text: str, pos: int) -> str:
    if unit in DURATION_UNITS:
        return "duration"
    if unit in PRICE_UNITS:
        return "price"
    if unit == "倍":
        return "multiple"
    if unit in ("%", "％"):
        return "percent"
    if unit in ("万", "亿"):
        return "amount"
    if unit in COUNTER_UNITS:
        return "count"
    if PRICE_CTX_RE.search(text):
        return "price"
    return "count"


def _scan_numbers(text: str) -> list[dict]:
    """抽出"有意义"的数字，并标注类型；量词（一个/一条）里的"一"不算数据。"""
    if not text:
        return []
    hits: list[tuple[int, int, str]] = []
    spans: list[tuple[int, int]] = []
    for m in NUM_RE.finditer(text):
        tok = m.group(0)
        # 「第」后面是序数，不是数据
        if m.start() > 0 and text[m.start() - 1] == "第":
            continue
        hits.append((m.start(), m.end(), tok))
        spans.append((m.start(), m.end()))
    for m in CN_RUN_RE.finditer(text):
        s, e = m.start(), m.end()
        if any(a <= s < b or a < e <= b for a, b in spans):
            continue
        tok = m.group(0)
        nxt = text[e:e + 1]
        # 无单位的中文数字：至少两位且带十/百/千/万，才当数据（"一百四十九"）
        if not re.search(r"[十百千万]", tok):
            continue
        if nxt and nxt in "别不没要太更最可能就会才都也还又再":
            continue
        if tok in CN_STOP_TOKENS:
            continue
        hits.append((s, e, tok))
        spans.append((s, e))
    hits.sort()
    out: list[dict] = []
    for s, e, tok in hits:
        unit_m = _UNIT_TAIL_RE.search(tok)
        unit = unit_m.group(1) if unit_m else ""
        raw = tok[: len(tok) - len(unit)] if unit else tok
        if re.fullmatch(rf"[{_CN}]+", raw):
            val = _cn_int(raw)
        else:
            try:
                val = float(raw)
            except ValueError:
                val = None
        if val is None or (float(val) == 0 and unit in ("", "个", "点")):
            continue
        if unit == "分" and text[e:e + 1] != "钟":
            continue                      # 「十分满意」不是十分钟
        if unit == "年" and val and val > 1800:
            continue                      # 年份不是时长
        if unit in ("万", "亿") and re.fullmatch(r"[十百千万]{1,2}", raw):
            continue                      # 「千万」「百万」是副词/成语
        # 「一条条」「一个个」：量词叠用 = "很多/每一条"，不是 1 条
        if unit and text[e:e + 1] == unit:
            continue
        # 「一个三分钟」「一条口播」：冠词，不是数据
        if val == 1 and unit in _ARTICLE_UNITS:
            if re.match(rf"(?:\d+|[{_CN}])", text[e:]):
                continue
            if any(n in text[e:e + 3] for n in GENERIC_ONE_NOUNS):
                continue
        if tok in CN_STOP_TOKENS:
            continue
        # 「百分之三十七」：百分数，不是"37 个"
        if text[max(0, s - 3):s] == "百分之":
            unit, val = "%", val
            ntype = "percent"
        else:
            ntype = _num_type(tok, unit, text, s)
        out.append({"tok": tok, "value": _fmt_val(val, raw), "unit": unit,
                    "type": ntype, "pos": s, "start": s, "end": e})
    return out


def _split_items(text: str) -> list[str]:
    """枚举项：冒号前是引导句（"…写成代码：配音、字幕、卡点、封面" → 四个词）。

    顺手丢掉"拖在后面的长从句"：条目长度中位数是 2 字时，一个 13 字的尾巴
    （"…六件事全写进代码"）不是并列项。
    """
    body = text or ""
    parts0 = re.split(r"[：:]", body)
    if len(parts0) > 1 and len(parts0[0].strip()) <= 18:
        body = parts0[-1]
    raw = [p.strip(TRIM_JUNK) for p in ITEM_SPLIT_RE.split(body)]
    items: list[str] = []
    for p in raw:
        p = ORDINAL_LEAD_RE.sub("", p).strip(TRIM_JUNK)
        if not p:
            continue
        if re.fullmatch(r"第?[一二三四五六七八九十\d]{1,3}", p):
            continue                      # 光秃秃的「第一」
        items.append(p)
    if len(items) >= 3:
        lens = sorted(len(i) for i in items)
        median = lens[len(lens) // 2]
        limit = max(8, int(median * 2.2))
        items = [i for i in items if len(i) <= limit]
    return items


def _split_compare(text: str) -> tuple[str, str]:
    left, right = _V._split_contrast(text)
    if left and right:
        return left, right
    m = re.search(r"(?:以前|原来|之前|过去)(.{2,20}?)[，,；;](?:现在|如今|今天)(.{2,20})", text)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    m = re.search(r"(.{2,20}?)(?:但是|可是|然而)(.{2,20})", text)
    if m:
        return m.group(1).strip("，, "), m.group(2).strip("，,。 ")
    return "", ""


def _split_myth(text: str) -> tuple[str, str]:
    m = re.search(r"不是(.{2,20}?)[，,]?(?:而是|其实是|其实)(.{2,24})", text)
    if m:
        return m.group(1).strip("，, "), m.group(2).strip("，,。 ")
    m = re.search(r"(?:以为|误区是|误区：?)(.{2,20}?)[，,](?:其实|实际|应该)(.{2,24})", text)
    if m:
        return m.group(1).strip("，, "), m.group(2).strip("，,。 ")
    m = re.search(r"(.{2,20}?)其实是(.{2,24})", text)
    if m:
        return m.group(1).strip("，, "), m.group(2).strip("，,。 ")
    return "", ""


def _confident_word(text: str) -> str:
    w, ok = _V._pick_word_ex(text)
    return w if ok else ""


def _solid_emph(f: "Feat") -> str:
    """强调词里挑一个能当高亮的：跳过"第一/第二"这种序数、和数字碎片（"百分"）。"""
    toks = [n["tok"] for n in f.nums]
    for e in f.emph:
        if re.fullmatch(r"第[一二三四五六七八九十\d]{1,3}", e):
            continue
        if NUM_RE.fullmatch(e) and e not in toks and not any(t in e for t in toks):
            continue                      # "百分" 这种数字碎片不是内容词
        return e
    return ""


def _same_type_pair(f: "Feat") -> dict | None:
    """「以前三小时，现在八分钟」这种前后同类型数字对比 → stat-pair 的数据。"""
    if f.n_nums < 2:
        return None
    before = re.search(r"(以前|原来|之前|过去|上一版|改之前)", f.body)
    after = re.search(r"(现在|如今|今天|这一版|改之后)", f.body)
    if not (before and after):
        return None
    same = [n for n in f.nums if n["type"] in ("duration", "price", "amount", "count")]
    if len(same) < 2:
        return None
    types = {n["type"] for n in same[:2]}
    if len(types) != 1:
        return None
    b, a = same[0], same[1]

    def side(num: dict, label: str) -> dict:
        return {"value": num["value"], "unit": num["unit"], "label": label}

    out = {"before": side(b, "以前"), "after": side(a, "现在")}
    if re.search(r"(省|快|少|降到|缩到|砍到)", f.body):
        out["delta"] = "省一半" if re.search(r"(一半|半)", f.body) else "更短"
    return out


def features(ln: Line, *, series: list[str] | None = None,
             material: dict | None = None) -> Feat:
    f = Feat()
    f.text = _clean(ln.text)
    f.body = _body(f.text)
    f.n = _chars(f.body)
    f.role = getattr(ln, "kind", "body") or "body"
    f.emph = [e for e in (getattr(ln, "emph", None) or []) if e]
    f.nums = _scan_numbers(f.body)
    f.types = {n["type"] for n in f.nums}
    f.items = _split_items(f.body)
    max_item = max((len(i) for i in f.items), default=0)
    toks = [n["tok"] for n in f.nums]
    has_num_item = any(t in i for i in f.items for t in toks)
    if len(f.items) >= 3 and max_item <= 16:
        f.list_shape = "enum"
    elif len(f.items) == 2 and max_item <= 16 and not has_num_item:
        f.list_shape = "pair"
    f.has_price = bool(PRICE_CTX_RE.search(f.body))
    f.compare_pair = _split_compare(f.body)
    f.has_contrast = bool(f.compare_pair[0] and f.compare_pair[1])
    w = WARN_RE.search(f.body)
    f.has_warn = bool(w)
    f.warn_word = w.group(1) if w else ""
    o = OUTCOME_RE.search(f.body)
    f.outcome_word = o.group(1) if o else ""
    h = getattr(ln, "hints", None) or {}
    f.quote = str(h.get("quote") or "")
    f.question = bool(h.get("question")) or f.text.rstrip().endswith(("？", "?"))
    f.series = [s for s in (series or []) if s]
    f.ordinal_lead = bool(ORDINAL_LEAD_RE.match(f.text))
    f.flow_tone = bool(FLOW_RE.search(f.body))
    f.checklist_tone = bool(CHECKLIST_RE.search(f.body))
    f.myth_tone = bool(MYTH_RE.search(f.body))
    f.def_tone = bool(DEF_RE.search(f.body))
    f.price_pair = _V._price_pair(f.body, [n["tok"] for n in f.nums])
    if f.price_pair:
        labels = [str((f.price_pair.get(k) or {}).get("label") or "")
                  for k in ("before", "after")]
        # 只有明确的"原价/现价"或"价格语境"才算价格对比，
        # 否则"以前三小时…现在八分钟"会被误判成 1 元 → 8 元
        if not ({"原价", "现价"} & set(labels) or PRICE_CTX_RE.search(f.body)):
            f.price_pair = _same_type_pair(f)
    else:
        f.price_pair = _same_type_pair(f)
    f.key_word = _confident_word(f.body)
    # 素材：显式传入 > hints 里的图片路径（管线目前不传，留给调用方/自检用）
    mat = material or h.get("material") or h.get("image")
    if isinstance(mat, str) and mat.strip():
        mat = {"path": mat.strip()}
    f.material = mat if isinstance(mat, dict) and mat.get("path") else None
    # 强调词位置：开头 / 中段 / 结尾
    if f.emph:
        pos = f.body.find(f.emph[0])
        ratio = (pos / max(1, len(f.body))) if pos >= 0 else 0.5
        f.emph_pos = "开头" if ratio < 0.34 else ("中段" if ratio < 0.67 else "结尾")
    return f


# ---------------------------------------------------------------- 候选打分

def _mk(tpl: str, data: dict, rules: list[tuple[float, str]]) -> dict:
    score = round(sum(p for p, _ in rules), 2)
    parts = []
    for pts, label in rules:
        parts.append(f"{label} {pts:+.2f}" if pts else label)
    why = " · ".join(parts) + f" = {score:.2f}"
    return {"tpl": tpl, "data": data, "score": score, "why": why}


def candidates(ln: Line, *, series: list[str] | None = None,
               limit: int = MAX_CANDIDATES,
               material: dict | None = None) -> list[dict]:
    """一句话 → 候选卡片（按分数降序，最多 ``limit`` 个）。

    每个候选都是"真能渲染出来"的一张卡：``data`` 过 ``cards.validate`` 的必填项；
    ``why`` 逐条写清哪条规则加减了多少分，总分 == 规则之和（门禁会重算）。
    """
    f = features(ln, series=series, material=material)
    out: list[dict] = []

    def add(tpl: str, data: dict | None, rules: list[tuple[float, str]]) -> None:
        if data is None:
            return
        cand = _mk(tpl, data, rules)
        if cand["score"] > 0 and not any(c["tpl"] == tpl for c in out):
            out.append(cand)

    # ---------- 1) 角色卡：hook → title / cta → cta（沿用旧语义，分数压过一切）
    if f.role == "hook":
        rules = [(3.0, "角色=hook(开场定调)")]
        if _solid_emph(f):
            rules.append((0.3, f"强调词「{_solid_emph(f)}」在句内"))
        if f.n <= 14:
            rules.append((0.2, f"句长{f.n}字(标题一行放得下)"))
        else:
            rules.append((-0.2, f"句长{f.n}字(标题要折行)"))
        add("title", {"title": _trim(f.body, 20),
                      "accent_word": _solid_emph(f)}, rules)
    if f.role == "cta":
        txt = re.sub(r"^(想要|如果|如果你们|觉得)", "", f.body).strip("，, ")
        add("cta", {"text": _trim(txt, 16), "sub": "关注一下，下期接着讲"},
            [(3.0, "角色=cta(收尾引导)"),
             (0.0, f"句长{f.n}字(引导语要短)")])

    # ---------- 2) 跨句枚举串（调用方传入 series，对应"第一…第二…第三…"）
    if f.series:
        items = [_trim(ORDINAL_LEAD_RE.sub("", s).strip(TRIM_JUNK), 22) for s in f.series[:4]]
        items = [i for i in items if i]
        if len(items) >= 3:
            add("flow", {"kicker": "流程", "items": items},
                [(2.9, f"跨句枚举{len(items)}条(调用方传入 series)")])
        elif len(items) == 2:
            add("steps", {"kicker": "2 步", "items": items},
                [(2.7, f"跨句枚举{len(items)}条(调用方传入 series)")])

    # ---------- 3) 数字系：stat-pair / stat / number-hero / metric
    if f.price_pair:
        pp = f.price_pair
        labels = [str((pp.get(k) or {}).get("label") or "") for k in ("before", "after")]
        is_price = bool({"原价", "现价"} & set(labels)) or "元" in json.dumps(pp, ensure_ascii=False)
        rules = [(2.2, "识别到前后两个价格" if is_price else "识别到前后两个同类型数字")]
        if pp.get("delta"):
            rules.append((0.4, f"带差额词「{pp['delta']}」"))
        if is_price:
            rules.append((0.3, "原价/现价语义明确"))
        else:
            rules.append((0.3, "对比两侧单位一致"))
        add("stat-pair", pp, rules)

    if f.n_nums >= 2:
        rules = [(1.0, f"{f.n_nums}个数字")]
        rules.append((min(1.2, 0.6 * (f.n_nums - 1)), f"多数字并排({f.n_nums}个)"))
        strong = sorted(f.types & STRONG_TYPES)
        if strong:
            rules.append((0.4, "数字带强单位(" + "/".join(strong) + ")"))
        if f.n >= 20:
            rules.append((-0.3, f"句长{f.n}字(数据卡读不完)"))
        if f.n_items >= 3:
            rules.append((-0.4, f"同时是{f.n_items}条枚举(列表卡更合适)"))
        if f.price_pair:
            rules.append((-0.9, "有明确前后对比(stat-pair 更贴切)"))
        items = []
        for num in f.nums[:3]:
            items.append({"value": num["value"], "label": _num_label(f.body, num)})
        if len(items) >= 2:
            add("stat", {"items": items}, rules)

    # 单数字卡：一句一数字是"一锤定音"；多数字句也留一个"只取主数字"的有损候选
    if f.n_nums >= 1:
        if f.n_nums == 1:
            num = f.nums[0]
            lossy = []
        else:
            def _num_key(n: dict) -> tuple:
                try:
                    v = float(n["value"])
                except (TypeError, ValueError):
                    v = 0.0
                return (n["type"] not in STRONG_TYPES, -v)
            num = sorted(f.nums, key=_num_key)[0]
            lossy = [(-0.6, f"本句有{f.n_nums}个数字，只取一个会丢信息")]
        strong = num["type"] in STRONG_TYPES
        # number-hero：居中一锤定音
        rules = [(1.4, "全句只有1个数字" if f.n_nums == 1 else "取主数字")]
        if strong:
            rules.append((0.6, f"数字类型={num['type']}(强单位)"))
        else:
            rules.append((0.1, f"数字类型={num['type']}"))
        if f.n <= 14:
            rules.append((0.3, f"句长{f.n}字(数字能占主视觉)"))
        elif f.n <= 18:
            rules.append((0.1, f"句长{f.n}字"))
        else:
            rules.append((-0.2, f"句长{f.n}字(略长)"))
        if f.n_items >= 3:
            rules.append((-0.6, f"同时是{f.n_items}条枚举(列表卡更合适)"))
        if num["type"] == "count" and f.n > 16:
            rules.append((-0.4, f"数量数字只是{f.n}字长句的修饰成分"))
        if f.question:
            rules.append((-0.6, "疑问句里的数字还不是结论"))
        rules.extend(lossy)
        val, unit = _V._split_unit(num["tok"])
        if val and not unit and re.fullmatch(rf"[{_CN}]+", val):
            iv = _cn_int(val)
            val = _fmt_val(iv, val) if iv is not None else val
        if num["type"] == "percent":
            unit = "%"
        add("number-hero", {"value": val, "unit": unit, "label": _hero_label(f, num)}, rules)
        # metric：单指标（左对齐、带脚注），比 number-hero 更像"数据卡"
        mrules = [(0.9, "全句只有1个数字" if f.n_nums == 1 else "取主数字")]
        if strong:
            mrules.append((0.4, f"数字类型={num['type']}(强单位)"))
        if f.n <= 16:
            mrules.append((0.2, f"句长{f.n}字(指标卡放得下)"))
        if f.n_items >= 3:
            mrules.append((-0.5, f"同时是{f.n_items}条枚举"))
        if num["type"] == "count" and f.n > 16:
            mrules.append((-0.3, f"数量数字只是{f.n}字长句的修饰成分"))
        if f.question:
            mrules.append((-0.4, "疑问句里的数字还不是结论"))
        mrules.extend(lossy)
        mval, munit = _V._split_unit(num["tok"])
        if mval and not munit and re.fullmatch(rf"[{_CN}]+", mval):
            iv = _cn_int(mval)
            mval = _fmt_val(iv, mval) if iv is not None else mval
        if num["type"] == "percent":
            munit = "%"
        add("metric", {"value": mval, "unit": munit, "label": _hero_label(f, num)}, mrules)

    # ---------- 4) 对比 / 误区 / 警告 / 引语 / 疑问 / 定义
    if f.has_contrast:
        left, right = f.compare_pair
        rules = [(1.2, "句内有对比结构")]
        if re.search(r"(以前|原来|之前|过去)", f.body):
            rules.append((0.5, "有前/后时间标记"))
        if f.price_pair:
            rules.append((-1.2, "价格/数字对比走 stat-pair 更准确"))
        if f.n <= 24:
            rules.append((0.3, f"句长{f.n}字(左右两栏放得下)"))
        same = bool(re.search(r"不是.{0,6}是", f.body))
        l_label = "以前" if re.search(r"(以前|原来|之前|过去)", f.body) else ("不是" if same else "原来")
        r_label = "现在" if re.search(r"(现在|如今|今天)", f.body) else ("而是" if same else "现在")
        add("compare", {"left_label": l_label, "left": _trim(left, 14),
                        "right_label": r_label, "right": _trim(right, 14)}, rules)

    if f.myth_tone:
        wrong, right = _split_myth(f.body)
        if wrong and right:
            rules = [(1.3, "句内有'以为/不是…而是'的纠错结构")]
            rules.append((0.4, "能拆出'错的说法→正解'两段"))
            if f.n <= 26:
                rules.append((0.2, f"句长{f.n}字(两行放得下)"))
            add("myth", {"wrong": _trim(wrong, 20), "right": _trim(right, 20)}, rules)

    if f.has_warn:
        rules = [(1.0, "句内有警告词")]
        if f.warn_word:
            rules.append((0.3, f"警告词「{f.warn_word}」"))
        if f.n <= 20:
            rules.append((0.2, f"句长{f.n}字(警告卡要短)"))
        if f.role == "hook":
            rules.append((-1.2, "角色是 hook(标题卡优先)"))
        add("warning", {"text": _trim(f.body, 20), "sub": "别踩这个坑"}, rules)
    elif f.outcome_word:
        add("warning", {"text": _trim(f.body, 20), "sub": "别踩这个坑"},
            [(0.6, "句内有负面后果词"), (0.25, f"负面词「{f.outcome_word}」"),
             (0.0, f"句长{f.n}字")])

    if f.quote:
        q = _trim(f.quote, 26)
        if len(q) <= 20:
            add("quote-card", {"text": q},
                [(2.2, f"句内引语「{_trim(q, 12)}」"),
                 (0.2, f"引语{len(q)}字(能整行读)")])
        else:
            add("quote", {"text": q},
                [(2.0, f"句内引语{len(q)}字(引一段)"), (0.1, "引语较长")])

    # 金句卡：非数字、短句、强调落在结尾 —— 这句话本身值得被单独砸出来
    if (not f.quote and f.n_nums == 0 and 8 <= f.n <= 26
            and not f.has_warn and not f.has_contrast):
        rules = [(0.7, f"非数字短句({f.n}字)可做金句")]
        if f.emph and f.emph_pos == "结尾":
            rules.append((0.2, "强调词在句尾(收得住)"))
        add("quote-card", {"text": _trim(f.body, 22)}, rules)

    if f.def_tone:
        m = DEF_RE.search(f.body)
        if m:
            term, text2 = m.group(1).strip(TRIM_JUNK), m.group(2).strip(TRIM_JUNK)
            term = re.sub(r"^(所谓|这个|那个|它|其实)", "", term)
            if term and text2:
                add("definition", {"term": _trim(term, 12), "text": _trim(text2, 30)},
                    [(1.5, "句内是'词条+定义'结构"),
                     (0.2, f"句长{f.n}字(定义卡放得下)")])
    if f.question and not f.quote:
        add("definition", {"term": _trim(f.body, 12), "text": "先别急着下结论"},
            [(1.0, "句子是疑问句(问号结尾)"),
             (0.2, f"句长{f.n}字(疑问适合'先别急着下结论')")])

    # ---------- 5) 列表系：bullets / checklist / tagcloud / ticker / flow / steps
    items = f.items
    if f.list_shape == "enum":
        n_items = len(items)
        max_len = max(len(i) for i in items)
        # tagcloud：短词铺开（4 个以上短词最有"云"的感觉）
        if n_items >= 3 and max_len <= 7:
            rules = [(1.0, f"{n_items}条短词(最长{max_len}字)")]
            if n_items >= 4:
                rules.append((0.3, f"条目{n_items}条(够铺开)"))
            if max_len <= 6:
                rules.append((0.2, "每条≤6字(字号有落差)"))
            if f.n >= 26:
                rules.append((-0.2, f"原句{f.n}字(词云会盖住'引导句')"))
            add("tagcloud", {"items": [_trim(i, 6) for i in items[:7]]}, rules)
        # bullets：条目稍长，逐条读
        if 3 <= n_items <= 5 and max_len <= 14:
            rules = [(0.9, f"{n_items}条枚举(最长{max_len}字)")]
            if max_len <= 12:
                rules.append((0.2, "每条≤12字(一行一条)"))
            if f.checklist_tone:
                rules.append((0.1, "带清单语气(bullets 也行)"))
            add("bullets", {"items": [_trim(i, 14) for i in items[:5]]}, rules)
        # ticker：条目多且短，滚动条带（6 条以上才比词云更合适）
        if n_items >= 5 and max_len <= 10:
            rules = [(0.9, f"{n_items}条枚举(够长可滚动)")]
            if max_len <= 6:
                rules.append((0.3, "每条≤6字(条带读得下)"))
            if n_items >= 6:
                rules.append((0.3, f"条目{n_items}条(滚动才不亏)"))
            add("ticker", {"items": [_trim(i, 6) for i in items[:10]]}, rules)
        # checklist：可执行清单（2-6 条，带"要做/别忘/检查"语气才高）
        rules = [(0.5, f"{n_items}条枚举(可做清单)")]
        if f.checklist_tone:
            rules.append((1.0, "带清单语气(做完/要做/别忘)"))
        if n_items >= 3:
            rules.append((0.2, f"条目{n_items}条"))
        if max_len > 14:
            rules.append((-0.8, f"有{max_len}字的长条目(清单放不下)"))
        add("checklist", {"items": [_trim(i, 14) for i in items[:6]]}, rules)
        if f.flow_tone:
            add("flow", {"kicker": "流程", "items": [_trim(i, 12) for i in items[:4]]},
                [(1.2, "带流程语气(先…再…然后)"), (0.2, f"{n_items}个节点")])

    if f.list_shape == "pair":
        n_items = len(items)
        # 两段并列：能当"两步"或"两条清单"，但证据弱，分数压低
        add("checklist", {"items": [_trim(i, 14) for i in items[:6]]},
            [(0.5, f"{n_items}条枚举(可做清单)"),
             (1.0, "带清单语气(做完/要做/别忘)") if f.checklist_tone else (0.0, "无清单语气")])
        if f.flow_tone:
            add("steps", {"kicker": "2 步", "items": [_trim(i, 16) for i in items]},
                [(1.0, "带流程语气(先…再…然后)"), (0.2, "两个节点")])

    # ---------- 6) 图文并排：有素材时，非数字句优先让画面说话
    if f.material and f.n >= 8:
        rules = [(1.2, "本句有可用素材")]
        if f.n_nums == 0:
            rules.append((0.3, "非数字句(画面补信息)"))
        if f.n <= 24:
            rules.append((0.2, f"句长{f.n}字(右栏放得下)"))
        if f.n_nums >= 2:
            rules.append((-0.8, "多数字句(数字卡更准)"))
        add("split-media", {"text": _trim(f.body, 24),
                            "image": str(f.material.get("path")),
                            "note": "素材：B-roll"}, rules)

    # ---------- 7) 兜底：要点卡（大字）；没有具体证据时它是最后的选择
    accent = _solid_emph(f) or f.key_word
    if f.n >= 8:
        rules = [(1.0, f"句长{f.n}字(大字卡放得下)")]
        if _solid_emph(f):
            rules.append((0.4, f"强调词「{_solid_emph(f)}」在{f.emph_pos}可做高亮"))
        elif accent:
            rules.append((0.2, f"句内关键词「{accent}」"))
        if f.n <= 24:
            rules.append((0.2, "一屏读得完"))
        if f.n > 34:
            rules.append((-0.5, f"句长{f.n}字(要读两行以上)"))
        if f.n_nums >= 2:
            rules.append((-0.5, "本句有多数字(数字卡更具体)"))
        elif f.n_nums == 1:
            rules.append((-0.3, "本句有数字(数字卡更具体)"))
        if f.n_items >= 3:
            rules.append((-0.6, f"{f.n_items}条枚举(列表卡更具体)"))
        if f.has_warn:
            rules.append((-0.4, "带警告语气(warning 更贴切)"))
        if f.has_contrast:
            rules.append((-0.3, "带对比结构(compare 更贴切)"))
        if f.question:
            rules.append((-0.3, "疑问句(definition 更贴切)"))
        kicker = "要点" if _solid_emph(f) else "这一句"
        add("keypoint", {"kicker": kicker, "text": _trim(f.body, 30),
                         "accent_word": accent, "note": ""}, rules)

    out.sort(key=lambda c: (-c["score"], _PRIORITY.get(c["tpl"], 99)))
    return out[: max(1, limit)]


# ---------------------------------------------------------------- 选择 + 比较记录

def _record(ln: Line, cands: list[dict], chosen: dict) -> dict:
    """把前 N 名（含被拒的）写进 hints["card_plan"]；返回写入的 plan。"""
    top = cands[:MIN_CANDIDATES] if len(cands) >= MIN_CANDIDATES else cands
    plan = {
        "chosen": chosen["tpl"],
        "score": round(float(chosen["score"]), 2),
        "candidates": [
            {"tpl": c["tpl"], "score": round(float(c["score"]), 2),
             "selected": c["tpl"] == chosen["tpl"], "why": c["why"]}
            for c in top
        ],
    }
    hints = dict(getattr(ln, "hints", None) or {})
    hints["card_plan"] = plan
    ln.hints = hints
    return plan


def _llm_candidate(ln: Line, llm: dict, cands: list[dict]) -> dict:
    """LLM 判断也进候选表：它的理由 = 特征证据 + "LLM 语义判断"。"""
    f = features(ln)
    ev = [f"角色={f.role}", f"句长{f.n}字", f"数字{f.n_nums}个", f"枚举{f.n_items}条"]
    if f.emph:
        ev.append(f"强调词「{f.emph[0]}」")
    if f.has_warn:
        ev.append(f"警告词「{f.warn_word}」")
    if f.price_pair:
        ev.append("前后价格")
    why = "LLM 语义判断优先：" + " · ".join(ev)
    tpl = str(llm["card"])
    base = max([c["score"] for c in cands], default=1.0)
    return {"tpl": tpl, "data": dict(llm.get("data") or {}), "score": round(base + 0.5, 2), "why": why}


def pick(ln: Line, *, series: list[str] | None = None,
         material: dict | None = None) -> tuple[str, dict] | None:
    """候选 → 选择 → 记录；返回 (模板, data)，没有可比/没有候选时返回 None。"""
    cands = candidates(ln, series=series, material=material)
    h = getattr(ln, "hints", None) or {}
    llm = h.get("llm_card")
    if isinstance(llm, dict) and llm.get("card"):
        llm_c = _llm_candidate(ln, llm, cands)
        rest = [c for c in cands if c["tpl"] != llm_c["tpl"]]
        cands = [llm_c] + rest
        chosen = llm_c
        _record(ln, cands, chosen)
        return chosen["tpl"], dict(llm.get("data") or chosen["data"])
    if len(cands) < MIN_CANDIDATES:
        # 没得比就不出卡：FredTalk 的门禁拦的就是"跳过比较直接给答案"
        return None
    chosen = cands[0]
    _record(ln, cands, chosen)
    return chosen["tpl"], dict(chosen["data"])


# ---------------------------------------------------------------- 门禁检查

EVIDENCE_PATTERNS = [
    ("条目数", r"\d+\s*(?:条|个|项|句|字|步|段|种|位|次|字)"),
    ("数字", r"数字|个数字|数值|强单位|单数字"),
    ("枚举", r"枚举|列表|逐条|条目|短词|词云|条带|滚动|清单|节点"),
    ("价格", r"价格|原价|现价|元|块|便宜"),
    ("对比", r"对比|前后|以前|现在|差额|同类型"),
    ("警告", r"警告|避坑|负面|后果|风险"),
    ("引语", r"引语|引用|金句"),
    ("疑问", r"疑问|问句|问号"),
    ("强调", r"强调|高亮|关键词"),
    ("句长", r"句长|超长|短句|一行|折行|一屏"),
    ("角色", r"角色|hook|cta|开场|收尾|开篇"),
    ("素材", r"素材|配图|图片"),
    ("语气", r"语气|流程|误区|定义|纠错|结构"),
]
_RULE_DELTA_RE = re.compile(r"([+-]\d+(?:\.\d+)?)")


def reason_evidence(why: str) -> list[str]:
    cats = []
    for name, pat in EVIDENCE_PATTERNS:
        if re.search(pat, why or ""):
            cats.append(name)
    return cats


def _formula_ok(why: str, score: float | None) -> tuple[bool, str]:
    """「+1.20 +0.60 +0.40 = 2.20」这类理由：重算一遍，对不上就算伪造。"""
    deltas = [float(x) for x in _RULE_DELTA_RE.findall(why or "")]
    if len(deltas) < 2 or score is None:
        return True, ""
    total = round(sum(deltas), 2)
    if abs(total - float(score)) > 0.02:
        return False, f"理由里的分数加起来是 {total:.2f}，和 score {float(score):.2f} 对不上"
    return True, ""


def _reason_ok(why: str, score: float | None = None) -> tuple[bool, str]:
    why = (why or "").strip()
    if len(why) < 12:
        return False, f"理由只有 {len(why)} 字：{why!r}"
    cats = reason_evidence(why)
    if not cats:
        return False, f"理由里没有任何具体依据（条目数/数字/枚举/关键词都没有）：{why!r}"
    if len(cats) < 2:
        return False, f"理由只有「{cats[0]}」一类依据，太空泛：{why!r}"
    ok, detail = _formula_ok(why, score)
    if not ok:
        return False, detail
    return True, ""


def _as_lines(plan: Any) -> list[dict]:
    raw = plan.lines if hasattr(plan, "lines") else (plan or {}).get("lines") or []
    out = []
    for ln in raw:
        if isinstance(ln, dict):
            out.append({"text": ln.get("text", ""), "start": float(ln.get("start") or 0.0),
                        "end": float(ln.get("end") or 0.0), "kind": ln.get("kind", "body"),
                        "hints": dict(ln.get("hints") or {})})
        else:
            out.append({"text": getattr(ln, "text", ""), "start": float(getattr(ln, "start", 0.0)),
                        "end": float(getattr(ln, "end", 0.0)),
                        "kind": getattr(ln, "kind", "body"),
                        "hints": dict(getattr(ln, "hints", None) or {})})
    return out


def _as_overlays(plan: Any) -> list[dict]:
    raw = plan.overlays if hasattr(plan, "overlays") else (plan or {}).get("overlays") or []
    out = []
    for o in raw:
        if isinstance(o, dict):
            out.append({"template": o.get("template", ""), "start": float(o.get("start") or 0.0),
                        "end": float(o.get("end") or 0.0), "data": o.get("data") or {}})
        else:
            out.append({"template": getattr(o, "template", ""),
                        "start": float(getattr(o, "start", 0.0)),
                        "end": float(getattr(o, "end", 0.0)),
                        "data": dict(getattr(o, "data", None) or {})})
    return out


def _overlap(a0: float, a1: float, b0: float, b1: float) -> bool:
    return a1 > b0 + 0.02 and a0 < b1 - 0.02


def _line_span(o: dict, lines: list[dict]) -> list[int]:
    return [i for i, ln in enumerate(lines) if _overlap(o["start"], o["end"], ln["start"], ln["end"])]


def _card_line(o: dict, lines: list[dict]) -> int:
    """卡片"起在哪一句"：用卡片的 start 判归属（卡片常常比句子活得久，按重叠算会错）。"""
    best, best_gap = 0, 1e9
    for i, ln in enumerate(lines):
        if ln["start"] - 0.25 <= o["start"] <= ln["end"] + 0.05:
            return i
        gap = abs(o["start"] - ln["start"])
        if gap < best_gap:
            best, best_gap = i, gap
    return best


# 跨句卡：枚举串的 flow/steps 由 build_overlays 按整串生成，不来自逐句 pick_card
CROSS_LINE_TEMPLATES = {"flow", "steps"}


def check_overlays(plan: Any) -> dict:
    """成片前门禁：逐句核对"有没有比较、理由够不够具体"，再看整片会不会退成大字页。

    ``plan`` 可以是 ``models.Plan`` 或 plan.json 反序列化出来的 dict。
    返回 ``{"ok", "problems", "stats", "rows"}``；``problems`` 每条都带句号与说明。
    """
    lines = _as_lines(plan)
    overlays = _as_overlays(plan)
    cards = [o for o in overlays if not str(o["template"]).startswith("txt:")]
    problems: list[dict] = []

    def prob(rule: str, detail: str, *, line: int | None = None,
             card: str = "", severity: str = "error") -> None:
        problems.append({"rule": rule, "severity": severity, "line": line,
                         "card": card, "detail": detail})

    # ---------- 逐句：漏比较 / 理由空泛 / 比较记录与成片不一致
    rows: list[dict] = []
    per_line_cards: dict[int, list[dict]] = {i: [] for i in range(len(lines))}
    cross_cards: list[dict] = []
    for o in cards:
        if o["template"] in FRAMING_TEMPLATES:
            continue
        span = _line_span(o, lines)
        owner = _card_line(o, lines)
        if len(span) >= 2 and o["template"] in CROSS_LINE_TEMPLATES:
            cross_cards.append(o)             # 跨句枚举卡：整串一张，不走逐句比较
            continue
        per_line_cards[owner].append(o)

    n_with_plan = 0
    cand_counts: list[int] = []
    reason_lens: list[int] = []
    for i, ln in enumerate(lines):
        rec = (ln["hints"] or {}).get("card_plan") or {}
        own = [o for o in per_line_cards.get(i, []) if o["template"] not in FRAMING_TEMPLATES]
        row = {"i": i + 1, "kind": ln["kind"], "text": _trim(ln["text"], 34),
               "card": own[0]["template"] if own else "",
               "chosen": rec.get("chosen") or "", "n_candidates": 0,
               "score": rec.get("score"), "why": ""}
        cands = list(rec.get("candidates") or [])
        row["n_candidates"] = len(cands)
        if cands:
            row["why"] = cands[0].get("why") or ""
            reason_lens.extend(len(str(c.get("why") or "")) for c in cands[:MIN_CANDIDATES])
        if own and not rec:
            prob("漏比较", f"第{i + 1}句出了「{own[0]['template']}」卡，但 hints['card_plan'] "
                          f"是空的（没留候选和理由，审不了）",
                 line=i + 1, card=own[0]["template"])
        elif own and len(cands) < MIN_CANDIDATES:
            prob("漏比较", f"第{i + 1}句出了「{own[0]['template']}」卡，只比较了 {len(cands)} 个候选"
                          f"（要求 ≥{MIN_CANDIDATES}）", line=i + 1, card=own[0]["template"])
        elif own:
            n_with_plan += 1
            if rec.get("chosen") != own[0]["template"]:
                prob("比较记录不一致", f"第{i + 1}句记录的选中是「{rec.get('chosen')}」，"
                                      f"成片里这张是「{own[0]['template']}」",
                     line=i + 1, card=own[0]["template"])
        if rec and cands:
            cand_counts.append(len(cands))
            for c in cands[:MIN_CANDIDATES]:
                ok, detail = _reason_ok(str(c.get("why") or ""), c.get("score"))
                if not ok:
                    prob("理由空泛", f"第{i + 1}句候选「{c.get('tpl')}」：{detail}",
                         line=i + 1, card=str(c.get("tpl") or ""))
        rows.append(row)

    # ---------- 整片：大字页退化 + 同模板重复过度
    seq = sorted(cards, key=lambda o: o["start"])
    run: list[dict] = []
    best_run: list[dict] = []
    for o in seq:
        if o["template"] in FRAMING_TEMPLATES:
            continue
        if o["template"] in TEXT_ONLY_TEMPLATES:
            run.append(o)
            if len(run) > len(best_run):
                best_run = list(run)
        else:
            run = []
    if len(best_run) >= 3:
        idx = [_card_line(o, lines) + 1 for o in best_run]
        chain = "→".join(o["template"] for o in best_run)
        prob("大字页退化", f"连续 {len(best_run)} 张纯文字卡（第 {'、'.join(map(str, idx))} 句：{chain}），"
                          f"观众看到的就是\"一页页大字\"，FredTalk 门禁明确禁止这种退化",
             line=idx[0], card=best_run[0]["template"], severity="warn")

    content = [o for o in cards if o["template"] not in FRAMING_TEMPLATES]
    total = len(content)
    top_tpl, top_count, top_ratio = "", 0, 0.0
    if total:
        counts: dict[str, int] = {}
        for o in content:
            counts[o["template"]] = counts.get(o["template"], 0) + 1
        top_tpl = max(counts, key=lambda k: (counts[k], k))
        top_count = counts[top_tpl]
        top_ratio = top_count / total
        if total >= 3 and top_count >= 3 and top_ratio > 0.40:
            idx = [_card_line(o, lines) + 1 for o in content if o["template"] == top_tpl]
            prob("同模板重复过度", f"「{top_tpl}」在一条片里出现 {top_count}/{total} = {top_ratio:.0%}"
                                  f"（>40%，第 {'、'.join(map(str, idx))} 句），画面会显得单调",
                 line=idx[0], card=top_tpl, severity="warn")

    lines_with_card = sum(1 for i, ln in enumerate(lines)
                          if any(o["template"] not in FRAMING_TEMPLATES
                                 for o in per_line_cards.get(i, [])))
    stats = {
        "lines": len(lines),
        "cards": len(cards),
        "content_cards": total,
        "lines_with_card": lines_with_card,
        "line_card_ratio": round(lines_with_card / max(1, len(lines)), 3),
        "cards_with_plan": n_with_plan,
        "avg_candidates": round(sum(cand_counts) / len(cand_counts), 2) if cand_counts else 0.0,
        "avg_reason_len": round(sum(reason_lens) / len(reason_lens), 1) if reason_lens else 0.0,
        "max_text_run": len(best_run),
        "text_run_lines": [_card_line(o, lines) + 1 for o in best_run] if len(best_run) >= 3 else [],
        "top_template": top_tpl,
        "top_template_count": top_count,
        "top_template_ratio": round(top_ratio, 3),
        "text_only_cards": sum(1 for o in content if o["template"] in TEXT_ONLY_TEMPLATES),
        "cross_line_cards": len(cross_cards),
        "errors": sum(1 for p in problems if p["severity"] == "error"),
        "warns": sum(1 for p in problems if p["severity"] == "warn"),
    }
    return {"ok": not problems, "problems": problems, "stats": stats, "rows": rows}


# ---------------------------------------------------------------- 打印

def _disp_w(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in (s or ""))


def _pad(s: str, w: int) -> str:
    s = s or ""
    return s + " " * max(0, w - _disp_w(s))


def _fit(s: str, w: int) -> str:
    """按显示宽度截断（中文算 2）。"""
    out, used = "", 0
    for ch in s or "":
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if used + cw > w:
            break
        out += ch
        used += cw
    return out + "…" if used < _disp_w(s or "") else out


def format_report(report: dict) -> str:
    st = report.get("stats") or {}
    rows = report.get("rows") or []
    head = (f"{'句':>2}  {'角色':<4} {'句子':<36} {'选中':<12} {'候选':>3} {'分数':>5}  {'理由摘要'}")
    out = [head, "-" * (_disp_w(head) + 6)]
    for r in rows:
        out.append("  ".join([
            f"{r['i']:>2}",
            _pad(str(r.get("kind", "")), 4),
            _pad(_fit(str(r.get("text", "")), 36), 36),
            _pad(str(r.get("card") or r.get("chosen") or "-"), 12),
            f"{r.get('n_candidates') or 0:>3}",
            f"{(r.get('score') if r.get('score') is not None else ''):>5}",
            _fit(str(r.get("why") or "-"), 66),
        ]))
    out.append("")
    out.append(f"卡片 {st.get('cards')} 张（内容卡 {st.get('content_cards')}）· "
               f"逐句卡片覆盖 {st.get('lines_with_card')}/{st.get('lines')} · "
               f"平均候选 {st.get('avg_candidates')} 个 · 平均理由 {st.get('avg_reason_len')} 字 · "
               f"最长纯文字卡连续 {st.get('max_text_run')} 张 · "
               f"最高重复模板 {st.get('top_template') or '-'} "
               f"{st.get('top_template_count')}/{st.get('content_cards')}"
               f"={float(st.get('top_template_ratio') or 0):.0%}")
    if report.get("problems"):
        out.append("")
        out.append(f"拦下 {len(report['problems'])} 条：")
        for p in report["problems"]:
            loc = f"第{p['line']}句" if p.get("line") else "整片"
            out.append(f"  [{p['severity']}][{p['rule']}] {loc} {p['detail']}")
    else:
        out.append("")
        out.append("门禁通过：每张卡都有 ≥3 个候选 + 具体理由，没有大字页退化、没有同模板刷屏。")
    return "\n".join(out)


# ---------------------------------------------------------------- 读项目

def load_project(arg: str) -> tuple[str, dict, Plan]:
    """项目 id 或路径 → (id, project.json, plan)。"""
    p = Path(arg)
    if p.is_dir() and (p / "plan.json").is_file():
        d = p
    else:
        d = WORKSPACE / arg
        if not (d / "plan.json").is_file():
            cands = sorted([x for x in WORKSPACE.iterdir() if x.is_dir() and arg in x.name])
            if not cands:
                raise SystemExit(f"找不到项目：{arg}（既不是目录，也不是 projects/ 下的 id）")
            d = cands[0]
    meta = {}
    if (d / "project.json").is_file():
        meta = json.loads((d / "project.json").read_text(encoding="utf-8"))
    plan = Plan.load(str(d / "plan.json"))
    return d.name, meta, plan


def replan(pid: str, meta: dict, plan: Plan) -> Plan:
    """用新候选重算逐句选择与叠加层（只在内存里，不写回项目）。"""
    from . import visuals as V

    style = resolve_style(meta.get("style") or plan.style)
    platform = resolve_platform(meta.get("platform") or plan.platform)
    # 与 stage_visuals 一致：按当前文本重算 hints（可能被正则/词典升级过）
    for ln in plan.lines:
        ln.hints = dict(ln.hints or {})
        ln.hints.pop("card_plan", None)          # 别让上一轮的比较记录混进这一轮
        ln.hints.update({k: v for k, v in script_mod._hints(ln.text).items()
                         if k != "llm_card"})
        if not ln.emph:
            ln.emph = script_mod._pick_emph(ln.text, [], ln.hints)
    chapters = V.split_chapters(plan.lines)
    opts = dict(meta.get("options") or {})
    plan.overlays = V.build_overlays(plan.lines, plan.shots or [], style,
                                     title=plan.title or meta.get("title") or "",
                                     options=opts, canvas_w=plan.width,
                                     canvas_h=plan.height, chapters=chapters)
    _ = platform  # 保留：未来按平台改卡片密度时要用
    return plan


# ---------------------------------------------------------------- 自检

SELFTEST_CASES = [
    ("hook", "别再用剪映一条条抠字幕了。", None, None),
    ("body", "一个三分钟的口播，剪字幕要四十分钟，", None, None),
    ("body", "做封面再来二十分钟。", None, None),
    ("body", "发布前四件事：定结论、出干声、对字幕、出封面。", None, None),
    ("body", "原价二百九十九，今天只要一百四十九。", None, None),
    ("body", "我把配音、字幕、卡点、封面、发布包、封面三尺寸六件事全写进代码。", None, None),
    ("body", "这条视频的完播率只有百分之三十七。", None, None),
    ("body", "同样的素材换个开头，播放量翻了三点二倍。", None, None),
    ("body", "以前一条片子手剪三小时，现在八分钟跑完。", None, None),
    ("body", "很多人以为是设备问题，其实是字幕节奏的问题。", None, None),
    ("body", "千万别用白底文本框做叠加层，压字又出画。", None, None),
    ("body", "所谓词级时间戳，就是每个字都有自己的开始和结束时间。", None, None),
    ("body", "他真的能靠这个工作台一周产出二十条视频吗？", None, None),
    ("body", "这条命令把配音、字幕、卡片一次出完。", None, None),
    ("body", "三分钟，够你把一条口播从稿子做到能发。", None, None),
    ("body", "这条片子我把整段流程重跑了一遍，中间卡了三次，最后发现是字幕时间戳和配音对不上导致的。", None, None),
    ("body", "素材库不用挑，画面跟着语义走。", None, {"path": "assets/stock/generated/gradient-mesh_1080x1920.mp4"}),
    ("cta", "想要这套工作台，评论区扣「口播」。", None, None),
    ("hook", "这个枕头，我劝你先别买。", None, None),
    ("body", "第一，字幕逐词高亮；第二，画面自动配素材；第三，封面三版一起出。",
     ["字幕逐词高亮", "画面自动配素材", "封面三版一起出"], None),
]


# ---------------------------------------------------------------- 门禁规则的对抗样例

def _good_cands(tpl: str) -> list[dict]:
    """合法的三候选记录（理由具体、分数能对上）——给规则样例当"干净底子"。"""
    return [
        {"tpl": tpl, "score": 1.6, "selected": True,
         "why": "数字1个 +1.00 · 句长12字(一屏读得完) +0.60 = 1.60"},
        {"tpl": "keypoint", "score": 1.0, "selected": False,
         "why": "句长12字(大字卡放得下) +1.00 · 本句有数字(数字卡更具体) +0.00 = 1.00"},
        {"tpl": "bullets", "score": 0.9, "selected": False,
         "why": "3条枚举(最长4字) +0.90 · 一条一行 +0.00 = 0.90"},
    ]


def _fixture_plan(cards: list[dict], *, n_lines: int = 6) -> dict:
    """造一份最小 plan：cards 每项 {i, tpl, plan(可空), why(可空)}。"""
    lines = []
    for i in range(n_lines):
        lines.append({"text": f"第{i + 1}句样例文案，用来占位。", "start": i * 2.0,
                      "end": i * 2.0 + 1.8, "kind": "body", "hints": {}})
    overlays = []
    for c in cards:
        i = c["i"]
        tpl = c["tpl"]
        plan = c.get("plan", "default")
        if plan == "default":
            cands = _good_cands(tpl)
            plan = {"chosen": tpl, "score": cands[0]["score"], "candidates": cands}
        if plan is not None:
            lines[i]["hints"]["card_plan"] = plan
        overlays.append({"template": tpl, "start": lines[i]["start"] + 0.1,
                         "end": lines[i]["start"] + 1.5, "data": {}})
    return {"lines": lines, "overlays": overlays}


def gate_rule_selftest() -> dict:
    """每条拦截规则都要能"真拦住"：给对抗样例，看它报不报、报在第几句。"""
    cases = [
        ("漏比较·没有记录", _fixture_plan([{"i": 1, "tpl": "stat", "plan": None}]), "漏比较"),
        ("漏比较·只比了2个", _fixture_plan([{"i": 1, "tpl": "stat", "plan": {
            "chosen": "stat", "score": 1.6, "candidates": _good_cands("stat")[:2]}}]), "漏比较"),
        ("理由空泛", _fixture_plan([{"i": 1, "tpl": "stat", "plan": {
            "chosen": "stat", "score": 1.6,
            "candidates": [{"tpl": "stat", "score": 1.6, "selected": True, "why": "合适"},
                           *_good_cands("stat")[1:]]}}]), "理由空泛"),
        ("理由分数对不上", _fixture_plan([{"i": 1, "tpl": "stat", "plan": {
            "chosen": "stat", "score": 3.0,
            "candidates": [{"tpl": "stat", "score": 3.0, "selected": True,
                            "why": "数字2个 +1.00 · 句长12字(一屏) +0.60 = 1.60"},
                           *_good_cands("stat")[1:]]}}]), "理由空泛"),
        ("大字页退化", _fixture_plan([{"i": 0, "tpl": "keypoint"},
                                     {"i": 1, "tpl": "bullets"},
                                     {"i": 2, "tpl": "keypoint"},
                                     {"i": 3, "tpl": "stat"}]), "大字页退化"),
        ("同模板重复", _fixture_plan([{"i": 0, "tpl": "stat"},
                                     {"i": 1, "tpl": "stat"},
                                     {"i": 2, "tpl": "stat"},
                                     {"i": 3, "tpl": "cta"},
                                     {"i": 4, "tpl": "keypoint"}]), "同模板重复过度"),
    ]
    rows = []
    for name, plan, expect in cases:
        rep = check_overlays(plan)
        hit = [p for p in rep["problems"] if p["rule"] == expect]
        rows.append({"case": name, "expect_rule": expect, "hit": bool(hit),
                     "ok": bool(hit) and not rep["ok"],
                     "problems": [{"rule": p["rule"], "line": p["line"], "detail": p["detail"]}
                                  for p in rep["problems"]]})
    clean = check_overlays(_fixture_plan([{"i": 0, "tpl": "stat"}, {"i": 1, "tpl": "keypoint"},
                                          {"i": 2, "tpl": "compare"}, {"i": 3, "tpl": "cta"}]))
    rows.append({"case": "干净样例应通过", "expect_rule": "", "hit": clean["ok"],
                 "ok": clean["ok"],
                 "problems": [{"rule": p["rule"], "line": p["line"], "detail": p["detail"]}
                              for p in clean["problems"]]})
    bad = [r for r in rows if not r["ok"]]
    return {"rows": rows, "ok": not bad, "failed": [r["case"] for r in bad]}


def selftest(*, quiet: bool = False) -> dict:
    """20 条构造句 + 6 条门禁对抗样例：打印候选/选择/理由，附 schema 校验 + 性能。"""
    from . import cards as cards_mod

    rows = []
    problems: list[str] = []
    tpls = set()
    chosen_tpls = set()
    for idx, (kind, text, series, material) in enumerate(SELFTEST_CASES, 1):
        ln = Line(text=text, start=0.0, end=2.0, kind=kind)
        ln.hints = script_mod._hints(text)
        ln.emph = script_mod._pick_emph(text, [], ln.hints)
        cands = candidates(ln, series=series, material=material)
        picked = pick(ln, series=series, material=material)
        plan = ln.hints.get("card_plan") or {}
        tpls.update(c["tpl"] for c in cands)
        if picked:
            chosen_tpls.add(picked[0])
            bad = cards_mod.validate(picked[0], picked[1])
            if bad:
                problems.append(f"#{idx} {text[:16]} 选中 {picked[0]} 的 data 不合 schema：{bad}")
            if plan.get("chosen") != picked[0]:
                problems.append(f"#{idx} 记录的选中和返回值不一致")
            if not plan.get("candidates") or len(plan["candidates"]) < MIN_CANDIDATES:
                problems.append(f"#{idx} 出了卡但候选不足 {MIN_CANDIDATES}")
        for c in cands:
            ok, detail = _reason_ok(c["why"], c["score"])
            if not ok:
                problems.append(f"#{idx} 候选 {c['tpl']} 的理由不合格：{detail}")
            if cards_mod.validate(c["tpl"], c["data"]):
                problems.append(f"#{idx} 候选 {c['tpl']} 的 data 不合 schema：{cards_mod.validate(c['tpl'], c['data'])}")
        rows.append({"i": idx, "kind": kind, "text": text,
                     "series": series, "material": bool(material),
                     "candidates": [{k: c[k] for k in ("tpl", "score", "why")} for c in cands],
                     "chosen": picked[0] if picked else None,
                     "chosen_data": picked[1] if picked else None,
                     "note": "候选不足 3 个，不出卡（宁缺勿滥）" if not picked else ""})
        if not quiet:
            print(f"\n[{idx:02d}] {kind:<4} {text}")
            if series:
                print(f"      跨句枚举：{series}；带素材" if material else f"      跨句枚举：{series}")
            elif material:
                print("      带素材：是")
            if not cands:
                print("      （没有候选 → 不出卡，只出文字层）")
            for k, c in enumerate(cands, 1):
                mark = "✔" if picked and c["tpl"] == picked[0] else " "
                print(f"      {mark} {k}. {c['tpl']:<12} {c['score']:>5.2f}  {c['why']}")
            if not picked:
                print("      → 选择：不出卡（候选 <3，没得比不硬凑）")

    t0 = time.perf_counter()
    corpus = []
    for i in range(100):
        text = SELFTEST_CASES[i % len(SELFTEST_CASES)][1]
        ln = Line(text=text, start=0.0, end=2.0, kind="body")
        ln.hints = script_mod._hints(text)
        corpus.append(ln)
    for ln in corpus:
        candidates(ln)
    perf = time.perf_counter() - t0
    if perf >= 0.5:
        problems.append(f"100 句候选生成用时 {perf:.3f}s，超过 0.5s")

    rule_selftest = gate_rule_selftest()
    if not rule_selftest["ok"]:
        problems.append(f"门禁规则样例没拦住：{rule_selftest['failed']}")

    kinds = sorted(tpls)
    chosen = sorted(chosen_tpls)
    if len(kinds) < 8:
        problems.append(f"候选只覆盖 {len(kinds)} 个模板：{kinds}")
    result = {
        "cases": rows,
        "gate_rules": rule_selftest,
        "templates_in_candidates": kinds,
        "templates_chosen": chosen,
        "candidate_template_count": len(kinds),
        "chosen_template_count": len(chosen),
        "perf_100_lines_s": round(perf, 4),
        "problems": problems,
        "ok": not problems,
    }
    if not quiet:
        print("\n候选覆盖模板：", "、".join(kinds))
        print("实际被选中：", "、".join(chosen))
        print(f"性能：100 句候选生成 {perf:.3f}s（要求 <0.5s）")
        print("\n门禁规则样例（每条都要真的拦住）：")
        for r in rule_selftest["rows"]:
            mark = "✔" if r["ok"] else "✘"
            print(f"  {mark} {r['case']:<14} 期望规则={r['expect_rule'] or '-'} "
                  f"实报={[p['rule'] for p in r['problems']] or '无'}")
            for p in r["problems"]:
                print(f"      第{p['line']}句 [{p['rule']}] {p['detail'][:88]}")
        print("自检：", "✅ 通过" if not problems else "❌ 失败")
        for p in problems:
            print("  -", p)
    return result


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m koubo.gate",
        description="画面门禁：逐句候选对比 + 成片前拦截（漏比较 / 理由空泛 / 大字页 / 模板刷屏）")
    ap.add_argument("project", nargs="?", help="项目 id 或项目目录（projects/xxx）")
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    ap.add_argument("--replan", action="store_true",
                    help="用新候选现场重算逐句选择（内存里，不写回项目）")
    ap.add_argument("--selftest", action="store_true", help="跑 20 条构造句的自检")
    ap.add_argument("--out", help="把报告 JSON 写到这个路径")
    ap.add_argument("--quiet", action="store_true", help="自检时不打印逐句细节")
    args = ap.parse_args(argv)

    if args.selftest:
        res = selftest(quiet=args.quiet)
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    if not args.project:
        ap.error("需要 <项目id>，或者用 --selftest")

    pid, meta, plan = load_project(args.project)
    if args.replan:
        plan = replan(pid, meta, plan)
    report = check_overlays(plan)
    report["project"] = pid
    report["mode"] = "replan" if args.replan else "plan"
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"项目：{pid}（{'新候选现场重算' if args.replan else '审 plan.json 原样'}）"
              f"· 标题：{plan.title or meta.get('title') or ''}")
        print(format_report(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
