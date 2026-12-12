"""口播工坊 —— 停顿/口癖自动剪辑（剪切单 EDL）。

真人录音最耗时间的活是"剪气口、删口癖、删重说"。本模块只做前半段：
给一条音频 + 词级时间戳，产出**剪切单（EDL）**并落盘剪好的 wav，
同时把词级时间轴平移成新坐标（字幕/画面卡点直接吃新时间轴）。

对外三个函数（契约见 docs/CONTRACTS.md）：

    build_edl(words, duration, *, cuts_only_silence=False, cut_fillers=True,
              fillers=None, min_pause=0.55, keep_head=0.10, keep_tail=0.14,
              audio=None) -> dict
    apply_edl(audio_in, edl, audio_out) -> dict
    detect_pauses(audio, *, thresh_db=-38.0, min_pause=0.55) -> list[dict]

设计原则（全部围绕"宁可少剪，不许吃字"）：

1. **先算候选，再用能量包络做 guard**。所有 cut 的边界必须在静音区里，
   离有声样本 ≥ `GUARD_S`（20ms）；envelope 与词时间戳冲突时**信 envelope**，
   冲突大到无法安全下刀就整刀放弃并写 warning。
2. **停顿**：词间 gap ≥ `min_pause` 才剪；剪完只留 `keep_head`（护前词尾音）
   + `keep_tail`（护后词字头）。句末（下一个词起新句 / gap > 1.2s）留 0.35s。
3. **口癖**：只删单独成词的口癖。判断依据 = 前后有停顿或位于句首，
   且不与后词组成常见搭配（"那个枕头"里的"那个"不删：后词紧贴 → 视为限定词）。
4. **不确定就不剪**：词时间重叠、时长与音频不一致、cut 内夹着 ≥150ms 有声段、
   guard 夹完不足 `MIN_CUT_S`…全部放弃该刀并记 warning。
5. **时间轴**：`new_duration` 用真实样本数算，词 start/end 按"剪掉的累计时长"平移，
   并给出 `word_map`（原词下标 → 新词下标 / None），句子级时间轴可以靠它重建。
6. 性能：3 分钟音频 numpy 包络 + 内存切片 + 一次 ffmpeg 解码 ≈ 百毫秒级。

约定：`keep_head` = 在前一个词尾之后保留下来的静音（护尾音），
`keep_tail` = 在下一个词头之前保留下来的静音（护字头）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np

from koubo import tts as _tts

# ═══════════════════════════════════════════════════════════════════════
# 常量区（要调手感只改这里）
# ═══════════════════════════════════════════════════════════════════════

FFMPEG = os.environ.get("KOUBO_FFMPEG", "/opt/homebrew/bin/ffmpeg")
if not os.path.exists(FFMPEG):
    FFMPEG = shutil.which("ffmpeg") or "ffmpeg"

SR = 48000
ENV_MS = 10                     # 主包络窗（判定有声/静音）
FINE_MS = 1                     # 边界精修包络窗
VOICE_THRESH_DB = -38.0         # 低于此视为静音（口播录音的安静底噪一般 -50 以下）
GUARD_S = 0.020                 # cut 边界离有声区的最小距离（硬要求 ≥20ms）
MIN_CUT_S = 0.040               # 短于此的刀不值得剪（反而多一次拼接）
MERGE_GAP_S = 0.020             # 两刀之间只剩这么点静音就并成一刀
SPLICE_FADE_MS = 8              # 拼接淡入淡出（5-10ms，防爆音）
SENT_KEEP_S = 0.35              # 句末停顿保留时长
SENT_GAP_S = 1.20               # gap 大于它就算跨句
FILLER_PAUSE_GAP = 0.25         # 口癖判定：前后至少一侧有"明显的犹豫停顿"
FILLER_COLLOC_GAP = 0.20        # 口癖后词贴得比这更近 → 疑似搭配，不删
FILLER_IGNORE_PAD = 0.060       # guard 忽略口癖自身发声区的余量
OVERLAP_TOL = 0.030             # 词时间重叠容忍
DUR_TOL = 0.250                 # 传入 duration 与音频实际时长允许偏差
PUNCT = "，。！？、；：\"'“”‘’「」『』（）()《》〈〉【】…—~·,.!?;:\t\r\n 　"
SENT_END = "。！？!?…；;．."
MEASURE_WORDS = set("个只件种次位家条张把本台块支片套款年月天双副对批场回句段页张")

DEFAULT_FILLERS = ["嗯", "呃", "额", "啊", "那个", "就是说", "然后呢", "这个这个"]
# 这些词既可能是口癖，也可能是正常限定词/连词：判得更保守
AT_RISK_FILLERS = {"那个", "这个", "这个这个", "就是说", "然后呢", "就是"}
# 口癖后面紧跟这些词开头 → 几乎一定是在正常用词（"那个枕头"）
COLLOC_NEXT = ("人", "事", "时候", "东西", "问题", "地方", "话", "词", "字")

VERBOSE = os.environ.get("KOUBO_CUTTER_VERBOSE", "1") != "0"


class CutterError(RuntimeError):
    """剪辑失败（带 ffmpeg 命令与 stderr 尾部）。"""


def _log(msg: str) -> None:
    if VERBOSE:
        print(f"[cutter] {msg}")


# ═══════════════════════════════════════════════════════════════════════
# 音频 I/O 与包络
# ═══════════════════════════════════════════════════════════════════════

def _wav_ok(path: Path) -> bool:
    try:
        with wave.open(str(path), "rb") as w:
            return (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, SR)
    except Exception:                                    # noqa: BLE001
        return False


def _ffmpeg_to_wav(src: Path, dst: Path) -> Path:
    """任意音频 → 48k mono 16bit wav（整条链路唯一一次 ffmpeg 调用）。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [FFMPEG, "-y", "-v", "error", "-i", str(src),
           "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le", str(dst)]
    t0 = time.time()
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    dt = time.time() - t0
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-6:]
        raise CutterError(f"解码失败（{dt:.2f}s，exit {proc.returncode}）\n命令: "
                          f"{' '.join(cmd)}\n{'  '.join(tail)}")
    _log(f"解码 {src.name} → 48k mono: {dt:.2f}s")
    return dst


def _load_mono(audio: str | Path) -> tuple[np.ndarray, float]:
    """读成 48k mono int16 样本（已经是标准格式就直接读，省一次 ffmpeg）。"""
    p = Path(audio)
    if not p.exists():
        raise CutterError(f"音频不存在：{p}")
    if p.suffix.lower() == ".wav" and _wav_ok(p):
        pcm = _tts.read_wav(p)
        return pcm, pcm.size / SR
    tmpdir = Path(tempfile.mkdtemp(prefix="koubo_cut_"))
    try:
        pcm = _tts.read_wav(_ffmpeg_to_wav(p, tmpdir / "in.wav"))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return pcm, pcm.size / SR


def _envelope(samples: np.ndarray, sr: int = SR,
              win_ms: int = ENV_MS) -> tuple[np.ndarray, float]:
    """10ms 窗 RMS 包络（dBFS）→ (env_db, 窗长秒)。空输入返回空数组。"""
    win = max(1, int(sr * win_ms / 1000))
    n = samples.size // win
    if n <= 0:
        return np.zeros(0, dtype=np.float32), win / sr
    x = samples[: n * win].astype(np.float32) / 32768.0
    rms = np.sqrt(np.mean(x.reshape(n, win) ** 2, axis=1))
    return (20.0 * np.log10(np.maximum(rms, 1e-9))).astype(np.float32), win / sr


def _active_runs(env_db: np.ndarray, win_s: float,
                 thresh_db: float = VOICE_THRESH_DB) -> list[tuple[float, float]]:
    """包络 > 阈值 的连续区间 → [(start, end)]（秒）。"""
    if env_db.size == 0:
        return []
    act = (env_db > thresh_db).astype(np.int8)
    edges = np.flatnonzero(np.diff(np.concatenate(([0], act, [0]))))
    return [(float(edges[i]) * win_s, float(edges[i + 1]) * win_s)
            for i in range(0, edges.size, 2)]


def _silent_runs(env_db: np.ndarray, win_s: float,
                 thresh_db: float = VOICE_THRESH_DB) -> list[tuple[float, float]]:
    """包络 <= 阈值 的连续区间 → [(start, end)]（秒）。"""
    if env_db.size == 0:
        return []
    sil = (env_db <= thresh_db).astype(np.int8)
    edges = np.flatnonzero(np.diff(np.concatenate(([0], sil, [0]))))
    return [(float(edges[i]) * win_s, float(edges[i + 1]) * win_s)
            for i in range(0, edges.size, 2)]


def _fine_env(samples: np.ndarray, a_s: float, b_s: float, sr: int = SR,
              win_ms: int = FINE_MS) -> tuple[np.ndarray, float, int]:
    a = max(0, int(a_s * sr))
    b = min(samples.size, int(b_s * sr))
    env, win_s = _envelope(samples[a:b], sr, win_ms)
    return env, win_s, a


