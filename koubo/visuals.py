"""画面编排 v2：章节结构 + 镜头节奏 + 卡片/文字层双层编排。

v1 的问题是"一句一条字幕贴在渐变上"，31 秒里只有 3 张卡，中间大段是空的。
v2 按专业口播号的剪法重排：

  章节（chapter）  每 3-5 句一章，换背景色板、章节卡、进度点、角标
  镜头（shot）     一章内 2.5-4.2 秒一镜，底纹/漂移/色相逐镜变化，章节边界用更硬的转场
  卡片（card）     语义触发：数字→stat/metric，枚举→steps/flow/timeline，对比→compare，
                  反常识→myth/warning，引用→quote，列表→bullets/tagcloud，钩子→title，结尾→cta
  文字层（text）   关键词气泡 chip、巨数字 bignum、章节进度 dots、角标 corner、小标签 label
                  作用：让人在"没有卡片"的句子里也有落点，画面不空。

一条硬规则：**任意 3 秒画面里至少要有一个信息层**（卡片或文字层），
但同一时刻最多一个"大件"（卡片或 bignum），其余用小件（chip/label）垫。
"""
from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import script as script_mod
from .config import Style
from .models import Cue, Line, Overlay, Shot

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
VID_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}

CARD_MIN_READ = 1.5
CARD_READ_PER_CHAR = 0.10
MAX_CARDS_PER_10S = 2.6          # 卡片密度上限：10 秒最多 2.6 张（≈ 每 4 秒一张）
CHAPTER_LINES = (3, 5)           # 每章 3-5 句


# ---------------------------------------------------------------- 素材

_DIM_CACHE: dict[str, tuple[int, int]] = {}


def _media_size(path: Path, kind: str) -> tuple[int, int]:
    """取素材宽高（带缓存），失败返回 (0,0)。"""
    key = str(path)
    if key in _DIM_CACHE:
        return _DIM_CACHE[key]
    size = (0, 0)
    try:
        if kind == "image":
            from PIL import Image as _I
            with _I.open(path) as im:
                size = im.size
        else:
            import subprocess
            out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                  "-show_entries", "stream=width,height",
                                  "-of", "csv=p=0", str(path)],
                                 capture_output=True, text=True, timeout=8).stdout.strip()
            if "," in out:
                w, h = out.split(",")[:2]
                size = (int(float(w)), int(float(h)))
    except Exception:  # noqa: BLE001
        size = (0, 0)
    _DIM_CACHE[key] = size
    return size


def scan_materials(dirs: list[str | Path]) -> list[dict]:
    out: list[dict] = []
    for d in dirs:
        p = Path(d)
        if not p.exists():
            continue
        for f in sorted(p.rglob("*")):
            if any(part in ("bg", "cards", "fonts", "sfx", "bgm", "text") for part in f.parts):
                continue          # 内部素材目录不算 B-roll
            if f.suffix.lower() in IMG_EXT:
                w, h = _media_size(f, "image")
                out.append({"path": str(f), "kind": "image", "width": w, "height": h,
                            "tags": _tags(f"{f.parent.name} {f.stem}")})
            elif f.suffix.lower() in VID_EXT:
                w, h = _media_size(f, "video")
                out.append({"path": str(f), "kind": "video", "width": w, "height": h,
                            "tags": _tags(f"{f.parent.name} {f.stem}")})
    return out


def _theme(path: str) -> str:
    """同一主题的横竖版算同一个素材（避免 data-bars 1080 + data-bars 1920 连着出现）。"""
    stem = Path(path).stem
    for sep in ("_", "-"):
        if sep in stem:
            head = stem.split(sep)[0]
            if head and not head.isdigit():
                return head
    return stem


def _kind_of(path: str) -> str:
    return "video" if Path(path).suffix.lower() in VID_EXT else "image"


def _tags(name: str) -> set[str]:
    name = re.sub(r"[_\-—\d]+", " ", name.lower())
    words = set(re.findall(r"[a-z]{3,}", name))
    for seg in re.findall(r"[\u4e00-\u9fa5]+", name):
        for i in range(len(seg) - 1):
            words.add(seg[i:i + 2])
        if len(seg) <= 4:
            words.add(seg)
    return words


def match_material(line: Line, materials: list[dict], used: set[str]) -> dict | None:
    text = line.text
    want = {text[i:i + 2] for i in range(len(text) - 1)} | set(line.emph)
    best, best_score = None, 0
    for m in materials:
        if m["path"] in used:
            continue
        score = len(m["tags"] & want)
        if score > best_score:
            best, best_score = m, score
    return best if best_score >= 1 else None


# ---------------------------------------------------------------- 章节

@dataclass
class Chapter:
    index: int
    start: float
    end: float
    lines: list[Line]
    title: str
    kicker: str = ""
    theme: int = 0

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


ORD_RE = re.compile(r"^第[一二三四五六七八九十\d]{1,3}[，,、.．:：\s]")


