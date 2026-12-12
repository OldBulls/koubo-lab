"""文案解析：把一段口播稿变成可排期、可上字幕的 Line 列表。

原则：不引入外部模型也能跑（规则 + 词典），有余量再让 LLM 润色。
只做四件事：清洗口癖 → 断句 → 判角色(hook/body/cta) → 挑强调整词 + 画面提示。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .models import Line

# 句末标点（保留它来断句，但不进字幕）
END_PUNCT = "。！？!?…"
SOFT_PUNCT = "，,、；;：:"

FILLERS = ["嗯", "呃", "额", "啊这", "那个", "然后呢", "就是说", "怎么说呢", "对吧", "你知道吗"]

CTA_WORDS = ["关注", "点赞", "收藏", "评论区", "转发", "私信", "链接", "下期", "主页", "别忘了", "三连"]
HOOK_WORDS = ["你知道吗", "很多人", "千万别", "别再", "为什么", "真相", "揭秘", "想不到", "99%", "普通人"]

# 各风格的强调词候选（口播里值得高亮的"抓手词"）
EMPH_LEXICON = [
    "关键", "本质", "核心", "秘密", "重点", "第一步", "最后", "最重要", "千万", "一定",
    "彻底", "免费", "省钱", "效率", "翻倍", "坑", "避坑", "真相", "其实", "根本",
    "唯一", "直接", "立刻", "马上", "错误", "正确", "区别", "对比", "数据", "结果",
    "代码", "自动", "一键", "流程", "模板", "工作台", "效率", "成本", "门槛",
]

# 单位要"长的排前面"，否则"三分钟"会被切成"三分"+"钟"
_UNIT = "(?:分钟|小时|个月|块钱|个点|秒钟|%|％|倍|万|亿|元|块|天|秒|个|次|条|单|年|月|人|版|步|页|集|期|分)"
NUM_RE = re.compile(
    rf"(?:\d+(?:\.\d+)?{_UNIT}?)|(?:[一二三四五六七八九十百千万两半]{{1,4}}{_UNIT})"
)
STEP_RE = re.compile(r"(?:第[一二三四五六七八九十\d]{1,3}(?=[，,、。；:：\s)）]|$)|首先|其次|然后|接着|最后)")
ORDINAL_RE = re.compile(r"^第([一二三四五六七八九十\d]{1,3})[，,、.．:：\s]")
CONTRAST_RE = re.compile(r"(?:但是|而是|其实|反而|不如|对比|区别|不是.+?而是)")
WARN_RE = re.compile(r"(?:千万别|不要|别|必须|一定要|小心|避坑|坑|注意|误区)")
QUOTE_RE = re.compile(r"[「“\"]([^」”\"]{2,24})[」”\"]")
MARK_RE = re.compile(r"[\[【]{1,2}([^\]】]{1,16})[\]】]{1,2}")


@dataclass
class ParsedScript:
    title: str
    lines: list[Line]
    cleaned: str


def clean_text(text: str, *, drop_fillers: bool = False) -> str:
    text = text.replace("\r\n", "\n").replace("\u3000", " ")
    text = re.sub(r"[ \t]+", " ", text)
    # 去掉 markdown 记号但保留标题行语义
    text = re.sub(r"^\s*#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    if drop_fillers:
        for f in FILLERS:
            text = re.sub(rf"(^|[，。！？、\s]){re.escape(f)}(?=[，。！？、\s]|$)", r"\1", text)
    text = re.sub(r"[，,]{2,}", "，", text)
    return text.strip()


def extract_markup(text: str) -> tuple[str, list[str]]:
    """把 [[强调词]] / 【强调词】 抠出来，正文里去掉标记。"""
    emph = [m.group(1).strip() for m in MARK_RE.finditer(text)]
    return MARK_RE.sub(lambda m: m.group(1), text), emph


def split_sentences(paragraph: str, max_chars: int = 26) -> list[str]:
    """先按句末标点断句；太长的句子再在逗号处断（保留逗号在句尾）。"""
    chunks = re.split(rf"(?<=[{END_PUNCT}])", paragraph)
    out: list[str] = []
    for c in chunks:
        c = c.strip()
        if not c:
            continue
        if len(c) <= max_chars:
            out.append(c)
            continue
        # 长句：按逗号聚合到 max_chars 以内
        parts = re.split(rf"(?<=[{SOFT_PUNCT}])", c)
        buf = ""
        for p in parts:
            if not p:
                continue
            if buf and len(buf) + len(p) > max_chars:
                out.append(buf)
                buf = p
            else:
                buf += p
        if buf:
            out.append(buf)
    # 超长且没有标点的，硬切
    final: list[str] = []
    for s in out:
        while len(s) > max_chars * 1.6:
            final.append(s[: int(max_chars * 1.4)])
            s = s[int(max_chars * 1.4):]
        if s:
            final.append(s)
    return final


def _hints(text: str) -> dict:
    nums = [m.group(0) for m in NUM_RE.finditer(text)]
    nums = [n for n in nums if len(n) >= 2 and len(n) <= 8][:3]
    steps = STEP_RE.findall(text)
    quote = QUOTE_RE.search(text)
    return {
        "numbers": nums,
        "steps": steps[:4],
        "contrast": bool(CONTRAST_RE.search(text)),
        "warning": bool(WARN_RE.search(text)),
        "question": text.rstrip().endswith(("？", "?")),
        "quote": quote.group(1) if quote else None,
        "chars": len(re.sub(r"\s", "", text)),
    }


STRONG_UNITS = set("倍%％万元块天小时分钟秒次人期")   # 钱/时间/倍数这类值得做数字卡


def strong_numbers(nums: list[str]) -> list[str]:
    """从候选里挑出"值得上数字卡"的：带强单位，或 2 位以上纯数字。"""
    out = []
    for n in nums:
        if re.search(r"\d", n):
            if len(n) >= 2:
                out.append(n)
        elif len(n) >= 2 and n[-1] in STRONG_UNITS:
            out.append(n)
    return out[:2]


def _pick_emph(text: str, markup: list[str], hints: dict) -> list[str]:
    emph: list[str] = []
    for m in markup:
        if m and m in text:
            emph.append(m)
    for n in strong_numbers(hints["numbers"]):
        emph.append(n)
    for w in EMPH_LEXICON:
        if w in text and w not in emph:
            emph.append(w)
    for s in hints["steps"]:
        if s not in emph:
            emph.append(s)
    # 去重、限 3 个、按出现顺序
    seen, out = set(), []
    for e in sorted(emph, key=lambda x: text.find(x) if text.find(x) >= 0 else 999):
        if e not in seen and len(e) >= 2:
            seen.add(e)
            out.append(e)
    return out[:3]


def estimate_seconds(text: str) -> float:
    """没有 TTS 时的粗估：中文 4.6 字/秒，标点略停。"""
    chars = len(re.sub(r"\s", "", text))
    punct = len(re.findall(rf"[{END_PUNCT}{SOFT_PUNCT}]", text))
    return max(0.9, chars / 4.6 + punct * 0.08)


def parse(script: str, *, title: str | None = None, drop_fillers: bool = False,
          max_chars: int = 26) -> ParsedScript:
    raw = script.strip()
    guess_title = title
    if not guess_title:
        first = raw.split("\n", 1)[0].strip()
        if len(first) <= 30 and not first.endswith(("。", "，", "！", "？")):
            guess_title = first
            raw = raw.split("\n", 1)[1] if "\n" in raw else raw
        else:
            guess_title = (re.split(rf"[{END_PUNCT}{SOFT_PUNCT}]", raw)[0] or "未命名")[:24]

    cleaned = clean_text(raw, drop_fillers=drop_fillers)
    paragraphs = [p for p in re.split(r"\n\s*\n|\n", cleaned) if p.strip()]

    lines: list[Line] = []
    t = 0.0
    for p in paragraphs:
        body, markup = extract_markup(p)
        for sent in split_sentences(body, max_chars=max_chars):
            hints = _hints(sent)
            dur = estimate_seconds(sent)
            emph = _pick_emph(sent, markup, hints)
            lines.append(Line(text=sent, start=t, end=t + dur, emph=emph, hints=hints))
            t += dur + 0.18

    # 角色判定：前两句/hook 词 → hook；含 CTA 词且在后 30% → cta
    n = len(lines)
    for i, ln in enumerate(lines):
        if i < 2 and (i == 0 or any(w in ln.text for w in HOOK_WORDS)):
            ln.kind = "hook"
        elif i >= n - 2 and any(w in ln.text for w in CTA_WORDS):
            ln.kind = "cta"
        else:
            ln.kind = "body"

    # 段落感：句尾停顿按角色给不同长度
    for i, ln in enumerate(lines):
        if ln.kind == "hook":
            ln.pause_after = 0.30
        elif ln.kind == "cta":
            ln.pause_after = 0.24
        elif ln.text.rstrip().endswith(("？", "?", "！", "!")):
            ln.pause_after = 0.24
        else:
            ln.pause_after = 0.16

    return ParsedScript(title=guess_title or "未命名", lines=lines, cleaned=cleaned)


def enumerate_series(lines: list[Line]) -> list[tuple[int, int, list[str]]]:
    """找出"第一，…第二，…第三，…"这种连续枚举，返回 (start_idx, end_idx, items)。"""
    out: list[tuple[int, int, list[str]]] = []
    i = 0
    while i < len(lines):
        m = ORDINAL_RE.match(lines[i].text)
        if not m:
            i += 1
            continue
        j, items = i, []
        while j < len(lines) and ORDINAL_RE.match(lines[j].text):
            items.append(ORDINAL_RE.sub("", lines[j].text).strip("，, "))
            j += 1
        if len(items) >= 2:
            out.append((i, j - 1, items))
        i = max(j, i + 1)
    return out


def outline(lines: list[Line]) -> list[dict]:
    """给前端/审看用的提纲。"""
    return [
        {"i": i, "text": ln.text, "kind": ln.kind, "emph": ln.emph,
         "start": round(ln.start, 2), "end": round(ln.end, 2),
         "card": _suggest_card(ln)}
        for i, ln in enumerate(lines)
    ]


def _suggest_card(ln: Line) -> str | None:
    h = ln.hints
    if ln.kind == "hook":
        return "title"
    if ln.kind == "cta":
        return "cta"
    if len(h.get("steps") or []) >= 2:
        return "steps"
    if len(strong_numbers(h.get("numbers") or [])) >= 2 or (strong_numbers(h.get("numbers") or []) and h.get("contrast")):
        return "stat"
    if h.get("contrast"):
        return "compare"
    if h.get("warning"):
        return "warning"
    if h.get("quote"):
        return "quote"
    if len(ln.text) >= 18 and ln.emph:
        return "keypoint"
    return None


if __name__ == "__main__":
    demo = """
别再用剪映一条条抠字幕了。

一个三分钟的口播，剪字幕要四十分钟，做封面再来二十分钟。

我把这套流程全写成代码：配音、字幕、卡点、封面，一条命令出九个平台的成片。

第一，字幕逐词高亮，不用手调。
第二，画面自动配素材，没有素材就用代码生成背景。
第三，封面和三版标题一起生成，你只管点发布。

想要这套工作台，评论区扣「口播」。
"""
    ps = parse(demo)
    print("title:", ps.title, "| lines:", len(ps.lines))
    for x in outline(ps.lines):
        print(f"[{x['kind']:4}] {x['start']:5.1f}-{x['end']:5.1f} {x['card'] or '-':10} {x['text']}  emph={x['emph']}")