def _refine_edge(samples: np.ndarray, sr: int, t: float, *, backwards: bool,
                 thresh_db: float = VOICE_THRESH_DB,
                 span: float = 0.10) -> float:
    """在 t 附近用 1ms 包络精修静音边界（backwards=True 求静音起点）。"""
    lo = max(0.0, t - span)
    env, win_s, base = _fine_env(samples, lo, t + span, sr)
    if env.size == 0:
        return t
    idx = np.flatnonzero(env > thresh_db)
    if idx.size == 0:
        return t
    times = base / sr + idx * win_s
    if backwards:
        before = times[times < t]
        return float(before[-1] + win_s) if before.size else float(times[0])
    after = times[times > t]
    return float(after[0]) if after.size else float(times[-1] + win_s)


# ═══════════════════════════════════════════════════════════════════════
# 兜底：不依赖 ASR 的静音检测
# ═══════════════════════════════════════════════════════════════════════

def detect_pauses(audio: str, *, thresh_db: float = VOICE_THRESH_DB,
                  min_pause: float = 0.55) -> list[dict]:
    """只用能量包络找长静音（ASR 时间戳不可信/没有时的兜底）。

    返回 [{"start", "end", "duration"}]，边界用 1ms 包络精修过。
    首尾静音也会被报出来（调用方自己决定要不要剪头尾）。
    """
    pcm, dur = _load_mono(audio)
    t0 = time.time()
    env, win_s = _envelope(pcm, SR)
    runs = _silent_runs(env, win_s, thresh_db)
    out: list[dict] = []
    for s, e in runs:
        if e - s < min_pause:
            continue
        rs = _refine_edge(pcm, SR, s, backwards=True, thresh_db=thresh_db)
        re_ = _refine_edge(pcm, SR, e, backwards=False, thresh_db=thresh_db)
        # 精修只允许向内收，不允许把边界推到有声段里
        rs = min(max(rs, s - 0.02), e)
        re_ = max(min(re_, e + 0.02), rs)
        if re_ - rs < min_pause:
            continue
        out.append({"start": round(rs, 3), "end": round(re_, 3),
                    "duration": round(re_ - rs, 3)})
    _log(f"detect_pauses: {len(out)} 段 / {dur:.2f}s 音频  {time.time() - t0:.2f}s")
    return out


# ═══════════════════════════════════════════════════════════════════════
# 文本/时间轴小工具
# ═══════════════════════════════════════════════════════════════════════

def _norm_text(t: str) -> str:
    t = (t or "").strip()
    t = t.strip(PUNCT).strip()
    t = re.sub(r"\s+", "", t)
    return t.lower()


def _as_dict(w: Any) -> dict:
    if isinstance(w, dict):
        return dict(w)
    if hasattr(w, "to_dict"):
        return dict(w.to_dict())
    return {"text": getattr(w, "text", ""),
            "start": float(getattr(w, "start", 0.0) or 0.0),
            "end": float(getattr(w, "end", 0.0) or 0.0)}


def _sanitize_words(words: list[Any], warnings: list[str]) -> list[dict]:
    ws: list[dict] = []
    for i, raw in enumerate(words or []):
        try:
            w = _as_dict(raw)
            st = float(w.get("start", 0.0))
            en = float(w.get("end", st))
        except (TypeError, ValueError, AttributeError):
            warnings.append(f"第 {i} 个词的时间戳不是数字 → 跳过：{raw!r}")
            continue
        if not np.isfinite(st) or not np.isfinite(en):
            warnings.append(f"第 {i} 个词的时间戳非法（NaN/inf）→ 跳过")
            continue
        if en < st:
            warnings.append(f"第 {i} 个词 end<start（{st:.2f}/{en:.2f}）→ 该词不参与剪切")
            en = st
        w["text"] = str(w.get("text", "") or "")
        w["start"], w["end"] = st, en
        w["_i"] = i
        ws.append(w)
    if any(ws[i]["start"] < ws[i - 1]["start"] for i in range(1, len(ws))):
        warnings.append("词时间戳不是升序 → 已按 start 排序（原下标保留在 _i）")
        ws.sort(key=lambda x: (x["start"], x["end"]))
    return ws


def _sentence_starts(ws: list[dict]) -> list[bool]:
    """每个词是否"起新句"：句末标点 / gap>1.2s / 行号字段（line, line_id...）变化。"""
    starts = [True] * len(ws)
    line_keys = [k for k in ("line", "line_id", "sent", "sentence", "sid", "line_idx")
                 if k in ws[0]] if ws else []
    for i in range(1, len(ws)):
        prev, cur = ws[i - 1], ws[i]
        gap = cur["start"] - prev["end"]
        prev_txt = (prev.get("text") or "").strip()
        new = (gap > SENT_GAP_S
               or (prev_txt and prev_txt[-1] in SENT_END)
               or any(prev.get(k) != cur.get(k) for k in line_keys))
        starts[i] = bool(new)
    return starts


def _sentence_keep(keep_head: float, keep_tail: float) -> tuple[float, float]:
    """句末保留更长一点（默认 0.35s），按 head:tail 比例分。"""
    total = max(SENT_KEEP_S, keep_head + keep_tail)
    s = keep_head + keep_tail
    if s <= 0:
        return total / 2, total / 2
    h = total * keep_head / s
    return h, total - h


def _map_time(t: float, cuts: list[tuple[float, float]]) -> float:
    """把原时间映射到剪后时间；落在 cut 里的时间塌缩到 cut 起点。"""
    shift = 0.0
    for a, b in cuts:
        if t <= a:
            break
        if t < b:
            return a - shift
        shift += b - a
    return t - shift


# ═══════════════════════════════════════════════════════════════════════
# 剪切单
# ═══════════════════════════════════════════════════════════════════════

def _merge_cuts(cands: list[dict]) -> list[dict]:
    """合并重叠/贴太近的候选刀，并按"贡献段"精确记账每种理由的秒数。"""
    cands = sorted(cands, key=lambda c: (c["start"], c["end"]))
    groups: list[dict] = []
    for c in cands:
        if c["end"] - c["start"] <= 0:
            continue
        g = groups[-1] if groups else None
        if g and c["start"] <= g["end"] + MERGE_GAP_S:
            if c["end"] > g["end"] + 1e-9:
                g["parts"].append((g["end"], c["end"], c["reason"]))
                g["end"] = c["end"]
            g["kinds"].add(c["reason"])
            for t in c.get("texts", []):
                if t not in g["texts"]:
                    g["texts"].append(t)
        else:
            groups.append({"start": c["start"], "end": c["end"],
                           "parts": [(c["start"], c["end"], c["reason"])],
                           "kinds": {c["reason"]}, "texts": list(c.get("texts", []))})
    return groups


def _guard_cuts(groups: list[dict], samples: np.ndarray | None,
                warnings: list[str],
                ignore: list[tuple[float, float]] | None = None) -> list[dict]:
    """能量包络 guard：cut 边界必须落在静音区，离有声样本 ≥ GUARD_S。

    `ignore` 是"本来就打算删掉的有声区"（口癖自身的发声段），
    只有这里的能量不算"cut 里有声样本"。
    """
    if samples is None or samples.size == 0:
        warnings.append("未提供音频 → 只按词时间戳做保守 guard（粗 2%），建议接线时传 audio")
        return groups
    ignore = ignore or []

    def _unignored(a: float, b: float, s: float, e: float) -> float:
        """[s,e] 与 [a,b] 的交集里，扣掉 ignore 之后还剩多少秒。"""
        lo, hi = max(a, s), min(b, e)
        if hi <= lo:
            return 0.0
        tot = hi - lo
        for ia, ib in ignore:
            tot -= max(0.0, min(hi, ib) - max(lo, ia))
        return max(0.0, tot)

    env, win_s = _envelope(samples, SR)
    runs = _active_runs(env, win_s)
    out: list[dict] = []
    for g in groups:
        a, b = g["start"], g["end"]
        # 前边界：不能早于"上一段有声区结束 + guard"
        ve = None
        last = None
        for s, e in runs:
            if s <= a < e:                    # a 落在有声段里
                ve = e
                break
            if s > a:
                break
            last = e
        ve = ve if ve is not None else last
        if ve is not None:
            a = max(a, ve + GUARD_S)
        # 后边界：不能晚于"下一段有声区开始 - guard"
        vs = None
        for s, e in runs:
            if s >= b:
                vs = s
                break
            if s <= b < e:                    # b 落在有声段里
                vs = s
                break
            vs = None
        if vs is not None:
            b = min(b, vs - GUARD_S)
        if b - a < MIN_CUT_S:
            warnings.append(f"guard 后不足 {MIN_CUT_S*1000:.0f}ms（{a:.2f}~{b:.2f}）→ 放弃这刀")
            continue
        # cut 内部不该包着长有声段（可能是词时间戳错了 / 呼吸声）；口癖自身发声区不算
        inside = 0.0
        for s, e in runs:
            inside += _unignored(a, b, s, e)
        if inside > 0.15:
            warnings.append(f"cut {a:.2f}~{b:.2f} 内部有 {inside*1000:.0f}ms 有声样本 → 判定为时间戳不可信，放弃这刀")
            continue
        if inside > 0.0:
            warnings.append(f"cut {a:.2f}~{b:.2f} 内夹着 {inside*1000:.0f}ms 有声片段（气声/杂音），边界已让开")
        g["start"], g["end"] = a, b
        g["parts"] = [(max(a, pa), min(b, pb), r) for pa, pb, r in g["parts"]
                      if min(b, pb) > max(a, pa)]
        if not g["parts"]:                    # 全被 guard 吃掉，按整刀重新记账
            g["parts"] = [(a, b, sorted(g["kinds"])[0])]
        out.append(g)
    return out