def split_chapters(lines: list[Line], *, target: int = 4) -> list[Chapter]:
    """按句数切章（3-5 句），边界优先落在话题句上，且绝不切断 第一/第二/第三 枚举。"""
    n = len(lines)
    if n <= 3:
        groups = [lines]
    else:
        groups: list[list[Line]] = []
        cur: list[Line] = []
        for i, ln in enumerate(lines):
            cur.append(ln)
            nxt = lines[i + 1] if i + 1 < n else None
            in_series = bool(ORD_RE.match(ln.text)) or bool(nxt and ORD_RE.match(nxt.text))
            if len(cur) < 3:
                continue
            if in_series and len(cur) < 6:
                continue
            if len(cur) >= target:
                groups.append(cur)
                cur = []
        if cur:
            if groups and len(cur) < 2:
                groups[-1].extend(cur)
            else:
                groups.append(cur)
    merged: list[list[Line]] = []
    for g in groups:
        if merged and len(g) < 2:
            merged[-1].extend(g)
        else:
            merged.append(g)
    chapters: list[Chapter] = []
    for i, g in enumerate(merged):
        chapters.append(Chapter(i, g[0].start, g[-1].end, g, _chapter_title(g),
                                kicker=f"0{i+1}" if i else "", theme=i + 1))
    return chapters


def _chapter_title(lines: list[Line]) -> str:
    """章标题：本章里最像"知识点"的短句（含名词/数字优先），挑不出来就返回空。"""
    best, best_score = "", 0
    for ln in lines[:3]:
        text = ln.text.strip("。！？，, ")
        for part in re.split(r"[，,、：:]", text):
            part = part.strip()
            if not 3 <= len(part) <= 8:      # 只取"短语长度"的候选，避免截断
                continue
            part = re.sub(r"^第[一二三四五六七八九十\d]{1,3}[，,、]?\s*", "", part)
            part = re.sub(r"^(那么|所以|但是|其实|另外|接下来|总之|最后|因为|如果)", "", part)
            if not part or len(part) < 3:
                continue
            score = sum(2 for w in CONTENT_WORDS if w in part)
            score += 2 if script_mod.strong_numbers(
                script_mod.NUM_RE.findall(part)) else 0
            score += 1 if ln.emph else 0
            score += 1 if 4 <= len(part) <= 6 else 0
            score -= 1 if part.endswith(("不", "也", "就", "还", "的")) else 0
            if score > best_score:
                best, best_score = part, score
    if best_score < 2:
        return ""                      # 没有像样的话题就当这章不需要标题
    return best[:9]


# ---------------------------------------------------------------- 镜头

def _word_cuts(line: Line, n: int) -> list[float]:
    if n <= 1 or not line.words:
        return [line.start, line.end]
    times = [w.start for w in line.words if line.start < w.start < line.end]
    cuts = [line.start]
    for k in range(1, n):
        target = line.start + (line.end - line.start) * k / n
        cuts.append(min(times, key=lambda t: abs(t - target)) if times else target)
    cuts.append(line.end)
    cuts = sorted(set(round(c, 3) for c in cuts))
    out = [cuts[0]]
    for c in cuts[1:-1]:
        if c - out[-1] >= 1.4 and line.end - c >= 1.4:
            out.append(c)
    out.append(cuts[-1])
    return out


def _bg_params(rng: random.Random, style: Style, variant: int) -> dict:
    kinds = {"mesh": ["mesh", "mesh", "grid"], "gradient": ["gradient", "mesh"],
             "grid": ["grid", "grid", "dots"], "paper": ["paper"], "noise": ["noise", "arcs"]}
    pool = kinds.get(style.bg_kind, [style.bg_kind])
    return {"variant": variant % 6, "bg_kind": rng.choice(pool),
            "drift": rng.choice(["up", "down", "left", "right", "none"])}


# ---------------------------------------------------------------- 镜头语法分配
# 这些 key 由 render.py 解释（不认识就静默退回旧渲染）：
#   move=push_in/pull_out/parallax  layout=split  light=sweep
#   letterbox=in/in_out  hold=True  whip_in/whip_out=True
SWEEP_BUDGET = 3            # 单点扫光全片最多 3 次（用在章节头，多了就廉价）
_WHIP_STYLES = ("whip", "slide")      # 只有这些转场风格才允许甩镜


def _shot_grammar(*, chapter_head: bool, has_src: bool, moving: bool, dur: float,
                  emph: bool, mat_i: int, plain_i: int) -> dict:
    """按"这个镜头要讲什么"发语法：

    * 章节头：黑边入场 + 单点扫光（预算内）+ 呼吸
    * 有素材的句子：分屏（对比/特写）与 2.5D 视差交替
    * 普通句：推近与拉远交替（不是每个镜头都推），每 5 个给一次视差
    * 时长 ≥2.6s 的镜头留 0.4s 呼吸
    * 真人 A-roll（moving）只加轻微语法，不裁脸、不推拉
    """
    p: dict = {}
    if has_src:
        if mat_i % 2 == 0:
            p["layout"] = "split"        # 左图右底：素材放得清楚，右边留给字幕/卡片
        else:
            p["move"] = "parallax"       # 同一张素材做 2.5D，比铺满更有纵深
    elif chapter_head:
        # 章节头：黑边"进出"括住章节标题 + 单点扫光；不再叠推拉（一个镜头只讲一个动作）
        p["letterbox"] = "in_out"
        p["light"] = "sweep"               # 调用方按 SWEEP_BUDGET 决定要不要真扫
    elif moving:
        pass                             # 口播 A-roll：镜头不动，动的是人
    else:
        # 交替推/拉：观众不会一直"被推近"，节奏有呼吸
        p["move"] = ("push_in", "pull_out", "push_in", "pull_out", "parallax")[plain_i % 5]
    if dur >= 2.6 or chapter_head or emph:
        p["hold"] = True                 # 落定后停 0.4s（历史反馈单向：要停留）
    return p


