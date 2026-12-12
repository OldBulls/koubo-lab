"""造一条"带重说"的测试录音 + 逐处真值（给 koubo/retake.py 的自检用）。

埋进去的东西（每一项都是**故意的**，位置和真值都写在 truth.json 里）：

  * retake ×2      整句说完 → 停 0.55~0.60s → 同一句重说一遍（前一句作废）
  * false_start ×2 句首只说了 3~4 个字 → 停 0.40~0.45s → 整句重说
  * repeat ×1      "然后然后"（两遍之间只有 ~0.11s 气口）
  * 正常长停顿 ×2  句间插 1.30s / 1.50s 静音（这是 cutter 的活，retake 不该动）

真值怎么来的（避免"拿答案考答案"）：
  * 每段音频都是单独合成的，插入的静音长度 = 精确值；
  * 一段的"发声区"用 **能量包络**（10ms RMS，-38dBFS）在合成音频上量出来，
    而不是用 edge-tts 的 WordBoundary（那是上游近似，<= 会变成"用被测对象当答案"）；
  * 每处重说的"应当剪掉的区间" = [作废段发声起点, 有效段发声起点]，两端都是量出来的。

产物：projects/_selftest/retake/{fixture.wav, truth.json, script.txt} + src/ 合成缓存

    ./.venv/bin/python scripts/make_retake_fixture.py            # 造/复用缓存
    ./.venv/bin/python scripts/make_retake_fixture.py --force    # 强制重合成
"""
from __future__ import annotations

import argparse
import json
import sys
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from koubo import tts                                    # noqa: E402
from koubo.cutter import SR, VOICE_THRESH_DB, _active_runs, _envelope  # noqa: E402

OUT = ROOT / "projects" / "_selftest" / "retake"
SRC = OUT / "src"
CACHE_VER = 1
VOICE = tts.DEFAULT_VOICE

# ═══════════════════════════════════════════════════════════════════════
# 稿件（12 句，正常口播稿）
# ═══════════════════════════════════════════════════════════════════════

SCRIPT_LINES = [
    "这个枕头，我劝你先别买。",
    "因为它真的会让你睡过头。",
    "第一，它是零压记忆棉，脖子不悬空。",
    "第二，枕套是凉的，夏天不闷汗。",
    "重点是价格，日常二百九十九。",
    "今天只要一百四十九。",
    "三百个库存，拍完恢复原价。",
    "然后闭眼入就行。",
    "链接在左下角。",
    "有需要的朋友，可以先点个收藏。",
    "我们下条视频见。",
    "关注我，下期讲怎么挑枕头。",
]

# ═══════════════════════════════════════════════════════════════════════
# 事件表：录音里实际出现的每一段（顺序即时间顺序）
#   kind: good=有效正文 / aborted=作废的重说段 / false_start=半截起句 / repeat=重复的第一遍
#   gap: 这一段**发声结束**之后插入的静音（秒）
# ═══════════════════════════════════════════════════════════════════════

EVENTS: list[dict] = [
    {"key": "s00", "kind": "good", "text": "这个枕头，我劝你先别买。", "gap": 0.30, "line": 0},
    {"key": "a01", "kind": "aborted", "text": "因为它真的会让你睡过头。", "gap": 0.55,
     "line": 1, "artifact": "retake1"},                      # ← 整句重说（作废）
    {"key": "s01", "kind": "good", "text": "因为它真的会让你睡过头。", "gap": 0.30, "line": 1},
    {"key": "s02", "kind": "good", "text": "第一，它是零压记忆棉，脖子不悬空。", "gap": 1.30, "line": 2},   # 正常长停顿 1
    {"key": "s03", "kind": "good", "text": "第二，枕套是凉的，夏天不闷汗。", "gap": 0.30, "line": 3},
    {"key": "f01", "kind": "false_start", "text": "重点是", "gap": 0.45,
     "line": 4, "artifact": "fs1"},                           # ← 半截起句 1
    {"key": "s04", "kind": "good", "text": "重点是价格，日常二百九十九。", "gap": 0.30, "line": 4},
    {"key": "s05", "kind": "good", "text": "今天只要一百四十九。", "gap": 1.50, "line": 5},   # 正常长停顿 2
    {"key": "a02", "kind": "aborted", "text": "三百个库存，拍完恢复原价。", "gap": 0.60,
     "line": 6, "artifact": "retake2"},                       # ← 整句重说（作废）
    {"key": "s06", "kind": "good", "text": "三百个库存，拍完恢复原价。", "gap": 0.30, "line": 6},
    {"key": "r01", "kind": "repeat", "text": "然后", "gap": 0.03,
     "line": 7, "artifact": "rep1"},                          # ← 连续重复第一遍
    {"key": "r02", "kind": "good", "text": "然后", "gap": 0.03, "line": 7,
     "artifact": "rep1"},
    {"key": "s07", "kind": "good", "text": "闭眼入就行。", "gap": 0.30, "line": 7},
    {"key": "f02", "kind": "false_start", "text": "链接在左", "gap": 0.40,
     "line": 8, "artifact": "fs2"},                           # ← 半截起句 2
    {"key": "s09", "kind": "good", "text": "链接在左下角。", "gap": 0.30, "line": 8},
    {"key": "s10", "kind": "good", "text": "有需要的朋友，可以先点个收藏。", "gap": 0.30, "line": 9},
    {"key": "s11", "kind": "good", "text": "我们下条视频见。", "gap": 0.30, "line": 10},
    {"key": "s12", "kind": "good", "text": "关注我，下期讲怎么挑枕头。", "gap": 0.40, "line": 11},
]