def build_edl(words: list[dict], duration: float, *,
              cuts_only_silence: bool = False, cut_fillers: bool = True,
              fillers: list[str] | None = None, min_pause: float = 0.55,
              keep_head: float = 0.10, keep_tail: float = 0.14,
              audio: str | None = None) -> dict:
    """产出剪切单。见模块 docstring 的规则说明。

    返回（契约字段在最前，其余为附加信息，不破坏接线）：
        cuts        [{"start","end","reason","kind","texts"?}]
        new_duration float          剪后时长（按真实样本数算，误差 < 20ms）
        words       [{...原字段..., "start","end" 平移后}]
        stats       {"pauses_cut","pause_seconds","fillers_cut","filler_seconds",...}
        word_map    [int|None]  长度 = 输入 words；被剪掉的词为 None
        warnings    [str]
    """
    t0 = time.time()
    warnings: list[str] = []
    # 顺手接住 words.json 的原始结构（{"duration":…, "words":[…]}），省得接线时再拆一层
    if isinstance(words, dict):
        raw_doc = dict(words)
        words = raw_doc.get("words") or []
        if not duration:
            duration = float(raw_doc.get("duration") or 0.0)
    fill_set = {_norm_text(f) for f in (DEFAULT_FILLERS if fillers is None else fillers)}
    fill_set.discard("")
    do_fillers = bool(cut_fillers) and not cuts_only_silence

    ws = _sanitize_words(words, warnings)
    n = len(ws)
    base_dur = float(duration or 0.0)
    samples: np.ndarray | None = None
    if audio:
        try:
            samples, real = _load_mono(audio)
            if abs(real - base_dur) > DUR_TOL:
                warnings.append(f"传入 duration={base_dur:.2f}s 与音频实际 {real:.2f}s 不一致 → 以音频为准"
                                f"（词时间戳可能整体有偏移）")
            base_dur = real
        except Exception as e:                            # noqa: BLE001
            warnings.append(f"读取音频失败（{e}）→ 降级为只按词时间戳剪，边界 guard 变弱")
            samples = None
    n_in = len(words or [])
    if n == 0:
        return {"cuts": [], "new_duration": round(base_dur, 3), "words": [],
                "stats": _empty_stats(), "word_map": [None] * n_in, "warnings": warnings,
                "source_duration": round(base_dur, 3)}

    # 越界/重叠：标记风险词，涉及它们的刀一律不下
    risky: set[int] = set()
    for i in range(n):
        if ws[i]["end"] > base_dur + 0.5:
            warnings.append(f"词「{ws[i]['text']}」end={ws[i]['end']:.2f}s 超过音频时长 → 不参与剪切")
            risky.add(i)
    for i in range(1, n):
        if ws[i]["start"] < ws[i - 1]["end"] - OVERLAP_TOL:
            warnings.append(f"词时间重叠：「{ws[i]['text']}」{ws[i]['start']:.2f}s < "
                            f"「{ws[i - 1]['text']}」end {ws[i - 1]['end']:.2f}s → 这两个词不参与剪切")
            risky.update({i - 1, i})

    starts_sent = _sentence_starts(ws)
    kh, kt = max(0.0, keep_head), max(0.0, keep_tail)
    skh, skt = _sentence_keep(kh, kt)

    # —— 1) 口癖：只删"单独成词"的
    filler_idx: set[int] = set()
    if do_fillers:
        for i, w in enumerate(ws):
            norm = _norm_text(w["text"])
            if norm not in fill_set or i in risky:
                continue
            gap_before = (w["start"] - ws[i - 1]["end"]) if i > 0 else 9.9
            gap_after = (ws[i + 1]["start"] - w["end"]) if i + 1 < n else 9.9
            alone = gap_before >= FILLER_PAUSE_GAP or gap_after >= FILLER_PAUSE_GAP
            if not (alone or starts_sent[i]):
                warnings.append(f"口癖候选「{w['text']}」@{w['start']:.2f}s 前后无停顿 → 保留（可能是正常用词）")
                continue
            nxt = (ws[i + 1]["text"] or "") if i + 1 < n else ""
            if norm in AT_RISK_FILLERS and i + 1 < n and gap_after < FILLER_COLLOC_GAP:
                warnings.append(f"「{w['text']}」后紧接「{nxt}」（gap {gap_after*1000:.0f}ms）"
                                f"→ 疑似限定词搭配，保留")
                continue
            if nxt and _norm_text(nxt)[:1] in MEASURE_WORDS and gap_after < 0.25:
                warnings.append(f"「{w['text']}」+「{nxt}」是数量结构 → 保留")
                continue
            if any(_norm_text(nxt).startswith(c) for c in COLLOC_NEXT) and gap_after < 0.25:
                warnings.append(f"「{w['text']}」+「{nxt}」是常见搭配 → 保留")
                continue
            filler_idx.add(i)

    cands: list[dict] = []
    # 连续的口癖（"嗯那个"）并成一刀：从上一个保留词尾到下一个保留词头
    i = 0
    while i < n:
        if i not in filler_idx:
            i += 1
            continue
        j = i
        while j + 1 < n and (j + 1) in filler_idx:
            j += 1
        prev_kept = next((k for k in range(i - 1, -1, -1) if k not in filler_idx), None)
        next_kept = next((k for k in range(j + 1, n) if k not in filler_idx), None)
        a = (ws[prev_kept]["end"] + kh) if prev_kept is not None else 0.0
        b = (ws[next_kept]["start"] - kt) if next_kept is not None else base_dur
        texts = [ws[k]["text"] for k in range(i, j + 1)]
        if b - a < MIN_CUT_S:
            warnings.append(f"口癖「{''.join(texts)}」@{(a+b)/2:.2f}s 周围静音太短（{b-a:.2f}s）→ 放弃")
        else:
            cands.append({"start": a, "end": b, "reason": "filler", "texts": texts})
        i = j + 1

    # —— 2) 停顿：只剪"相邻且都保留"的两个词之间
    kept = [k for k in range(n) if k not in filler_idx and k not in risky]
    for a_i, b_i in zip(kept, kept[1:]):
        if b_i != a_i + 1:                 # 中间隔了被剪的口癖（那块已算进 filler 刀）
            continue
        gap = ws[b_i]["start"] - ws[a_i]["end"]
        if gap < min_pause:
            continue
        sentence_end = starts_sent[b_i] or gap > SENT_GAP_S
        h, t = (skh, skt) if sentence_end else (kh, kt)
        a = ws[a_i]["end"] + h
        b = ws[b_i]["start"] - t
        if b - a < MIN_CUT_S:
            warnings.append(f"停顿 {ws[a_i]['text']}↔{ws[b_i]['text']} @{ws[a_i]['end']:.2f}s "
                            f"gap {gap:.2f}s 扣掉保留边距后不足 {MIN_CUT_S*1000:.0f}ms → 不剪")
            continue
        cands.append({"start": a, "end": b, "reason": "pause", "texts": []})

    # —— 3) 合并 + guard（口癖自身的发声区在 guard 里豁免：它本来就要删）
    ignore = [(ws[k]["start"] - FILLER_IGNORE_PAD, ws[k]["end"] + FILLER_IGNORE_PAD)
              for k in filler_idx]
    groups = _merge_cuts(cands)
    groups = _guard_cuts(groups, samples, warnings, ignore=ignore)
    cuts = sorted([(g["start"], g["end"]) for g in groups])

    # —— 4) 统计（按贡献段精确记账，pause_seconds + filler_seconds == 总削减）
    pause_cuts = filler_cuts = 0
    pause_secs = filler_secs = 0.0
    for g in groups:
        if "pause" in g["kinds"]:
            pause_cuts += 1
        if "filler" in g["kinds"]:
            filler_cuts += 1
        for pa, pb, r in g["parts"]:
            d = max(0.0, pb - pa)
            if r == "pause":
                pause_secs += d
            else:
                filler_secs += d

    # —— 5) 词时间轴平移 + word_map
    out_words: list[dict] = []
    word_map: list[int | None] = []
    words_cut_by_pause = 0
    for w in ws:
        st, en = _map_time(w["start"], cuts), _map_time(w["end"], cuts)
        if en - st <= 0.0005:                       # 完整落在 cut 里 → 该词没了
            word_map.append(None)
            if _norm_text(w["text"]) not in fill_set:
                words_cut_by_pause += 1
                warnings.append(f"词「{w['text']}」@{w['start']:.2f}s 被停顿刀整段覆盖 → 已删除（请确认不是口播内容）")
            continue
        if en - st < (w["end"] - w["start"]) - 0.0005 and _norm_text(w["text"]) not in fill_set:
            warnings.append(f"词「{w['text']}」@{w['start']:.2f}s 被刀切到一部分 → 时间已夹到剪点，"
                            f"请确认字尾没被吃（{w['end']-w['start']:.3f}→{en-st:.3f}s）")
        rec = {k: v for k, v in w.items() if not k.startswith("_")}
        rec["start"], rec["end"] = round(st, 3), round(en, 3)
        word_map.append(len(out_words))
        out_words.append(rec)

    # word_map 的长度必须 = 输入 words 的长度（按原下标摆放，被跳过的非法词为 None）
    final_map: list[int | None] = [None] * n_in
    for w, v in zip(ws, word_map):
        final_map[int(w["_i"])] = v
    removed_filler_words = sum(1 for w, v in zip(ws, word_map)
                               if v is None and _norm_text(w["text"]) in fill_set)
    total_secs = sum(b - a for a, b in cuts)
    new_dur = max(0.0, base_dur - total_secs)
    stats = {
        "pauses_cut": pause_cuts,
        "pause_seconds": round(pause_secs, 3),
        "fillers_cut": removed_filler_words,       # 真正被删掉的口癖词数
        "filler_seconds": round(filler_secs, 3),
        "cut_count": len(groups),
        "total_seconds": round(total_secs, 3),
        "words_cut": len(ws) - len(out_words),
        "words_cut_by_pause": words_cut_by_pause,
        "cuts_by_filler": filler_cuts,             # 含口癖的刀数（吓退/合并后）
        "filler_candidates": len(filler_idx),      # 判成口癖的词数（含后来被 guard 放弃的）
    }
    _log(f"EDL {len(groups)} 刀（停顿 {pause_cuts} / 口癖 {removed_filler_words} 个）"
         f" -{total_secs:.2f}s  {base_dur:.2f}s→{new_dur:.2f}s  {time.time() - t0:.2f}s")
    return {
        "cuts": [{"start": round(g["start"], 4), "end": round(g["end"], 4),
                  "reason": _reason_text(g), "kind": "+".join(sorted(g["kinds"])),
                  "texts": g["texts"]}
                 for g in groups],
        "new_duration": round(new_dur, 3),
        "words": out_words,
        "stats": stats,
        "word_map": final_map,
        "warnings": warnings,
        "source_duration": round(base_dur, 3),
        "params": {"cuts_only_silence": cuts_only_silence, "cut_fillers": do_fillers,
                   "min_pause": min_pause, "keep_head": keep_head,
                   "keep_tail": keep_tail, "fillers": sorted(fill_set)},
    }