def _fit_for(mat: dict, canvas_aspect: float) -> str:
    """素材画幅和输出画幅差太多就模糊铺底，不要硬裁。

    代码生成的抽象素材（assets/stock/generated）例外：它们本来就是铺满用的，
    裁掉一部分不影响信息，反而比"模糊铺底"更干净。
    """
    if "stock/generated" in str(mat.get("path") or ""):
        return "cover"
    w, h = mat.get("width") or 0, mat.get("height") or 0
    if not w or not h:
        return "auto"
    return "pad" if abs(w / h - canvas_aspect) > 0.18 else "cover"


def build_shots(lines: list[Line], style: Style, platform, options: dict,
                materials: list[dict] | None = None,
                chapters: list[Chapter] | None = None) -> list[Shot]:
    rng = random.Random(hashlib.md5(str(options.get("seed", 7)).encode()).hexdigest()[:8])
    materials = materials or []
    # 氛围素材池：优先用素材库给的（带真实 tag），没有就按文件名兜底
    generic_pool = list(options.get("_generic_pool") or [])
    if not generic_pool:
        GENERIC = {"抽象", "氛围", "背景", "色块", "质感", "abstract", "backdrop", "texture"}
        generic_pool = [m for m in materials if (m.get("tags") or set()) & GENERIC]
    canvas_aspect = (getattr(platform, "width", 1080) or 1080) / (getattr(platform, "height", 1920) or 1920)
    used: set[str] = set()
    talking = options.get("talking_video")
    chapters = chapters or split_chapters(lines)
    ch_of = {}
    for c in chapters:
        for ln in c.lines:
            ch_of[id(ln)] = c

    shots: list[Shot] = []
    if talking:
        shots.append(Shot("talking", 0.0, lines[-1].end + 0.5, src=talking,
                          params={"zoom": 1.02, "focus": options.get("focus", "center")}))
        for ln in lines:
            if ln.kind != "body" or rng.random() > 0.26:
                continue
            mat = match_material(ln, materials, used)
            dur = min(2.6, max(1.8, ln.duration * 0.7))
            kind = mat["kind"] if mat else "bg"
            src = mat["path"] if mat else None
            if src:
                used.add(src)
            shots.append(Shot(kind, round(ln.start + 0.15, 3), round(ln.start + 0.15 + dur, 3),
                              src=src, params={**_bg_params(rng, style, 2), "cutaway": True}))
        return _cover_full(shots, lines[-1].end + 0.5, style, rng)

    max_mat_shots = max(1, int(len(lines) * 0.45))
    # 语义命中（_picks）先占名额，氛围素材只能用剩下的，别把命中的挤掉
    reserved = len(options.get("_picks") or {})
    generic_budget = max(0, max_mat_shots - reserved)
    generic_used = 0
    mat_count = 0
    last_themes: list[str] = []
    theme_uses: dict[str, int] = {}
    first_of_chapter: set[int] = set()
    mat_i = 0          # 第几个素材镜（分屏 / 视差 交替）
    plain_i = 0        # 第几个纯底片镜（推 / 拉 交替）
    swept = 0          # 已用掉的扫光次数
    for c in chapters:
        if c.lines:
            first_of_chapter.add(id(c.lines[0]))
    seen_chapter: set[int] = set()

    for ln in lines:
        ch = ch_of.get(id(ln))
        # 节奏：钩子快、正文稳、结尾收
        if ln.kind == "hook":
            lo, hi = 2.2, 3.0
        elif ln.kind == "cta":
            lo, hi = 2.6, 3.4
        else:
            lo, hi = style.shot_seconds[0] * 0.95, style.shot_seconds[1] * 0.9
        pace = float(options.get("shot_pace") or 1.0)
        target = rng.uniform(lo, hi) * (1.0 / max(0.6, min(1.6, pace)))
        n = max(1, int(ln.duration / (target + 0.9)))
        cuts = _word_cuts(ln, n)
        picks = options.get("_picks") or {}
        # 素材镜占比硬上限：45%（超了就退回代码生成背景，画面才不会变成"素材拼盘"）
        over_budget = mat_count >= max_mat_shots
        # 素材优先级：素材库语义命中（_picks）> 文件名匹配 > 氛围素材兜底
        mat = None
        if picks:
            pick = picks.get(lines.index(ln))
            if pick and pick.get("path") and not over_budget and theme_uses.get(_theme(pick["path"]), 0) < 2:
                mat = {"path": pick["path"], "kind": pick.get("kind") or _kind_of(pick["path"]),
                       "width": pick.get("width"), "height": pick.get("height"), "tags": set()}
        if mat is None and materials:
            cand = match_material(ln, materials, used)
            if cand and _theme(cand["path"]) not in last_themes:
                mat = cand
        if (mat is None and generic_pool and ln.kind == "body"
                and mat_count < max_mat_shots and generic_used < generic_budget):
            for cand in generic_pool:
                if cand["path"] in used or _theme(cand["path"]) in last_themes:
                    continue
                mat = cand
                break
        for k in range(len(cuts) - 1):
            s, e = cuts[k], cuts[k + 1]
            if e - s < 0.9:
                continue
            kind, src, mat_params = "bg", None, {}
            if mat and k == 0:
                kind, src = mat["kind"], mat["path"]
                if not picks.get(lines.index(ln)):
                    generic_used += 1
                used.add(src)
                mat_count += 1
                last_themes.append(_theme(src))
                del last_themes[:-2]
                theme_uses[_theme(src)] = theme_uses.get(_theme(src), 0) + 1
                mat_params = {
                    "fit": _fit_for(mat, canvas_aspect),
                    "punch": False,
                    "drift": "none",
                }
                if kind == "video":
                    mat_params["src_start"] = round(rng.uniform(0.2, 3.5), 2)
            params = _bg_params(rng, style, ch.theme if ch else 0)
            params["line"] = lines.index(ln)
            if id(ln) in first_of_chapter and ch and ch.index not in seen_chapter:
                params["chapter_start"] = True
                seen_chapter.add(ch.index)
            if src:
                params.update(mat_params)
            elif ln.emph:
                params["drift"] = "none"   # 强调句的"推"交给 push_in，不再用 punch
            grammar = _shot_grammar(
                chapter_head=bool(params.get("chapter_start")),
                has_src=bool(src), moving=False, dur=e - s, emph=bool(ln.emph),
                mat_i=mat_i, plain_i=plain_i)
            if grammar.get("light") == "sweep":
                if swept >= SWEEP_BUDGET:      # 预算用完就不扫，静默退化成黑边入场
                    grammar.pop("light")
                else:
                    swept += 1
                    # 有黑边时等黑边进来再扫，别两个动作叠在同一帧
                    params["light_at"] = 0.34 if grammar.get("letterbox") else 0.16
            if src:
                mat_i += 1
            else:
                plain_i += 1
            params.update(grammar)
            shots.append(Shot(kind, round(s, 3), round(e, 3), src=src, params=params))
    shots = _film_grammar(shots, style)
    return _cover_full(shots, lines[-1].end + 0.5, style, rng)


