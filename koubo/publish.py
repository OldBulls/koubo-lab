"""口播工坊 —— 发布包（全部离线规则生成，不调用任何外部模型）。

一个发布包 = `publish/` 目录：
    publish.json        机读：每平台 {name, video, cover, title, alt_titles, desc, tags,
                                        upload_url, checklist, notes}
    发布清单.md          人读：每个平台点哪个链接、传哪个文件、标题贴哪句、标签贴哪些
    <platform>.txt      一键复制：标题 / 正文 / 标签 分块

文案原则（v2，按 lead 实测反馈修正）：
* **不造词**：备选标题只用稿件里真实出现过的句子片段（+ 真实数字），并列的两句只在
  原文本来就是逗号相连时才拼；疑问句只在稿件本身有问号时才用。
* **标签不用泛词**：过滤度量词/时间词/泛词（分钟、小时、标题、封面、视频…），
  只留 2~4 字名词短语（工具名/领域词/受众词），不够再补平台垂类池。
* **符号有预算**：每条正文最多 2 个 emoji，每种符号只用一次，同一符号不重复出现。
* **英文平台纯英文**：YouTube 的标题/描述骨架/标签全英文，中文原稿放
  `Original script (中文)` 块里。
* 平台表 / 链接 / 字数与标签上限一律来自 `config.PLATFORMS`，不写死平台名或 URL；
  新增平台会自动进入发布包（语气按平台规格推导，未知平台走通用画像）。

对外：
    build_pack(pid, plan, style_key, video_paths, out_dir) -> dict
    title_variants(title, script, n=5) -> list[str]
    tags_for(script, platform_key, n) -> list[str]
    desc_for(platform_key, plan, title) -> str
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import config, store
from .cover import COVER_ASPECTS, COVER_NAMES, COVER_ORDER, COMMON_WORDS, make_covers

# ================================================================ 平台语气画像
#
# 只描述"怎么写文案"，不含任何 URL / 平台限制（那些都在 config.PLATFORMS）。
# 未收录的平台会由 _infer_tone() 按规格推导，保证新增平台也能生成完整发布包。

@dataclass
class Tone:
    label_title: str = "标题"
    label_desc: str = "正文"
    label_tags: str = "标签"
    style: str = "punchy"        # punchy | community | longform | english
    emoji: bool = True
    hashtag: bool = True         # 正文结尾是否挂话题
    tags_first: bool = False     # 话题是否直接挂在正文末尾
    opener: str = ""
    cta: str = ""
    bullet: str = "· "
    english: bool = False
    notes: str = ""
    tag_pool: tuple[str, ...] = ()


PROFILES: dict[str, Tone] = {
    "douyin": Tone(
        style="punchy", emoji=True, hashtag=True, tags_first=True,
        cta="",
        tag_pool=("干货分享", "涨知识", "避坑指南", "效率工具", "职场干货",
                  "自媒体", "短视频", "AI工具"),
        notes="开头 3 秒必须给到利益点；话题挂在正文末尾更像真人。",
    ),
    "kuaishou": Tone(
        style="punchy", emoji=True, hashtag=True, tags_first=True,
        opener="",
        tag_pool=("实用技巧", "生活小妙招", "干货", "老铁必看", "效率工具", "短视频"),
        notes="口语化、少书面词；一句一行，别堆长句。",
    ),
    "shipinhao": Tone(
        style="punchy", emoji=False, hashtag=True, tags_first=False,
        cta="觉得有用，转给需要的人。",
        tag_pool=("生活经验", "职场成长", "实用技巧", "效率工具", "自媒体", "学习方法"),
        notes="偏熟龄，少用网络黑话；正文可以完整说清一件事。",
    ),
    "xiaohongshu": Tone(
        style="community", emoji=True, hashtag=True, tags_first=True,
        opener="先说结论：",
        cta="先收藏，用的时候翻出来对照。",
        tag_pool=("干货分享", "效率工具", "博主日常", "笔记灵感", "自媒体",
                  "AI工具", "学习方法", "打工人"),
        notes="正文短句 + 分段；封面 3:4 是点击率大头。",
    ),
    "bilibili": Tone(
        style="longform", emoji=False, hashtag=False, tags_first=False,
        cta="如果对你有用，点个赞让更多人看到。",
        tag_pool=("教程", "知识分享", "效率工具", "软件推荐", "生产力",
                  "AI工具", "自媒体", "干货"),
        notes="简介写清「这期讲什么 + 时间线」，标签放分区关键词。",
    ),
    "youtube": Tone(
        style="english", emoji=False, hashtag=True, tags_first=True,
        label_title="Title", label_desc="Description", label_tags="Tags",
        cta="Subscribe for more 60-second explainers.",
        english=True,
        tag_pool=("shorts", "automation", "subtitles", "productivity",
                  "creatortools", "tutorial", "workflow"),
        notes="描述里的 Original script 块留着中文原稿，方便你自己校对。",
    ),
}


def _aspect_ratio(w: int, h: int) -> float:
    return w / h if h else 1.0


def _infer_tone(platform: config.Platform) -> Tone:
    """未知平台：按画幅/标题/标签规格推导语气（新增平台自动适配）。"""
    ratio = _aspect_ratio(platform.width, platform.height)
    if ratio > 1.25:
        base = Tone(style="longform", emoji=False,
                    tag_pool=("知识分享", "教程", "效率工具", "学习方法", "干货"))
    elif platform.tag_count >= 6 or platform.title_limit <= 20:
        base = Tone(style="community", emoji=True,
                    tag_pool=("干货分享", "笔记灵感", "经验分享", "自我提升", "实用技巧"))
    else:
        base = Tone(style="punchy", emoji=True,
                    tag_pool=("干货分享", "涨知识", "实用技巧", "效率工具", "经验分享"))
    base.notes = "按平台规格自动推导的文案语气，可按需微调。"
    return base


def tone_for(platform_key: str) -> Tone:
    p = config.resolve_platform(platform_key)
    return PROFILES.get(p.key) or _infer_tone(p)


# ================================================================ 文本工具

_STOP = set("""
的 了 是 在 我 你 他 她 它 我们 你们 他们 这 那 这个 那个 这些 那些 有 没有 就 都 也 还 又 很 更 最
不 一个 一种 什么 怎么 为什么 如何 可以 因为 所以 但是 如果 然后 而且 真的 其实 就是 已经 一下
现在 时候 东西 事情 自己 大家 别人 有些 很多 非常 比较 一直 一起 这样 那样 这么 那么 不是 还有
吧 呢 啊 吗 着 过 地 得 和 与 及 或 而 但 把 被 让 给 对 向 从 为 以 于 跟 同 上 下 里 中 后 前
""".split())

# 禁止做标签的词：度量词、时间词、泛词（lead 实测：分钟/封面/标题 不能当标签）
_TAG_STOP = set("""
分钟 小时 秒钟 天 年 月 周 秒 元 块 次 倍 步 个 条 份 张 位 点 号 层
标题 封面 视频 内容 东西 方法 方式 流程 步骤 平台 成片 命令 作品 东西 事情 工作 工作台
时间 今天 明天 昨天 现在 时候 第一 第二 第三 最后 之前 之后
一条 一个 一套 一点 一种 一件 三版 想要 需要 觉得 知道 看到 做到 出来 起来
""".split())

_PUNCT = "，。！？；：、,.!?;:…—·|/ \t\"'“”‘’()（）【】[]《》"
_Q_END = "？！?!"


def _trim(text: str, keep_q: bool = False) -> str:
    s = (text or "").strip()
    s = s.strip(_PUNCT)
    if keep_q:
        s = s.rstrip("。，；：、,.;:")
    else:
        s = s.rstrip(_PUNCT)
    return s


def _clauses(text: str) -> list[str]:
    out = re.split(r"[，。！？；：、,.!?;:…\n]+", text or "")
    return [c.strip() for c in out if c.strip()]


def _count(s: str) -> int:
    """按平台口径算字数（中文/字符/emoji 都算 1）。"""
    return len(s or "")


def _fit(text: str, limit: int, *, ellipsis: str = "…") -> str:
    """裁到 limit 字以内：优先在标点处收尾，其次硬切 + 省略号。"""
    s = (text or "").strip()
    if not limit or limit <= 0 or _count(s) <= limit:
        return s
    head = s[:limit]
    for i in range(len(head) - 1, max(0, int(limit * 0.55)), -1):
        if head[i] in "，。！？；：、,.!?;:":
            return head[:i].rstrip()
    if limit <= len(ellipsis):
        return s[:limit]
    return head[:limit - len(ellipsis)].rstrip(_PUNCT) + ellipsis


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return 0x3400 <= o <= 0x9fff or 0x3040 <= o <= 0x30ff or 0xac00 <= o <= 0xd7af


def _is_emoji(ch: str) -> bool:
    """真 emoji 才算：中文标点（，：、）和全角符号必须排除。"""
    o = ord(ch)
    if 0x3000 <= o <= 0x303F or 0xFF00 <= o <= 0xFFEF or _is_cjk(ch):
        return False
    return (0x1F000 <= o <= 0x1FAFF) or (0x2600 <= o <= 0x27BF) \
        or (0x2B00 <= o <= 0x2BFF) or o in (0xFE0F, 0x200D)


def _emoji_count(text: str) -> int:
    return sum(1 for ch in text or "" if _is_emoji(ch))


def _emoji_chars(text: str) -> list[str]:
    return [ch for ch in text or "" if _is_emoji(ch)]


def _has_cjk(text: str) -> bool:
    return any(_is_cjk(c) for c in text or "")


# ================================================================ 关键词 / 标签

def extract_keywords(text: str, limit: int = 8, *, title: str = "") -> list[str]:
    """只从正文里抽词（标题只用来加权）：词表命中 + 正文高频二字词 + 英文词。

    标题里的词只有"正文也出现"才算数，避免从标题里造出"成代/一条里"这种伪词。
    """
    text = text or ""
    title = title or ""
    scores: dict[str, float] = {}

    for w in COMMON_WORDS:
        c = text.count(w)
        if c:
            scores[w] = scores.get(w, 0.0) + c * (1.6 + 0.35 * len(w))
    # 正文高频二字词（词表外的领域词，如"剪映/字幕/口播"）；虚词打头的组合一律不要
    _FN = set("把被让给对向往从为以于跟同和与及或而但就都很最更还也又是在有没这那我你他她它个些")
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        for i in range(len(run) - 1):
            w = run[i:i + 2]
            if w in _STOP or any(ch in "的了着过地得" for ch in w):
                continue
            if w[0] in _FN:
                continue
            prev_ch = run[i - 1] if i > 0 else ""
            if prev_ch.isdigit() and w[0] in "天个条年月份次步":
                continue
            c = text.count(w)
            if c >= 2 and w not in scores:
                scores[w] = scores.get(w, 0.0) + min(c, 5) * 1.0
    for w in re.findall(r"[A-Za-z][A-Za-z0-9\+#]{1,14}", text):
        wl = w.lower()
        if wl in {"the", "and", "for", "you", "with", "this", "that", "are", "was"}:
            continue
        scores[wl] = scores.get(wl, 0.0) + 1.4

    for w in list(scores):
        if len(w) < 2 or w in _STOP:
            scores.pop(w, None)
    for w in list(scores):
        if w in title:
            scores[w] += 5.0
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], -len(kv[0])))
    picked: list[str] = []
    for w, _ in ordered:
        if len(picked) >= limit:
            break
        if any(w in p for p in picked) or any(p in w for p in picked):
            continue
        picked.append(w)
    return picked


def _tag_ok(word: str, tone: Tone) -> bool:
    """能不能当标签：2~4 字名词短语优先，过滤泛词/度量词/虚词。"""
    w = (word or "").strip().lstrip("#")
    if not (2 <= len(w) <= 6):
        return False
    if w in _TAG_STOP or w in _STOP:
        return False
    if tone.english:
        return not _has_cjk(w)
    return not _has_cjk(w) or True


def _tag_pool(platform: config.Platform, tone: Tone) -> list[str]:
    pool = list(tone.tag_pool)
    pool += ["干货", "实用技巧", "自我提升", "效率", "教程", "知识分享"]
    seen, out = set(), []
    for t in pool:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def tags_for(script: str, platform_key: str, n: int, *, title: str = "") -> list[str]:
    """正文关键词（2~4 字名词短语）+ 平台垂类池，凑满 platform.tag_count 个。"""
    platform = config.resolve_platform(platform_key)
    tone = tone_for(platform_key)
    n = max(0, int(n or platform.tag_count))
    kws = extract_keywords(script, limit=max(4, n), title=title)
    # 2~4 字优先，5~6 字兜底
    cand = [k for k in kws if _tag_ok(k, tone)]
    cand.sort(key=lambda w: (0 if 2 <= len(w) <= 4 else 1, -len(w)))

    tags: list[str] = []

    def add(t: str) -> None:
        t = (t or "").strip().lstrip("#")
        if not t or t in tags or len(t) > 12:
            return
        if tone.english and _has_cjk(t):
            return
        tags.append(t)

    kw_quota = max(1, math.ceil(n * 0.6)) if n else 0
    for t in cand:
        if len(tags) >= min(n, kw_quota):
            break
        add(t)
    for t in _tag_pool(platform, tone):
        if len(tags) >= n:
            break
        add(t)
    if len(tags) < n:
        for t in cand:
            if len(tags) >= n:
                break
            add(t)
    return tags[:n]


# ================================================================ 标题（只用真实短语）

@dataclass
class TitleCand:
    text: str
    angle: str       # original | hook | number | question | result | workflow | plain
    weak: bool = False   # 半句（"剪字幕要四十分钟"），只做兜底


ANGLE_CN = {
    "original": "原题",
    "hook": "命令式",
    "number": "数字式",
    "question": "疑问式",
    "result": "结果式",
    "workflow": "过程式",
    "plain": "原句",
    "english": "英文模板",
}

_NUM_UNIT_RE = re.compile(
    r"(\d{1,3}|[一二三四五六七八九十两半]{1,2})\s*"
    r"(分钟|小时|天|个|条|年|月|步|招|件|次|周|秒|平台|版|倍|万|千|元|块)")
_NUM_VERB_RE = re.compile(r"要|出|用|花|省|得|做|跑|占|写|剪|改|生成|多|少|超过|不到|再来|然后")
_NUM_CMP_RE = re.compile(r"要|花|用|省|得|跑|占|超过|不到|再来")
# 泛句兜底候选必须"读得完"：有动词，且不是 CTA/列表开头
_PLAIN_VERB_RE = re.compile(r"是|有|把|让|能|会|用|变成|生成|写成|做成|自动|省|花|得|搞定")
_CTA_HEAD_RE = re.compile(r"^(想要|评论区|点赞|关注|收藏|私信|扣)")


def _script_text(script: str) -> str:
    """把多行稿子拼成一段：只在缺标点时补句号，避免出现"，。"这种双击。"""
    out = ""
    for raw in (script or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if out and out[-1] not in "，。！？；：、,.!?;:":
            out += "。"
        out += line
    return out


def _clause_spans(text: str) -> list[tuple[int, int, str]]:
    spans = []
    for m in re.finditer(r"[^，。！？；：,.!?;:…\n]+", text or ""):
        spans.append((m.start(), m.end(), text[m.start():m.end()]))
    return spans


def _strip_end(text: str) -> str:
    s = (text or "").strip()
    while s and s[-1] in "，。；：、,.;:":
        s = s[:-1]
    return s


def _title_candidates(title: str, script: str, *, limit: int = 60) -> list[TitleCand]:
    """从原题 + 稿件真实句子里挑标题候选（不造词：每个候选都是原文子串）。"""
    title = (title or "").strip()
    text = _script_text(script)
    spans = _clause_spans(text)
    clauses = [(a, b, c.strip()) for a, b, c in spans if c.strip()]
    src_all = f"{title}\n{text}"

    def grounded(s: str) -> bool:
        s2 = s.strip()
        return bool(s2) and (s2 in src_all or s2 in title or s2 in text)

    cands: list[TitleCand] = []
    weak: list[TitleCand] = []       # 半句（"剪字幕要四十分钟"）只做兜底
    seen: set[str] = set()

    def add(s: str, angle: str, *, weak_ok: bool = False) -> None:
        s = _strip_end(s)
        if not (6 <= len(s) <= limit) or s in seen or not grounded(s):
            return
        seen.add(s)
        (weak if weak_ok else cands).append(TitleCand(s, angle, weak_ok))

    # 1) 原题永远第一优先（作者自己的话）
    if title:
        add(title, "original")

    # 2) 命令式钩子：稿件里"别再/不要/千万别/停止"
    for _, _, c in clauses:
        if re.match(r"^(别再|不要|千万别|停止|先把|与其)", c):
            add(c, "hook")

    # 3) 数字式：正文里真实出现的"数字 + 单位"对比句（相邻两句原文是逗号相连才拼）
    for i, (a, b, c) in enumerate(clauses):
        if _NUM_UNIT_RE.search(c):
            nxt = clauses[i + 1] if i + 1 < len(clauses) else None
            if nxt is not None:
                sep = text[b:nxt[0]]
                joined = c + sep + nxt[2] if sep.strip() in ("，", ",", "、") else ""
                if joined and _NUM_UNIT_RE.search(nxt[2]) and len(joined) <= limit:
                    add(joined, "number")
            if len(c) >= 8 and _NUM_CMP_RE.search(c):
                add(c, "number", weak_ok=True)

    # 4) 疑问式：稿件本身有问号才用
    if "？" in title or "?" in title:
        q = re.split(r"[？?]", title)[0]
        if q and len(q) + 1 >= 9:
            add(q + "？", "question")
    for _, _, c in clauses:
        if (c.endswith("？") or c.endswith("?")) and len(c) >= 9:
            add(c, "question")

    # 5) 结果式 / 过程式：真实句子里的"一条命令出…/我把…写成…"（≥9 字才有信息量）
    for _, _, c in clauses:
        if len(c) >= 9 and re.search(r"出|省|搞定|变成|自动|多出|提效|一条命令|三版|九个", c):
            add(c, "result")
        if re.match(r"^(我把|我用|我花|我试|我整理)", c) and len(c) >= 9:
            add(c, "workflow")

    # 6) 其他信息量足够的原句（8 字以上、不是"...一二三"这种列表开头）
    for _, _, c in clauses:
        if re.match(r"^(第一|第二|第三|第四|最后|然后)", c) or _CTA_HEAD_RE.match(c):
            continue
        if len(c) >= 8 and _PLAIN_VERB_RE.search(c):
            add(c, "plain")
    cands.extend(weak)
    return cands


def title_variants(title: str, script: str = "", n: int = 5, *,
                   limit: int = 30, title_i: str = "") -> list[str]:
    """真实短语拼出的备选标题；不够 n 条就如实返回更少（绝不硬造）。"""
    cands = _title_candidates(title_i or title, script, limit=limit)
    out: list[str] = []
    for c in cands:
        t = c.text
        if _count(t) > limit or len(t) < 4:
            continue
        if t not in out:
            out.append(t)
        if len(out) >= n:
            break
    return out


def _angle_of(title_i: str, script: str, text: str) -> str:
    for c in _title_candidates(title_i, script, limit=max(60, len(text))):
        if c.text == text:
            return c.angle
    return "plain"


_ANGLE_KEY = {v: k for k, v in ANGLE_CN.items()}


def _angle_score(angle_cn: str, platform: config.Platform, tone: Tone,
                 length: int) -> float:
    """角度 × 平台规格打分（只看配置里的画幅/标题上限/语气，不认平台名）。"""
    if tone.english:
        return -1.0
    angle = _ANGLE_KEY.get(angle_cn, "plain")
    fit = 1.0 if length <= platform.title_limit * 0.85 else 0.0
    if angle == "original":
        return 0.75
    if angle == "number":
        base = {"punchy": 0.60, "community": 0.20}.get(tone.style, 0.10)
        return base + 0.30 * fit
    if angle == "hook":
        base = {"punchy": 0.65, "community": 0.35}.get(tone.style, 0.10)
        return base + 0.05 * fit
    if angle == "question":
        base = {"longform": 0.70, "community": 0.10}.get(tone.style, 0.05)
        return base + (0.15 if platform.title_limit >= 22 else 0.0)
    if angle == "result":
        return {"community": 0.55, "longform": 0.40, "punchy": 0.25}.get(tone.style, 0.15)
    if angle == "workflow":
        return {"longform": 0.55, "community": 0.35, "punchy": 0.20}.get(tone.style, 0.10)
    return 0.10


def _angle_fits(angle: str, platform: config.Platform, tone: Tone) -> bool:
    """角度 → 平台适配（按平台规格推导，不认平台名）。"""
    if angle == "original":
        return True
    if angle == "number":
        return tone.style in ("punchy", "community") or platform.title_limit <= 30
    if angle == "question":
        return tone.style == "longform" or platform.title_limit >= 22
    if angle in ("hook",):
        return tone.style in ("punchy", "community")
    if angle in ("result", "workflow"):
        return tone.style in ("community", "longform", "punchy")
    return True


# ---------------------------------------------------------------- 英文标题模板

def _numbers_with_units(text: str) -> list[tuple[str, str]]:
    out = []
    for m in _NUM_UNIT_RE.finditer(text or ""):
        out.append((m.group(1), m.group(2)))
    return out


_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
             "六": 6, "七": 7, "八": 8, "九": 9}
_EN_ONES = ["Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven",
            "Eight", "Nine", "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen",
            "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen"]
_EN_TENS = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy",
            "Eighty", "Ninety"]


def _cn_int(raw: str) -> int | None:
    if raw.isdigit():
        return int(raw)
    if raw in _CN_DIGIT:
        return _CN_DIGIT[raw]
    if len(raw) == 2:
        if raw[0] == "十" and raw[1] in _CN_DIGIT:
            return 10 + _CN_DIGIT[raw[1]]
        if raw[1] == "十" and raw[0] in _CN_DIGIT:
            return _CN_DIGIT[raw[0]] * 10
    if len(raw) == 3 and raw[1] == "十" and raw[0] in _CN_DIGIT and raw[2] in _CN_DIGIT:
        return _CN_DIGIT[raw[0]] * 10 + _CN_DIGIT[raw[2]]
    return None


def _en_num(raw: str) -> str:
    n = _cn_int(raw)
    if n is None:
        return raw
    if n < 20:
        return _EN_ONES[n]
    if n < 100:
        t, o = divmod(n, 10)
        return _EN_TENS[t] + (f"-{_EN_ONES[o]}" if o else "")
    return str(n)


def english_titles(title: str, script: str = "", n: int = 5, *,
                   limit: int = 100) -> list[str]:
    """英文平台标题模板：纯英文，数字用稿子里真实出现的数字。"""
    nums = _numbers_with_units(script)
    mins = [x for x in nums if x[1] == "分钟"]
    plats = [x for x in nums if x[1] == "平台"]
    cands: list[str] = []
    if len(mins) >= 2:
        a, b = _en_num(mins[0][0]), _en_num(mins[1][0])
        cands.append(f"{a}-Minute Video, {b} Minutes of Subtitles — I Automated It")
    if plats:
        cands.append(f"One Command, {_en_num(plats[0][0])} Platform-Ready Videos")
    cands += [
        "Stop Editing Subtitles by Hand",
        "I Turned My Whole Editing Workflow Into Code",
        "Automated Subtitles, Cuts and Covers in One Command",
        "The Editing Workflow I Should Have Built Sooner",
    ]
    out: list[str] = []
    for c in cands:
        c = _fit(c, limit)
        if c and c not in out and not _has_cjk(c):
            out.append(c)
        if len(out) >= n:
            break
    return out


# ================================================================ 正文

_EMOJI_HOOK = {"punchy": "🔥", "community": "🔥"}
_EMOJI_CLOSE = {"punchy": "👉", "community": "📌"}


def _plan_lines(plan: Any) -> list[Any]:
    return list(getattr(plan, "lines", []) or [])


def _line_text(line: Any) -> str:
    return _strip_end(getattr(line, "text", "") or "")


def _split_kind(plan: Any) -> tuple[str, list[str], str]:
    hook, body, cta = "", [], ""
    for line in _plan_lines(plan):
        kind = getattr(line, "kind", "body")
        txt = _line_text(line)
        if not txt:
            continue
        if kind == "hook" and not hook:
            hook = txt
        elif kind == "cta":
            cta = cta or txt
        else:
            body.append(txt)
    if not hook and body:
        hook = body.pop(0)
    if not hook and not body and not cta:
        hook = _strip_end(getattr(plan, "title", "") or "")
    return hook, body, cta


def _timeline(plan: Any, *, max_items: int = 6) -> list[str]:
    """B站长视频简介用的时间线（时间戳来自 lines，不是假数据）。"""
    items = []
    for line in _plan_lines(plan):
        kind = getattr(line, "kind", "body")
        if kind in ("hook", "cta"):
            continue
        start = float(getattr(line, "start", 0.0) or 0.0)
        txt = _line_text(line)
        if not txt:
            continue
        mm, ss = int(start // 60), int(round(start % 60))
        label = re.sub(r"^(第[一二三四五六七八九十]+)[，,、]\s*", "", txt)
        if len(label) > 22:
            head = label.split("，")[0]
            label = head if len(head) >= 8 else _fit(label, 22)
        items.append(f"{mm:02d}:{ss:02d} {label}")
        if len(items) >= max_items:
            break
    return items


def desc_for(platform_key: str, plan: Any, title: str = "",
             tags: list[str] | None = None) -> str:
    """按平台语气离线拼装正文（不调用模型）。

    符号预算：全篇 ≤2 个 emoji，每种符号只用一次（lead 实测反馈）。
    """
    platform = config.resolve_platform(platform_key)
    tone = tone_for(platform_key)
    hook, body, cta = _split_kind(plan)
    title = title or getattr(plan, "title", "") or ""
    script = "\n".join(_line_text(l) for l in _plan_lines(plan))
    kws = extract_keywords(script, limit=4, title=title)
    kw1 = _topic_kw(kws)
    tg = list(tags) if tags is not None else tags_for(
        script, platform_key, platform.tag_count, title=title)

    parts: list[str] = []

    if tone.style == "english":
        parts.append(f"I turned my whole short-form video workflow into code: "
                     f"voice-over, subtitles, beat-synced cuts and covers.")
        parts.append("One command gives me platform-ready videos, and the title "
                     "and cover are generated too.")
        parts.append("")
        parts.append("Original script (中文):")
        if hook:
            parts.append(hook)
        for ln in body[:6]:
            parts.append(ln)
        if cta:
            parts.append(cta)
        parts.append("")
        parts.append(tone.cta)
        parts.append("#Shorts")
    elif tone.style == "longform":
        extra = [w for w in kws[1:] if w not in _TAG_STOP][:2]
        parts.append(f"本期讲清楚：{kw1}" + (f"、{'、'.join(extra)}" if extra else "") + "。")
        if hook:
            parts.append("")
            parts.append(hook)
        tl = _timeline(plan)
        if tl:
            parts.append("")
            parts.append("时间线：")
            if not tl[0].startswith("00:00"):
                parts.append("00:00 开场")
            parts.extend(tl)
        if cta:
            parts.append("")
            parts.append(cta)
        parts.append("")
        parts.append(tone.cta)
    elif tone.style == "community":
        if tone.opener:
            parts.append(tone.opener)
        if hook:
            parts.append(f"{_EMOJI_HOOK['community'] + ' ' if tone.emoji else ''}{hook}")
        if body:
            parts.append("")
            for ln in body[:5]:
                parts.append(f"{tone.bullet}{ln}")
        if cta:
            parts.append("")
            parts.append(cta)
        if tone.cta:
            parts.append("")
            mark = _EMOJI_CLOSE["community"] + " " if tone.emoji else ""
            parts.append(f"{mark}{tone.cta}")
    else:  # punchy
        if tone.opener:
            parts.append(tone.opener)
            parts.append("")
        if hook:
            parts.append(f"{_EMOJI_HOOK['punchy'] + ' ' if tone.emoji else ''}{hook}")
        if body:
            parts.append("")
            for ln in body[:4]:
                parts.append(f"{tone.bullet}{ln}")
        if cta:
            parts.append("")
            mark = _EMOJI_CLOSE["punchy"] + " " if tone.emoji else ""
            parts.append(f"{mark}{cta}")
        elif tone.cta:
            parts.append("")
            parts.append(tone.cta)

    text = "\n".join(parts).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    if tone.tags_first and tone.hashtag and tg:
        text = text + "\n\n" + " ".join("#" + t for t in tg)
    text = _dedupe_emoji(text)
    return _fit_desc(text, platform.desc_limit)


def _dedupe_emoji(text: str) -> str:
    """同一 emoji 只保留第一次；超过 2 个就删掉后面的（符号预算）。"""
    seen: set[str] = set()
    out: list[str] = []
    count = 0
    for ch in text:
        if _is_emoji(ch):
            if ch in seen or count >= 2:
                continue
            seen.add(ch)
            count += 1
        out.append(ch)
    return "".join(out)


def _topic_kw(kws: list[str], fallback: str = "这件事") -> str:
    for w in kws:
        if w not in _TAG_STOP and not w.isdigit():
            return w
    return kws[0] if kws else fallback


def _fit_desc(text: str, limit: int) -> str:
    """正文裁剪：优先保留整行/整段。"""
    if not limit or len(text) <= limit:
        return text
    cut = text[:limit]
    nl = cut.rfind("\n")
    if nl > limit * 0.6:
        return cut[:nl].rstrip() + "\n…"
    return cut[:limit - 1].rstrip() + "…"


# ================================================================ 封面 / 视频 / 清单

def _aspect_key(platform: config.Platform) -> str:
    hint = (platform.aspect_hint or "").replace("：", ":").replace("/", ":").strip()
    m = re.match(r"^(\d+)\s*:\s*(\d+)$", hint)
    ratio = None
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        if w and h:
            ratio = w / h
    if ratio is None:
        ratio = _aspect_ratio(platform.width, platform.height)
    best, best_err = COVER_ORDER[0], 1e9
    for key, (w, h) in COVER_ASPECTS.items():
        err = abs(math.log(max(1e-6, w / h) / max(1e-6, ratio)))
        if err < best_err:
            best, best_err = key, err
    return best


def _find_covers(project_root: Path, out_dir: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for d in (project_root / "out", out_dir, project_root):
        if not d.is_dir():
            continue
        for key in COVER_ORDER:
            p = d / COVER_NAMES[key]
            if p.is_file() and key not in found:
                found[key] = p
    return found


def _rel(path: Path | None, root: Path) -> str:
    if path is None:
        return ""
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except Exception:
        return str(path)


def _fmt_size(n: int) -> str:
    if not n:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024.0
    return f"{n} B"


def _checklist(platform: config.Platform, *, title: str, desc: str, tags: list[str],
               cover: Path | None, video: Path | None, cover_key: str) -> list[str]:
    items = [
        f"标题 ≤ {platform.title_limit} 字（当前 {_count(title)} 字）",
        f"正文 ≤ {platform.desc_limit} 字（当前 {_count(desc)} 字）",
        f"标签 {platform.tag_count} 个（当前 {len(tags)} 个）",
        f"画幅 {platform.width}x{platform.height}"
        f"{'（' + platform.aspect_hint + '）' if platform.aspect_hint else ''}，"
        + (f"封面用 {cover.name}（{cover_key}）" if cover
           else f"⚠️ 缺 {COVER_NAMES[cover_key]} 封面"),
    ]
    if platform.max_seconds:
        items.append(f"时长 ≤ {platform.max_seconds}s，超了容易被限流/拒收")
    if platform.safe_bottom:
        items.append(f"字幕/文字离底边 ≥ {platform.safe_bottom}px，别被平台 UI 遮住")
    if video is None or not video.is_file():
        items.append("⚠️ 该平台视频还没生成，上传前先跑渲染")
    items.append("上传后先预览一遍：标题没被截断、封面没被裁掉字")
    items.append("本工具只填不发布：确认无误，发布按钮自己点")
    return items


def _notes(platform: config.Platform, tone: Tone, warnings: list[str]) -> str:
    bits = [b for b in (platform.notes, tone.notes) if b]
    if warnings:
        bits.append("；".join(warnings))
    return "　｜　".join(b for b in bits if b).strip()


# ================================================================ 主流程

def build_pack(*, pid: str, plan: Any, style_key: str,
               video_paths: dict[str, str] | None = None,
               out_dir: str | None = None,
               project_root: str | None = None) -> dict:
    """生成 publish.json + 发布清单.md + 每平台 <key>.txt，返回 publish.json 的内容。"""
    root = Path(project_root) if project_root else config.project_dir(pid)
    out = Path(out_dir) if out_dir else root / "publish"
    out.mkdir(parents=True, exist_ok=True)

    video_paths = {k: str(v) for k, v in (video_paths or {}).items() if v}
    known = list(config.PLATFORMS)
    keys = [k for k in known if k in video_paths] if video_paths else known
    extra = [k for k in video_paths if k not in config.PLATFORMS]

    title0 = (getattr(plan, "title", "") or "").strip() or "未命名项目"
    script = "\n".join(str(getattr(l, "text", "") or "") for l in _plan_lines(plan))
    covers = _find_covers(root, out)

    cands = _title_candidates(title0, script, limit=90)
    cands_en = english_titles(title0, script, n=8)

    platforms: dict[str, Any] = {}
    for key in keys:
        platform = config.PLATFORMS[key]
        tone = tone_for(key)
        warnings: list[str] = []

        pool = ([(t, "english", False) for t in cands_en] if tone.english
                else [(c.text, c.angle, c.weak) for c in cands])
        chosen, chosen_angle = "", ""
        for text, angle, _weak in pool:
            if _count(text) <= platform.title_limit:
                chosen, chosen_angle = text, angle
                break
        if not chosen:
            chosen = _fit(pool[0][0] if pool else title0, platform.title_limit)
            chosen_angle = pool[0][1] if pool else "original"

        # 备选按"这个平台更适合哪个角度"排序（同一个话题，不同平台给不同首选）
        alts = [(text, angle, weak) for text, angle, weak in pool
                if text != chosen and _count(text) <= platform.title_limit]
        alts.sort(key=lambda ta: -(_angle_score(ANGLE_CN.get(ta[1], "原句"),
                                                platform, tone, _count(ta[0]))
                                   - (0.20 if ta[2] else 0.0)))
        alt_titles: list[str] = []
        alt_info: list[dict[str, Any]] = []
        for text, angle, _weak in alts:
            if len(alt_titles) >= 4 or text in alt_titles:
                continue
            alt_titles.append(text)
            alt_info.append({"title": text, "angle": ANGLE_CN.get(angle, "原句")})
        chosen_cn = ANGLE_CN.get(chosen_angle, "原句")

        tags = tags_for(script, key, platform.tag_count, title=title0)
        desc = desc_for(key, plan, chosen, tags=tags)

        cover_key = _aspect_key(platform)
        cover = covers.get(cover_key)
        if cover is None:
            warnings.append(f"没找到 {COVER_NAMES[cover_key]} 封面，先跑封面生成")

        vp = video_paths.get(key)
        video: Path | None = None
        if vp:
            video = Path(vp)
            if not video.is_absolute():
                video = root / vp
            if not video.is_file():
                warnings.append(f"视频文件不存在：{vp}")
        else:
            warnings.append("该平台暂无视频产物")

        platforms[key] = {
            "name": platform.name,
            "video": _rel(video, root) if video else "",
            "cover": _rel(cover, root) if cover else "",
            "title": chosen,
            "title_angle": chosen_cn,
            "alt_titles": alt_titles,
            "alt_title_angles": alt_info,
            "desc": desc,
            "tags": tags,
            "upload_url": platform.upload_url,
            "checklist": _checklist(platform, title=chosen, desc=desc, tags=tags,
                                    cover=cover, video=video, cover_key=cover_key),
            "notes": _notes(platform, tone, warnings),
            "limits": {
                "title": platform.title_limit,
                "desc": platform.desc_limit,
                "tags": platform.tag_count,
                "seconds": platform.max_seconds,
            },
            "stats": {
                "title_len": _count(chosen),
                "desc_len": _count(desc),
                "tag_count": len(tags),
                "emoji": _emoji_count(desc),
                "cover_aspect": cover_key,
                "video_bytes": video.stat().st_size if video and video.is_file() else 0,
            },
            "warnings": warnings,
        }

    data = {
        "project": {
            "id": pid,
            "title": title0,
            "style": style_key,
            "style_name": config.resolve_style(style_key).name,
            "duration": round(float(getattr(plan, "duration", 0.0) or 0.0), 2),
            "aspect": f"{getattr(plan, 'width', 1080)}x{getattr(plan, 'height', 1920)}",
            "cover_dir": "out",
            "platforms": keys,
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "generator": "koubo.publish（离线规则生成，未调用外部模型）",
            "title_candidates": [
                {"title": c.text, "angle": ANGLE_CN.get(c.angle, "原句")}
                for c in cands[:8]
            ],
        },
        "platforms": platforms,
    }
    if extra:
        data["project"]["ignored_platforms"] = extra

    store.atomic_write_json(out / "publish.json", data)
    _write_checklist_md(out / "发布清单.md", data, keys)
    for key, item in platforms.items():
        _write_platform_txt(out / f"{key}.txt", key, item, config.PLATFORMS[key],
                            tone_for(key))
    return data


def _tags_line(tags: list[str], tone: Tone) -> str:
    """正文/话题串（话题型平台带 #）。"""
    if not tags:
        return ""
    if tone.hashtag:
        return " ".join("#" + t for t in tags)
    return ", ".join(tags)