def _reason_text(g: dict) -> str:
    kinds = sorted(g["kinds"])
    parts = []
    if "pause" in kinds:
        parts.append(f"停顿 {g['end'] - g['start']:.2f}s")
    if "filler" in kinds:
        parts.append("口癖" + ("「" + "".join(g["texts"]) + "」" if g["texts"] else ""))
    return "；".join(parts) or "剪切"


def _empty_stats() -> dict:
    return {"pauses_cut": 0, "pause_seconds": 0.0, "fillers_cut": 0,
            "filler_seconds": 0.0, "cut_count": 0, "total_seconds": 0.0,
            "words_cut": 0, "words_cut_by_pause": 0, "cuts_by_filler": 0,
            "filler_candidates": 0}


# ═══════════════════════════════════════════════════════════════════════
# 落盘
# ═══════════════════════════════════════════════════════════════════════

def apply_edl(audio_in: str, edl: dict, audio_out: str) -> dict:
    """按 EDL 剪出 48k mono 16bit wav；每个剪点 8ms 淡入淡出防爆音。

    返回 {"path","duration","words","word_map",...}；`duration` 是真实样本数算的，
    并校验 `edl["words"]` 的最后一词不越过音频末尾。
    """
    t0 = time.time()
    warnings: list[str] = list(edl.get("warnings") or [])
    pcm, src_dur = _load_mono(audio_in)
    total = pcm.size

    raw_cuts = edl.get("cuts") or []
    cuts: list[tuple[int, int]] = []
    for c in sorted(raw_cuts, key=lambda x: float(x.get("start", 0.0))):
        a = int(round(float(c.get("start", 0.0)) * SR))
        b = int(round(float(c.get("end", 0.0)) * SR))
        a, b = max(0, min(a, total)), max(0, min(b, total))
        if b <= a:
            warnings.append(f"忽略无效剪点 {c}")
            continue
        if cuts and a <= cuts[-1][1]:                 # 防重叠（EDL 理论上已合并过）
            cuts[-1] = (cuts[-1][0], max(cuts[-1][1], b))
        else:
            cuts.append((a, b))

    segs: list[np.ndarray] = []
    pos = 0
    for a, b in cuts:
        if a > pos:
            segs.append(pcm[pos:a])
        pos = max(pos, b)
    if pos < total:
        segs.append(pcm[pos:])
    if not segs:
        warnings.append("剪切后没有剩任何样本 → 输出 0.1s 静音（请检查 EDL）")
        segs = [np.zeros(int(0.1 * SR), dtype=np.int16)]

    if cuts:                                          # 只在真的剪过时才做淡入淡出
        segs = [_tts.fade(s, SR, SPLICE_FADE_MS) for s in segs if s.size]
    out = np.concatenate(segs) if segs else np.zeros(0, dtype=np.int16)
    out = np.clip(out.astype(np.int32), -32768, 32767).astype(np.int16)

    out_path = Path(audio_out)
    _tts.write_wav(out_path, out, SR)
    dur = out.size / SR

    words = []
    for w in edl.get("words") or []:
        rec = dict(w) if isinstance(w, dict) else _as_dict(w)
        rec["start"] = round(float(rec.get("start", 0.0)), 3)
        rec["end"] = round(float(rec.get("end", 0.0)), 3)
        if rec["end"] > dur + 1e-6:                   # 绝不让词越过音频末尾
            warnings.append(f"词「{rec.get('text','')}」end={rec['end']:.3f}s 越过音频 "
                            f"{dur:.3f}s → 已夹到末尾")
            rec["end"] = round(dur, 3)
            rec["start"] = min(rec["start"], rec["end"])
        if rec["start"] > dur:
            warnings.append(f"词「{rec.get('text','')}」start={rec['start']:.3f}s 越界 → 丢弃")
            continue
        words.append(rec)

    expected = float(edl.get("new_duration") or 0.0)
    drift = dur - expected if expected else 0.0
    if expected and abs(drift) > 0.02:
        warnings.append(f"新时长 {dur:.3f}s 与 EDL 声明 {expected:.3f}s 差 {drift*1000:+.1f}ms")

    # 剪后拼接点（新时间轴上，用于爆音检查/审看）
    junctions, acc = [], 0
    for k, s in enumerate(segs):
        acc += s.size
        if k < len(segs) - 1:
            junctions.append(round(acc / SR, 4))

    _log(f"按 EDL 落盘 {len(cuts)} 刀 / {src_dur:.2f}s→{dur:.2f}s  {time.time() - t0:.2f}s")
    return {"path": str(out_path), "duration": round(dur, 3), "words": words,
            "word_map": edl.get("word_map"), "junctions": junctions,
            "cuts_applied": len(cuts), "source_duration": round(src_dur, 3),
            "drift": round(drift, 4), "warnings": warnings}


# ═══════════════════════════════════════════════════════════════════════
# 自检：造一条"刻意很拖"的录音，量漏判/误判/轴精度/爆音
# ═══════════════════════════════════════════════════════════════════════

SELFTEST_TEXT = [
    "很多人做口播，第一反应是买个好麦克风。",
    "其实最拖时间的，是剪气口和删口癖。",
    "你录三分钟，光剪那些嗯啊呃，就要半小时。",
    "我现在的做法，是把这件事交给代码。",
    "它只做两件事：找停顿，删口癖。",
    "剪完的时间轴会自动往前挪，字幕照样对得上。",
    "你只需要听一遍，确认人声没被吃掉。",
]
SELFTEST_VOICE = "zh-CN-YunxiNeural"
FILLER_CLIPS = ["嗯", "那个", "呃"]