def _film_grammar(shots: list[Shot], style: Style) -> list[Shot]:
    """整片级编排：开场给"黑边入场 + 推近"，章节边界在允许的风格里给甩镜进出。"""
    shots = list(shots)
    if shots:
        first = shots[0]
        if first.kind != "talking":
            p = dict(first.params)
            p["letterbox"] = "in_out"
            p["hold"] = True
            p.pop("light", None)             # 开场靠黑边+推近就够了，扫光留给章节头
            if p.get("layout") != "split" and "whip_out" not in p:
                p.setdefault("move", "push_in")
            shots[0] = Shot(first.kind, first.start, first.end, first.src, p)
    if style.transition in _WHIP_STYLES:
        for k in range(1, len(shots)):
            s = shots[k]
            if s.kind == "talking" or not s.params.get("chapter_start"):
                continue
            prev = shots[k - 1]
            if prev.kind == "talking":
                continue
            p, pp = dict(s.params), dict(prev.params)
            p["whip_in"] = True
            pp["whip_out"] = True
            shots[k] = Shot(s.kind, s.start, s.end, s.src, p)
            shots[k - 1] = Shot(prev.kind, prev.start, prev.end, prev.src, pp)
    return shots


def _cover_full(shots: list[Shot], total: float, style: Style, rng: random.Random) -> list[Shot]:
    shots = sorted(shots, key=lambda s: s.start)
    fixed: list[Shot] = []
    t = 0.0
    for s in shots:
        if s.start - t > 0.02:
            gap = s.start - t
            if fixed and gap <= 1.6:
                fixed[-1] = Shot(fixed[-1].kind, fixed[-1].start, s.start,
                                 fixed[-1].src, dict(fixed[-1].params))
            elif gap > 0.02:
                fixed.append(Shot("bg", round(t, 3), round(s.start, 3),
                                  params={**_bg_params(rng, style, 2), "fill": True}))
        if s.start < t:
            s = Shot(s.kind, t, s.end, s.src, dict(s.params))
        if s.end - s.start < 1.2 and fixed and s.kind == "bg":
            fixed[-1] = Shot(fixed[-1].kind, fixed[-1].start, s.end,
                             fixed[-1].src, dict(fixed[-1].params))
            t = s.end
            continue
        if s.end <= s.start:
            continue
        fixed.append(s)
        t = s.end
    if t < total - 0.05:
        if fixed and total - t <= 2.0:
            last = fixed[-1]
            fixed[-1] = Shot(last.kind, last.start, round(total, 3), last.src, dict(last.params))
        else:
            fixed.append(Shot("bg", round(t, 3), round(total, 3),
                              params={**_bg_params(rng, style, 3), "fill": True}))
    return fixed


# ---------------------------------------------------------------- 卡片

def _trim(text: str, n: int) -> str:
    text = text.strip()
    return text if len(text) <= n else text[: n - 1] + "…"


CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
            "六": 6, "七": 7, "八": 8, "九": 9}


def cn_to_int(s: str) -> int | None:
    """把 三 / 十二 / 四十 / 一百二 这类中文数字转成 int（够用就行）。"""
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total, section, num = 0, 0, 0
    for ch in s:
        if ch in CN_DIGIT:
            num = CN_DIGIT[ch]
        elif ch == "十":
            section += (num or 1) * 10
            num = 0
        elif ch == "百":
            section += (num or 1) * 100
            num = 0
        elif ch == "千":
            section += (num or 1) * 1000
            num = 0
        else:
            return None
    return total + section + num


