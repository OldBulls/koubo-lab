"""口播工坊 · 重说 / 半截起句 / 连续重复 的检测与剪切单。

真人录音里最耗时间的不是停顿、也不是口癖，而是**重说**：

    这个枕头、我劝你先……（停顿）这个枕头我劝你先别买。

前一句作废。cutter.py 只管停顿和口癖，这个模块专管"说废了又说一遍"的三类：

    1. retake       重说：说完一段（≥3 字）→ 停顿 → 从头/从半句把同一段重说一遍
    2. false_start  半截起句：句首只说了 1~4 个字就停，停顿后又完整说了一遍
    3. repeat       连续重复：同一词组连说两遍（"然后然后"、"就是说就是说"、"这个这个"）

对外两个函数（docs/CONTRACTS.md 之外的新模块，接线方式见 docs/reports/retake.md）：

    detect(words, script, *, duration=None, aligned=None, min_span=0.35,
           keep_before=0.06, keep_after=0.10, audio=None) -> dict
        # {"cuts":[{"start","end","reason","text","kind","texts"}...],
        #  "stats":{"retakes","false_starts","repeats","seconds","cut_count"},
        #  "notes":[...], "deleted":[...], "source_duration":float}
        # 只提示不剪的"审看模式"也用它。

    build_edl(words, script, *, duration=None, aligned=None, audio=None,
              min_span=0.35) -> dict
        # 和 cutter.build_edl **同形状**：cuts / new_duration / words / word_map /
        #  stats / warnings / source_duration / params，可以直接丢给
        #  cutter.apply_edl(audio_in, retake_edl, audio_mid)。
        #  → pipeline 用"两遍剪"：先剪重说（本模块），再剪停顿/口癖（cutter），
        #    每遍各有自己的 word_map，时间轴各挪一次，不会互相错位。

设计原则（和 cutter 一脉相承：宁可漏剪，不许误删）

1. **判据要有"稿件"这一侧的独立证据**。只在 ASR 词序列里找相似片段是不够的：
   口播里本来就有合法重复（"研究研究"、"看看"）。所以每个候选都要过四道门：
       a. 两段之间**真有停顿**（用 10ms 能量包络量出来的静音，不是信 ASR 的 gap）；
       b. 前一段与后一段**高度相似**（字符级相似度 ≥0.7，且开头至少 2 个字对得上）；
       c. 前一段 + 后一段的镜像**合起来不能被稿件完整解释**
          （span 匹配率 ≤0.75 —— 这一条同时挡住"稿件里本来就写了两遍"的情况）；
       d. 后一段**能对上稿件**（匹配率 ≥0.6）—— 说明后一段才是有效内容。
   缺一条就只在 notes 里记一笔，不剪。

2. **"对得上稿件"要用局部 / 整段证据，不能只看全局 LCS**。
   同一句在录音里说了两遍时，全局 LCS 只能把它对到其中一遍（常常是对到**前**一遍，
   因为那一段后面还连着上一句的对齐），后一遍就会显示"没对上稿件" —— 而它才是有效段。
   把两条字符串倒过来再对齐一次也救不回来（两遍等长时 difflib 仍取最左块）。
   所以门 c / 门 d 用不同视角：
     * 门 c（能否被稿件解释）：正向 + 反向两遍全局对齐（+ 调用方传的 aligned）取 max —— 最保守，
       专挡"稿件本来就写了两遍"；
     * 门 d（后段是否有效）：**从 j 重新对齐** + **"这段字能不能在稿件里整段找到"**取 max，
       专治"后一遍被全局对齐判成没对上"（自检里两处重说就是这么救回来的）。

3. **边界和"停顿"都由能量包络决定，不信 ASR 时间戳**。
   ASR 词时间戳有 ±100ms 上下的误差，whisper 还会在停顿处**多吐一个字**
   （自检素材里「重点是」后面就多吐了个「重」）—— 拿词边界当"停顿多长"用会判错类型。
   所以：
   * 从包络里找出"作废段真正发声的那几段"（10ms RMS，-38dBFS）；
   * cut.start 落在它前面的静音里（离有声样本 ≥20ms，并尽量保留 keep_before）；
   * cut.end 落在它后面的静音里（离下一段有声 ≥20ms，并尽量保留 keep_after）；
   * 剪完如果 cut 里还夹着 ≥150ms **不属于作废段**的人声 → 整刀放弃；
   * 作废段自己的发声量到覆盖率 <90% → 也放弃（说明刀没把该删的删掉，删了反而更糟）；
   * 三类怎么分（重说/半截起句/重复）也看"作废段发声结束 → 下一段发声开始"的实测静音。
   没有 `audio` 时降级成"只按 ASR 时间戳外扩 150ms"的弱 guard（停顿 <100ms 的一律不剪，
   并在 notes 里明说）。

4. **cut 不重叠、单调、落在 [0, duration]**；长度短于 `min_span` 的不剪（多一次拼接不划算）。

5. `build_edl` 的 `word_map` 语义与 `cutter.build_edl` 完全一致：
   长度 = 输入 words；被删的词为 None；元素 = 该词在剪后 `words` 里的下标。

命令行：
    ./.venv/bin/python -m koubo.retake --selftest        # 造录音 + 真值对比 + 两遍剪端到端
    ./.venv/bin/python -m koubo.retake --audio a.wav --words w.json --script s.txt
"""
from __future__ import annotations

import argparse
import difflib
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from koubo import asr as _asr
from koubo import cutter as _cutter

REPO = Path(__file__).resolve().parent.parent
SELFTEST_DIR = REPO / "projects" / "_selftest" / "retake"
SR = _cutter.SR

# ═══════════════════════════════════════════════════════════════════════
# 判据常量（要调手感只改这里；报告里逐条对应）
# ═══════════════════════════════════════════════════════════════════════

GAP_MIN = 0.25              # 重说/半截起句：两段之间"实测静音"至少 0.25s
GAP_REPEAT_MAX = 0.20       # 连续重复：两遍之间"实测静音"短于 0.20s
SIM_MIN = 0.70              # 前段 vs 后段（等长前缀）的字符级相似度下限
FS_MAX_CHARS = 4            # 半截起句：作废片段 1~4 个字（且必须是后续内容的严格前缀）
RETAKE_MIN_CHARS = 3        # 重说：作废段至少 3 个字
SPAN_EXPLAINED_MAX = 0.75   # 重复区间"能被稿件完整解释"的上限（超了说明稿件里本来就两遍）
FOLLOW_MATCH_MIN = 0.60     # 后段内容对稿件的匹配率下限
MAX_DEL_CHARS = 32          # 单次向后看多少字
MAX_SPAN_S = 15.0           # 作废段与有效段的最大时间跨度
MIN_SPAN = 0.35             # 剪掉区间短于此不剪（多一次拼接不划算）
MIN_CUT_S = _cutter.MIN_CUT_S
GUARD_S = _cutter.GUARD_S   # 20ms：cut 边界离有声样本的最小距离
KEEP_BEFORE = 0.06          # cut 前保留的静音（护上一段的尾音）
KEEP_AFTER = 0.10           # cut 后保留的静音（护下一段的字头）
WEAK_GUARD_PAD = 0.15       # 没给 audio 时，边界外扩（ASR 时间戳误差 ~±100ms）
WEAK_GAP_MIN = 0.10         # 没给 audio 时，ASR 停顿短于此一律不剪（量不到静音）
VOICED_PAD = 0.15           # 找"作废段发声区"时窗口外扩（ASR 时间戳误差）
INSIDE_OTHER_MAX = 0.15     # cut 里夹着的"非作废段人声"上限（超过整刀放弃）
COVERAGE_MIN = 0.90         # 作废段发声被 cut 覆盖的比例下限

# 合法叠词（"研究研究"/"商量商量"这类动词重叠）——即便稿件里只写了一遍也不剪
LEGIT_REDUP = {
    "研究", "讨论", "商量", "休息", "考虑", "了解", "打听", "学习", "整理", "活动",
    "锻炼", "检查", "确认", "比较", "体验", "感受", "琢磨", "合计", "收拾", "准备",
    "练习", "介绍", "琢磨", "尝试", "解释", "体会", "分析", "观察", "思考", "请教",
    "帮助", "照顾", "考虑", "规划", "体验", "交流", "沟通", "统计", "核对", "盘点",
}

VERBOSE = True


def _log(msg: str) -> None:
    if VERBOSE:
        print(f"[retake] {msg}", flush=True)


# ═══════════════════════════════════════════════════════════════════════
# 小工具
# ═══════════════════════════════════════════════════════════════════════

def _overlap(a: tuple[float, float], b: tuple[float, float]) -> float:
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0]))


def _iou(a: tuple[float, float], b: tuple[float, float]) -> float:
    inter = _overlap(a, b)
    union = (a[1] - a[0]) + (b[1] - b[0]) - inter
    return inter / union if union > 0 else 0.0


def _lev(a: str, b: str) -> int:
    """编辑距离（CER 用；两条 canon 串都很短，二维 DP 足够快）。"""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _cer(script: str | list[str], text: str) -> float:
    ref = _asr.canon_text("".join(_asr.split_script(script)) if isinstance(script, str)
                          else "".join(str(s) for s in script))
    hyp = _asr.canon_text(text or "")
    return _lev(ref, hyp) / max(1, len(ref))


def _fmt_table(rows: list[list[str]], headers: list[str] | None = None) -> str:
    rows = ([headers] if headers else []) + rows
    if not rows:
        return ""
    w = [max(len(str(r[i])) for r in rows) for i in range(len(rows[0]))]
    out = []
    for k, r in enumerate(rows):
        out.append("  ".join(str(c).ljust(w[i]) for i, c in enumerate(r)))
        if k == 0 and headers:
            out.append("  ".join("-" * w[i] for i in range(len(w))))
    return "\n".join(out)


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