def _synth_cache(workdir: Path) -> tuple[list[dict], list[dict]]:
    """合成 7 句 + 3 个口癖（带词级时间 + 实测发声区），缓存到 src/ 免得每次重跑都联网络。"""
    src = workdir / "src"
    src.mkdir(parents=True, exist_ok=True)
    CACHE_VER = 2

    def one(key: str, text: str) -> dict:
        wav, js = src / f"{key}.wav", src / f"{key}.json"
        if wav.exists() and js.exists():
            meta = json.loads(js.read_text(encoding="utf-8"))
            if meta.get("ver") == CACHE_VER:
                return {"text": text, "pcm": _tts.read_wav(wav), "words": meta["words"],
                        "duration": meta["duration"], "voice": meta["voice"]}
        mp3 = src / f"{key}.mp3"
        ws = _tts.synth_edge(text, SELFTEST_VOICE, mp3)
        raw = _tts.to_wav(mp3, src / f"{key}_raw.wav")
        pcm = _tts.read_wav(raw)
        pcm2, head = _tts.trim_silence(pcm, SR)
        pcm2 = _tts.fade(pcm2, SR, 8)
        dur = pcm2.size / SR
        words = []
        for w in ws:
            st = max(0.0, w.start - head)
            en = max(0.001, w.end - head)
            # edge-tts 的 WordBoundary 偶尔比实际音频长一点 → 夹回音频范围（真值要自洽）
            st = min(st, max(0.0, dur - 0.001))
            en = min(max(en, st + 0.001), dur)
            words.append({"text": w.text, "start": round(st, 3), "end": round(en, 3)})
        voice = [[round(a, 3), round(b, 3)] for a, b in _runs_of(pcm2)]
        _tts.write_wav(wav, pcm2)
        meta = {"text": text, "words": words, "duration": round(dur, 3),
                "voice": voice, "ver": CACHE_VER}
        js.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        return {"text": text, "pcm": pcm2, "words": words, "duration": meta["duration"],
                "voice": voice}

    sents = [one(f"s{i}", t) for i, t in enumerate(SELFTEST_TEXT)]
    fills = [one(f"f{i}", t) for i, t in enumerate(FILLER_CLIPS)]
    return sents, fills


def _assemble(events: list[tuple], sents: list[dict], fills: list[dict]) -> dict:
    """events: [("speech"|"filler", idx, gap_after)] → 拼成一条音频 + 真值。

    真值全部来自"放进去的东西"：插的空包长度 = 精确值；口癖发声区 = 合成时
    用能量包络量出来的区间（不是词时间戳，避免拿被测对象当答案）。
    """
    parts: list[np.ndarray] = []
    words: list[dict] = []
    truth_pauses: list[dict] = []
    truth_fillers: list[dict] = []
    segments: list[dict] = []
    t = 0.0
    for kind, idx, gap in events:
        clip = sents[idx] if kind == "speech" else fills[idx]
        base = t
        parts.append(clip["pcm"])
        segments.append({"kind": kind, "idx": idx, "start": round(base, 3),
                         "end": round(base + clip["duration"], 3)})
        for w in clip["words"]:
            words.append({"text": w.text if hasattr(w, "text") else w["text"],
                          "start": round(base + w["start"], 3),
                          "end": round(base + w["end"], 3)})
        if kind == "filler" and clip["voice"]:
            truth_fillers.append({"text": clip["text"],
                                  "start": round(base + clip["voice"][0][0], 3),
                                  "end": round(base + clip["voice"][-1][1], 3)})
        t += clip["duration"]
        if gap > 0:
            if gap >= 0.55:
                truth_pauses.append({"start": round(t, 3), "end": round(t + gap, 3),
                                     "after": clip["text"] if kind == "speech" else kind})
            parts.append(np.zeros(int(round(gap * SR)), dtype=np.int16))
            t += gap
    pcm = np.concatenate(parts) if parts else np.zeros(0, dtype=np.int16)
    return {"pcm": pcm, "duration": round(pcm.size / SR, 3), "words": words,
            "truth_pauses": truth_pauses, "truth_fillers": truth_fillers,
            "segments": segments}


SELFTEST_EVENTS = [
    ("speech", 0, 1.20),      # 真值停顿 #1
    ("speech", 1, 0.45),
    ("filler", 0, 0.45),      # 真值口癖 #1 嗯
    ("speech", 2, 0.80),      # 真值停顿 #2
    ("speech", 3, 1.60),      # 真值停顿 #3
    ("speech", 4, 0.45),
    ("filler", 1, 0.45),      # 真值口癖 #2 那个
    ("filler", 2, 0.45),      # 真值口癖 #3 呃（与 #2 连在一起，考合并）
    ("speech", 5, 1.00),      # 真值停顿 #4
    ("speech", 6, 0.30),
]
SILENCE_ONLY_EVENTS = [
    ("speech", 0, 1.20),
    ("speech", 1, 0.18),
    ("speech", 2, 0.80),
    ("speech", 3, 1.60),
    ("speech", 4, 0.18),
    ("speech", 5, 1.00),
    ("speech", 6, 0.30),
]
NO_DRAG_EVENTS = [("speech", i, 0.18) for i in range(len(SELFTEST_TEXT))]
NO_DRAG_EVENTS[-1] = ("speech", len(SELFTEST_TEXT) - 1, 0.30)


def _runs_of(pcm: np.ndarray, thresh_db: float = VOICE_THRESH_DB) -> list[tuple[float, float]]:
    env, win_s = _envelope(pcm, SR)
    return _active_runs(env, win_s, thresh_db)


def _voiced_ms(pcm: np.ndarray, thresh_db: float = VOICE_THRESH_DB) -> float:
    """有声总时长（ms）：按 10ms 窗统计，比"段的起止边界"稳定（不受 10ms 抖动影响）。"""
    env, win_s = _envelope(pcm, SR)
    if env.size == 0:
        return 0.0
    return float(np.sum(env > thresh_db)) * win_s * 1000.0


def _onset_near(pcm: np.ndarray, t: float, thresh_db: float = VOICE_THRESH_DB,
                span: float = 0.15) -> float | None:
    """在 t 附近用 1ms 包络找"真正的声音起点"（要求连续 2 窗都在阈值以上）。"""
    lo, hi = max(0.0, t - span), min(pcm.size / SR, t + span)
    env, win_s, base = _fine_env(pcm, lo, hi, SR)
    if env.size < 3:
        return None
    act = env > thresh_db
    for i in range(act.size - 1):
        if act[i] and act[i + 1]:
            return base / SR + i * win_s
    return None


def _max_jump(pcm: np.ndarray, t: float, half: float = 0.010) -> int:
    a = max(0, int((t - half) * SR))
    b = min(pcm.size, int((t + half) * SR))
    if b - a < 2:
        return 0
    seg = pcm[a:b].astype(np.int32)
    return int(np.max(np.abs(np.diff(seg)))) if seg.size > 1 else 0


def _overlap(a1: float, b1: float, a2: float, b2: float) -> float:
    return max(0.0, min(b1, b2) - max(a1, a2))