_UNIT_RE = re.compile(r"^(\d+(?:\.\d+)?|[零一二两三四五六七八九十百千]+)(分钟|小时|个月|块钱|个点|秒钟|%|％|倍|万|亿|元|块|天|秒|个|次|条|单|年|月|人|版|步|页|集|期|分)")


COUNTER_UNITS = {"个", "条", "次", "版", "人", "步", "页", "集", "期", "单"}


def _stat_pairs(text: str, nums: list[str]) -> list[dict]:
    """大数字卡只要"数字"，单位+语境词挪到 label —— "四十分钟"整串塞进卡里会折行。"""
    pairs: list[dict] = []
    for i, n in enumerate(nums[:3]):
        m = _UNIT_RE.match(n)
        raw, unit = (m.group(1), m.group(2)) if m else (n, "")
        val = cn_to_int(raw)
        value = str(val) if val is not None else raw
        # 语境词：同一句里离数字最近的内容名词（口播/剪辑/封面…）
        ctx_word = ""
        for w in CONTENT_WORDS:
            if w in text and w != n:
                ctx_word = w
                break
        unit_txt = "" if unit in COUNTER_UNITS else unit
        label = " · ".join([x for x in (unit_txt, ctx_word) if x]) or (
            "耗时" if i == 0 else ("成本" if i == 1 else "数量"))
        pairs.append({"value": value, "label": label[:14]})
    return pairs


def _hero_label(text: str, num: str) -> str:
    """大数字卡的说明文字：去掉数字、"我/我们"、"只花了/连续用了"这类连接短语。"""
    rest = text.replace(num, "").strip("，,。！？ 、")
    rest = re.sub(r"^(我们|我|你|你们|他|它)", "", rest)
    verbs = r"(?:连续|真的|居然|几乎|只|才|就|一共|总共|仅|已|曾经|也|都)?(?:用了|用|花了|花|只要|要|做了|做|跑了|跑|需要|要花|坚持了|坚持|测了|测)"
    for _ in range(3):
        new_rest = re.sub("^" + verbs, "", rest).strip("，,。！？ 、")
        if new_rest == rest:
            break
        rest = new_rest
    if re.search(r"(了|用|花|跑|测|要|需要)$", rest):
        head = re.sub(r"(只|才|就|一共|总共|都|已经)?(花了|用了|要|需要|跑了|做了|测了)$", "", rest).strip("，,。")
        if len(head) >= 2:
            return _trim(head, 16)
    if len(rest) < 2:
        return "实测数据"
    return _trim(rest, 16)


def _split_unit(num: str) -> tuple[str, str]:
    """把「三分钟」「127 条」拆成 (值, 单位)。"""
    m = _UNIT_RE.match(num)
    if not m:
        return num, ""
    raw, unit = m.group(1), m.group(2)
    val = cn_to_int(raw)
    return (str(val) if val is not None else raw), ("" if unit in COUNTER_UNITS else unit)


def _is_number_hero(text: str, nums: list[str]) -> bool:
    """一句话里只有一个数字、且句子短 → 值得用大数字卡一锤定音。"""
    if len(nums) != 1 or len(text) > 16:
        return False
    n = nums[0]
    # 数字要占句子分量：「三分钟」「四十分钟」「127 条」
    return bool(re.search(r"(分钟|小时|秒|天|倍|元|块|万|个|条|次|%|％|天)", n))


_PRICE_NUM = r"[零一二三四五六七八九十百千万两\d]+(?:\.\d+)?"


def _price_pair(text: str, nums: list[str]) -> dict | None:
    """「原价 299，今天 149」这类前后价格 → stat-pair（数字未必被 hints 抽出来，自己认）。"""
    before_n = after_n = ""
    m = re.search(r"(?:原价|平时|日常|以前|之前|原来)[^\d零一二三四五六七八九十百千万]{0,3}(" + _PRICE_NUM + r")", text)
    if m:
        before_n = m.group(1)
    m2 = re.search(r"(?:今天|现在|现价|只要|降到|改成|变成)[^\d零一二三四五六七八九十百千万]{0,3}(" + _PRICE_NUM + r")", text)
    if m2:
        after_n = m2.group(1)
    if not (before_n and after_n):
        # 只有明确"钱/价格"语境才允许退化成"前两个数字对比"，否则交给 stat
        if len(nums) < 2 or not re.search(r"(价格|价钱|价|块|元|卖|买|收费|花销|成本)", text):
            return None
        before_n, after_n = nums[0], nums[1]
    if not (before_n and after_n):
        return None
    def _side(num: str, label: str) -> dict:
        v, u = _split_unit(num)
        if not u and not v.isdigit():
            iv = cn_to_int(v)
            if iv is not None:
                v = str(iv)
        return {"value": v, "unit": u, "label": label}
    b_label = "原价" if re.search(r"(原价|平时|日常)", text) else "以前"
    a_label = "现价" if re.search(r"(现价|今天|只要)", text) else "现在"
    out = {"before": _side(before_n, b_label), "after": _side(after_n, a_label)}
    if re.search(r"(省一半|省了|便宜|一半)", text):
        out["delta"] = "省一半"
    return out


def _split_contrast(text: str) -> tuple[str, str]:
    m = re.search(r"(.{2,20}?)(?:而是|其实|不如|反而)(.{2,20})", text)
    if not m:
        return "", ""
    return m.group(1).strip("，, "), m.group(2).strip("，,。 ")


