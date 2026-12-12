"""造一条"真人感"的测试录音：带长停顿 + 口癖，并记录逐句真值时间轴。

用途：验证 ASR 对齐精度、自动剪辑（停顿/口癖）的召回与误剪。
产物：projects/_selftest/recorded/{recording.wav, truth.json, script.txt}

    ./.venv/bin/python scripts/make_messy_recording.py
"""
from __future__ import annotations

import json
import sys
import wave
from pathlib import Path

import numpy as np

from koubo import script as script_mod, tts

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "projects" / "_selftest" / "recorded"
SR = 48000
SCRIPT = ROOT / "examples" / "03-sales.txt"
STYLE = "sales"

# 在哪些句后插长停顿、哪些句前插口癖
PAUSE_AFTER = {0: 1.4, 2: 1.1, 4: 1.6, 6: 0.9}
FILLER_BEFORE = {2: "嗯，", 5: "那个，", 7: "就是说，"}


def synth(text: str, path: Path, voice: str = tts.DEFAULT_VOICE) -> np.ndarray:
    mp3 = path.with_suffix(".mp3")
    tts.synth_edge(text, voice, mp3, rate="+0%")
    wav = tts.to_wav(mp3, path.with_suffix(".wav"))
    pcm = tts.read_wav(wav)
    pcm, _head = tts.trim_silence(pcm)
    return tts.fade(pcm, SR, 6)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    from koubo.config import resolve_style
    style = resolve_style(STYLE)
    # 与 pipeline.stage_script 完全一致的断句参数，保证真值行 == 成片行
    parsed = script_mod.parse(SCRIPT.read_text(encoding="utf-8"),
                              max_chars=style.sub_max_chars * 2)
    lines = [ln.text for ln in parsed.lines]
    (OUT / "script.txt").write_text("\n\n".join(lines), encoding="utf-8")

    parts: list[np.ndarray] = []
    t = 0.0
    truth: list[dict] = []
    tmp = OUT / "_tmp"
    tmp.mkdir(exist_ok=True)

    for i, text in enumerate(lines):
        if i in FILLER_BEFORE:
            filler = synth(FILLER_BEFORE[i], tmp / f"f{i:02d}.wav")
            parts.append(filler)
            parts.append(np.zeros(int(0.12 * SR), dtype=np.int16))
            t += filler.size / SR + 0.12
        pcm = synth(text, tmp / f"s{i:02d}.wav")
        start = t
        parts.append(pcm)
        t += pcm.size / SR
        truth.append({"i": i, "text": text, "start": round(start, 3), "end": round(t, 3)})
        gap = PAUSE_AFTER.get(i, 0.35)
        parts.append(np.zeros(int(gap * SR), dtype=np.int16))
        t += gap

    mix = np.concatenate(parts)
    peak = int(np.max(np.abs(mix.astype(np.int32))))
    if peak > 30000:
        mix = (mix.astype(np.float32) * 30000 / peak).astype(np.int16)
    out = OUT / "recording.wav"
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(mix.tobytes())

    (OUT / "truth.json").write_text(json.dumps(
        {"duration": round(mix.size / SR, 3), "lines": truth,
         "pauses_after": PAUSE_AFTER, "fillers_before": FILLER_BEFORE,
         "expected_cut_seconds": round(sum(PAUSE_AFTER.values()) - len(PAUSE_AFTER) * 0.24, 2)},
        ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wav: {out}  dur={mix.size / SR:.2f}s  lines={len(truth)}")
    print(f"truth: {OUT / 'truth.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