# ═══════════════════════════════════════════════════════════════════════
# 字符级对齐：正向 + 反向（反向 = 让"后说的那遍"优先对上稿件）
# ═══════════════════════════════════════════════════════════════════════

def _align_pairs(s: str, a: str) -> list[tuple[int, int]]:
    """稿件 canon × ASR canon 的字符级单调配对。

    和 `asr._match_pairs` 同策略：equal 块逐字配；replace 块按位置硬配
    （同音/形近错字不至于让整块丢掉锚点）。
    """
    if not s or not a:
        return []
    sm = difflib.SequenceMatcher(None, s, a, autojunk=False)
    pairs: list[tuple[int, int]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            pairs.extend((i1 + k, j1 + k) for k in range(i2 - i1))
        elif tag == "replace":
            n = min(i2 - i1, j2 - j1)
            pairs.extend((i1 + k, j1 + k) for k in range(n))
    return pairs


def _flags(s: str, a: str, *, reverse: bool = False) -> list[int]:
    """ASR 每个字符"是否对上稿件" → [0/1] * len(a)。

    reverse=True：两条字符串倒过来做对齐（重说时作废段在**前**，
    倒过来对齐会让稿件优先吃后一段 → 前一段被判成"没对上"）。
    """
    if not s or not a:
        return [0] * len(a)
    if reverse:
        pairs = [(len(s) - 1 - i, len(a) - 1 - j) for i, j in
                 _align_pairs(s[::-1], a[::-1])]
    else:
        pairs = _align_pairs(s, a)
    out = [0] * len(a)
    for _i, j in pairs:
        if 0 <= j < len(a):
            out[j] = 1
    return out


def _prefix(vals: list[int]) -> list[int]:
    ps = [0] * (len(vals) + 1)
    for k, v in enumerate(vals):
        ps[k + 1] = ps[k] + v
    return ps


# ═══════════════════════════════════════════════════════════════════════
# 输入规范化
# ═══════════════════════════════════════════════════════════════════════

def _unpack_words(words: Any, duration: float | None) -> tuple[list[Any], float | None]:
    """顺手接住 words.json 的原始结构（{"duration":…, "words":[…]}），省得接线时再拆一层。"""
    if isinstance(words, dict):
        doc = dict(words)
        words = doc.get("words") or []
        if duration is None:
            duration = float(doc.get("duration") or 0.0) or None
    return list(words or []), duration


def _prep_words(words: list[Any], duration: float | None,
                warnings: list[str]) -> list[dict]:
    """ASR 词 → 带 canon 与字符区间的内部结构（按时间排序，保留原始下标 _i）。"""
    ws: list[dict] = []
    for i, raw in enumerate(words or []):
        if isinstance(raw, dict):
            w = dict(raw)
        else:
            w = {"text": getattr(raw, "text", ""), "start": getattr(raw, "start", 0.0),
                 "end": getattr(raw, "end", 0.0)}
        text = str(w.get("text") or "")
        try:
            st = float(w.get("start", 0.0))
            en = float(w.get("end", st))
        except (TypeError, ValueError):
            warnings.append(f"第 {i} 个词时间戳不是数字 → 跳过：{raw!r}")
            continue
        if not (st == st and en == en):            # NaN
            warnings.append(f"第 {i} 个词时间戳非法（NaN）→ 跳过")
            continue
        if en < st:
            warnings.append(f"第 {i} 个词 end<start（{st:.2f}/{en:.2f}）→ 按零长处理")
            en = st
        if duration:
            st = max(0.0, min(st, float(duration)))
            en = max(st, min(en, float(duration)))
        canon = _asr.canon_text(text)
        ws.append({"i": i, "text": text, "start": st, "end": en, "canon": canon})
    ws.sort(key=lambda x: (x["start"], x["end"]))
    lo = 0
    for w in ws:
        w["lo"], w["hi"] = lo, lo + len(w["canon"])
        lo += len(w["canon"])
    return ws


def _prep_script(script: str | list[str]) -> tuple[list[str], str]:
    lines = (_asr.split_script(script) if isinstance(script, str)
             else [str(s) for s in script])
    canon = "".join(_asr.canon_char(c) for line in lines for c in line)
    return lines, canon


def _aligned_counts(ws: list[dict], aligned: list[dict] | None) -> list[int] | None:
    """`aligned`（asr.align 的输出）→ 每个 ASR 词"对上稿件的字符数"。

    契约里说"传了就用"：这里只用它做**正向证据**（后段是否对得上稿件），
    反向证据仍然由我们自己算（重说必须偏向后半段）。
    """
    if not aligned or not ws:
        return None
    idx = {w["i"]: k for k, w in enumerate(ws)}
    out = [0] * len(ws)
    hit = False
    for ln in aligned:
        for tok in (ln.get("words") or []):
            si = tok.get("src_index")
            if si is None or si not in idx:
                continue
            k = idx[si]
            n = len(_asr.canon_text(str(tok.get("text") or "")))
            if n:
                out[k] = min(len(ws[k]["canon"]), max(out[k], n))
                hit = True
    return out if hit else None


# ═══════════════════════════════════════════════════════════════════════
# 能量包络：量"接缝静音"与"作废段发声区"
# ═══════════════════════════════════════════════════════════════════════

def _runs(samples) -> list[tuple[float, float]]:
    env, win_s = _cutter._envelope(samples, SR)
    return _cutter._active_runs(env, win_s, _cutter.VOICE_THRESH_DB)


# ═══════════════════════════════════════════════════════════════════════
# 候选判定：四道门
# ═══════════════════════════════════════════════════════════════════════

def _follow_ratio(s_canon: str, ac: str, lo: int, n: int, cache: dict) -> float:
    """"j 之后的内容能对上稿件"——从 j 开始的局部对齐（不是全局对齐）。

    为什么要局部：全局 LCS 遇到"同一句说了两遍"时只能把它对到其中一遍（多半是前一遍），
    于是后一遍会显示成"没对上稿件"，把真正的有效段误判掉。从 j 开始重新对齐，
    后段就是稿件本身，匹配率自然高。这也正是契约里"j 之后的内容能对上稿件"的字面意思。
    """
    key = ("suf", lo, n)
    if key in cache:
        return cache[key]
    flags = _flags(s_canon, ac[lo:]) if s_canon else []
    nn = min(n, len(flags))
    r = (sum(flags[:nn]) / nn) if nn else 0.0
    cache[key] = r
    return r


def _in_script_ratio(s_canon: str, w: str, cache: dict) -> float:
    """w 作为**连续一段**在稿件里出现得有多完整（最好的滑动窗口相似度）。

    比"从 j 起局部对齐"更抗干扰：录音里若有**别的**重复（后面还有一处重说），
    局部对齐会把先出现的那段判成"没对上"，这一项仍然能认出"它确实是稿件内容"。
    """
    if not w or not s_canon:
        return 0.0
    key = ("win", w)
    if key in cache:
        return cache[key]
    n = len(w)
    if len(s_canon) <= n:
        r = _ratio(w, s_canon)
    else:
        best = 0.0
        for p, ch in enumerate(s_canon):
            if ch != w[0] or p + n > len(s_canon):
                continue
            best = max(best, _ratio(w, s_canon[p:p + n]))
            if best >= 0.999:
                break
        r = best
    cache[key] = r
    return r


def _judge(i: int, j: int, ws: list[dict], *, s_canon: str, ac: str,
           follow_all: str, ps_fwd: list[int], ps_bwd: list[int], ps_align: list[int],
           follow_cache: dict, notes: list[str]) -> dict | None:
    """判断 ws[i:j] 是不是"被弃掉的前一遍"。返回候选或 None。"""
    nd = ws[j]["lo"] - ws[i]["lo"]
    if nd <= 0:
        return None
    if len(follow_all) < min(nd, 2) + 1:            # 后面没内容可对 → 没法确认
        return None
    D = ac[ws[i]["lo"]:ws[j]["lo"]]
    F = follow_all[: max(nd, 8)]
    # ---- 门 b：开头至少 2 个字对得上（先比前缀，绝大多数候选在这里就被否掉，省一次相似度计算），
    #      再算"前段 vs 后段等长前缀"的字符级相似度
    common = _common_prefix(D, F)
    if common < min(2, nd):
        return None                                  # 开头就对不上 → 不是"重说同一段"
    Fp = F[:nd] if len(F) >= nd else F
    sim = _ratio(D, Fp)
    if sim < SIM_MIN:
        return None
    # ---- 门 c：前段 + 后段镜像 合起来不能被稿件完整解释
    mirror = min(nd, len(follow_all))
    span_lo, span_hi = ws[i]["lo"], ws[j]["lo"] + mirror
    n_span = max(1, span_hi - span_lo)
    explained = max((ps_fwd[span_hi] - ps_fwd[span_lo]) / n_span,
                    (ps_bwd[span_hi] - ps_bwd[span_lo]) / n_span,
                    (ps_align[span_hi] - ps_align[span_lo]) / n_span)
    if explained > SPAN_EXPLAINED_MAX:
        notes.append(f"「{D}」+ 后续镜像的 {n_span} 字有 {explained:.0%} 能对上稿件 → "
                     f"疑似稿件本来就写了两遍，不剪")
        return None
    # ---- 门 d：后段能对上稿件（局部对齐 + "整段能在稿件里找到" 两条证据取好的）
    n_follow = min(len(follow_all), max(12, nd + 6))
    w = follow_all[:n_follow]
    follow = max(_follow_ratio(s_canon, ac, ws[j]["lo"], n_follow, follow_cache),
                 _in_script_ratio(s_canon, w, follow_cache))
    if follow < FOLLOW_MATCH_MIN:
        notes.append(f"「{D}」后面那段只有 {follow:.0%} 能对上稿件 → 判不准哪段作废，不剪")
        return None
    # ---- 分类放到 _guard 里做：用"作废段发声结束 → 下一段发声开始"的**实测静音**，
    #      不用 ASR 词边界（whisper 会在停顿处多吐一个字，词边界并不可靠）。
    prefix = (F[:nd] == D)
    return {"i": i, "j": j, "d_chars": nd, "sim": round(sim, 3),
            "common": common, "explained": round(explained, 3),
            "follow": round(follow, 3), "prefix": prefix, "text": D,
            "texts": [w["text"] for w in ws[i:j]]}


def _classify(cand: dict, gap_after: float, notes: list[str]) -> str | None:
    """按"两段之间实测静音"和"作废段长度"定性。返回 kind 或 None（不剪）。"""
    nd = cand["d_chars"]
    D = cand["text"]
    if cand["prefix"] and gap_after <= GAP_REPEAT_MAX:
        if D in LEGIT_REDUP:
            notes.append(f"「{D}」是合法叠词（研究研究/商量商量这类）→ 不剪")
            return None
        return "repeat"
    if gap_after < GAP_MIN:
        notes.append(f"「{D}」与后段几乎连读（实测静音 {gap_after * 1000:.0f}ms）"
                     f"且不是完全重复 → 拿不准，不剪")
        return None
    if nd <= FS_MAX_CHARS and cand["prefix"]:
        return "false_start"
    if nd >= RETAKE_MIN_CHARS:
        return "retake"
    notes.append(f"「{D}」只有 {nd} 字，又不像是后续内容的严格前缀 → 拿不准，不剪")
    return None


def _find_candidates(ws: list[dict], s_canon: str, ac: str,
                     ps_fwd: list[int], ps_bwd: list[int], ps_align: list[int],
                     duration: float, notes: list[str]) -> list[dict]:
    """扫所有"两段之间的断点" j，向前找被弃的前一遍。"""
    cands: list[dict] = []
    follow_cache: dict = {}
    n = len(ws)
    for j in range(1, n):
        # 每一个词边界都当候选断点：定性不靠 ASR 的 gap（whisper 在停顿处会多吐字），
        # 而是靠 guard 用包络量出来的"作废段发声 → 下一段发声"实测静音。
        if ws[j]["start"] - ws[j - 1]["end"] < -0.5:
            continue
        follow_all = ac[ws[j]["lo"]:]
        best: dict | None = None
        for i in range(j - 1, -1, -1):
            if ws[i]["start"] < ws[j]["start"] - MAX_SPAN_S:
                break
            if ws[j]["lo"] - ws[i]["lo"] > MAX_DEL_CHARS:
                break
            c = _judge(i, j, ws, s_canon=s_canon, ac=ac, follow_all=follow_all,
                       ps_fwd=ps_fwd, ps_bwd=ps_bwd, ps_align=ps_align,
                       follow_cache=follow_cache, notes=notes)
            if c is None:
                continue
            # 只保留"能删得最多"的那个 i（不然会把作废段只剪掉尾巴）
            if best is None or c["d_chars"] > best["d_chars"]:
                best = c
        if best is not None:
            cands.append(best)
    return cands


def _dedupe(cuts: list[dict], notes: list[str]) -> list[dict]:
    """刀去重：按"剪掉的时长"从大到小贪心，重叠的只留最长的那个。"""
    cuts = sorted(cuts, key=lambda c: (-(c["end"] - c["start"]), c["start"]))
    kept: list[dict] = []
    for c in cuts:
        dup = [k for k in kept if _overlap((c["start"], c["end"]),
                                           (k["start"], k["end"])) > 0.05]
        if dup:
            notes.append(f"刀「{c['text']}」@{c['start']:.2f}s 与"
                         f"「{dup[0]['text']}」@{dup[0]['start']:.2f}s 重叠 → 只留更长的那个")
            continue
        kept.append(c)
    return sorted(kept, key=lambda c: c["start"])


# ═══════════════════════════════════════════════════════════════════════
# 能量 guard：把边界放进静音里（离有声样本 ≥20ms）
# ═══════════════════════════════════════════════════════════════════════

def _guard(cands: list[dict], ws: list[dict], samples, duration: float, *,
           keep_before: float, keep_after: float, min_span: float,
           notes: list[str]) -> list[dict]:
    out: list[dict] = []
    runs = _runs(samples) if samples is not None else None

    for c in cands:
        a0, b0 = c["start0"], c["end0"]
        if runs is None:
            # ---- 弱 guard（没给音频）：量不到静音，只敢剪"ASR 层就明显分开"的
            gap_asr = ws[c["j"]]["start"] - ws[c["j"] - 1]["end"]
            if gap_asr < WEAK_GAP_MIN:
                notes.append(f"「{c['text']}」没有音频、ASR 停顿只有 {gap_asr * 1000:.0f}ms "
                             f"→ 无法确认边界在静音里，不剪")
                continue
            kind = _classify(c, gap_asr, notes)
            if kind is None:
                continue
            a = max(0.0, a0 - keep_before - WEAK_GUARD_PAD)
            b = min(duration, max(a, b0 - keep_after - WEAK_GUARD_PAD))
            if b - a < max(MIN_CUT_S, min_span):
                notes.append(f"「{c['text']}」弱 guard 后只剩 {b - a:.2f}s → 不剪")
                continue
            c.update({"start": round(a, 3), "end": round(b, 3), "coverage": None,
                      "kind": kind, "gap_after": round(gap_asr, 3)})
            out.append(c)
            continue

        # ---- 作废段"真正发声"的那几段（不信 ASR 时间戳，看包络）
        d_lo, d_hi = ws[c["i"]]["start"], ws[c["j"] - 1]["end"]
        win_lo = max(0.0, d_lo - VOICED_PAD)
        win_hi = min(duration, d_hi + VOICED_PAD)
        del_runs = [r for r in runs
                    if _overlap(r, (win_lo, win_hi)) >= 0.5 * (r[1] - r[0])]
        if not del_runs:
            notes.append(f"「{c['text']}」@({d_lo:.2f}~{d_hi:.2f}) 附近量不到发声样本 → 不剪")
            continue
        del_lo, del_hi = del_runs[0][0], del_runs[-1][1]
        stay = [r for r in runs if r not in del_runs]
        prev_end = max([r[1] for r in stay if r[1] <= del_lo + 1e-6] or [0.0])
        nxt = [r[0] for r in stay if r[0] >= del_hi - 1e-6]
        next_start = min(nxt) if nxt else duration
        a_min, a_max = prev_end + GUARD_S, del_lo - GUARD_S
        b_min, b_max = del_hi + GUARD_S, next_start - GUARD_S
        if a_max < a_min or b_max < b_min:
            notes.append(f"「{c['text']}」@({del_lo:.2f}~{del_hi:.2f}) 前后没有 ≥40ms 静音可以下刀 → 不剪")
            continue
        # 边界锚在"包络量出来的发声区"上，不锚 ASR 词时间戳：
        # whisper 会在停顿处多吐一个字（自检素材里就在"重点是"后面多吐了个"重"），
        # 拿它当锚会把 0.5s 静音留在刀里。
        a = min(max(del_lo - keep_before, a_min), a_max)
        b = min(max(next_start - keep_after, b_min), b_max)
        if b <= a:
            notes.append(f"「{c['text']}」边界夹完后为空 → 不剪")
            continue
        # 刀里夹着的"非作废段人声"
        inside_other = sum(_overlap(r, (a, b)) for r in stay)
        if inside_other > INSIDE_OTHER_MAX:
            notes.append(f"「{c['text']}」@({a:.2f}~{b:.2f}) 里夹着 "
                         f"{inside_other * 1000:.0f}ms 正文人声 → 放弃这刀")
            continue
        # 作废段发声被覆盖的比例（删了就得删干净）
        tot = sum(r[1] - r[0] for r in del_runs)
        cov = sum(_overlap(r, (a, b)) for r in del_runs) / tot if tot > 0 else 1.0
        if cov < COVERAGE_MIN:
            notes.append(f"「{c['text']}」@({a:.2f}~{b:.2f}) 只覆盖作废段发声的 "
                         f"{cov:.0%} → 放弃这刀（半截剪反而更难听）")
            continue
        if b - a < max(MIN_CUT_S, min_span):
            notes.append(f"「{c['text']}」@({a:.2f}~{b:.2f}) 只有 {b - a:.2f}s "
                         f"< min_span {min_span:.2f}s → 不剪")
            continue
        # 定性：作废段发声结束 → 下一段发声开始 的实测静音（不是 ASR 词边界）
        kind = _classify(c, next_start - del_hi, notes)
        if kind is None:
            continue
        c.update({"start": round(a, 3), "end": round(b, 3), "coverage": round(cov, 3),
                  "kind": kind, "gap_after": round(next_start - del_hi, 3),
                  "del_voiced": [round(del_lo, 3), round(del_hi, 3)],
                  "inside_other": round(inside_other, 3)})
        out.append(c)
    return out


def _finalize(cuts: list[dict], duration: float) -> list[dict]:
    """不重叠、单调、落在 [0, duration]。"""
    cuts = sorted(cuts, key=lambda c: (c["start"], c["end"]))
    out: list[dict] = []
    for c in cuts:
        a = max(0.0, min(float(c["start"]), duration))
        b = max(a, min(float(c["end"]), duration))
        if b - a <= 0:
            continue
        if out and a < out[-1]["end"]:
            a = out[-1]["end"]
            if b - a <= 0.02:
                continue
        c["start"], c["end"] = round(a, 3), round(b, 3)
        out.append(c)
    return out


def _reason(c: dict) -> str:
    if c["kind"] == "retake":
        head = "重说"
        detail = f"前一遍「{c['text']}」作废"
    elif c["kind"] == "false_start":
        head = "半截起句"
        detail = f"句首只说了「{c['text']}」"
    else:
        head = "连续重复"
        detail = f"「{c['text']}」连说两遍，删前保后"
    gap = c.get("gap_after")
    tail = f"，后接静音 {gap:.2f}s" if gap is not None else ""
    return f"{head}：{detail}（{c['end'] - c['start']:.2f}s{tail}）"


# ═══════════════════════════════════════════════════════════════════════
# 内部主流程
# ═══════════════════════════════════════════════════════════════════════

def _detect(words: list[Any], script: str | list[str], *, duration: float | None = None,
            aligned: list[dict] | None = None, min_span: float = MIN_SPAN,
            keep_before: float = KEEP_BEFORE, keep_after: float = KEEP_AFTER,
            audio: str | None = None) -> dict:
    t0 = time.time()
    notes: list[str] = []
    lines, s_canon = _prep_script(script)
    ws = _prep_words(words, duration, notes)
    src_dur = float(duration or 0.0)
    samples = None
    if audio and Path(audio).is_file():
        try:
            samples, real = _cutter._load_mono(audio)
            if src_dur and abs(real - src_dur) > 0.25:
                notes.append(f"传入 duration={src_dur:.2f}s 与音频实际 {real:.2f}s 不一致 → 以音频为准")
            src_dur = real
        except Exception as e:                       # noqa: BLE001
            notes.append(f"读音频失败（{e}）→ 降级为弱 guard")
            samples = None
    elif audio:
        notes.append(f"音频不存在：{audio} → 降级为弱 guard")
    if samples is None:
        notes.append("没有可用音频 → 边界只能按 ASR 词时间戳外扩 "
                     f"{WEAK_GUARD_PAD * 1000:.0f}ms（弱 guard，建议接线时传 audio=…）")
    if not src_dur:
        src_dur = max([w["end"] for w in ws] or [0.0])
    if not ws:
        return {"cuts": [], "stats": _stats([]), "notes": notes + ["没有可用的词"],
                "deleted": [], "source_duration": round(src_dur, 3), "elapsed": 0.0}

    # ---- 字符级证据：正向 / 反向 / aligned
    ac = "".join(w["canon"] for w in ws)
    flags_fwd = _flags(s_canon, ac, reverse=False)
    flags_bwd = _flags(s_canon, ac, reverse=True)
    ps_fwd, ps_bwd = _prefix(flags_fwd), _prefix(flags_bwd)

    aligned_flags = [0] * len(ac)
    counts = _aligned_counts(ws, aligned)
    if counts is not None:
        for k, w in enumerate(ws):
            n = min(counts[k], len(w["canon"]))
            for q in range(n):
                aligned_flags[w["lo"] + q] = 1
    ps_align = _prefix(aligned_flags)

    # ---- 找候选（重说 / 半截起句 / 连续重复 同一套扫描）
    runs = _runs(samples) if samples is not None else None
    cands = _find_candidates(ws, s_canon, ac, ps_fwd, ps_bwd, ps_align, src_dur, notes)

    # ---- 候选的粗区间（还没 guard）：起点锚在"作废段第一词"，终点锚在"有效段第一词"
    #      注意：这里**不加减 keep 边距**（那是 guard 的事），也刻意不用"上一个保留词尾"
    #      作起点 —— 否则会把重说前面那段合法的长停顿一起吃掉（那是 cutter 的活）。
    for c in cands:
        c["start0"] = max(0.0, ws[c["i"]]["start"])
        c["end0"] = max(c["start0"], ws[c["j"]]["start"])
    cands = [c for c in cands if c["end0"] - c["start0"] > 0]

    # ---- 先逐个候选过 guard（含定性），再去重：反过来的话"时间上更长但判不准"的
    #      候选会把真正该剪的那个挤掉（自检里 retake1 就是这么丢的）。
    cuts = _guard(cands, ws, samples, src_dur, keep_before=keep_before,
                  keep_after=keep_after, min_span=min_span, notes=notes)
    cuts = _dedupe(cuts, notes)
    cuts = _finalize(cuts, src_dur)

    deleted = []
    for c in cuts:
        for k in range(c["i"], c["j"]):
            deleted.append({"i": ws[k]["i"], "text": ws[k]["text"],
                            "start": ws[k]["start"], "end": ws[k]["end"],
                            "reason": c["kind"]})
    out_cuts = []
    for c in cuts:
        out_cuts.append({
            "start": c["start"], "end": c["end"], "reason": _reason(c),
            "text": c["text"], "kind": c["kind"], "texts": c["texts"],
            "coverage": c.get("coverage"), "gap_after": c.get("gap_after"),
        })
    stats = _stats(cuts)
    _log(f"detect: {len(out_cuts)} 刀 / {src_dur:.2f}s  {time.time() - t0:.2f}s  "
         f"重说 {stats['retakes']} 半截 {stats['false_starts']} 重复 {stats['repeats']} "
         f"-{stats['seconds']:.2f}s")
    return {"cuts": out_cuts, "stats": stats, "notes": notes, "deleted": deleted,
            "source_duration": round(src_dur, 3), "elapsed": round(time.time() - t0, 3)}


def _stats(cuts: list[dict]) -> dict:
    return {
        "retakes": sum(1 for c in cuts if c["kind"] == "retake"),
        "false_starts": sum(1 for c in cuts if c["kind"] == "false_start"),
        "repeats": sum(1 for c in cuts if c["kind"] == "repeat"),
        "seconds": round(sum(c["end"] - c["start"] for c in cuts), 3),
        "cut_count": len(cuts),
    }


# ═══════════════════════════════════════════════════════════════════════
# 对外接口 1：detect（只出"要剪的区间 + 原因"）
# ═══════════════════════════════════════════════════════════════════════

def detect(words: list[dict], script: str, *, duration: float | None = None,
           aligned: list[dict] | None = None,
           min_span: float = 0.35, keep_before: float = 0.06,
           keep_after: float = 0.10, audio: str | None = None) -> dict:
    """检测重说/半截起句/连续重复，返回要剪的区间（不含 word_map）。

    参数：
      words      ASR 词 [{text,start,end}]（可含 matched/src_index，只用来看匹配情况）
      script     稿件原文（str 会按句末标点切句；list[str] 视为已切好）
      duration   音频总长（给了 audio 时以音频实际时长为准）
      aligned    asr.align 的输出（可选；传了就用它做"后段对得上稿件"的正向证据）
      min_span   剪掉区间短于此不剪（秒）
      keep_before / keep_after  cut 两侧保留的静音（护尾音 / 护字头）
      audio      音频路径（强烈建议传：边界靠 10ms RMS 包络落进静音，
                 不传就只能用 ASR 时间戳做弱 guard）

    返回 {"cuts":[{"start","end","reason","text","kind","texts"}...],
          "stats":{"retakes","false_starts","repeats","seconds","cut_count"},
          "notes":[...], "deleted":[...], "source_duration":float}
    """
    words, duration = _unpack_words(words, duration)
    return _detect(words, script, duration=duration, aligned=aligned, min_span=min_span,
                   keep_before=keep_before, keep_after=keep_after, audio=audio)


# ═══════════════════════════════════════════════════════════════════════
# 对外接口 2：build_edl（和 cutter.build_edl 同形状，可直接 apply_edl）
# ═══════════════════════════════════════════════════════════════════════

def build_edl(words: list[dict], script: str | list[str], *,
              duration: float | None = None, aligned: list[dict] | None = None,
              audio: str | None = None, min_span: float = 0.35,
              keep_before: float = KEEP_BEFORE, keep_after: float = KEEP_AFTER) -> dict:
    """重说剪切单：字段与 `cutter.build_edl` 一致，可直接 `cutter.apply_edl` 落盘。

    返回 {"cuts","new_duration","words","word_map","stats","warnings",
          "source_duration","params","notes"}
      - cuts       [{"start","end","reason","kind","texts"}]（另有 text 便于人看）
      - words      平移后的词表（保留输入里的其它字段，只改 start/end）
      - word_map   长度 = 输入 words；被删掉的词 = None；元素 = 剪后 words 的下标
      - new_duration = source_duration − Σ刀长
    """
    words, duration = _unpack_words(words, duration)
    det = _detect(words, script, duration=duration, aligned=aligned, min_span=min_span,
                  keep_before=keep_before, keep_after=keep_after, audio=audio)
    src_dur = float(det["source_duration"])
    cuts_t = [(c["start"], c["end"]) for c in det["cuts"]]

    warnings: list[str] = []
    ws = _prep_words(words, src_dur, warnings)
    deleted_idx = {int(d["i"]) for d in det.get("deleted") or []}

    out_words: list[dict] = []
    word_map_by_ws: list[int | None] = []
    for w in ws:
        st = _cutter._map_time(w["start"], cuts_t)
        en = _cutter._map_time(w["end"], cuts_t)
        # 判成"作废"的词一律删（即使 ASR 时间戳让它跨在刀口上剩了 10ms 碎片），
        # 否则 word_map 和"实际删了几个词"会对不上，字幕/画面也会留半个字。
        if w["i"] in deleted_idx or en - st <= 0.0005:
            word_map_by_ws.append(None)
            continue
        raw = words[w["i"]] if isinstance(words, list) and w["i"] < len(words) else {}
        rec = {k: v for k, v in dict(raw or {}).items() if k not in ("start", "end")}
        rec["text"] = w["text"]
        rec["start"], rec["end"] = round(st, 3), round(en, 3)
        word_map_by_ws.append(len(out_words))
        out_words.append(rec)

    n_in = len(words or []) if isinstance(words, list) else 0
    word_map: list[int | None] = [None] * n_in
    for k, w in enumerate(ws):
        if w["i"] < n_in:
            word_map[w["i"]] = word_map_by_ws[k]

    new_dur = max(0.0, src_dur - sum(b - a for a, b in cuts_t))
    stats = dict(det["stats"])
    stats["words_deleted"] = len(ws) - len(out_words)
    _log(f"EDL {len(det['cuts'])} 刀 {src_dur:.2f}s→{new_dur:.2f}s "
         f"删 {stats['words_deleted']} 词")
    return {
        "cuts": [{"start": c["start"], "end": c["end"], "reason": c["reason"],
                  "kind": c["kind"], "texts": c["texts"], "text": c["text"]}
                 for c in det["cuts"]],
        "new_duration": round(new_dur, 3),
        "words": out_words,
        "word_map": word_map,
        "stats": stats,
        "warnings": det["notes"],
        "notes": det["notes"],
        "source_duration": round(src_dur, 3),
        "deleted": det["deleted"],
        "params": {"min_span": min_span, "keep_before": keep_before,
                   "keep_after": keep_after, "audio": audio},
    }


# ═══════════════════════════════════════════════════════════════════════
# 自检
# ═══════════════════════════════════════════════════════════════════════

def _load_truth(out: Path) -> dict:
    fx = out / "fixture.wav"
    tp = out / "truth.json"
    if not (fx.is_file() and tp.is_file()):
        _log("没有自检素材 → 先造一条（首次要联网合成，约 1 分钟）")
        subprocess.run([sys.executable, str(REPO / "scripts" / "make_retake_fixture.py")],
                       check=True)
    return json.loads(tp.read_text(encoding="utf-8"))


def _grade(det: dict, truth: dict) -> dict:
    """和真值比：命中/漏判、IoU、误剪（正文有声被剪掉多少）。"""
    cuts = [(c["start"], c["end"], c) for c in det["cuts"]]
    rows = []
    for art in truth["artifacts"]:
        t0, t1 = art["cut_truth"]
        hit = [(a, b, c) for a, b, c in cuts if _overlap((a, b), (t0, t1)) > 0.05]
        best = max(hit, key=lambda x: _overlap((x[0], x[1]), (t0, t1)), default=None)
        # 作废段发声被剪掉的比例（"该删的删干净了没"）
        cov = 0.0
        if best is not None:
            d0, d1 = art["deleted_voiced"][0]
            cov = _overlap((best[0], best[1]), (d0, d1)) / max(1e-6, d1 - d0)
        rows.append({
            "id": art["id"], "type": art["type"], "text": art["deleted_text"],
            "truth": [t0, t1],
            "cut": [round(best[0], 3), round(best[1], 3)] if best else None,
            "kind": best[2]["kind"] if best else None,
            "kind_ok": bool(best) and best[2]["kind"] == art["type"],
            "iou": round(_iou((best[0], best[1]), (t0, t1)), 3) if best else 0.0,
            "voicing_cover": round(cov, 3),
        })
    # 误剪：刀碰到"有效正文"的发声区多少秒
    good_runs = [tuple(r) for c in truth["clips"] if c["kind"] == "good" for r in c["voiced"]]
    wrong = 0.0
    wrong_list = []
    for a, b, c in cuts:
        s = sum(_overlap((a, b), r) for r in good_runs)
        if s > 0.005:
            wrong_list.append([round(a, 2), round(b, 2), round(s, 3)])
        wrong += s
    # 额外刀：既没命中任何真值、也没碰正文的刀（少见，但也要报）
    art_spans = [tuple(a["cut_truth"]) for a in truth["artifacts"]]
    extra = [[round(a, 2), round(b, 2)] for a, b, _c in cuts
             if not any(_overlap((a, b), s) > 0.05 for s in art_spans)]
    # 正常长停顿有没有被越权剪掉（刀口允许带 keep_before 那么点静音，不算越权）
    pause_eaten = []
    for p in truth["normal_pauses"]:
        s = sum(_overlap((a, b), (p["start"], p["end"])) for a, b, _c in cuts)
        if s > KEEP_BEFORE + GUARD_S + 0.02:
            pause_eaten.append({"span": [p["start"], p["end"]], "eaten": round(s, 3)})
    recall = {}
    for t in ("retake", "false_start", "repeat"):
        tot = sum(1 for a in truth["artifacts"] if a["type"] == t)
        got = sum(1 for r in rows if r["type"] == t and r["cut"] is not None)
        recall[t] = [got, tot]
    return {"rows": rows, "recall": recall, "wrong_cut_seconds": round(wrong, 3),
            "wrong_cut_list": wrong_list, "extra_cuts": extra,
            "pause_eaten": pause_eaten,
            "mean_iou": round(sum(r["iou"] for r in rows) / max(1, len(rows)), 3)}


def _locate(needle: str, hay: str) -> int:
    """needle 在 hay 里的起点（canon 串，找不到返回 -1）。"""
    if not needle:
        return -1
    return hay.find(needle)


def _check_words(words: list[dict], duration: float, label: str) -> dict:
    """词时间轴的单调性 / 覆盖 / 与 duration 的一致性（两遍剪最容易错的地方）。"""
    mono = all(words[k]["start"] >= words[k - 1]["start"] - 1e-6 and
               words[k]["end"] >= words[k]["start"] - 1e-6
               for k in range(1, len(words)))
    in_range = all(0 <= w["start"] <= duration + 0.05 and w["end"] <= duration + 0.05
                   for w in words)
    head_gap = words[0]["start"] if words else 0.0
    tail_gap = (duration - words[-1]["end"]) if words else duration
    return {"label": label, "monotonic": mono, "in_range": in_range,
            "head_gap": round(head_gap, 3), "tail_gap": round(tail_gap, 3),
            "n_words": len(words)}


def _diff_lag(x, y, max_lag: int = 3) -> int:
    """两段样本的最小 max|Δ|（允许 ±max_lag 个样本的落点误差）。

    apply_edl 把每个剪点**各自**取整到样本，累计平移可能比 _map_time 的浮点累计差 1~2 个样本；
    48kHz 下 1 个样本的错位在辅音上就能差出几千，所以比较时允许 ±3 样本的搜索。
    """
    if x.size < 8 or y.size < 8:
        return 0
    best = None
    for lag in range(-max_lag, max_lag + 1):
        xs = x[max(0, lag):x.size + min(0, lag)]
        ys = y[max(0, -lag):y.size - max(0, lag)]
        m = min(xs.size, ys.size)
        if m <= 8:
            continue
        d = int(abs(xs[:m].astype("int64") - ys[:m].astype("int64")).max())
        best = d if best is None else min(best, d)
    return 0 if best is None else best


def _sample_diff(pcm, out_pcm, a: float, b: float, cuts: list[tuple[float, float]],
                 pad_ms: int = 12) -> int:
    """原音频 [a,b] 与剪后音频同位置的最大样本差（证明正文一个样本没被改）。"""
    m0 = _cutter._map_time(a, cuts)
    n0, n1 = int(round(a * SR)), int(round(b * SR))
    k0 = int(round(m0 * SR))
    n = n1 - n0
    pad = int(SR * pad_ms / 1000)
    if n <= 2 * pad:
        return 0
    x = pcm[n0 + pad:n1 - pad]
    y = out_pcm[k0 + pad:k0 + n - pad]
    return _diff_lag(x, y)


def _word_audit(words_in: list[dict], words_out: list[dict],
                word_map: list[int | None], pcm_in, pcm_out,
                cuts: list[tuple[float, float]] | None = None,
                pad_ms: int = 10) -> dict:
    """逐词核对：保留下来的每个词，在剪后音频里是否**逐样本**等于原音频。

    比"整段比"准：刀口附近的低电平尾音（气声/混响）本来就可能被剪，那不是"字"；
    而字本身一个样本都不该动。所以这是"没吃字"最硬的证据。

    `cuts` 里被刀口夹到的词单独计数不参与比对：那是 ASR 词边界误差
    （自检素材里 whisper 把"然后"的起点给了 26.94，真实发声在 27.18），
    这种词的窗口本身就错位，比出来的数没有意义。
    """
    pad = int(SR * pad_ms / 1000)
    worst, worst_txt, n, bad, clipped = 0, "—", 0, [], []
    for k, w in enumerate(words_in):
        tgt = word_map[k] if k < len(word_map) else None
        if tgt is None:
            continue
        a, b = float(w["start"]), float(w["end"])
        if cuts and any(_overlap((a, b), c) > 0.001 for c in cuts):
            clipped.append((str(w.get("text") or ""), round(a, 2)))
            continue
        ow = words_out[tgt]
        n0, n1 = int(round(a * SR)), int(round(b * SR))
        k0 = int(round(float(ow["start"]) * SR))
        length = n1 - n0
        if length <= 2 * pad + 8:
            continue
        x = pcm_in[n0 + pad:n1 - pad]
        y = pcm_out[k0 + pad:k0 + length - pad]
        d = _diff_lag(x, y)
        n += 1
        if d > worst:
            worst, worst_txt = d, str(w.get("text") or "")
        if d > 2:
            bad.append((str(w.get("text") or ""), round(a, 2), d))
    return {"n": n, "worst": worst, "worst_text": worst_txt, "bad": bad[:8],
            "clipped": clipped}


def _segment_audit(pcm_in, pcm_out, cuts: list[tuple[float, float]],
                   pad_ms: int = 12) -> dict:
    """整条音频核对：把 cuts 挖掉之后，剩下的每一段是否逐样本等于剪后音频。

    这比"逐词"更硬也更能覆盖全片：刀口在静音里、段内一个样本都不该变。
    """
    pad = int(SR * pad_ms / 1000)
    worst, segs = 0, 0
    pos = 0.0
    dur = pcm_in.size / SR
    timeline = sorted(cuts) + [(dur, dur)]
    shift = 0.0
    for a, b in timeline:
        if a > pos:
            n0, n1 = int(round(pos * SR)), int(round(a * SR))
            if n1 - n0 > 2 * pad + 8:
                k0 = int(round((pos - shift) * SR))
                length = n1 - n0
                d = _diff_lag(pcm_in[n0 + pad:n1 - pad],
                              pcm_out[k0 + pad:k0 + length - pad])
                worst = max(worst, d)
                segs += 1
        shift += max(0.0, b - max(a, pos))
        pos = max(pos, b)
    return {"segments": segs, "worst": worst}


def _unit_cases() -> list[dict]:
    """判据单元测试：手搭词表（不跑 ASR），验证"四道门"在干净输入下的行为。

    这些用例覆盖的是**判据**本身：改词重说 / 说错一个字 / 稿件本来就两遍 /
    连读重复 / 带口癖的重说 / 半截起句 / 正常相似句。
    """
    CHAR_S = 0.22           # 每字时长（只影响时间轴，不影响判据）

    def mk(events: list[tuple[str, float]]) -> tuple[list[dict], float]:
        """[("文字", 后面留多少静音)] → 逐字词表（whisper 对中文基本就是单字词）。"""
        words: list[dict] = []
        t = 0.0
        for text, gap in events:
            for ch in text:
                words.append({"text": ch, "start": round(t, 3),
                              "end": round(t + CHAR_S, 3)})
                t += CHAR_S
            t += gap
        return words, round(t, 3)

    cases: list[dict] = []

    def run(key: str, name: str, script: str, events: list[tuple[str, float]],
            expect: str, want_kind: str | None = None) -> None:
        words, dur = mk(events)
        det = detect(words, script, duration=dur)          # 不给 audio → 弱 guard
        got = f"{len(det['cuts'])} 刀" + (f"（{det['cuts'][0]['kind']}）" if det["cuts"] else "")
        ok = (len(det["cuts"]) == (0 if expect.startswith("0") else int(expect.split()[0])))
        if ok and want_kind:
            ok = det["cuts"][0]["kind"] == want_kind
        detail = ""
        if det["cuts"]:
            c = det["cuts"][0]
            detail = f"{c['start']:.2f}–{c['end']:.2f} 删「{c['text']}」"
        cases.append({"key": key, "name": name, "expect": expect, "got": got,
                      "ok": bool(ok), "detail": detail or "（不剪）"})

    run("retake", "整句重说（前废后有效）", "这个枕头我劝你先别买。",
        [("这个枕头我劝你先别买", 0.60), ("这个枕头我劝你先别买", 0.30)],
        expect="1 刀", want_kind="retake")
    run("wrongchar", "说错一个字接着说对", "这个枕头我劝你先别买。",
        [("这个枕头我劝你鲜别买", 0.60), ("这个枕头我劝你先别买", 0.30)],
        expect="1 刀", want_kind="retake")
    run("reword", "改词后重说（句子后半改了）", "这个枕头我劝你先别买。",
        [("这个枕头我劝你先", 0.60), ("这个枕头我挺推荐的", 0.30)],
        expect="0 刀")
    run("script_twice", "稿件本来就写了两遍", "然后我走了。然后我走了。",
        [("然后我走了", 0.60), ("然后我走了", 0.30)],
        expect="0 刀")
    run("colloc", "正常用词（然后/这个）", "然后我走了。这个方法不错。",
        [("然后我走了", 0.40), ("这个方法不错", 0.30)],
        expect="0 刀")
    run("false_start", "半截起句（3 字后停）", "重点是价格日常二百九十九。",
        [("重点是", 0.45), ("重点是价格日常二百九十九", 0.30)],
        expect="1 刀", want_kind="false_start")
    run("repeat_pause", "「然后」两遍（中间 0.35s 气口）", "然后闭眼入就行。",
        [("然后", 0.35), ("然后闭眼入就行", 0.30)],
        expect="1 刀", want_kind="false_start")
    run("filler_retake", "重说前面带口癖「嗯」", "这个枕头我劝你先别买。",
        [("嗯", 0.40), ("这个枕头我劝你先", 0.60), ("这个枕头我劝你先别买", 0.30)],
        expect="1 刀", want_kind="retake")
    run("legit_redup", "合法叠词（研究研究）", "我们研究研究这个问题。",
        [("我们研究研究这个问题", 0.30)],
        expect="0 刀")
    return cases


def selftest(workdir: str | Path | None = None) -> int:
    out = Path(workdir) if workdir else SELFTEST_DIR
    out.mkdir(parents=True, exist_ok=True)
    t_all = time.time()
    truth = _load_truth(out)
    fx = out / "fixture.wav"
    script = truth["script"]
    dur = truth["duration"]
    checks: list[dict] = []
    report: dict = {"fixture": {"path": str(fx), "duration": dur,
                                "script_lines": len(script),
                                "clips": len(truth["clips"])}}

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"  {'PASS' if ok else 'FAIL'}  {name:<28} {detail}")

    # ================= 1) 第一遍 ASR（真·被测输入） =================
    print(f"\n[1] ASR 识别自检录音（{fx.name}, {dur:.2f}s）")
    r0 = _asr.transcribe(str(fx), model=_asr.DEFAULT_MODEL)
    if not r0.get("ok"):
        print("  ASR 不可用：" + json.dumps(r0.get("error") or {}, ensure_ascii=False))
        return 2
    words0, dur0 = r0["words"], float(r0["duration"])
    al0 = _asr.align(script, words0, duration=dur0)
    print(f"  词 {len(words0)} 个 / duration {dur0:.2f}s；识别文本 CER "
          f"{_cer(script, r0.get('text') or ''):.4f}")
    print(f"  ASR 原文：{(r0.get('text') or '')[:120]}")

    # ================= 2) detect() =================
    print("\n[2] detect()：三类检测结果")
    det = detect(words0, script, duration=dur0, aligned=al0, audio=str(fx))
    rows = [[c["kind"], f"{c['start']:.2f}–{c['end']:.2f}", f"{c['end'] - c['start']:.2f}",
             c["text"], c["reason"]] for c in det["cuts"]]
    print(_fmt_table(rows, ["kind", "start–end", "len", "被删文字", "reason"]))
    print(f"  stats: {json.dumps(det['stats'], ensure_ascii=False)}")
    for n in det["notes"]:
        print(f"  note: {n}")

    # ================= 3) 与真值对比 =================
    print("\n[3] 真值对比（召回 / IoU / 误剪）")
    grade = _grade(det, truth)
    rows = [[r["id"], r["type"], r["text"], f"{r['truth'][0]:.2f}–{r['truth'][1]:.2f}",
             (f"{r['cut'][0]:.2f}–{r['cut'][1]:.2f}" if r["cut"] else "—"),
             r["kind"] or "—", f"{r['iou']:.2f}", f"{r['voicing_cover']:.0%}"]
            for r in grade["rows"]]
    print(_fmt_table(rows, ["处", "类型", "作废文字", "真值应剪", "检出", "判类",
                            "IoU", "发声覆盖"]))
    recall_txt = "  ".join(f"{k} {v[0]}/{v[1]}" for k, v in grade["recall"].items())
    print(f"  召回：{recall_txt}   mean IoU {grade['mean_iou']:.2f}")
    print(f"  误剪：刀碰到有效正文发声 {grade['wrong_cut_seconds'] * 1000:.0f}ms "
          f"（{len(grade['wrong_cut_list'])} 处）")
    if grade["extra_cuts"]:
        print(f"  额外刀（与真值无关）：{grade['extra_cuts']}")
    if grade["pause_eaten"]:
        print(f"  越权剪正常长停顿：{grade['pause_eaten']}")
    add("detect.recall.retake", grade["recall"]["retake"][0] == grade["recall"]["retake"][1],
        f"{grade['recall']['retake'][0]}/{grade['recall']['retake'][1]}")
    add("detect.recall.false_start",
        grade["recall"]["false_start"][0] == grade["recall"]["false_start"][1],
        f"{grade['recall']['false_start'][0]}/{grade['recall']['false_start'][1]}")
    add("detect.recall.repeat", grade["recall"]["repeat"][0] == grade["recall"]["repeat"][1],
        f"{grade['recall']['repeat'][0]}/{grade['recall']['repeat'][1]}")
    add("detect.kind", all(r["kind_ok"] for r in grade["rows"]),
        "三类分类与真值一致" if all(r["kind_ok"] for r in grade["rows"]) else "分类不一致")
    add("detect.no_wrong_cut", grade["wrong_cut_seconds"] < 0.001,
        f"误剪正文 {grade['wrong_cut_seconds'] * 1000:.0f}ms")
    add("detect.no_extra_cut", not grade["extra_cuts"], f"额外刀 {len(grade['extra_cuts'])} 个")
    add("detect.no_pause_overreach", not grade["pause_eaten"],
        f"越权剪停顿 {len(grade['pause_eaten'])} 处")

    # ================= 4) build_edl()（cutter 同形状） =================
    print("\n[4] build_edl()：与 cutter 同形状 + word_map 语义")
    edl1 = build_edl(words0, script, duration=dur0, aligned=al0, audio=str(fx))
    n_in = len(words0)
    wm = edl1["word_map"]
    keys_ok = all(k in edl1 for k in ("cuts", "new_duration", "words", "word_map",
                                      "stats", "warnings", "source_duration"))
    wm_ok = (len(wm) == n_in and all(v is None or 0 <= v < len(edl1["words"]) for v in wm))
    last = -1
    for v in wm:
        if v is None:
            continue
        if v <= last:
            wm_mono = False
            break
        last = v
    else:
        wm_mono = True
    n_dropped = sum(1 for v in wm if v is None)
    n_deleted = len(edl1["deleted"])
    del_idx = {d["i"] for d in edl1["deleted"]}
    nones = {k for k, v in enumerate(wm) if v is None}
    missing = sorted(del_idx - nones)                  # 判成作废却没删掉
    extra = sorted(nones - del_idx)                    # 额外被删的（应整词落在刀里）

    def _inside_cut(w: dict) -> bool:
        return any(c["start"] - 0.005 <= float(w["start"]) and float(w["end"]) <= c["end"] + 0.005
                   for c in edl1["cuts"])

    extra_ok = all(_inside_cut(words0[k]) for k in extra)
    print(f"  cuts {len(edl1['cuts'])} 刀 / {edl1['source_duration']:.2f}s → "
          f"{edl1['new_duration']:.2f}s；words {n_in} → {len(edl1['words'])}"
          f"（word_map None {n_dropped} ≈ deleted {n_deleted}）")
    add("edl.shape", keys_ok, "字段与 cutter.build_edl 一致")
    add("edl.word_map", wm_ok and wm_mono, f"len={len(wm)} 单调={wm_mono}")
    add("edl.dropped", not missing and extra_ok,
        f"None {n_dropped}（判废 {n_deleted} + 整词落在刀里另删 {len(extra)}）；"
        f"该删没删 {len(missing)} 个")

    # ================= 5) 第一遍剪：落盘 + 样本级"不误剪" =================
    print("\n[5] 第一遍剪（重说）落盘 + 正文样本级核对")
    audio_mid = out / "pass1_retake_cut.wav"
    _cutter.apply_edl(str(fx), edl1, str(audio_mid))
    pcm, _ = _cutter._load_mono(str(fx))
    mid_pcm, mid_dur = _cutter._load_mono(str(audio_mid))
    cuts_t = [(c["start"], c["end"]) for c in edl1["cuts"]]
    worst, worst_key, tok = 0, "—", 0
    rows = []
    for clip in truth["clips"]:
        if clip["kind"] != "good":
            continue
        a, b = clip["voiced"][0][0], clip["voiced"][-1][1]
        d = _sample_diff(pcm, mid_pcm, a, b, cuts_t)
        tok += 1
        rows.append([clip["key"], clip["text"][:14],
                     f"{_cutter._map_time(a, cuts_t):.2f}", f"{d}"])
        if d > worst:
            worst, worst_key = d, clip["key"]
    print(_fmt_table(rows[:6], ["段", "文字", "剪后位置", "max|Δ|"]) + "\n  …（其余同理）")
    print(f"  有效正文 {tok} 段逐样本比：最大样本差 {worst}（{worst_key}）")
    aud1 = _word_audit(words0, edl1["words"], edl1["word_map"], pcm, mid_pcm, cuts_t)
    seg1 = _segment_audit(pcm, mid_pcm, cuts_t)
    print(f"  逐词审计（第一遍）：比对 {aud1['n']} 个保留词，max|Δ| = {aud1['worst']}"
          f"（{aud1['worst_text']}）；被刀口夹到词界、不参与比对的 {len(aud1['clipped'])} 个"
          f"（{aud1['clipped']}）")
    print(f"  段级审计（第一遍）：{seg1['segments']} 段（挖掉 5 刀后）max|Δ| = {seg1['worst']}")
    add("edl.no_eat_voiced", worst <= 2, f"正文逐样本 max|Δ|={worst}")
    add("edl.no_eat_word", aud1["worst"] <= 2,
        f"{aud1['n']} 个保留词逐样本 max|Δ|={aud1['worst']}")
    add("edl.cut_integrity", seg1["worst"] <= 2,
        f"{seg1['segments']} 段切后逐样本 max|Δ|={seg1['worst']}")
    add("edl.duration", abs(mid_dur - edl1["new_duration"]) < 0.02,
        f"落盘 {mid_dur:.3f}s vs EDL {edl1['new_duration']:.3f}s")

    # ================= 6) 时间轴审计（第二遍的输入） =================
    print("\n[6] 第一遍输出词表：单调 / 覆盖 / 与重识别对齐")
    r1 = _asr.transcribe(str(audio_mid), model=_asr.DEFAULT_MODEL)
    al1 = _asr.align(script, r1["words"], duration=r1["duration"]) if r1.get("ok") else []
    chk1 = _check_words(edl1["words"], edl1["new_duration"], "pass1.words")
    print(f"  单调={chk1['monotonic']} 落在[0,{edl1['new_duration']:.2f}]={chk1['in_range']} "
          f"首词起点 {chk1['head_gap']:.2f}s 末词离片尾 {chk1['tail_gap']:.2f}s "
          f"词数 {chk1['n_words']}")
    # 拿"真值里每段正文的位置"过一遍 _map_time，去剪后音频的重识别结果里找它
    hay = _asr.canon_text(r1.get("text") or "")
    char_time = []
    for w in r1["words"]:
        n = len(_asr.canon_text(w["text"]))
        for k in range(n):
            char_time.append(w["start"] + (w["end"] - w["start"]) * k / max(1, n))
    deltas = []
    cursor = 0          # 单调向后找：同一句在稿件/录音里出现多次时，按出现顺序配对
    for clip in truth["clips"]:
        if clip["kind"] != "good":
            continue
        needle = _asr.canon_text(clip["text"])
        pos = _locate(needle, hay[cursor:])
        if pos < 0:
            pos = _locate(needle, hay)
        else:
            pos += cursor
        if pos < 0 or pos >= len(char_time):
            continue
        cursor = pos + 1
        want = _cutter._map_time(clip["voiced"][0][0], cuts_t)
        deltas.append((clip["key"], round((char_time[pos] - want) * 1000)))
    dmax = max((abs(d) for _k, d in deltas), default=0)
    print("  真值位置 vs 剪后重识别位置偏差(ms)：" +
          ", ".join(f"{k}:{d:+d}" for k, d in deltas[:8]) + (" …" if len(deltas) > 8 else ""))
    add("timeline.monotonic", chk1["monotonic"] and chk1["in_range"],
        f"单调={chk1['monotonic']} in_range={chk1['in_range']}")
    add("timeline.coverage", chk1["head_gap"] < 0.5 and chk1["tail_gap"] < 1.5,
        f"头 {chk1['head_gap']:.2f}s / 尾 {chk1['tail_gap']:.2f}s")
    add("timeline.matches_audio", dmax <= 400,
        f"最大偏差 {dmax}ms（≤400ms；抖动来自重识别的单字词边界）")

    # ================= 7) 第二遍剪：停顿/口癖（cutter） =================
    print("\n[7] 第二遍剪（cutter 剪停顿/口癖）→ 再 ASR → CER")
    edl2 = _cutter.build_edl(edl1["words"], edl1["new_duration"], audio=str(audio_mid))
    print("  第二遍 cuts：" + ("无" if not edl2["cuts"] else ""))
    for c in edl2["cuts"]:
        print(f"    {c['start']:.2f}–{c['end']:.2f}  {c['reason']}")
    print(f"  第二遍 stats: {json.dumps(edl2['stats'], ensure_ascii=False)}")
    audio_final = out / "pass2_final.wav"
    _cutter.apply_edl(str(audio_mid), edl2, str(audio_final))
    chk2 = _check_words(edl2["words"], edl2["new_duration"], "pass2.words")
    print(f"  pass2.words 单调={chk2['monotonic']} 首词 {chk2['head_gap']:.2f}s "
          f"末词离片尾 {chk2['tail_gap']:.2f}s")
    add("pass2.timeline", chk2["monotonic"] and chk2["in_range"] and chk2["head_gap"] < 0.5,
        f"单调={chk2['monotonic']} head={chk2['head_gap']:.2f}s")

    # 第二遍是否吃掉了正文（真值正文发声在第二遍坐标里）
    final_pcm, final_dur = _cutter._load_mono(str(audio_final))
    cuts1 = [(c["start"], c["end"]) for c in edl1["cuts"]]
    cuts2 = [(c["start"], c["end"]) for c in edl2["cuts"]]

    def _map2(t: float) -> float:
        return _cutter._map_time(_cutter._map_time(t, cuts1), cuts2)

    aud2 = _word_audit(edl1["words"], edl2["words"], edl2["word_map"], mid_pcm, final_pcm,
                       cuts2)
    seg2 = _segment_audit(mid_pcm, final_pcm, cuts2)
    print(f"  逐词审计（第二遍）：比对 {aud2['n']} 个保留词，max|Δ| = {aud2['worst']}"
          f"（{aud2['worst_text']}）；被刀口夹到词界的 {len(aud2['clipped'])} 个")
    print(f"  段级审计（第二遍）：{seg2['segments']} 段 max|Δ| = {seg2['worst']}")
    # 第二遍的停顿刀会不会带走"字尾气声"（不属于字、cutter 自带 warning）
    tail_lost = 0.0
    for clip in truth["clips"]:
        if clip["kind"] != "good":
            continue
        a, b = clip["voiced"][0][0], clip["voiced"][-1][1]
        for c in cuts2:
            tail_lost += _overlap((c[0], c[1]),
                                  (_cutter._map_time(a, cuts1), _cutter._map_time(b, cuts1)))
    print(f"  第二遍停顿刀带走正文段的发声区（含字尾气声）合计 {tail_lost * 1000:.0f}ms"
          f" —— cutter 对这类低电平尾巴只告警、不平移，属它的既定行为；字本身用逐词审计")
    add("pass2.no_eat_word", aud2["worst"] <= 2,
        f"{aud2['n']} 个保留词逐样本 max|Δ|={aud2['worst']}")
    add("pass2.cut_integrity", seg2["worst"] <= 2,
        f"{seg2['segments']} 段切后逐样本 max|Δ|={seg2['worst']}")

    cer0 = _cer(script, r0.get("text") or "")
    cer1 = _cer(script, r1.get("text") or "")
    r2 = _asr.transcribe(str(audio_final), model=_asr.DEFAULT_MODEL)
    cer2 = _cer(script, r2.get("text") or "")
    print(f"  时长：原 {dur0:.2f}s → 剪重说 {mid_dur:.2f}s → 剪停顿 {final_dur:.2f}s")
    print(f"  CER：剪前 {cer0:.4f} → 只剪重说 {cer1:.4f} → 剪完 {cer2:.4f}")
    print(f"  剪完识别：{(r2.get('text') or '')[:120]}")
    add("e2e.cer_drop", cer2 < cer0 - 0.005, f"{cer0:.4f} → {cer2:.4f}")
    add("e2e.cer_pass1_drop", cer1 < cer0 - 0.005, f"{cer0:.4f} → {cer1:.4f}")

    # 单遍合并 vs 两遍：同一套刀合并成一次 apply_edl，落盘长度应当一致
    print("\n[8] 交叉验证：单遍合并（两波刀一次剪）vs 两遍剪")
    merged = {"cuts": [{"start": a, "end": b} for a, b in cuts1] +
                       [{"start": a, "end": b} for a, b in cuts2]}
    audio_merged = out / "merged_single_pass.wav"
    _cutter.apply_edl(str(fx), merged, str(audio_merged))
    _mp, merged_dur = _cutter._load_mono(str(audio_merged))
    d_mt = abs(final_dur - merged_dur)
    print(f"  两遍剪 {final_dur:.3f}s vs 单遍合并 {merged_dur:.3f}s（差 {d_mt * 1000:.0f}ms）")
    print("  差从哪来：第二遍的停顿刀是「在第一遍剪过的音频上」算的，刀口/保留边距"
          "与「在原音上算」天然不同；两遍剪才是接线方式（每遍各有 word_map）。")
    add("e2e.single_vs_two", d_mt < 0.50, f"差 {d_mt * 1000:.0f}ms（≤500ms，两遍才是接线方式）")

    # ================= 9) 真实项目：不该剪 =================
    print("\n[9] 真实项目音轨（没有重说 → 应当 0 刀）")
    real_dir = REPO / "projects" / "261127-真人录音验收-0b42"
    real_wav = real_dir / "audio" / "narration.wav"
    real_words_json = real_dir / "audio" / "words.json"
    real_script = real_dir / "script.txt"
    real = {"available": real_wav.is_file() and real_words_json.is_file()}
    if real["available"]:
        doc = json.loads(real_words_json.read_text(encoding="utf-8"))
        sc = real_script.read_text(encoding="utf-8") if real_script.is_file() else ""
        det_r = detect(doc["words"], sc, duration=float(doc.get("duration") or 0),
                       audio=str(real_wav))
        edl_r = build_edl(doc["words"], sc, duration=float(doc.get("duration") or 0),
                          audio=str(real_wav))
        real.update({"cuts": len(det_r["cuts"]), "seconds": det_r["stats"]["seconds"],
                     "words": len(doc["words"]), "notes": det_r["notes"][:6],
                     "word_map_none": sum(1 for v in edl_r["word_map"] if v is None)})
        print(f"  {real_wav.name} {doc.get('duration')}s / {len(doc['words'])} 词 → "
              f"{len(det_r['cuts'])} 刀 / -{det_r['stats']['seconds']:.2f}s")
        for c in det_r["cuts"]:
            print(f"    {c['start']:.2f}–{c['end']:.2f} {c['kind']} {c['text']}")
        add("real.no_cut", len(det_r["cuts"]) == 0, f"{len(det_r['cuts'])} 刀")
        add("real.word_map_identity", real["word_map_none"] == 0,
            f"None {real['word_map_none']} 个")
    else:
        print("  真实项目音频不存在 → 跳过")
        add("real.no_cut", False, "素材缺失")

    # ================= 10) 判据单元测试（合成词表，不依赖 ASR 噪声） =================
    print("\n[10] 判据单元测试（手搭词表 → 该剪的剪、该放的放）")
    unit = _unit_cases()
    rows = [[c["name"], c["expect"], c["got"], c["ok"] and "OK" or "NG",
             c["detail"]] for c in unit]
    print(_fmt_table(rows, ["用例", "期望", "实测", "", "细节"]))
    for c in unit:
        add(f"unit.{c['key']}", c["ok"], c["detail"])
    report["unit"] = unit

    # ================= 11) 边界用例 =================
    print("\n[11] 边界用例")
    edge_ok = True
    # (a) 空词表 / 空稿件
    d = detect([], script, duration=dur0, audio=str(fx))
    edge_ok &= d["cuts"] == []
    print(f"  空词表 → {len(d['cuts'])} 刀")
    # (b) 只有停顿没有重说：拿第一遍剪后的词表再跑一遍（幂等）
    d = detect(edl1["words"], script, duration=edl1["new_duration"], audio=str(audio_mid))
    idem = len(d["cuts"]) == 0
    print(f"  幂等（剪后词表再跑一遍）→ {len(d['cuts'])} 刀")
    # (c) 不给 audio：弱 guard 也必须给出同样的刀（边界保守）
    d2 = detect(words0, script, duration=dur0)
    strong = [(c["start"], c["end"]) for c in det["cuts"]]
    same = all(any(_overlap((c["start"], c["end"]), s) > 0.3 * (c["end"] - c["start"])
                   for s in strong) for c in d2["cuts"])
    print(f"  不给 audio（弱 guard）→ {len(d2['cuts'])} 刀，有 audio 时 {len(det['cuts'])} 刀"
          f"（弱模式的刀{'都能对上' if same else '有对不上的'}）")
    # (d) 稿件里本来就写了两遍（合法重复）→ 不剪
    dup_script = "我们研究研究这个问题。我们研究研究这个问题。"
    d3 = detect(words0, dup_script, duration=dur0, audio=str(fx))
    print(f"  稿件与录音不匹配的极端输入 → {len(d3['cuts'])} 刀（应 0，宁可不剪）")
    edge_ok &= idem and same and d3["cuts"] == []
    add("edge.idempotent", idem, "剪后词表再跑 → 0 刀")
    add("edge.weak_guard", same,
        f"弱 guard {len(d2['cuts'])} 刀 ⊆ 有 audio {len(det['cuts'])} 刀（没音频会少剪，不会多剪）")
    add("edge.mismatched_script", d3["cuts"] == [], f"{len(d3['cuts'])} 刀")

    # ================= 汇总 =================
    report.update({
        "detect": {"cuts": det["cuts"], "stats": det["stats"], "notes": det["notes"]},
        "grade": grade,
        "edl": {"cuts": edl1["cuts"], "new_duration": edl1["new_duration"],
                "word_map_none": n_dropped, "words": len(edl1["words"]),
                "stats": edl1["stats"]},
        "timeline": {"pass1": chk1, "pass2": chk2, "pass1_vs_realign_max_ms": dmax},
        "e2e": {"duration": [dur0, mid_dur, final_dur],
                "cer": {"before": round(cer0, 4), "pass1": round(cer1, 4),
                        "after": round(cer2, 4)},
                "pass1_cuts": edl1["cuts"], "pass2_cuts": edl2["cuts"],
                "merged_single_pass_duration": round(merged_dur, 3),
                "texts": {"before": r0.get("text"), "after": r2.get("text")}},
        "real": real,
        "checks": checks,
        "elapsed": round(time.time() - t_all, 2),
    })
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                     encoding="utf-8")
    ok = all(c["ok"] for c in checks)
    print("\n" + "=" * 78)
    for c in checks:
        print(f"  {'PASS' if c['ok'] else 'FAIL'}  {c['name']}")
    print(f"自检结论：{'PASS' if ok else 'FAIL'}"
          f"（{sum(1 for c in checks if c['ok'])}/{len(checks)} 项，{report['elapsed']}s）")
    print(f"产物目录：{out}")
    print(f"报告：{out / 'report.json'}")
    return 0 if ok else 1