def _tags_field(tags: list[str], tone: Tone) -> str:
    """平台"标签"输入框里的样子：B站/YouTube 是纯标签，其他是话题。"""
    if not tags:
        return ""
    if tone.hashtag and not tone.english and tone.style != "longform":
        return " ".join("#" + t for t in tags)
    return ", ".join(tags)


def _write_platform_txt(path: Path, key: str, item: dict, platform: config.Platform,
                        tone: Tone) -> None:
    tl = platform.title_limit
    dl = platform.desc_limit
    lines = [
        f"# {platform.name}（{key}）· 一键复制区",
        f"# 上传页：{platform.upload_url}",
        f"========== {tone.label_title}（≤{tl} 字，当前 {_count(item['title'])} 字）==========",
        item["title"],
    ]
    if item.get("alt_titles"):
        lines.append(f"---------- 备选标题（≤{tl} 字，标注角度）----------")
        for i, (t, info) in enumerate(zip(item["alt_titles"],
                                          item.get("alt_title_angles", []))):
            angle = info.get("angle", "")
            lines.append(f"{i + 1}. {t}" + (f"（{angle}）" if angle else ""))
    lines += [
        f"========== {tone.label_desc}（≤{dl} 字，当前 {_count(item['desc'])} 字）==========",
        item["desc"],
        f"========== {tone.label_tags}（{platform.tag_count} 个）==========",
    ]
    if tone.tags_first and tone.hashtag:
        lines.append("（注：正文末尾已带同样的话题，贴过一次就够）")
    lines += [
        _tags_field(item["tags"], tone),
        "========== 上传自查 ==========",
    ]
    lines += [f"- [ ] {c}" for c in item["checklist"]]
    if item.get("notes"):
        lines += ["", f"备注：{item['notes']}"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_checklist_md(path: Path, data: dict, keys: list[str]) -> None:
    proj = data["project"]
    plats = data["platforms"]

    cands_all = proj.get("title_candidates") or []
    best_angle: dict[str, str] = {}
    best_pick: dict[str, str] = {}
    for key in keys:
        p = config.PLATFORMS[key]
        tone = tone_for(key)
        if tone.english:
            best_angle[key] = "__english__"
            continue
        best_val, best_cn, best_text = -1.0, "", ""
        for c in cands_all:
            if len(c["title"]) > p.title_limit:
                continue
            v = _angle_score(c["angle"], p, tone, len(c["title"]))
            if v > best_val + 1e-9:
                best_val, best_cn, best_text = v, c["angle"], c["title"]
        best_angle[key] = best_cn
        best_pick[key] = best_text

    def best_for(angle_cn: str) -> list[str]:
        return [config.PLATFORMS[k].name for k in keys
                if best_angle.get(k) == angle_cn]

    md: list[str] = [
        f"# 发布清单 · {proj['title']}",
        "",
        f"- 项目：`{proj['id']}`",
        f"- 风格：{proj['style_name']}（{proj['style']}）",
        f"- 时长：{proj['duration']}s　画幅：{proj['aspect']}",
        f"- 生成：{proj['generated_at']}　{proj['generator']}",
        "",
        "> **填好，不点发布。** 每个平台按下面 4 步：打开链接 → 传视频 → 传封面 → 贴文案。",
        "",
        "## 总览",
        "",
        "| 平台 | 画幅 | 视频 | 封面 | 标题 | 标签 | 上传入口 |",
        "|---|---|---|---|---|---|---|",
    ]
    for key in keys:
        it = plats[key]
        p = config.PLATFORMS[key]
        cover = Path(it["cover"]).name if it["cover"] else "—"
        video = Path(it["video"]).name if it["video"] else "—"
        md.append(
            f"| {p.name} | {p.width}x{p.height}"
            f"{(' ' + p.aspect_hint) if p.aspect_hint else ''} | `{video}` | `{cover}` "
            f"| {it['stats']['title_len']}/{p.title_limit} 字 "
            f"| {it['stats']['tag_count']}/{p.tag_count} "
            f"| [上传页]({p.upload_url}) |"
        )

    if proj.get("title_candidates"):
        md += ["", "## 备选标题（只用稿件里的真实句子，按角度标推荐平台）", "",
               "| 备选标题 | 角度 | 更合适 |", "|---|---|---|"]
        for c in proj["title_candidates"]:
            names = best_for(c["angle"])
            md.append(f"| {c['title']} | {c['angle']} | "
                      f"{'、'.join(names) if names else '—'} |")
        md.append("")
        md.append("> 角度说明：数字式=开头就是真实数字对比，抓 3 秒；疑问式=视频号/B站这类"
                  "能承载长标题的平台；命令式/结果式更适合抖音、快手这种一屏定生死的竖屏。"
                  "「更合适」由平台画幅/标题上限/语气自动推导，不是拍脑袋。")
        if "__english__" in best_angle.values():
            md.append("> YouTube 用英文模板标题，不参与中文备选（见该平台段落）。")

    md += ["", "## 逐平台操作单", ""]
    for key in keys:
        it = plats[key]
        p = config.PLATFORMS[key]
        tone = tone_for(key)
        md += [
            f"### {p.name} · {p.width}x{p.height}"
            f"{'（' + p.aspect_hint + '）' if p.aspect_hint else ''}",
            "",
            f"1. **点这个链接**：{p.upload_url}",
            f"2. **传视频**：`{it['video'] or '（缺）'}`"
            + (f"（{_fmt_size(it['stats']['video_bytes'])}）" if it["stats"]["video_bytes"] else ""),
            f"3. **传封面**：`{it['cover'] or '（缺）'}`（版式 {it['stats']['cover_aspect']}）",
            f"4. **标题**（≤{p.title_limit} 字 · {it['title_angle']}）：`{it['title']}`",
        ]
        pick = best_pick.get(key)
        if pick and pick != it["title"]:
            md.append(f"   - 本平台更吃「{best_angle[key]}」：`{pick}`")
        if it["alt_titles"]:
            md.append("   - 备选（角度）：")
            for t, info in zip(it["alt_titles"], it.get("alt_title_angles", [])):
                md.append(f"     - `{t}`（{info.get('angle', '')}）")
        md.append(f"5. **标签**（{p.tag_count} 个）：{_tags_field(it['tags'], tone) or '（无）'}")
        md.append(f"6. **正文**：复制 `publish/{key}.txt` 的「{tone.label_desc}」块")
        if p.notes:
            md.append(f"7. **平台备注**：{p.notes}")
        md += ["", "自查：", ""]
        md += [f"- [ ] {c}" for c in it["checklist"]]
        if it.get("warnings"):
            md += [""] + [f"> ⚠️ {w}" for w in it["warnings"]]
        md += [""]

    md += [
        "---",
        "",
        "产物：`publish/publish.json`（机读）、`publish/发布清单.md`（本文件）、"
        "`publish/<platform>.txt`（一键复制）。",
        "",
    ]
    path.write_text("\n".join(md), encoding="utf-8")


# ================================================================ 自检

def _fake_plan() -> Any:
    from .models import Line, Plan, Word

    def line(text: str, start: float, end: float, kind: str, emph: list[str]) -> Line:
        words = []
        step = (end - start) / max(1, len(text))
        for i, ch in enumerate(text):
            words.append(Word(text=ch, start=start + i * step, end=start + (i + 1) * step))
        return Line(text=text, start=start, end=end, words=words, kind=kind, emph=emph)

    return Plan(
        title="我用 30 天把通勤时间变成了第二份收入",
        lines=[
            line("每天加班两小时，你的时间其实被人偷走了。", 0.0, 4.6, "hook", ["偷走"]),
            line("我把通勤、排队、睡前这些碎片时间攒起来，一个月多出 40 个小时。",
                 4.8, 12.4, "body", ["碎片时间", "40 个小时"]),
            line("从今天开始，先记一周的时间账，你就知道时间去哪了。",
                 12.6, 18.0, "cta", ["时间账"]),
        ],
        duration=18.0,
        style="knowledge",
        platform="douyin",
        width=1080,
        height=1920,
    )


def _fake_portrait(path: Path) -> Path:
    """造一张"人物照"替身，验证 image 参数（cover 裁切 + 暗角 + 渐变蒙版）。"""
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter
    W, H = 1200, 1600
    img = Image.new("RGB", (W, H), (58, 44, 62))
    d = ImageDraw.Draw(img)
    for i in range(60):
        r = int(900 - i * 14)
        d.ellipse([W // 2 - r, -r // 2, W // 2 + r, r + H // 4],
                  fill=(70 + i, 52 + i, 66 + i))
    img = img.filter(ImageFilter.GaussianBlur(30))
    d = ImageDraw.Draw(img)
    d.ellipse([W * 0.06, H * 0.62, W * 0.94, H * 1.5], fill=(34, 30, 40))
    d.rectangle([W * 0.42, H * 0.50, W * 0.58, H * 0.72], fill=(120, 94, 78))
    d.ellipse([W * 0.34, H * 0.18, W * 0.66, H * 0.60], fill=(132, 102, 84))
    d.ellipse([W * 0.32, H * 0.14, W * 0.68, H * 0.40], fill=(30, 26, 32))
    img = ImageEnhance.Contrast(img).enhance(1.06)
    img.save(path)
    return path


def _cover_subtitle(script: str, title: str) -> str:
    """封面副标题：优先用稿件里一句真实的完整短句。"""
    best = ""
    for c in _clauses(script):
        c = _strip_end(c)
        if c == title or not (10 <= len(c) <= 26):
            continue
        if re.match(r"^(第一|第二|第三|最后|想要|评论)", c):
            continue
        if len(c) > len(best):
            best = c
    return best or "口播工坊 · 一条文案到九个平台"


def _load_project_plan(pid: str) -> tuple[Any, str, Path]:
    from .models import Plan

    root = config.project_dir(pid)
    pp = root / "plan.json"
    if not pp.is_file():
        raise FileNotFoundError(f"{pp} 不存在，先跑完 script 阶段")
    plan = Plan.load(str(pp))
    script = (root / "script.txt").read_text(encoding="utf-8") if (root / "script.txt").is_file() else ""
    return plan, script, root


def _selftest(project: str | None = None) -> int:
    base = config.WORKSPACE / "_selftest"
    cover_dir = base / "cover"
    demo = base / "publish_demo"
    publish_dir = demo / "publish"
    out_dir = demo / "out"
    for d in (cover_dir, demo):
        shutil.rmtree(d, ignore_errors=True)
    for d in (cover_dir, publish_dir, out_dir):
        d.mkdir(parents=True, exist_ok=True)

    ok = True
    failures: list[str] = []

    def check(cond: bool, msg: str) -> None:
        nonlocal ok
        print(("  ✅ " if cond else "  ❌ ") + msg)
        if not cond:
            ok = False
            failures.append(msg)

    print("=" * 78)
    print("口播工坊 · 封面 + 发布包 自检" + (f"（真实项目：{project}）" if project else ""))
    print("=" * 78)

    if project:
        plan, script_txt, real_root = _load_project_plan(project)
        title = plan.title
        subtitle = _cover_subtitle(script_txt, title)
        style_key = plan.style or "knowledge"
        cover_image = None
        brand = "口播工坊"
    else:
        plan = _fake_plan()
        title = plan.title
        subtitle = "3 个动作，碎片时间也能攒出作品"
        style_key = "knowledge"
        cover_image = None
        brand = "口播工坊"
    script = script_txt if project else "\n".join(str(getattr(l, "text", "") or "")
                                                  for l in plan.lines)
    if not script.strip():
        script = "\n".join(_line_text(l) for l in plan.lines)

    print("\n[1/6] 输入")
    print(f"  title : {title}")
    print(f"  来源  : {'projects/' + project + '/plan.json' if project else '内置假 Plan（hook/body/cta）'}")
    for ln in plan.lines[:8]:
        print(f"  {ln.kind:<5}: {ln.text}  [{ln.start:.1f}-{ln.end:.1f}s]")
    if len(plan.lines) > 8:
        print(f"  ... 共 {len(plan.lines)} 句")

    print("\n[2/6] 生成三版封面 →", cover_dir)
    covers = make_covers(title=title, subtitle=subtitle, style_key=style_key,
                         out_dir=str(cover_dir), image=cover_image, brand=brand)
    for p in covers:
        print("  ", p)

    print("\n[3/6] 封面自检：尺寸 / 非纯色 / 文字不进边缘 32px")
    from .cover import inspect_cover, render_bare, render_raw, text_bbox
    raw_main = render_raw(title=title, subtitle=subtitle, style_key=style_key,
                          out_dir=str(cover_dir / "_chk"), brand=brand)
    raw_bare = render_bare(title=title, subtitle=subtitle, style_key=style_key,
                           out_dir=str(cover_dir / "_chk"), brand=brand)
    for key, path in zip(COVER_ORDER, covers):
        want_w, want_h = COVER_ASPECTS[key]
        info = inspect_cover(path)
        check(info["size"] == [want_w, want_h],
              f"{key} 尺寸 {info['size'][0]}x{info['size'][1]} == {want_w}x{want_h}")
        check(info["nonflat"],
              f"{key} 不是纯色（var={info['variance']}, colors={info['colors']}, "
              f"std={info['stddev']}）")
        main = cover_dir / "_chk" / f"text_{key}.png"
        bare = cover_dir / "_chk" / f"bare_{key}.png"
        bbox = text_bbox(main, bare) if main.exists() and bare.exists() else None
        if not bbox:
            check(False, f"{key} 文字像素差检测失败（找不到文字框）")
            continue
        l, t, r, b = bbox
        safe = 32
        check(l >= safe and t >= safe and r <= want_w - safe and b <= want_h - safe,
              f"{key} 文字框 {bbox} 在画幅内且留白 ≥{safe}px"
              f"（边距 L{l} T{t} R{want_w - r} B{want_h - b}）")
    person = _fake_portrait(cover_dir / "_test_portrait.png")
    img_covers = make_covers(title=title, subtitle="真实经历 · 方法可复制",
                             style_key="story", out_dir=str(cover_dir / "_with_image"),
                             image=str(person), brand=brand)
    check(len(img_covers) == 3 and all(Path(p).is_file() for p in img_covers),
          "带人物图的封面也能出三版（cover 裁切 + 暗角 + 渐变蒙版）")

    # ---- 文案：标题必须"只用真实句子"，不造词 ----
    print("\n[4/6] 文案规则自检（标题只用真实短语 / 标签无泛词 / 符号有预算）")
    cands = _title_candidates(title, script, limit=90)
    banned = ("瞎忙", "一条里", "白忙", "只做对了一件事", "这么做", "到底怎么选", "真相，第")
    check(len(cands) >= 3, f"标题候选 {len(cands)} 条（≥3）：" +
          " / ".join(f"[{ANGLE_CN[c.angle]}] {c.text}" for c in cands))
    check(all(not any(b in c.text for b in banned) for c in cands),
          "标题候选里没有模板造词（瞎忙/一条里/白忙/只做对了一件事…）")
    src_all = f"{title}\n{_script_text(script)}"
    check(all(c.text in src_all for c in cands),
          "每条标题候选都是原题/原稿的连续子串（可逐字核对）")
    check(all(6 <= len(c.text) <= 90 for c in cands), "标题候选长度合理（6~90 字）")

    print("\n[5/6] 造视频占位 + 生成发布包 →", publish_dir)
    keys = list(config.PLATFORMS)[:5] if not project else list(config.PLATFORMS)
    video_paths: dict[str, str] = {}
    for key in keys:
        vp = out_dir / f"final_{key}.mp4"
        vp.write_bytes(b"\x00" * 4096)
        video_paths[key] = _rel(vp, demo)
    for key in COVER_ORDER:
        src = cover_dir / COVER_NAMES[key]
        if src.is_file():
            shutil.copy2(src, out_dir / COVER_NAMES[key])
    data = build_pack(pid="_selftest/publish_demo", plan=plan, style_key=style_key,
                      video_paths=video_paths, out_dir=str(publish_dir),
                      project_root=str(demo))
    print("  平台：", ", ".join(f"{k}({config.PLATFORMS[k].name})" for k in keys))

    print("\n[6/6] 发布包逐平台自检")
    check((publish_dir / "publish.json").is_file(), "publish.json 已生成")
    check((publish_dir / "发布清单.md").is_file(), "发布清单.md 已生成")
    for key, it in data["platforms"].items():
        p = config.PLATFORMS[key]
        check(_count(it["title"]) <= p.title_limit,
              f"{key} 标题 {_count(it['title'])}/{p.title_limit} 字（{it['title_angle']}）：{it['title']}")
        check(_count(it["desc"]) <= p.desc_limit,
              f"{key} 正文 {_count(it['desc'])}/{p.desc_limit} 字")
        check(len(it["tags"]) == p.tag_count,
              f"{key} 标签 {len(it['tags'])}/{p.tag_count} 个：{' '.join(it['tags'])}")
        check(not any(t in _TAG_STOP or len(t) < 2 for t in it["tags"]),
              f"{key} 标签无度量词/泛词（分钟/标题/封面/方法…）")
        check(it["stats"]["emoji"] <= 2,
              f"{key} 正文 emoji {it['stats']['emoji']} 个（≤2）")
        check(len(_emoji_chars(it["desc"])) == len(set(_emoji_chars(it["desc"]))),
              f"{key} emoji 不重复：{_emoji_chars(it['desc'])}")
        check(it["upload_url"] == p.upload_url, f"{key} 上传链接来自 config.PLATFORMS")
        check(bool(it["cover"]) and Path(demo / it["cover"]).is_file(),
              f"{key} 封面按画幅挑中 {Path(it['cover']).name}")
        check((publish_dir / f"{key}.txt").is_file(), f"{key}.txt 一键复制文件存在")
        if it.get("warnings"):
            print(f"  ℹ️ {key} 提示：{'；'.join(it['warnings'])}")
        if key == "youtube":
            check(not _has_cjk(it["title"]), f"youtube 标题纯英文：{it['title']}")
            check(all(not _has_cjk(t) for t in it["tags"]), f"youtube 标签纯英文：{it['tags']}")
            head = it["desc"].split("Original script")[0]
            check(not _has_cjk(head), "youtube 描述骨架纯英文（中文只在 Original script 块）")

    print("\n  全平台文案巡检（标题 / 标签 / 正文前 3 行）：")
    for key in keys:
        it = data["platforms"][key]
        p = config.PLATFORMS[key]
        variants = title_variants(title, script, n=5, limit=p.title_limit)
        print(f"\n  ── {p.name}（{p.width}x{p.height} · 标题≤{p.title_limit} 字）")
        print(f"     标题：{it['title']}")
        print(f"     备选：{it['alt_titles'] or '（无）'}")
        print(f"     标签：{' '.join(it['tags'])}")
        for ln in it["desc"].splitlines()[:3]:
            print(f"     正文｜{ln}")
        check(bool(variants) and all(_count(v) <= p.title_limit for v in variants),
              f"{key} 备选标题 {len(variants)} 条且都在 {p.title_limit} 字内")

    print("\n  contact sheet")
    from .cover import contact_sheet
    sheet = contact_sheet(covers, cover_dir / "_contact.png", height=720)
    check(Path(sheet).is_file(), f"三版封面拼图：{sheet}")

    print("\n" + "=" * 78)
    print("产物")
    print("=" * 78)
    print("封面：")
    for pth in covers:
        print("  ", Path(pth).resolve())
    print(" 人物图版：", Path(img_covers[0]).parent.resolve())
    print(" 联系表：", Path(sheet).resolve())
    print("发布包：")
    for pth in sorted(publish_dir.iterdir()):
        print("  ", pth.resolve())
    print("\n" + "=" * 78)
    print(("✅ 全部通过" if ok else f"❌ {len(failures)} 项未通过"))
    for f in failures:
        print("  -", f)
    print("=" * 78)
    return 0 if ok else 1


def _main(argv: list[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="koubo.publish", description="发布包 / 封面自检")
    ap.add_argument("--selftest", action="store_true", help="跑端到端自检")
    ap.add_argument("--project", default=None,
                    help="用真实项目的 plan.json/script.txt 跑自检（只读取，不写项目目录）")
    if not argv or "--selftest" not in argv:
        ap.print_help()
        return 2
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest(args.project)
    return 2


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))