# 每处重说/口误的真值定义：作废段 key（repeat 是重复的第一遍）+ 有效段 key
ARTIFACTS: list[dict] = [
    {"id": "retake1", "type": "retake", "delete": ["a01"], "good": "s01",
     "note": "整句重说：a01 作废，s01 有效"},
    {"id": "retake2", "type": "retake", "delete": ["a02"], "good": "s06",
     "note": "整句重说：a02 作废，s06 有效"},
    {"id": "fs1", "type": "false_start", "delete": ["f01"], "good": "s04",
     "note": "句首只说了「重点是」就停，随后整句重说"},
    {"id": "fs2", "type": "false_start", "delete": ["f02"], "good": "s09",
     "note": "句首只说了「链接在左」就停，随后整句重说"},
    {"id": "rep1", "type": "repeat", "delete": ["r01"], "good": "r02",
     "note": "「然后然后」连说两遍，删前保后"},
]

NOISE_AMP = 20          # 极低底噪（≈ -64dBFS，远低于 -38dBFS 有声阈值，只让包络更真实）
RNG_SEED = 20261127


# ═══════════════════════════════════════════════════════════════════════
# 合成（带缓存；edge-tts 只在第一次联网）
# ═══════════════════════════════════════════════════════════════════════

def voiced_runs(pcm: np.ndarray) -> list[list[float]]:
    """用 10ms RMS 包络量出这段音频的"发声区"（秒，相对这段自己的起点）。"""
    env, win_s = _envelope(pcm, SR)
    return [[round(a, 3), round(b, 3)] for a, b in _active_runs(env, win_s, VOICE_THRESH_DB)]


def synth_clip(key: str, text: str, *, force: bool = False) -> dict:
    SRC.mkdir(parents=True, exist_ok=True)
    wav, js = SRC / f"{key}.wav", SRC / f"{key}.json"
    if wav.is_file() and js.is_file() and not force:
        meta = json.loads(js.read_text(encoding="utf-8"))
        if meta.get("ver") == CACHE_VER and meta.get("text") == text:
            pcm = tts.read_wav(wav)
            return {"text": text, "pcm": pcm, "dur": pcm.size / SR, **meta}
    mp3 = SRC / f"{key}.mp3"
    words = tts.synth_edge(text, VOICE, mp3)
    pcm = tts.read_wav(tts.to_wav(mp3, SRC / f"{key}_raw.wav"))
    pcm, head = tts.trim_silence(pcm, SR)          # 去首尾静音（-42dB，留 40ms）
    pcm = tts.fade(pcm, SR, 8)                     # 8ms 淡入淡出，跟 cutter 落盘一致
    words = [{"text": w.text, "start": round(max(0.0, w.start - head), 3),
              "end": round(max(0.001, w.end - head), 3)} for w in words]
    tts.write_wav(wav, pcm)
    meta = {"ver": CACHE_VER, "text": text, "voice": VOICE,
            "dur": round(pcm.size / SR, 3), "words": words,
            "voiced": voiced_runs(pcm)}
    js.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"text": text, "pcm": pcm, **meta}


# ═══════════════════════════════════════════════════════════════════════
# 拼装 + 真值
# ═══════════════════════════════════════════════════════════════════════