def _listy(text: str) -> list[str]:
    """顿号/逗号并列 ≥3 项时抽出来，做 bullets / tagcloud。"""
    parts = [p.strip(" ，,。") for p in re.split(r"[、，,]", text) if p.strip(" ，,。")]
    parts = [p for p in parts if 1 < len(p) <= 10]
    return parts if len(parts) >= 3 else []


def pick_card(ln: Line, *, series: list[str] | None = None,
              material: dict | None = None) -> tuple[str, dict] | None:
    """给一句话挑卡片：先产出候选、再打分、再选，最后把比较记录写进 hints。

    原来这里是一串 if/elif 直接返回模板 —— 能出卡但没法审。现在拆成两层：

      * ``koubo.gate.candidates()``  按"看得见的对象和动作"（角色/句长/枚举/数字
        类型/对比/警告/引语/疑问/强调/素材…）产出最多 5 个候选，每个候选的分数
        都是逐条规则累加的，理由写进 ``why``；
      * 这里取最高分那个，把 **前 3 名（含被拒的）连同理由** 写进
        ``ln.hints["card_plan"]``，供 ``python -m koubo.gate`` 重算/拦截。

    对外行为保持不变：返回 ``(tpl, data)``；没有任何候选时返回 ``None``（只出文字层）。
    有一条新增的收敛：候选不足 3 个时也不出卡 —— 没得比就不硬凑（FredTalk 的
    library_gate 拦的就是"跳过比较直接给答案"）。

    优先级仍是 LLM 语义判断（hints["llm_card"]）> 规则，但 LLM 那一票现在也进候选表，
    理由写的是这句的实际特征，一样可审。
    """
    from . import gate as gate_mod

    return gate_mod.pick(ln, series=series, material=material)


def build_overlays(lines: list[Line], shots: list[Shot], style: Style, *,
                   title: str = "", options: dict | None = None,
                   canvas_w: int = 1080, canvas_h: int = 1920,
                   chapters: list[Chapter] | None = None) -> list[Overlay]:
    options = options or {}
    chapters = chapters or split_chapters(lines)
    k = (0.82 * min(canvas_w, canvas_h * 1.2)) / 880.0
    overlays: list[Overlay] = []
    taken: list[tuple[float, float]] = []

    def free(s: float, e: float) -> bool:
        return all(e <= a + 0.05 or s >= b - 0.05 for a, b in taken)

    def add(tpl: str, s: float, e: float, data: dict, *, anim: str = "rise",
            anchor: str = "center", width: int = 880, min_read: float = CARD_MIN_READ) -> bool:
        s, e = round(max(0.0, s), 2), round(e, 2)
        # 与已排好的卡做"裁剪式避让"：撞到前面就从它尾巴之后开始，撞到后面就截短
        for a, b in sorted(taken):
            if b <= s + 0.02 or a >= e - 0.02:
                continue
            if a <= s:
                s = round(b + 0.06, 2)
            else:
                e = round(a - 0.06, 2)
        if e - s < min_read:
            return False
        overlays.append(Overlay(template=tpl, start=s, end=e, data=data,
                                animation=anim, anchor=anchor, width=int(width * k)))
        taken.append((s, e))
        return True

    # 密度预算：全长最多 duration/3.8 张卡
    budget = max(3, int((lines[-1].end if lines else 10) / 3.2))
    used = 0

    # 1) 开头：标题卡（比 v1 稍长，给观众读标题的时间）
    hook = next((l for l in lines if l.kind == "hook"), lines[0] if lines else None)
    if hook and options.get("title_card", True):
        txt = (options.get("headline") or title or hook.text).strip()
        sub = options.get("subtitle", "") or ""
        if len(txt) > 15 and not sub:
            parts = [p for p in re.split(r"[？?！!，,。]", txt) if p.strip()]
            if len(parts) >= 2 and 4 <= len(parts[0]) <= 13:
                txt, sub = parts[0] + ("？" if "？" in (title or "") else ""), "、".join(parts[1:])[:16]
        max_title = 20 if canvas_w > canvas_h else 13
        add("title", hook.start + 0.15, hook.end + 0.75,
            {"kicker": options.get("kicker", "口播 · 干货"), "title": _trim(txt, max_title),
             "sub": _trim(sub, 18), "accent_word": (hook.emph[0] if hook.emph else "")},
            anim="pop", anchor="center", width=900)
        used += 1

    # 2) 章节卡：从第 2 章起，每章开头给一张
    for ch in chapters[1:]:
        if used >= budget or not ch.title:
            break
        first = ch.lines[0]
        if add("chapter", first.start - 0.1, first.start + 2.2,
               {"no": f"0{ch.index}", "title": ch.title},
               anim="wipe" if False else "pop", anchor="center", width=860):
            used += 1

    # 3) 枚举 → 流程/步骤卡（跨句一张，信息量最大的一种卡）
    for a, b, items in script_mod.enumerate_series(lines):
        if used >= budget:
            break
        # 枚举卡要覆盖整串（有逐条点亮，长一点不会闷），但也别超过 11 秒
        s, e = lines[a].start - 0.15, min(lines[b].end + 0.9, lines[a].start + 11.0)
        tpl = "flow" if len(items) >= 3 else "steps"
        data_items = [_trim(re.sub(r"^第[一二三四五六七八九十\d]+[，,、]\s*", "", it), 22)
                      for it in items[:4]]
        if add(tpl, s, max(e, s + 2.0),
               {"kicker": "三步走" if len(data_items) == 3 else f"{len(data_items)} 步",
                "items": data_items, "_motion": "steps",
                "_schedule": [round(lines[i].start, 2) for i in range(a, min(b + 1, a + len(data_items)))]},
               anim="rise", anchor="center", width=920):
            used += 1

    # 4) 逐句卡片（CTA 先占位，保证结尾一定有卡）
    last_end = 0.0
    ordered = [l for l in lines if l.kind == "cta"] + [l for l in lines if l.kind != "cta"]
    for ln in ordered:
        if used >= budget:
            break
        if ln.kind in ("hook",):
            continue
        picked = pick_card(ln)
        strong = bool(picked and picked[0] in ("stat", "metric", "compare", "quote", "warning", "cta"))
        if ln.kind != "cta" and ln.start < last_end + (0.35 if strong else 1.2):
            continue
        if not picked:
            continue
        tpl, data = picked
        dur = max(CARD_MIN_READ, ln.duration * 0.9 + CARD_READ_PER_CHAR * len(ln.text))
        end = min(ln.start + dur, max(ln.end + 0.9, ln.start + CARD_MIN_READ), ln.start + 5.2)
        anim = {"stat": "pop", "metric": "pop", "compare": "slide-left",
                "quote": "fade", "warning": "pop", "title": "pop",
                "cta": "rise"}.get(tpl, "rise")
        width = {"compare": 940, "flow": 960, "tagcloud": 900, "terminal": 940}.get(tpl, 880)
        if tpl in ("stat", "metric"):
            data = {**data, "_motion": "count"}
        elif tpl in ("steps", "flow", "bullets", "timeline", "proscons"):
            data = {**data, "_motion": "steps"}
        if add(tpl, ln.start + 0.12, end, data, anim=anim, anchor="center", width=width):
            if ln.kind != "cta":
                last_end = end
            used += 1

    overlays.sort(key=lambda o: o.start)
    return overlays