# ═══════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="重说/半截起句/连续重复 检测")
    ap.add_argument("--selftest", action="store_true", help="跑完整自检（造录音→检测→真值→两遍剪）")
    ap.add_argument("--audio", help="音频路径（强烈建议给，边界靠能量包络）")
    ap.add_argument("--words", help="ASR 词表 json：[{text,start,end}] 或 words.json 全文")
    ap.add_argument("--script", help="稿件 txt")
    ap.add_argument("--duration", type=float, default=None)
    ap.add_argument("--out", help="把 build_edl 的结果写到这个 json")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    global VERBOSE
    if args.quiet:
        VERBOSE = False
    if args.selftest:
        return selftest()
    if not (args.words and args.script):
        ap.print_help()
        return 2
    doc = json.loads(Path(args.words).read_text(encoding="utf-8"))
    if isinstance(doc, dict) and "words" not in doc:
        print(f"{args.words} 里没有 words 字段（要 ASR 词表，不是别的东西）", file=sys.stderr)
        return 2
    dur = args.duration if args.duration is not None else (
        doc.get("duration") if isinstance(doc, dict) else None)
    script = Path(args.script).read_text(encoding="utf-8")
    edl = build_edl(doc, script, duration=dur, audio=args.audio)
    print(json.dumps({"cuts": edl["cuts"], "new_duration": edl["new_duration"],
                      "stats": edl["stats"]}, ensure_ascii=False, indent=1))
    if args.out:
        Path(args.out).write_text(json.dumps(edl, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
        print(f"→ {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