def build(*, force: bool = False) -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    clips: list[dict] = []
    parts: list[np.ndarray] = []
    t = 0.0
    for ev in EVENTS:
        clip = synth_clip(ev["key"], ev["text"], force=force)
        pcm = clip["pcm"]
        start, end = t, t + pcm.size / SR
        voiced = [[round(start + a, 3), round(start + b, 3)] for a, b in clip["voiced"]]
        clips.append({
            "key": ev["key"], "kind": ev["kind"], "text": ev["text"], "line": ev["line"],
            "start": round(start, 3), "end": round(end, 3),
            "voiced": voiced, "artifact": ev.get("artifact"),
        })
        parts.append(pcm)
        gap = float(ev["gap"])
        parts.append(np.zeros(int(round(gap * SR)), dtype=np.int16))
        t = end + gap
    mix = np.concatenate(parts) if parts else np.zeros(0, dtype=np.int16)

    if NOISE_AMP > 0:                              # 极低底噪：让"静音"不是数字零
        rng = np.random.default_rng(RNG_SEED)
        mix = np.clip(mix.astype(np.int32) + rng.integers(-NOISE_AMP, NOISE_AMP + 1,
                                                           mix.size, dtype=np.int32),
                      -32768, 32767).astype(np.int16)
    peak = int(np.max(np.abs(mix.astype(np.int32)))) if mix.size else 0
    if peak > 30000:
        mix = (mix.astype(np.float32) * 30000 / peak).astype(np.int16)

    wav = OUT / "fixture.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(mix.tobytes())
    duration = round(mix.size / SR, 3)

    by_key = {c["key"]: c for c in clips}
    artifacts: list[dict] = []
    for art in ARTIFACTS:
        deleted = [by_key[k] for k in art["delete"]]
        good = by_key[art["good"]]
        d_start = min(c["voiced"][0][0] for c in deleted)
        d_end = max(c["voiced"][-1][1] for c in deleted)
        good_start = good["voiced"][0][0]
        artifacts.append({
            "id": art["id"], "type": art["type"], "note": art["note"],
            "deleted_keys": art["delete"], "good_key": art["good"],
            "deleted_text": "".join(c["text"] for c in deleted),
            # 作废段自己的发声区（"必须被剪掉"的部分）
            "deleted_voiced": [[d_start, d_end]],
            # 应当剪掉的区间 = [作废段开口, 有效段开口]（两端都是量出来的）
            "cut_truth": [round(d_start, 3), round(good_start, 3)],
        })

    # 正常长停顿真值（插进去的静音块；起点=上一段发声结束，终点=下一段发声开始）
    pauses: list[dict] = []
    for i in range(1, len(clips)):
        prev, cur = clips[i - 1], clips[i]
        gap = cur["voiced"][0][0] - prev["voiced"][-1][1]
        if gap >= 0.80:
            pauses.append({"after_key": prev["key"], "before_key": cur["key"],
                           "start": round(prev["voiced"][-1][1], 3),
                           "end": round(cur["voiced"][0][0], 3),
                           "length": round(gap, 3)})

    truth = {
        "duration": duration,
        "voice": VOICE,
        "sr": SR,
        "script": SCRIPT_LINES,
        "clips": clips,
        "artifacts": artifacts,
        "normal_pauses": pauses,
        "noise_amp": NOISE_AMP,
        "notes": [
            "真值发声区用 10ms RMS 能量包络（-38dBFS）从合成音频量得，不用 WordBoundary",
            "cut_truth = [作废段发声起点, 有效段发声起点]；剪点本身必然多含几十毫秒护音静音",
        ],
    }
    (OUT / "truth.json").write_text(json.dumps(truth, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
    (OUT / "script.txt").write_text("\n\n".join(SCRIPT_LINES), encoding="utf-8")
    return truth


def fmt_truth(truth: dict) -> str:
    rows = [["处", "类型", "作废文字", "作废发声区", "应剪区间", "剪长"]]
    for a in truth["artifacts"]:
        a0, a1 = a["deleted_voiced"][0]
        c0, c1 = a["cut_truth"]
        rows.append([a["id"], a["type"], a["deleted_text"],
                     f"{a0:.2f}–{a1:.2f}", f"{c0:.2f}–{c1:.2f}", f"{c1 - c0:.2f}s"])
    w = [max(len(str(r[i])) for r in rows) for i in range(len(rows[0]))]
    out = [" | ".join(str(c).ljust(w[i]) for i, c in enumerate(r)) for r in rows]
    out.insert(1, "-+-".join("-" * x for x in w))
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="造带重说的测试录音 + 真值")
    ap.add_argument("--force", action="store_true", help="强制重新合成（默认复用 src/ 缓存）")
    args = ap.parse_args(argv)
    truth = build(force=args.force)
    print(f"录音：{OUT / 'fixture.wav'}  {truth['duration']:.2f}s")
    print(f"稿件：{len(truth['script'])} 句   片段：{len(truth['clips'])} 段")
    print()
    print(fmt_truth(truth))
    print()
    for p in truth["normal_pauses"]:
        print(f"正常长停顿（cutter 的活，retake 不该剪）：{p['start']:.2f}–{p['end']:.2f} "
              f"{p['length']:.2f}s  （{p['after_key']} → {p['before_key']}）")
    print(f"\n真值：{OUT / 'truth.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