# ---------------------------------------------------------------- 文字层

def build_text_layers(lines: list[Line], style: Style, *, options: dict | None = None,
                      canvas_w: int = 1080, canvas_h: int = 1920,
                      chapters: list[Chapter] | None = None,
                      cards: list[Overlay] | None = None) -> list[Overlay]:
    """细碎信息层：角标、章节进度点、关键词气泡、巨数字、小标签。

    规则：
      corner  整片常在（每章一段，文字换成章标题）
      dots    每章一段，显示"第几章 / 共几章"
      bignum  数字句铺一个大数字当气氛（比卡片更轻）
      chip    没有卡片的句子里，把关键词贴出来（每 2-3 句一个）
      label   偶尔来一枚"实测 / 避坑 / 三步走"小标签
    """
    options = options or {}
    chapters = chapters or split_chapters(lines)
    cards = cards or []
    k = (0.82 * min(canvas_w, canvas_h * 1.2)) / 880.0
    out: list[Overlay] = []
    channel = options.get("channel") or options.get("brand") or "口播工坊"
    end_total = lines[-1].end + 0.4 if lines else 10.0

    # 1) 角标 + 章节进度点
    for ch in chapters:
        s = max(0.0, ch.lines[0].start - 0.2)
        e = min(end_total, ch.lines[-1].end + 0.5)
        if e - s < 1.0:
            continue
        out.append(Overlay("txt:corner", s, e,
                           {"text": channel, "sub": ch.title if len(chapters) > 1 else "",
                            "side": "left"}, animation="fade", anchor="top-left",
                           width=int(560 * k)))
        if len(chapters) > 1:
            out.append(Overlay("txt:dots", s, e, {"total": len(chapters), "current": ch.index},
                               animation="fade", anchor="top-right", width=int(240 * k)))

    BIG_CARDS = {"steps", "flow", "compare", "terminal", "tagcloud", "timeline", "proscons"}

    def any_card(s: float, e: float) -> bool:
        return any(not (e <= c.start + 0.1 or s >= c.end - 0.1) for c in cards)

    def card_overlaps(s: float, e: float, *, big_only: bool = False) -> bool:
        for c in cards:
            if e <= c.start + 0.1 or s >= c.end - 0.1:
                continue
            if big_only and c.template not in BIG_CARDS:
                continue
            return True
        return False

    # 2) 巨数字（数字句的气氛层，压在画面一侧）
    for ln in lines:
        nums = script_mod.strong_numbers((ln.hints or {}).get("numbers") or [])
        if not nums or any_card(ln.start, ln.end):
            continue
        out.append(Overlay("txt:bignum", ln.start, min(ln.end + 0.4, ln.start + 2.6),
                           {"text": nums[0], "align": "right", "opacity": 0.16},
                           animation="fade", anchor="right", width=int(880 * k)))

    # 3) 关键词气泡：给"没有卡片"的句子
    last = -9.0
    for i, ln in enumerate(lines):
        if ln.kind in ("hook", "cta"):
            continue
        if any_card(ln.start, ln.end) or ln.start - last < 2.6:
            continue
        cand = [e for e in ln.emph if _clean_word(e)]
        word, confident = (cand[0], True) if cand else _pick_word_ex(ln.text)
        if not confident or not _clean_word(word):
            continue
        out.append(Overlay("txt:chip", ln.start + 0.25, min(ln.end + 0.3, ln.start + 2.4),
                           {"text": _trim(word, 8), "style": "solid",
                            "rotate": (-4 if i % 2 else 3)},
                           animation="pop", anchor="upper", width=int(560 * k)))
        last = ln.start
        if i % 3 == 2 and not card_overlaps(ln.start, ln.end):
            out.append(Overlay("txt:label", ln.start + 0.4, min(ln.end, ln.start + 2.2),
                               {"text": _label_for(ln), "tone": "accent"},
                               animation="fade", anchor="lower-left", width=int(300 * k)))

    out.sort(key=lambda o: o.start)
    return out


