"""配音：文案 → 词级时间轴 + 一条人声主轨。

用 edge-tts（免费、无需 Key）逐句合成，拿到 WordBoundary 词级时间戳；
再逐句去头尾静音、按句尾停顿拼成整条 narration.wav，同时把每句的绝对时间
写回 Line/Words —— 后面的字幕与画面卡点全靠这张时间表。

没有 edge-tts 网络时降级到 macOS `say`（拿不到词级时间，只能按字数均分）。
用户自带录音时走 `file:` 前缀，按字数比例挂时间轴（后续可接 ASR 精修）。
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import wave
from pathlib import Path
from typing import Callable

import numpy as np

from .models import Line, Word

SR = 48000
FFMPEG = "ffmpeg"

# 常用中文音色（UI 兜底用；服务端会再拉一次 edge_tts 全量列表）
VOICES: list[dict] = [
    {"id": "zh-CN-YunxiNeural", "name": "云希 · 男 · 阳光青年", "gender": "male", "style": "口播/科技"},
    {"id": "zh-CN-YunyangNeural", "name": "云扬 · 男 · 新闻播音", "gender": "male", "style": "资讯/权威"},
    {"id": "zh-CN-YunjianNeural", "name": "云健 · 男 · 浑厚解说", "gender": "male", "style": "赛事/纪录片"},
    {"id": "zh-CN-YunxiaNeural", "name": "云夏 · 男 · 少年感", "gender": "male", "style": "轻松/剧情"},
    {"id": "zh-CN-XiaoxiaoNeural", "name": "晓晓 · 女 · 亲切自然", "gender": "female", "style": "口播/日常"},
    {"id": "zh-CN-XiaoyiNeural", "name": "晓伊 · 女 · 活泼", "gender": "female", "style": "带货/种草"},
    {"id": "zh-CN-XiaochenNeural", "name": "晓辰 · 女 · 知性", "gender": "female", "style": "知识/科普"},
    {"id": "zh-CN-XiaomoNeural", "name": "晓墨 · 女 · 情感", "gender": "female", "style": "故事/情绪"},
    {"id": "zh-CN-liaoning-XiaobeiNeural", "name": "晓北 · 女 · 东北", "gender": "female", "style": "方言/搞笑"},
    {"id": "zh-CN-shaanxi-XiaoniNeural", "name": "晓妮 · 女 · 陕西", "gender": "female", "style": "方言"},
    {"id": "zh-HK-HiuMaanNeural", "name": "HiuMaan · 女 · 粤语", "gender": "female", "style": "粤语"},
    {"id": "zh-TW-HsiaoChenNeural", "name": "曉臻 · 女 · 台湾腔", "gender": "female", "style": "台湾腔"},
]
DEFAULT_VOICE = "zh-CN-YunxiNeural"


class TTSError(RuntimeError):
    pass


# ---------------------------------------------------------------- 底层合成

async def _synth_edge(text: str, voice: str, rate: str, pitch: str,
                      out_mp3: Path) -> list[Word]:
    import edge_tts  # 延迟导入，服务端不装也能起

    comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch,
                                boundary="WordBoundary")
    words: list[Word] = []
    buf = bytearray()
    async for ch in comm.stream():
        if ch["type"] == "audio":
            buf.extend(ch["data"])
        elif ch["type"] == "WordBoundary":
            st = ch["offset"] / 1e7
            words.append(Word(text=ch["text"], start=st, end=st + ch["duration"] / 1e7))
    if not buf:
        raise TTSError("edge-tts 返回空音频（可能被限流或断网）")
    out_mp3.write_bytes(bytes(buf))
    return words


def synth_edge(text: str, voice: str, out_mp3: Path, *, rate: str = "+0%",
               pitch: str = "+0Hz", retries: int = 3) -> list[Word]:
    last: Exception | None = None
    for i in range(retries):
        try:
            return asyncio.run(_synth_edge(text, voice, rate, pitch, out_mp3))
        except Exception as e:  # noqa: BLE001 - 网络/限流都要重试
            last = e
            import time
            time.sleep(0.8 * (i + 1))
    raise TTSError(f"edge-tts 合成失败（{voice}）: {last}")


def synth_say(text: str, out_aiff: Path, voice: str = "Tingting") -> list[Word]:
    """macOS 兜底：没有词级时间，按字符均分估算。"""
    subprocess.run(["say", "-v", voice, "-o", str(out_aiff), text], check=True)
    dur = probe_duration(out_aiff)
    chars = max(1, len(text))
    step = dur / chars
    return [Word(text=c, start=i * step, end=(i + 1) * step) for i, c in enumerate(text)]


def probe_duration(path: str | Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True).stdout.strip()
    return float(out or 0)


def to_wav(src: str | Path, dst: str | Path, *, sr: int = SR, mono: bool = True) -> Path:
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-i", str(src),
         "-ac", "1" if mono else "2", "-ar", str(sr), "-c:a", "pcm_s16le", str(dst)],
        check=True)
    return dst


# ---------------------------------------------------------------- 音频处理

def read_wav(path: str | Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        assert w.getsampwidth() == 2, "只支持 16bit wav"
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype=np.int16)


def write_wav(path: str | Path, samples: np.ndarray, sr: int = SR) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(samples.astype(np.int16).tobytes())
    return path


def trim_silence(samples: np.ndarray, sr: int = SR, *, thresh_db: float = -42.0,
                 keep: float = 0.04) -> tuple[np.ndarray, float]:
    """去掉首尾静音，返回 (裁剪后样本, 被裁掉的头部秒数)。"""
    if samples.size == 0:
        return samples, 0.0
    # 10ms 窗 RMS 包络
    win = max(1, int(sr * 0.01))
    n = samples.size // win * win
    if n == 0:
        return samples, 0.0
    env = np.sqrt(np.mean((samples[:n].astype(np.float32).reshape(-1, win) / 32768.0) ** 2, axis=1))
    thresh = 10 ** (thresh_db / 20)
    idx = np.where(env > thresh)[0]
    if idx.size == 0:
        return samples, 0.0
    keep_n = int(keep * sr)
    start = max(0, idx[0] * win - keep_n)
    end = min(samples.size, (idx[-1] + 1) * win + keep_n)
    return samples[start:end], start / sr


def fade(samples: np.ndarray, sr: int = SR, ms: int = 8) -> np.ndarray:
    n = min(int(sr * ms / 1000), samples.size // 2)
    if n <= 0:
        return samples
    ramp = np.linspace(0.0, 1.0, n)
    out = samples.astype(np.float32)
    out[:n] *= ramp
    out[-n:] *= ramp[::-1]
    return out.astype(np.int16)


# ---------------------------------------------------------------- 主流程

def build_narration(pid_dir: str | Path, lines: list[Line], *, voice: str = DEFAULT_VOICE,
                    rate: str = "+0%", pitch: str = "+0Hz",
                    on_event: Callable[[str, float], None] | None = None,
                    locked_audio: str | None = None) -> dict:
    """逐句合成 → 拼主轨 → 回写 Line.start/end/words。

    返回 {'wav': 路径, 'words': 路径, 'duration': 秒, 'voice':..., 'engine':...}
    """
    d = Path(pid_dir)
    (d / "audio").mkdir(parents=True, exist_ok=True)

    # 模式一：用户自带整条录音（数字人/真人录制）
    if locked_audio:
        return _attach_recorded(d, lines, locked_audio)

    engine = "edge-tts"
    segs: list[tuple[np.ndarray, list[Word], float]] = []
    total = len(lines)
    for i, ln in enumerate(lines):
        if on_event:
            on_event("tts", 5 + 80 * i / max(1, total), f"合成第 {i+1}/{total} 句")
        mp3 = d / "audio" / f"s{i:03d}.mp3"
        wav = d / "audio" / f"s{i:03d}.wav"
        # 增量重跑的核心：同一句（文本+音色+语速）直接复用上次的波形和词时间，不再调 TTS
        from . import cache as _cache
        ck = _cache.key("tts", ln.text, voice, rate, pitch, "v2")
        hit_wav = _cache.restore("tts", ck, ".wav", wav)
        hit_meta = _cache.get("tts", ck, ".json")
        if hit_wav is not None and hit_meta is not None:
            try:
                meta = json.loads(Path(hit_meta).read_text(encoding="utf-8"))
                words = [Word(text=w["text"], start=float(w["start"]), end=float(w["end"]))
                         for w in meta.get("words") or []]
                raw = read_wav(hit_wav)
                pcm, head = trim_silence(raw)      # 和首次合成走完全相同的裁剪路径
                segs.append((fade(pcm), words, head))
                continue
            except Exception:  # noqa: BLE001 - 缓存脏了就当没有
                pass
        try:
            rel = synth_edge(ln.text, voice, mp3, rate=rate, pitch=pitch)
        except TTSError:
            if engine == "edge-tts":
                engine = "say-fallback"
            aiff = d / "audio" / f"s{i:03d}.aiff"
            rel = synth_say(ln.text, aiff)
            mp3 = aiff
        to_wav(mp3, wav)
        pcm = read_wav(wav)
        pcm, head = trim_silence(pcm)
        pcm_f = fade(pcm)
        _cache.put("tts", ck, wav)                     # 存的是"未 fade"的原波形
        try:
            meta_path = d / "audio" / f"s{i:03d}.words.json"
            meta_path.write_text(json.dumps(
                {"head": head, "words": [{"text": w.text, "start": w.start, "end": w.end}
                                         for w in rel]}, ensure_ascii=False), encoding="utf-8")
            _cache.put("tts", ck, meta_path, suffix=".json")
        except Exception:  # noqa: BLE001
            pass
        segs.append((pcm_f, rel, head))

    # 拼接：句间停顿 = line.pause_after（按角色给过不同长度），整体再收一点
    out_parts: list[np.ndarray] = []
    words_all: list[Word] = []
    t = 0.0
    for i, (ln, (pcm, rel, head)) in enumerate(zip(lines, segs)):
        dur = pcm.size / SR
        ln.start = round(t, 3)
        ln.end = round(t + dur, 3)
        ln.words = [Word(text=w.text, start=round(t + max(0.0, w.start - head), 3),
                         end=round(t + max(0.02, w.end - head), 3)) for w in rel]
        words_all.extend(ln.words)
        out_parts.append(pcm)
        gap = min(0.45, max(0.06, ln.pause_after))
        if i == len(lines) - 1:
            gap = 0.55
        pad = np.zeros(int(gap * SR), dtype=np.int16)
        out_parts.append(pad)
        t += dur + gap

    mix = np.concatenate(out_parts) if out_parts else np.zeros(SR, dtype=np.int16)
    peak = int(np.max(np.abs(mix.astype(np.int32)))) if mix.size else 0
    if peak > 30000:                      # 防止拼接口削波
        mix = (mix.astype(np.float32) * (30000 / peak)).astype(np.int16)
    wav_out = write_wav(d / "audio" / "narration.wav", mix)
    words_path = d / "audio" / "words.json"
    words_path.write_text(json.dumps(
        {"voice": voice, "rate": rate, "engine": engine,
         "duration": round(mix.size / SR, 3),
         "words": [w.to_dict() for w in words_all],
         "lines": [{"i": i, "text": ln.text, "start": ln.start, "end": ln.end}
                   for i, ln in enumerate(lines)]},
        ensure_ascii=False, indent=2), encoding="utf-8")
    return {"wav": str(wav_out), "words": str(words_path),
            "duration": round(mix.size / SR, 3), "voice": voice, "engine": engine}


def _attach_recorded(d: Path, lines: list[Line], audio: str) -> dict:
    """自带录音：先按字数比例挂时间轴（可后续接 ASR/SRT 精修）。"""
    src = Path(audio)
    if not src.exists():
        raise TTSError(f"录音文件不存在: {audio}")
    wav = to_wav(src, d / "audio" / "narration.wav")
    dur = probe_duration(wav)
    body = max(0.1, dur - 0.55 * len(lines) * 0.0)
    weights = [max(1, len(ln.text)) for ln in lines]
    total_w = sum(weights)
    t = 0.0
    for ln, w in zip(lines, weights):
        seg = (body - 0.16 * (len(lines) - 1)) * w / total_w
        ln.start, ln.end = round(t, 3), round(t + seg, 3)
        chars = [c for c in ln.text if c.strip()]
        step = seg / max(1, len(chars))
        ln.words = [Word(text=c, start=round(ln.start + k * step, 3),
                         end=round(ln.start + (k + 1) * step, 3))
                    for k, c in enumerate(chars)]
        t += seg + 0.16
    words_path = d / "audio" / "words.json"
    words_path.write_text(json.dumps(
        {"engine": "recorded", "duration": dur, "approx": True,
         "words": [w.to_dict() for ln in lines for w in ln.words]},
        ensure_ascii=False, indent=2), encoding="utf-8")
    return {"wav": str(wav), "words": str(words_path), "duration": dur,
            "engine": "recorded", "approx": True}


if __name__ == "__main__":
    import sys
    text = sys.argv[1] if len(sys.argv) > 1 else "测试一下配音，这条口播大概五秒钟。"
    out = Path("/tmp/koubo_tts_test")
    out.mkdir(exist_ok=True)
    l = Line(text=text, start=0, end=0)
    info = build_narration(out, [l], voice=DEFAULT_VOICE)
    print(json.dumps({**info, "line": l.to_dict()}, ensure_ascii=False, indent=2)[:1200])