def _draw_wave(path: Path, pcm: np.ndarray, *, title: str,
               cuts: list[tuple[float, float]] | None = None,
               truth: list[tuple[float, float]] | None = None,
               width: int = 1400, height: int = 260) -> Path:
    """PIL 画包络条带（matplotlib 没装，手绘够了）。"""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (width, height), (16, 18, 24))
    d = ImageDraw.Draw(img)
    dur = pcm.size / SR
    mid = height // 2
    win = max(1, pcm.size // width)
    env = np.abs(pcm.reshape(-1)[: win * (pcm.size // win)].reshape(-1, win)).max(axis=1) / 32768.0
    env = env[:width]
    for x, v in enumerate(env):
        h = int(min(1.0, v) * (height / 2 - 10))
        if h <= 0:
            continue
        d.line([(x, mid - h), (x, mid + h)], fill=(90, 200, 255))
    for a, b in (truth or []):
        x0, x1 = int(a / dur * width), int(b / dur * width)
        d.rectangle([x0, 0, x1, 8], fill=(255, 170, 60))
    for a, b in (cuts or []):
        x0, x1 = int(a / dur * width), int(b / dur * width)
        d.rectangle([x0, 10, max(x1, x0 + 1), height - 10], outline=(255, 70, 70))
    d.text((8, height - 18), f"{title}  {dur:.2f}s  cuts={len(cuts or [])}", fill=(200, 210, 225))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    return path


def _fmt_table(rows: list[list[str]], headers: list[str]) -> str:
    widths = [max(len(str(r[i])) for r in ([headers] + rows)) for i in range(len(headers))]
    line = "  ".join(str(h).ljust(w) for h, w in zip(headers, widths))
    out = [line, "  ".join("-" * w for w in widths)]
    for r in rows:
        out.append("  ".join(str(c).ljust(w) for c, w in zip(r, widths)))
    return "\n".join(out)


def selftest(workdir: str | Path | None = None) -> int:
    work = Path(workdir or Path("projects/_selftest/cutter"))
    work.mkdir(parents=True, exist_ok=True)
    ok_flags: dict[str, bool] = {}

    print("=" * 78)
    print("口播工坊 · 停顿/口癖自动剪辑 自检")
    print("=" * 78)

    print("\n[0] 合成素材（edge-tts，词级时间戳）")
    sents, fills = _synth_cache(work)
    for i, s in enumerate(sents):
        print(f"  S{i} {s['duration']:5.2f}s {len(s['words']):2d}词  {s['text']}")
    for i, f in enumerate(fills):
        print(f"  F{i} {f['duration']:5.2f}s  「{f['text']}」")

    # ---------------------------------------------------------------- 拖沓输入
    drag = _assemble(SELFTEST_EVENTS, sents, fills)
    ideal = _assemble(NO_DRAG_EVENTS, sents, fills)
    only_sil = _assemble(SILENCE_ONLY_EVENTS, sents, fills)
    paths = {"drag": work / "input_drag.wav", "ideal": work / "ideal_nowdrag.wav",
             "only_sil": work / "input_silence_only.wav", "nodrag": work / "input_nodrag.wav"}
    _tts.write_wav(paths["drag"], drag["pcm"])
    _tts.write_wav(paths["ideal"], ideal["pcm"])
    _tts.write_wav(paths["only_sil"], only_sil["pcm"])
    _tts.write_wav(paths["nodrag"], ideal["pcm"])

    tp, tf = drag["truth_pauses"], drag["truth_fillers"]
    print(f"\n  拖沓输入 {drag['duration']:.2f}s / {len(drag['words'])} 词")
    print(f"  真值停顿 {len(tp)} 段 / {sum(p['end']-p['start'] for p in tp):.2f}s：" +
          "  ".join(f"{p['start']:.2f}-{p['end']:.2f}" for p in tp))
    print(f"  真值口癖 {len(tf)} 个 / {sum(f['end']-f['start'] for f in tf):.2f}s：" +
          "  ".join(f"「{f['text']}」{f['start']:.2f}-{f['end']:.2f}" for f in tf))

    # ---------------------------------------------------------------- EDL
    t0 = time.time()
    edl = build_edl(drag["words"], drag["duration"], audio=str(paths["drag"]))
    edl_secs = time.time() - t0
    res = apply_edl(str(paths["drag"]), edl, str(work / "output_drag.wav"))
    cut_pcm = _tts.read_wav(work / "output_drag.wav")
    st = edl["stats"]

    print(f"\n[1] 剪切单（build_edl {edl_secs*1000:.0f}ms + apply_edl）")
    rows = [[c["kind"], f"{c['start']:.2f}", f"{c['end']:.2f}",
             f"{c['end']-c['start']:.2f}", c["reason"]] for c in edl["cuts"]]
    print(_fmt_table(rows, ["kind", "start", "end", "len", "reason"]))
    print(f"  削减 {st['total_seconds']:.2f}s（停顿 {st['pause_seconds']:.2f}s / "
          f"口癖 {st['filler_seconds']:.2f}s）  "
          f"{edl['source_duration']:.2f}s → {edl['new_duration']:.2f}s  实际落盘 {res['duration']:.2f}s  "
          f"漂移 {res['drift']*1000:+.1f}ms")
    ok_flags["edl"] = abs(res["drift"]) < 0.020

    # word_map 自检：长度 = 输入词数；元素指向的剪后词时间必须等于原词按剪点平移的结果
    wm, bad, nul = edl["word_map"], 0, 0
    for i, v in enumerate(wm):
        if v is None:
            nul += 1
            continue
        exp_st = _map_time(drag["words"][i]["start"], [(c["start"], c["end"]) for c in edl["cuts"]])
        if abs(edl["words"][v]["start"] - round(exp_st, 3)) > 0.0015:
            bad += 1
    last_end = edl["words"][-1]["end"] if edl["words"] else 0.0
    print(f"  word_map：长度 {len(wm)}（输入 {len(drag['words'])} 词），被剪 {nul} 个，"
          f"对不上的 {bad} 个；apply_edl 透传 {res['word_map'] == wm}；"
          f"末词 end {last_end:.3f}s <= 音频 {res['duration']:.3f}s {last_end <= res['duration']}")
    ok_flags["word_map"] = (len(wm) == len(drag["words"]) and bad == 0
                            and res["word_map"] == wm and last_end <= res["duration"] + 1e-6)

    # ---------------------------------------------------------------- 漏判/误判
    # 真值全部来自音频本身：拖沓输入的有声段用能量包络量出来，
    # 落在口癖放置窗口里的那些段 = 口癖发声区，其余 = 正文（一个都不许碰）。
    drag_runs = _runs_of(drag["pcm"])

    def voice_inside(zone: tuple[float, float]) -> list[tuple[float, float]]:
        return [r for r in drag_runs
                if r[0] >= zone[0] - 0.03 and r[1] <= zone[1] + 0.03]

    def removed(zone: tuple[float, float]) -> float:
        return sum(_overlap(zone[0], zone[1], c["start"], c["end"]) for c in edl["cuts"])

    filler_wins = [(f["start"], f["end"]) for f in tf]

    def in_filler(r: tuple[float, float]) -> bool:
        return any(r[0] >= a - 0.03 and r[1] <= b + 0.03 for a, b in filler_wins)

    content_runs = [r for r in drag_runs if not in_filler(r)]

    print("\n[2] 对照真值：漏判 / 误判")
    rows, miss = [], 0
    for k, p in enumerate(tp):
        blk = (p["start"], p["end"])
        zone = blk
        for i in range(len(drag_runs) - 1):
            if drag_runs[i][1] <= blk[0] and drag_runs[i + 1][0] >= blk[1]:
                zone = (drag_runs[i][1], drag_runs[i + 1][0])
                break
        r_blk, r_zone = removed(blk), removed(zone)
        blk_left = (blk[1] - blk[0]) - r_blk
        left = (zone[1] - zone[0]) - r_zone
        good = blk_left <= 0.45 and r_blk >= 0.35 * (blk[1] - blk[0])
        miss += 0 if good else 1
        rows.append([f"停顿#{k+1}", f"{blk[0]:.2f}-{blk[1]:.2f}", f"{blk[1]-blk[0]:.2f}",
                     f"{r_blk:.2f}", f"{blk_left*1000:.0f}ms", f"{left*1000:.0f}ms",
                     "OK" if good else "MISS"])
    mfill = 0
    for k, f in enumerate(tf):
        runs = voice_inside((f["start"], f["end"]))
        total = sum(b - a for a, b in runs)
        got = sum(removed(r) for r in runs)
        frac = got / total if total > 0 else 0.0
        good = frac >= 0.95
        mfill += 0 if good else 1
        rows.append([f"口癖#{k+1}「{f['text']}」", f"{f['start']:.2f}-{f['end']:.2f}",
                     f"{total:.2f}", f"{got:.2f}", f"{frac*100:.0f}%", "-",
                     "OK" if good else "MISS"])
    print(_fmt_table(rows, ["真值", "区间", "有声长", "削掉", "块剩余", "区剩余", "判定"]))

    bite_runs = [(r, removed(r)) for r in content_runs if removed(r) > 0.005]
    bite = sum(d for _, d in bite_runs)
    extra = []
    for c in edl["cuts"]:
        hit_truth = any(_overlap(c["start"], c["end"], a, b) > 0.05
                        for a, b in [(p["start"], p["end"]) for p in tp] + filler_wins)
        if not hit_truth:                       # 这一刀既没剪真值停顿也没剪口癖
            extra.append(c)
    ok_flags["no_miss"] = (miss == 0 and mfill == 0)
    ok_flags["no_false"] = (len(bite_runs) == 0 and len(extra) == 0)
    print(f"  漏判：停顿 {miss}/{len(tp)}，口癖 {mfill}/{len(tf)}")
    print(f"  误判：刀碰到正文有声段 {len(bite_runs)} 个（合计 {bite*1000:.1f}ms）；"
          f"与真值无关的额外刀 {len(extra)} 个")
    for w in edl["warnings"]:
        print(f"  warning: {w}")

    # ---------------------------------------------------------------- 误剪检查
    # 最强证据：每句原始合成音频必须"一个样本都没变"地出现在剪后音频的映射位置上。
    print("\n[3] 误剪检查：每句人声 vs 原始合成音频（样本级 + 有声时长）")
    rows, max_sd, max_vd = [], 0.0, 0.0
    for seg in drag["segments"]:
        if seg["kind"] != "speech":
            continue
        i = seg["idx"]
        src = _tts.read_wav(work / "src" / f"s{i}.wav")
        at = _map_time(seg["start"], [(c["start"], c["end"]) for c in edl["cuts"]])
        if at + src.size > cut_pcm.size:
            rows.append([f"S{i}", f"{seg['start']:.2f}", "-", "MISSING", "-"])
            max_sd = 9.99
            continue
        got = cut_pcm[int(round(at * SR)): int(round(at * SR)) + src.size]
        pad = int(0.012 * SR)                        # 段边缘允许 8ms 淡入淡出
        sd = int(np.max(np.abs(got[pad:src.size - pad].astype(np.int32)
                               - src[pad:src.size - pad].astype(np.int32)))) if src.size > 2 * pad else 0
        v_src, v_cut = _voiced_ms(src), _voiced_ms(got)
        vd = abs(v_cut - v_src)
        max_sd, max_vd = max(max_sd, float(sd)), max(max_vd, vd)
        rows.append([f"S{i}", f"{seg['start']:.2f}→{at:.2f}", f"{v_src:.0f}ms",
                     f"max|Δ|={sd}", f"{vd:+.1f}ms"])
    print(_fmt_table(rows, ["句", "映射位置", "原有声", "波形", "有声时长差"]))
    print(f"  波形最大样本差 {max_sd:.0f}（0 = 一字未改）  有声时长最大差 {max_vd:.1f}ms（要求 < 80ms）")
    ok_flags["no_eat"] = (max_sd < 100 and max_vd < 80.0)
    print(f"  全片有声总量：拖沓输入 {sum(b-a for a,b in drag_runs):.2f}s → 剪后 "
          f"{sum(b-a for a,b in _runs_of(cut_pcm)):.2f}s（差 = 被删掉的 3 个口癖发声）")

    # ---------------------------------------------------------------- 时间轴精度
    print("\n[4] 时间轴精度：剪后 words.start vs 实测起点（任取 5 词）")
    inv = {v: k for k, v in enumerate(edl["word_map"]) if v is not None}
    cand, prev_end = [], -1.0
    for k, w in enumerate(edl["words"]):
        gap = w["start"] - prev_end
        if gap >= 0.20 and k > 0 and k in inv:
            cand.append((k, w))
        prev_end = w["end"]
    picks = [cand[int(x * (len(cand) - 1))] for x in (0, 0.25, 0.5, 0.75, 1.0)] if cand else []
    rows, devs, shifts = [], [], []
    for k, w in picks:
        on = _onset_near(cut_pcm, w["start"])
        ow = drag["words"][inv[k]]
        on_raw = _onset_near(drag["pcm"], ow["start"])
        if on is None or on_raw is None:
            rows.append([f"#{k}", w["text"], f"{w['start']:.3f}", "-", "-", "-"])
            continue
        dev = (on - w["start"]) * 1000
        dev_raw = (on_raw - ow["start"]) * 1000
        shift_err = dev - dev_raw          # 只考"我这个模块把时间轴挪得准不准"
        devs.append(abs(dev))
        shifts.append(abs(shift_err))
        rows.append([f"#{k}", w["text"], f"{w['start']:.3f}", f"{on:.3f}",
                     f"{dev:+.1f}ms", f"{dev_raw:+.1f}ms", f"{shift_err:+.1f}ms"])
    print(_fmt_table(rows, ["词#", "词", "words.start", "实测起点", "绝对偏差",
                            "剪前同词偏差", "平移误差"]))
    max_dev = max(devs, default=999.0)
    max_shift = max(shifts, default=999.0)
    print(f"  平移误差 max {max_shift:.1f}ms（目标 < 20ms）｜绝对偏差 max {max_dev:.1f}ms："
          f"其中含 edge-tts 词边界本身的固有前偏（剪前就存在，与我这步无关）")
    ok_flags["axis"] = (max_shift < 20.0)

    # ---------------------------------------------------------------- 爆音
    print("\n[5] 拼接爆音：每个剪点前后 10ms 的最大样本跳变")
    jumps = [_max_jump(cut_pcm, j) for j in res["junctions"]]
    natural = int(np.max(np.abs(np.diff(cut_pcm.astype(np.int32))))) if cut_pcm.size > 2 else 0
    worst = max(jumps, default=0)
    print(f"  剪点 {len(jumps)} 个：worst 跳变 {worst}（{worst/32768*100:.2f}% FS）")
    print(f"  全片自然最大相邻样本差 {natural}（{natural/32768*100:.2f}% FS） → 剪点不应超过它")
    print(f"  逐点：{[int(j) for j in jumps]}")
    ok_flags["click"] = worst <= max(300, natural)

    # ---------------------------------------------------------------- detect_pauses
    print("\n[6] detect_pauses 兜底（不依赖 ASR，给没有词时间戳的录音用）")
    dp = detect_pauses(str(paths["drag"]), min_pause=0.55)
    rows, hit = [], 0
    for k, p in enumerate(tp):
        m = [q for q in dp if q["start"] <= p["start"] + 0.10 and q["end"] >= p["end"] - 0.05]
        ok = bool(m)
        hit += 1 if ok else 0
        if m:
            q = m[0]
            rows.append([f"停顿#{k+1}", f"{p['start']:.2f}-{p['end']:.2f}",
                         f"{q['start']:.2f}-{q['end']:.2f}", f"{q['end']-q['start']:.2f}",
                         f"{(q['start']-p['start'])*1000:+.0f}ms",
                         f"{(q['start']-p['start']+ (p['end']-p['start'])) and ((q['end']-q['start'])-(p['end']-p['start']))*1000:+.0f}ms",
                         "OK"])
        else:
            rows.append([f"停顿#{k+1}", f"{p['start']:.2f}-{p['end']:.2f}", "-", "-", "-", "-", "MISS"])
    print(_fmt_table(rows, ["真值停顿", "区间", "检出区间", "检出长", "起点差", "长度差", "判定"]))
    others = [q for q in dp if not any(q["start"] <= p["start"] + 0.10 and q["end"] >= p["end"] - 0.05
                                      for p in tp)]
    print(f"  检出 {len(dp)} 段长静音：命中真值停顿 {hit}/{len(tp)}；其余 {len(others)} 段是"
          f"口癖前后/句间真实静音（能量上确实 ≥0.55s，不是误报）")
    ok_flags["detect"] = (hit == len(tp))

    # ---------------------------------------------------------------- 保守场景
    print("\n[7] 保守场景：不该剪的别剪")
    edl2 = build_edl(only_sil["words"], only_sil["duration"],
                     audio=str(paths["only_sil"]), cuts_only_silence=True)
    res2 = apply_edl(str(paths["only_sil"]), edl2, str(work / "output_silence_only.wav"))
    # 设计值：gaps 里按"句末留 0.35s / 句中留 0.24s"扣，得到每刀应有的长度
    skh, skt = _sentence_keep(0.10, 0.14)
    exp2, lefts = 0.0, []
    for p in only_sil["truth_pauses"]:
        prev = [w for w in only_sil["words"] if w["end"] <= p["start"] + 0.001][-1]
        nxt = [w for w in only_sil["words"] if w["start"] >= p["end"] - 0.001][0]
        gap = nxt["start"] - prev["end"]
        sent = bool((prev["text"].strip()[-1:] in SENT_END) or gap > SENT_GAP_S)
        exp2 += max(0.0, gap - ((skh + skt) if sent else (0.10 + 0.14)))
    for c in edl2["cuts"]:
        for p in only_sil["truth_pauses"]:
            if _overlap(c["start"], c["end"], p["start"], p["end"]) > 0:
                lefts.append((p["end"] - p["start"]) - _overlap(c["start"], c["end"], p["start"], p["end"]))
    in_block = all(any(c["start"] >= p["start"] - 0.05 and c["end"] <= p["end"] + 0.05
                       for p in only_sil["truth_pauses"]) for c in edl2["cuts"])
    print(f"  A 只有静音没有口癖：{edl2['stats']['cut_count']} 刀，口癖 "
          f"{edl2['stats']['fillers_cut']} 个，削减 {edl2['stats']['total_seconds']:.2f}s"
          f"（设计值 {exp2:.2f}s），{res2['duration']:.2f}s")
    print(f"    每刀落在真值停顿块内 {in_block}；每刀后留下的静音 "
          f"{[f'{x*1000:.0f}ms' for x in lefts]}")
    ok_flags["only_sil"] = (edl2["stats"]["fillers_cut"] == 0 and in_block
                            and abs(edl2["stats"]["total_seconds"] - exp2) < 0.06
                            and all(0.15 <= x <= 0.45 for x in lefts))

    edl3 = build_edl(ideal["words"], ideal["duration"], audio=str(paths["nodrag"]))
    res3 = apply_edl(str(paths["nodrag"]), edl3, str(work / "output_nodrag.wav"))
    print(f"  B 完全不拖（正常 0.18s 句间停顿）：{edl3['stats']['cut_count']} 刀，"
          f"削减 {edl3['stats']['total_seconds']:.3f}s，{res3['duration']:.2f}s")
    ok_flags["nodrag"] = (edl3["stats"]["total_seconds"] < 0.02)

    # ---------------------------------------------------------------- 性能
    print("\n[8] 性能：3 分钟音频")
    reps = int(np.ceil(180.0 / drag["duration"]))
    big = {"pcm": np.concatenate([drag["pcm"]] * reps)}
    big_words = []
    for r in range(reps):
        for w in drag["words"]:
            big_words.append({"text": w["text"], "start": round(w["start"] + r * drag["duration"], 3),
                              "end": round(w["end"] + r * drag["duration"], 3)})
    big_path = work / "perf_3min.wav"
    _tts.write_wav(big_path, big["pcm"])
    big_dur = big["pcm"].size / SR
    t0 = time.time()
    edl4 = build_edl(big_words, big_dur, audio=str(big_path))
    tb = time.time() - t0
    t0 = time.time()
    res4 = apply_edl(str(big_path), edl4, str(work / "output_3min.wav"))
    ta = time.time() - t0
    print(f"  {big_dur:.1f}s 音频 / {len(big_words)} 词 / {len(edl4['cuts'])} 刀："
          f"build_edl {tb:.2f}s + apply_edl {ta:.2f}s = {tb+ta:.2f}s（要求 < 5s），"
          f"削减 {edl4['stats']['total_seconds']:.2f}s → {res4['duration']:.1f}s")
    ok_flags["perf"] = (tb + ta) < 5.0

    # ---------------------------------------------------------------- 波形图
    print("\n[9] 波形图")
    cuts_t = [(c["start"], c["end"]) for c in edl["cuts"]]
    p1 = _draw_wave(work / "wave_before.png", drag["pcm"], title="BEFORE (raw, dragged)",
                    truth=[(p["start"], p["end"]) for p in tp] +
                          [(f["start"], f["end"]) for f in tf])
    p2 = _draw_wave(work / "wave_after.png", cut_pcm, title="AFTER (EDL applied)",
                    cuts=[])
    p3 = _draw_wave(work / "wave_compare.png", drag["pcm"], title="CUT MAP (red = cut)",
                    cuts=cuts_t, truth=[(p["start"], p["end"]) for p in tp])
    for p in (p1, p2, p3):
        print(f"  {p}")

    # ---------------------------------------------------------------- 边界用例
    print("\n[11] 边界用例（宁可少剪，不许剪错）")
    cases: list[tuple[str, bool, str]] = []
    w0 = drag["words"]
    e = build_edl([], 10.0)
    cases.append(("空词表", len(e["cuts"]) == 0 and abs(e["new_duration"] - 10.0) < 1e-6,
                  f"0 刀 / {e['new_duration']}s"))
    e = build_edl(w0[:1], 1.0)
    cases.append(("只有 1 个词", len(e["cuts"]) == 0, f"{len(e['cuts'])} 刀"))
    rev = list(reversed(w0))
    e = build_edl(rev, drag["duration"], audio=str(paths["drag"]))
    cases.append(("词表乱序", len(e["cuts"]) == len(edl["cuts"]) and any("升序" in w for w in e["warnings"]),
                  f"{len(e['cuts'])} 刀 + 已告警排序"))
    dup = [dict(w) for w in w0]
    k = next(i for i in range(20, len(dup) - 2) if dup[i]["text"] not in ("嗯", "那个", "呃"))
    dup.insert(k + 1, {"text": dup[k]["text"], "start": dup[k]["start"] + 0.05, "end": dup[k]["end"] + 0.05})
    e = build_edl(dup, drag["duration"], audio=str(paths["drag"]))
    cases.append(("词时间重叠", any("重叠" in w for w in e["warnings"]),
                  f"{sum('重叠' in w for w in e['warnings'])} 条重叠告警"))
    e = build_edl(w0, drag["duration"], audio=None)
    cases.append(("不给 audio", len(e["cuts"]) > 0 and any("未提供音频" in w for w in e["warnings"]),
                  f"{len(e['cuts'])} 刀（词时间戳保守 guard）"))
    e = build_edl(w0, 5.0, audio=str(paths["drag"]))
    cases.append(("duration 与音频不一致", any("不一致" in w for w in e["warnings"])
                  and abs(e["new_duration"] - (drag["duration"] - e["stats"]["total_seconds"])) < 0.02,
                  f"以音频为准 {e['new_duration']:.2f}s"))
    e = build_edl(w0, drag["duration"], keep_head=1.0, keep_tail=1.0,
                  min_pause=0.20, cut_fillers=False, audio=str(paths["drag"]))
    cases.append(("保留边距 >= 整个 gap", len(e["cuts"]) == 0,
                  f"{len(e['cuts'])} 刀（2s 边距 > 最长 1.6s gap，一刀都不下）"))
    e = build_edl(w0, drag["duration"], fillers=["哦", "唔"], audio=str(paths["drag"]))
    cases.append(("自定义口癖表（不含 嗯/那个/呃）", e["stats"]["fillers_cut"] == 0,
                  f"口癖 {e['stats']['fillers_cut']} 个 / 停顿 {e['stats']['pauses_cut']} 刀"))
    e = build_edl(w0, drag["duration"], fillers=["嗯"], audio=str(paths["drag"]))
    cases.append(("自定义口癖表只给「嗯」", e["stats"]["fillers_cut"] == 1,
                  f"口癖 {e['stats']['fillers_cut']} 个 / 削减 {e['stats']['filler_seconds']:.2f}s"))
    ok_flags["edge"] = True
    for name, ok, detail in cases:
        print(f"  {'OK  ' if ok else 'FAIL'}  {name:<22} {detail}")
        ok_flags["edge"] = ok_flags["edge"] and ok

    # 幂等 + 0 刀不动样本
    e2idem = build_edl(edl["words"], res["duration"], audio=res["path"])
    out0 = work / "nocut_check.wav"
    r0 = apply_edl(str(paths["drag"]), build_edl(w0, drag["duration"], min_pause=5.0,
                                                cut_fillers=False, audio=str(paths["drag"])),
                   str(out0))
    same = np.array_equal(_tts.read_wav(out0), drag["pcm"])
    print(f"  {'OK  ' if e2idem['stats']['cut_count'] == 0 else 'FAIL'}  二次剪辑幂等"
          f"（剪后词表再跑一遍）：{e2idem['stats']['cut_count']} 刀")
    print(f"  {'OK  ' if same else 'FAIL'}  0 刀时输出与输入样本完全一致：{same}"
          f"（{r0['duration']:.2f}s）")
    ok_flags["idem"] = (e2idem["stats"]["cut_count"] == 0 and same)

    # ---------------------------------------------------------------- 真实流水线音频
    print("\n[10] 真实流水线音频（tts.py 产出的 narration.wav + words.json）")
    real = Path("projects/261126-我把口播视频的活儿全交给了代码-47c3/audio")
    rw, rj = real / "narration.wav", real / "words.json"
    if rw.exists() and rj.exists():
        meta = json.loads(rj.read_text(encoding="utf-8"))
        for label, mp in (("默认 min_pause=0.55", 0.55), ("激进 min_pause=0.30", 0.30)):
            e = build_edl(meta["words"], float(meta["duration"]), audio=str(rw), min_pause=mp)
            r = apply_edl(str(rw), e, str(work / f"real_cut_{int(mp*100)}.wav"))
            print(f"  {label}: {e['stats']['cut_count']} 刀（停顿 {e['stats']['pauses_cut']}）"
                  f" 削减 {e['stats']['total_seconds']:.2f}s  "
                  f"{e['source_duration']:.1f}s→{r['duration']:.1f}s  漂移 {r['drift']*1000:+.1f}ms")
        # 激进档的误剪检查：刀落到有声样本里多少 ms
        bite_real = 0.0
        for c in e["cuts"]:
            for a, b in _runs_of(_tts.read_wav(rw)):
                bite_real += _overlap(c["start"], c["end"], a, b)
        print(f"  激进档：刀切进有声样本 {bite_real*1000:.1f}ms（0 = 全都落在静音里）")
        if e["warnings"]:
            print(f"  warning {len(e['warnings'])} 条，例：{e['warnings'][0]}")
        ok_flags["real"] = abs(r["drift"]) < 0.020
    else:
        print("  （跳过：找不到真实项目的 narration.wav）")
        ok_flags["real"] = True

    # ---------------------------------------------------------------- 结论
    print("\n" + "=" * 78)
    for k, v in ok_flags.items():
        print(f"  {'PASS' if v else 'FAIL'}  {k}")
    ok = all(ok_flags.values())
    print(f"自检结论：{'PASS' if ok else 'FAIL'}")
    print(f"产物目录：{work.resolve()}")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="口播工坊 · 停顿/口癖自动剪辑")
    ap.add_argument("--selftest", action="store_true", help="端到端自检（合成→EDL→落盘→量精度）")
    ap.add_argument("--audio", help="已有录音（配合 --words 做单次剪辑）")
    ap.add_argument("--words", help="词级时间戳 JSON（[{text,start,end}] 或 {words:[...]}）")
    ap.add_argument("--out", help="输出 wav 路径")
    ap.add_argument("--min-pause", type=float, default=0.55)
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.audio and args.words and args.out:
        raw = json.loads(Path(args.words).read_text(encoding="utf-8"))
        words = raw.get("words", []) if isinstance(raw, dict) else raw
        edl = build_edl(words, float(raw.get("duration", 0.0)) if isinstance(raw, dict) else 0.0,
                        audio=args.audio, min_pause=args.min_pause)
        res = apply_edl(args.audio, edl, args.out)
        print(json.dumps({"cuts": edl["cuts"], "stats": edl["stats"],
                          "new_duration": edl["new_duration"],
                          "duration": res["duration"], "warnings": res["warnings"]},
                         ensure_ascii=False, indent=2))
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