CONTENT_WORDS = [
    "字幕", "配音", "封面", "标题", "文案", "素材", "剪辑", "发布", "工作台", "流程",
    "代码", "镜头", "卡片", "模板", "账号", "流量", "价格", "成本", "效率", "门槛",
    "手机", "枕头", "睡眠", "颈椎", "记忆棉", "库存", "链接", "评论区", "关注",
]
ORDINAL_RE = re.compile(r"^第[一二三四五六七八九十\d]{1,3}")


def _clean_word(w: str) -> bool:
    """过滤：数字碎片、序数、虚词、单字。"""
    if not w or len(w) < 2:
        return False
    if script_mod.NUM_RE.fullmatch(w) or ORDINAL_RE.match(w):
        return False
    return w not in ("然后", "就是", "这个", "那个", "一个", "我们", "你们", "他们",
                     "什么", "怎么", "如果", "但是", "所以", "其实", "还有", "可以")


def _pick_word_ex(text: str) -> tuple[str, bool]:
    """挑关键词，并告诉调用方"有没有把握"（没把握就别贴气泡，宁缺勿滥）。"""
    for w in CONTENT_WORDS:
        if w in text:
            return w, True
    for w in sorted(script_mod.EMPH_LEXICON, key=len, reverse=True):
        if w in text and _clean_word(w):
            return w, True
    return "", False


def _pick_word(text: str) -> str:
    """挑一个真·关键词：优先内容名词表，其次强调词典，最后取 2-4 字实词。"""
    w, ok = _pick_word_ex(text)
    if ok:
        return w
    for m in re.finditer(r"(?<![\u4e00-\u9fa5])[\u4e00-\u9fa5]{2,3}", text):
        w = m.group(0)
        if _clean_word(w):
            return w
    return ""


def _label_for(ln: Line) -> str:
    h = ln.hints or {}
    if h.get("warning"):
        return "避坑"
    if h.get("numbers"):
        return "实测"
    if h.get("steps"):
        return "做法"
    if h.get("contrast"):
        return "对比"
    return "要点"


# ---------------------------------------------------------------- 音效

def build_cues(shots: list[Shot], overlays: list[Overlay], lines: list[Line],
               style: Style, duration: float,
               chapters: list[Chapter] | None = None) -> list[Cue]:
    if not style.sfx:
        return []
    cues: list[Cue] = []
    g = style.sfx_gain_db
    cues.append(Cue("sfx", "basstone", 0.0, gain_db=g + 2))

    # 章节切换：一记 riser + 转场 whoosh
    for ch in (chapters or [])[1:]:
        t = ch.lines[0].start
        if t > 1.0:
            cues.append(Cue("sfx", "riser", round(t - 0.85, 2), gain_db=g - 3))
            cues.append(Cue("sfx", "impact", round(t, 2), gain_db=g - 4))
    # 卡片：pop/ding（按模板挑音色）
    for o in overlays:
        if o.template in ("stat", "metric"):
            cues.append(Cue("sfx", "ding", round(o.start, 2), gain_db=g - 1))
        elif o.template in ("chapter",):
            cues.append(Cue("sfx", "swipe", round(o.start, 2), gain_db=g - 2))
        elif o.template.startswith("txt:"):
            continue
        else:
            cues.append(Cue("sfx", "pop", round(o.start, 2), gain_db=g - 1))
    # 动效节拍：数字滚动 / 逐条点亮，各来一记轻点（限量，不盖字头）
    for o in overlays:
        motion = (o.data or {}).get("_motion")
        sched = (o.data or {}).get("_schedule") or []
        if motion == "steps" and sched:
            for t in sched[1:]:
                cues.append(Cue("sfx", "click", round(t, 2), gain_db=g - 6))
        elif motion == "count":
            for t in (o.start + 0.08, o.start + 0.20, o.start + 0.32):
                cues.append(Cue("sfx", "typing", round(t, 2), gain_db=g - 8))

    # 镜头切换 whoosh（限量）
    last = -99.0
    for s in shots[1:]:
        if s.start - last < 3.2 or s.end - s.start < 1.0:
            continue
        cues.append(Cue("sfx", "whoosh", round(s.start, 2), gain_db=g - 2))
        last = s.start
    cta = next((l for l in lines if l.kind == "cta"), None)
    if cta and cta.start - 1.2 > 0:
        cues.append(Cue("sfx", "riser", round(cta.start - 1.2, 2), gain_db=g - 3))
    if duration > 2:
        cues.append(Cue("sfx", "tape-stop", round(duration - 0.9, 2), gain_db=g - 2))

    cues.sort(key=lambda c: c.at)
    out: list[Cue] = []
    for c in cues:
        if out and c.at - out[-1].at < 0.55:
            continue
        if 0 <= c.at <= duration:
            out.append(c)
    return out


def talking_hint(options: dict) -> dict:
    return {"supported": True,
            "how": "把数字人成片放到 options.talking_video，流水线会按画幅裁切并在关键句插 B-roll。"}
