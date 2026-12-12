"""口播工坊 —— 混音台（人声处理 / BGM 侧链闪避 / 音效放置 / 总线响度）。

对外只有一个函数：

    mix(narration=..., out_path=..., duration=..., bgm=..., cues=[...], style_key=...)

内部全部用 ffmpeg 子进程实现，参数集中在本文件的"常量区"，每一步打印耗时；
任何一步失败都抛带命令尾部的 RuntimeError，不让错误静默变成一条静音视频。

信号链（全是 48kHz 立体声）：

    narration -- highpass90 -- acompressor -- deess(7k -2.5dB) -- apad/atrim -- adelay(lead_in)
                                    ├─→ 直接进总线（voice）
                                    └─→ 作 sidechain key
    bgm       -- 2k -2dB -- fade in 0.8 -- fade out 1.5 -- volume(--22dB) -- sidechaincompress
                 (ratio 8 / attack 20ms / release 300ms，由人声触发闪避)
    sfx[i]    -- atrim -- volume(每 cue gain，落在人声区间再 -3dB) -- adelay(cue.at)
    ── amix(normalize=0) ── loudnorm 两遍（I=-14 LUFS / TP=-1.5 / LRA=11）── alimiter ── 24bit wav

时间轴约定：`Cue.at` 是"最终成片时间"（从 0 起算，不是相对 narration），
narration 整体后移 `lead_in`。adelay 以毫秒为单位，量化误差 ≤1ms，远好于 ±10ms 要求。
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

from koubo import config
from koubo.models import Cue

# ═══════════════════════════════════════════════════════════════════════
# 常量区（要调混音手感只改这里）
# ═══════════════════════════════════════════════════════════════════════

FFMPEG = os.environ.get("KOUBO_FFMPEG", "/opt/homebrew/bin/ffmpeg")
SR = 48000
CHANNELS = 2

# —— 人声
VOICE_HPF_HZ = 90.0                     # 去隆隆/桌面震动
VOICE_COMP = ("threshold=0.126:ratio=2.6:attack=8:release=180:makeup=1.6"
              ":knee=2.8:link=average:detection=rms")   # threshold 0.126 ≈ -18 dBFS
VOICE_DEESS_HZ = 7000.0                 # 齿音区（没有 deesser，用窄 Q 搁架压一点）
VOICE_DEESS_Q = 1.3
VOICE_DEESS_DB = -2.5
VOICE_MUD_HZ = 320.0                    # 手机外放的"糊"区，轻轻收一层
VOICE_MUD_DB = -1.2
VOICE_MUD_Q = 0.9

# —— BGM
BGM_FADE_IN_S = 0.8
BGM_FADE_OUT_S = 1.5
BGM_MAKE_ROOM_HZ = 2000.0               # 1~3kHz 给人声让位
BGM_MAKE_ROOM_Q = 1.0
BGM_MAKE_ROOM_DB = -2.0
BGM_SIDECHAIN = ("threshold=0.05:ratio=8:attack=20:release=300:makeup=1"
                 ":knee=2.8:link=average:detection=rms")   # 0.05 ≈ -26 dBFS
# 侧链 key 先规一到固定 RMS：否则 TTS 音量小的句子会让闪避"几乎不动作"
KEY_TARGET_RMS_DBFS = -14.0
KEY_GAIN_MIN_DB, KEY_GAIN_MAX_DB = -12.0, 24.0
SFX_IN_SPEECH_DB = -3.0                 # 音效落在人声区间时再压 3dB

# —— 总线
LOUDNORM_I = -14.0
LOUDNORM_TP = -1.5
LOUDNORM_LRA = 11.0
LIMITER = "alimiter=limit=0.891:attack=5:release=60:level=0:latency=true"  # 0.891≈-1dBFS；latency=true 补偿 5ms lookahead
OUT_CODEC = "pcm_s24le"

# Cue.gain_db 的 dataclass 默认值是 -6.0；这个值视为"没指定"，回退到 style.sfx_gain_db
CUE_DEFAULT_GAIN_DB = -6.0
SPEECH_MARGIN_S = 0.03                  # 判定"音效落在人声区间"的边界容差


# ═══════════════════════════════════════════════════════════════════════
# ffmpeg 小工具
# ═══════════════════════════════════════════════════════════════════════

class MixError(RuntimeError):
    """混音失败（带 ffmpeg 命令与 stderr 尾部，方便定位）。"""


def _require_ffmpeg() -> str:
    if not os.path.exists(FFMPEG):
        raise MixError(f"找不到 ffmpeg：{FFMPEG}（可用环境变量 KOUBO_FFMPEG 覆盖）")
    return FFMPEG


def _run(cmd: list[str], *, what: str, timeout: float = 900.0) -> subprocess.CompletedProcess:
    t0 = time.time()
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout)
    dt = time.time() - t0
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-8:]
        raise MixError(f"{what} 失败（{dt:.2f}s，exit {proc.returncode}）\n命令: "
                       f"{' '.join(cmd)}\n{'  '.join(tail)}")
    print(f"[audio] {what}: {dt:.2f}s")
    return proc


def _parse_ebur128(err: str) -> dict:
    """从 ebur128 的 stderr 里取 Summary 段（逐帧日志里也有 I:/Peak:，必须只看汇总）。

    逐帧行形如 `t: 0.1 M: -70.0 S: -70.0 I: -70.0 LUFS`，开头几帧永远是 -70；
    拿第一个匹配会把一条正常的曲子读成"静音"，所以先切到 "Summary:" 之后。
    """
    res: dict[str, float | None] = {"lufs": None, "true_peak_dbfs": None,
                                    "lra": None, "threshold": None}
    if "Summary:" not in err:
        # 没有汇总段（ffmpeg 异常退出/文件过短）就返回 None，绝不回退到"第一个匹配"：
        # 逐帧日志的开头几帧永远是 -70，那会把一条正常成片读成静音。
        return res
    summary = err.split("Summary:", 1)[-1]
    m = re.search(r"^\s*I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", summary, re.M)
    res["lufs"] = float(m.group(1)) if m else None
    m = re.search(r"^\s*Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", summary, re.M)
    res["true_peak_dbfs"] = float(m.group(1)) if m else None
    m = re.search(r"^\s*LRA:\s*(-?\d+(?:\.\d+)?)\s*LU\b", summary, re.M)
    res["lra"] = float(m.group(1)) if m else None
    m = re.search(r"^\s*Threshold:\s*(-?\d+(?:\.\d+)?)\s*LUFS", summary, re.M)
    res["threshold"] = float(m.group(1)) if m else None
    return res


def measure_loudness(path: str | Path) -> dict:
    """用 ffmpeg ebur128 量一个文件的整体响度（LUFS / true peak / LRA）。"""
    _require_ffmpeg()
    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-nostats", "-i", str(path),
         "-af", "ebur128=peak=true", "-f", "null", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
    if proc.returncode != 0:
        raise MixError("ebur128 测量失败: " + proc.stderr.decode("utf-8", "replace")[-600:])
    return _parse_ebur128(proc.stderr.decode("utf-8", "replace"))


def _decode_stereo(path: str | Path) -> np.ndarray:
    """解成 (n,2) float64 @48kHz，只用于分析（响度/波形/落点），不参与混音。"""
    _require_ffmpeg()
    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-nostats", "-v", "error", "-i", str(path),
         "-f", "f32le", "-ac", "2", "-ar", str(SR), "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
    if proc.returncode != 0:
        raise MixError(f"分析解码失败 {path}: " + proc.stderr.decode("utf-8", "replace")[-400:])
    return np.frombuffer(proc.stdout, dtype="<f4").astype(np.float64).reshape(-1, 2)


def _wav_duration(path: str | Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / float(w.getframerate())


def _decode_mono(path: str | Path) -> np.ndarray:
    """任意音频 → 48kHz 单声道 float32 numpy（用于语音区间检测）。"""
    _require_ffmpeg()
    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-nostats", "-v", "error", "-i", str(path),
         "-f", "f32le", "-ac", "1", "-ar", str(SR), "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
    if proc.returncode != 0:
        raise MixError("解码 narration 失败: " + proc.stderr.decode("utf-8", "replace")[-600:])
    return np.frombuffer(proc.stdout, dtype="<f4").astype(np.float64)


# ═══════════════════════════════════════════════════════════════════════
# 语音区间（用于"人声内的音效再压 3dB"）
# ═══════════════════════════════════════════════════════════════════════

def speech_regions(narration: str | Path, *, hop_s: float = 0.02,
                   min_gap_s: float = 0.15, min_len_s: float = 0.12) -> list[tuple[float, float]]:
    """从 narraration 波形里找说话区间（20ms RMS + 自适应阈值 + 填小缝）。"""
    x = _decode_mono(narration)
    hop = max(1, int(round(hop_s * SR)))
    nframes = len(x) // hop
    if nframes < 2:
        return []
    frames = x[: nframes * hop].reshape(nframes, hop)
    rms = np.sqrt(np.mean(frames ** 2, axis=1) + 1e-12)
    db = 20.0 * np.log10(rms + 1e-9)
    floor = float(np.percentile(db, 20))
    thr = max(floor + 8.0, -55.0)
    mask = db > thr
    # 填掉句内小缝（标点处的停顿不算"无人声"）
    min_gap_frames = int(round(min_gap_s / hop_s))
    i = 0
    while i < len(mask):
        if not mask[i]:
            j = i
            while j < len(mask) and not mask[j]:
                j += 1
            if 0 < i and j < len(mask) and (j - i) <= min_gap_frames:
                mask[i:j] = True
            i = j
        else:
            i += 1
    regions: list[tuple[float, float]] = []
    i = 0
    while i < len(mask):
        if mask[i]:
            j = i
            while j < len(mask) and mask[j]:
                j += 1
            if (j - i) * hop_s >= min_len_s:
                regions.append((i * hop_s, j * hop_s))
            i = j
        else:
            i += 1
    return regions


def compute_key_gain_db(narration: str | Path,
                        speech: list[tuple[float, float]]) -> float:
    """把侧链 key 的"说话段 RMS"规一到 KEY_TARGET_RMS_DBFS，闪避深度才稳定。"""
    x = _decode_mono(narration)
    if speech:
        idx = np.concatenate([np.arange(int(a * SR), min(int(b * SR), len(x)))
                              for a, b in speech] or [np.arange(0)])
        seg = x[idx] if len(idx) else x
    else:
        seg = x
    rms = float(np.sqrt(np.mean(seg ** 2) + 1e-12))
    rms_db = 20.0 * math.log10(rms + 1e-12)
    return float(np.clip(KEY_TARGET_RMS_DBFS - rms_db, KEY_GAIN_MIN_DB, KEY_GAIN_MAX_DB))


def _overlaps(regions: list[tuple[float, float]], a: float, b: float,
              margin: float = SPEECH_MARGIN_S) -> bool:
    for s, e in regions:
        if a < e + margin and b > s - margin:
            return True
    return False


# ═══════════════════════════════════════════════════════════════════════
# 滤镜链片段
# ═══════════════════════════════════════════════════════════════════════

def voice_filter(duration: float, lead_in: float) -> str:
    return ",".join([
        f"aresample={SR}",
        "aformat=sample_fmts=fltp:channel_layouts=stereo",
        f"highpass=f={VOICE_HPF_HZ:g}:poles=2",
        f"acompressor={VOICE_COMP}",
        f"equalizer=f={VOICE_MUD_HZ:g}:t=q:w={VOICE_MUD_Q:g}:g={VOICE_MUD_DB:g}",
        f"equalizer=f={VOICE_DEESS_HZ:g}:t=q:w={VOICE_DEESS_Q:g}:g={VOICE_DEESS_DB:g}",
        f"apad=whole_dur={duration:.3f}",
        f"atrim=0:{duration:.3f}",
        f"adelay={int(round(lead_in * 1000))}|{int(round(lead_in * 1000))}",
        "asetpts=PTS-STARTPTS",
    ])


def bgm_filter(duration: float, gain_db: float, *, sidechain: bool = True) -> str:
    fade_out_st = max(0.0, duration - BGM_FADE_OUT_S)
    parts = [
        f"aresample={SR}",
        "aformat=sample_fmts=fltp:channel_layouts=stereo",
        f"atrim=0:{duration:.3f}",
        f"equalizer=f={BGM_MAKE_ROOM_HZ:g}:t=q:w={BGM_MAKE_ROOM_Q:g}:g={BGM_MAKE_ROOM_DB:g}",
        f"afade=t=in:st=0:d={BGM_FADE_IN_S:g}",
        f"afade=t=out:st={fade_out_st:.3f}:d={BGM_FADE_OUT_S:g}",
        f"volume={gain_db:g}dB",
        "asetpts=PTS-STARTPTS",
    ]
    chain = ",".join(parts)
    if sidechain:
        chain += f",sidechaincompress={BGM_SIDECHAIN}"
    return chain


def sfx_filter(sfx_dur: float, play_dur: float, gain_db: float,
               delay_ms: int) -> str:
    d = max(0.01, min(play_dur, sfx_dur))
    return ",".join([
        f"aresample={SR}",
        "aformat=sample_fmts=fltp:channel_layouts=stereo",
        f"atrim=0:{d:.3f}",
        f"volume={gain_db:g}dB",
        f"adelay={delay_ms}|{delay_ms}",
        "asetpts=PTS-STARTPTS",
    ])


# ═══════════════════════════════════════════════════════════════════════
# 主函数
# ═══════════════════════════════════════════════════════════════════════

def _resolve_bgm(bgm: str) -> str | None:
    """解析 BGM：显式路径 → assets/bgm/<名字>.wav。

    仓库默认不预置 BGM（版权与体积原因）。找不到时返回 None，
    由上层跳过混音、只出人声＋音效，不让整条流水线因缺 BGM 失败。
    需要 BGM 时：`python -m koubo.bgmgen` 生成，或自行放同名 wav 到 assets/bgm/。
    """
    p = Path(bgm)
    if p.exists():
        return str(p)
    cand = config.BGM_DIR / (bgm if bgm.endswith(".wav") else bgm + ".wav")
    if cand.exists():
        return str(cand)
    return None


def _resolve_sfx(name: str, sfx_dir: str | None) -> str:
    base = Path(sfx_dir) if sfx_dir else config.SFX_DIR
    p = base / (name if name.endswith(".wav") else name + ".wav")
    if not p.exists():
        have = sorted(x.stem for x in base.glob("*.wav")) if base.exists() else []
        raise MixError(f"音效不存在：{p}\n现有音效: {', '.join(have) or '（空）'}")
    return str(p)


def _plan_cues(cues: list[Cue], *, sfx_dir: str | None, style_sfx_gain: float,
               duration: float, speech: list[tuple[float, float]],
               lead_in: float = 0.0) -> list[dict]:
    """把 Cue 翻译成 ffmpeg 输入参数：路径 / 增益 / 延迟 / 播放长度。"""
    plan: list[dict] = []
    for cue in cues:
        if cue.kind not in ("sfx", "music"):
            print(f"[audio] 跳过未知 cue.kind={cue.kind!r}（name={cue.name}）")
            continue
        if cue.at < 0 or cue.at >= duration:
            print(f"[audio] 跳过越界 cue {cue.name}@{cue.at:.3f}s（时长 {duration:.2f}s）")
            continue
        path = _resolve_sfx(cue.name, sfx_dir)
        sfx_dur = _wav_duration(path)
        explicit = cue.gain_db is not None and abs(float(cue.gain_db) - CUE_DEFAULT_GAIN_DB) > 1e-9
        gain = float(cue.gain_db) if explicit else float(style_sfx_gain)
        play = min(cue.duration, sfx_dur, duration - cue.at) if cue.duration else \
            min(sfx_dur, duration - cue.at)
        # speech 是 narration 内的时间，换算到成片时间轴
        speech_tl = [(a + lead_in, b + lead_in) for a, b in speech]
        in_speech = _overlaps(speech_tl, cue.at, cue.at + max(play, 0.0))
        if in_speech:
            gain += SFX_IN_SPEECH_DB                # 落在人声区间：再压 3dB
        plan.append({
            "name": cue.name, "path": path, "at": float(cue.at),
            "gain_db": gain, "base_gain_db": float(cue.gain_db) if explicit else None,
            "in_speech": in_speech, "play": play, "sfx_dur": sfx_dur,
            "delay_ms": int(round(cue.at * 1000)),
        })
    return plan


def _render_premix(*, narration: str, out_premix: str, duration: float, lead_in: float,
                   bgm: str | None, bgm_gain_db: float, plan: list[dict],
                   key_gain_db: float = 0.0) -> str:
    """第一遍：人声 + BGM(闪避) + 音效 → float32 预混（不做总线响度）。"""
    cmd = [_require_ffmpeg(), "-hide_banner", "-nostats", "-y", "-i", narration]
    if bgm:
        # 循环床底乐：BGM 通常 45~75s，比成片短就无缝接
        cmd += ["-stream_loop", "-1", "-i", bgm]
    for c in plan:
        cmd += ["-i", c["path"]]

    fc: list[str] = []
    fc.append(f"[0:a]{voice_filter(duration, lead_in)}[voice]")
    if bgm:
        fc.append("[voice]asplit=2[vmix][vkey]")
        fc.append(f"[1:a]{bgm_filter(duration, bgm_gain_db, sidechain=False)}[bgmp]")
        fc.append(f"[vkey]volume={key_gain_db:.2f}dB[vkey2]")
        fc.append(f"[bgmp][vkey2]sidechaincompress={BGM_SIDECHAIN}[bgm]")
        buses = ["[vmix]", "[bgm]"]
        first_sfx = 2
    else:
        fc.append("[voice]anull[vmix]")
        buses = ["[vmix]"]
        first_sfx = 1

    for k, c in enumerate(plan):
        idx = first_sfx + k
        fc.append(f"[{idx}:a]{sfx_filter(c['sfx_dur'], c['play'], c['gain_db'], c['delay_ms'])}[sfx{k}]")
        buses.append(f"[sfx{k}]")

    if len(buses) == 1:
        fc.append("[vmix]anull[pm]")
    else:
        fc.append(f"{''.join(buses)}amix=inputs={len(buses)}:duration=longest"
                  f":dropout_transition=0:normalize=0[pm]")

    cmd += ["-filter_complex", ";".join(fc), "-map", "[pm]",
            "-ar", str(SR), "-ac", str(CHANNELS), "-c:a", "pcm_f32le",
            "-t", f"{duration:.3f}", out_premix]
    _run(cmd, what=f"预混（{len(plan)} 个音效{' + BGM 闪避' if bgm else ''}）")
    return out_premix


def _loudnorm_measure(path: str) -> dict:
    cmd = [_require_ffmpeg(), "-hide_banner", "-nostats", "-i", path, "-af",
           f"loudnorm=I={LOUDNORM_I:g}:TP={LOUDNORM_TP:g}:LRA={LOUDNORM_LRA:g}"
           f":print_format=json", "-f", "null", "-"]
    proc = _run(cmd, what="总线响度测量（loudnorm pass1）")
    err = proc.stderr.decode("utf-8", "replace")
    m = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", err, re.S)
    if not m:
        raise MixError("loudnorm 没吐 JSON：\n" + err[-800:])
    return json.loads(m[-1])


def _meas_usable(meas: dict) -> bool:
    """loudnorm 一测量结果能不能用：静音输入会吐 "-inf"，LRA 是正数，别一起判。"""
    try:
        i = float(meas.get("input_i"))
        tp = float(meas.get("input_tp"))
        lra = float(meas.get("input_lra"))
        th = float(meas.get("input_thresh"))
    except (TypeError, ValueError):
        return False
    if not all(math.isfinite(v) for v in (i, tp, lra, th)):
        return False
    return -99.0 <= i <= 0.0 and -99.0 <= tp <= 0.0 and -99.0 <= th <= 0.0 and 0.0 <= lra <= 99.0


def _encode_plain(premix: str, out_path: str, duration: float) -> str:
    """不要 loudnorm 的直出（预混是静音/极短时的兜底），只过 limiter。"""
    cmd = [_require_ffmpeg(), "-hide_banner", "-nostats", "-y", "-i", premix,
           "-af", LIMITER, "-ar", str(SR), "-ac", str(CHANNELS), "-c:a", OUT_CODEC,
           "-t", f"{duration:.3f}", out_path]
    _run(cmd, what="总线直出（预混近乎静音，跳过 loudnorm）")
    return out_path


def _loudnorm_final(premix: str, out_path: str, meas: dict, duration: float) -> str:
    fc = (f"loudnorm=I={LOUDNORM_I:g}:TP={LOUDNORM_TP:g}:LRA={LOUDNORM_LRA:g}"
          f":measured_I={meas['input_i']}:measured_TP={meas['input_tp']}"
          f":measured_LRA={meas['input_lra']}:measured_thresh={meas['input_thresh']}"
          f":offset={meas['target_offset']}:linear=true,"
          + LIMITER)
    cmd = [_require_ffmpeg(), "-hide_banner", "-nostats", "-y", "-i", premix,
           "-af", fc, "-ar", str(SR), "-ac", str(CHANNELS), "-c:a", OUT_CODEC,
           "-t", f"{duration:.3f}", out_path]
    _run(cmd, what="总线 loudnorm(linear) + alimiter")
    return out_path


def mix(*, narration: str, out_path: str, duration: float, bgm: str | None = None,
        bgm_gain_db: float = -22.0, cues: list[Cue] | None = None,
        sfx_dir: str | None = None, style_key: str = "knowledge",
        lead_in: float = 0.0, lead_out: float = 0.6) -> str:
    """混一条成片音轨（人声 + 闪避 BGM + 精确落点音效），返回 out_path。

    narration : 人声文件（wav/mp3/aac 均可，ffmpeg 能解就行）
    duration  : 成片总时长（秒）；narration 不足会补静音，超出会裁切
    bgm       : BGM 文件路径，或 assets/bgm 下的名字（如 "tech"）
    cues      : 音效提示点，Cue.at 是最终成片时间轴
    lead_in   : narration 整体后移多少秒（给开场画面/音效留空间）
    lead_out  : 人声结束后留多少秒余量（不够时会告警）
    """
    t_start = time.time()
    if not os.path.exists(narration):
        raise MixError(f"narration 不存在：{narration}")
    if duration <= 0:
        raise MixError(f"duration 必须 > 0（收到 {duration}）")
    _require_ffmpeg()
    style = config.resolve_style(style_key)
    bgm_path = _resolve_bgm(bgm) if bgm else None

    narr_dur = _decode_mono(narration).size / SR
    narr_end = lead_in + narr_dur
    if narr_end + lead_out > duration + 0.01:
        print(f"[audio] 警告：人声结束 {narr_end:.2f}s + 余量 {lead_out:.2f}s > 时长 "
              f"{duration:.2f}s，尾部会被裁切")

    speech = speech_regions(narration)
    key_gain = compute_key_gain_db(narration, speech) if bgm_path else 0.0
    plan = _plan_cues(cues or [], sfx_dir=sfx_dir, style_sfx_gain=style.sfx_gain_db,
                      duration=duration, speech=speech, lead_in=lead_in)

    out_p = Path(out_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="koubo_mix_")
    premix = os.path.join(tmpdir, "premix.f32.wav")
    try:
        _render_premix(narration=narration, out_premix=premix, duration=duration,
                       lead_in=lead_in, bgm=bgm_path, bgm_gain_db=bgm_gain_db, plan=plan,
                       key_gain_db=key_gain)
        meas = _loudnorm_measure(premix)
        if _meas_usable(meas):
            _loudnorm_final(premix, str(out_p), meas, duration)
        else:
            print("[audio] 警告：预混近乎静音（loudnorm 量不出有效值），跳过响度归一化")
            _encode_plain(premix, str(out_p), duration)
    finally:
        for f in Path(tmpdir).glob("*"):
            try:
                f.unlink()
            except OSError:
                pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass

    final = measure_loudness(out_p)
    if final["lufs"] is None or final["lufs"] <= -69.0:
        # 兜底：ebur128 汇总缺失或读到近似静音，用 loudnorm 的 JSON（只吐一个块）复核一次
        try:
            alt = _loudnorm_measure(str(out_p))
        except MixError:
            alt = {}
        if _meas_usable(alt):
            print("[audio] 注意：ebur128 汇总不可用，已用 loudnorm JSON 复核输出响度")
            final = {"lufs": float(alt["input_i"]), "true_peak_dbfs": float(alt["input_tp"]),
                     "lra": float(alt["input_lra"]), "threshold": None}
    print(f"[audio] 人声 {narr_dur:.2f}s @ {lead_in:.2f}s，语音区间 {len(speech)} 段，"
          f"侧链 key 增益 {key_gain:+.1f}dB，"
          f"音效 {len(plan)} 个（其中 {sum(1 for c in plan if c['in_speech'])} 个落在人声段 -3dB）")
    for c in plan:
        tag = "人声段" if c["in_speech"] else "空档"
        print(f"[audio]   {c['name']:<9} @ {c['at']:6.3f}s  {c['gain_db']:+5.1f} dB  {tag}")
    def _fmt(v, unit=""):
        return "n/a" if v is None else f"{v:.2f}{unit}"
    print(f"[audio] 输出 {out_p}  总耗时 {time.time() - t_start:.2f}s  "
          f"LUFS {_fmt(final['lufs'])}  TP {_fmt(final['true_peak_dbfs'], ' dBFS')}  "
          f"LRA {_fmt(final['lra'], ' LU')}")
    return str(out_p)


# ═══════════════════════════════════════════════════════════════════════
# 自检：edge-tts 造 3 句口播 → 混 25s → 量响度/闪避/落点精度
# ═══════════════════════════════════════════════════════════════════════

def _tts_narration(out_wav: str, workdir: Path) -> str:
    """edge-tts 合成 3 句中文口播，句间 0.45s 停顿，拼成一条 24bit wav。"""
    import asyncio
    import edge_tts

    from koubo.sfxgen import write_wav

    sentences = ["今天聊一个反常识的结论。",
                 "大多数人以为努力就够了。",
                 "其实选择比努力更重要。"]
    voice = "zh-CN-YunxiNeural"
    chunks: list[np.ndarray] = []
    for i, text in enumerate(sentences):
        mp3 = workdir / f"tts_{i}.mp3"
        asyncio.run(edge_tts.Communicate(text, voice).save(str(mp3)))
        proc = subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-i", str(mp3),
                               "-f", "f32le", "-ac", "1", "-ar", str(SR), "-"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        if proc.returncode != 0:
            raise MixError("edge-tts mp3 解码失败: " + proc.stderr.decode("utf-8", "replace")[-400:])
        chunks.append(np.frombuffer(proc.stdout, dtype="<f4").astype(np.float64))
        if i < len(sentences) - 1:
            chunks.append(np.zeros(int(0.45 * SR)))
    x = np.concatenate(chunks)
    peak = float(np.max(np.abs(x))) or 1.0
    x = x / peak * 0.7
    write_wav(out_wav, x, sr=SR)
    return out_wav


def _render_bgm_stem(narration: str, bgm: str, duration: float, gain_db: float,
                     out_path: str, *, sidechain: bool, lead_in: float = 0.0) -> str:
    """只渲染 BGM 支路（带/不带闪避），给自检量"闪避到底压了多少 dB"。"""
    fc = f"[1:a]{bgm_filter(duration, gain_db, sidechain=False)}[bgmp]"
    if sidechain:
        kg = compute_key_gain_db(narration, speech_regions(narration))
        fc += (";[0:a]" + voice_filter(duration, lead_in) + "[vkey]"
               + f";[vkey]volume={kg:.2f}dB[vkey2]"
               + f";[bgmp][vkey2]sidechaincompress={BGM_SIDECHAIN}[out]")
    else:
        fc += ";[bgmp]anull[out]"
    cmd = [_require_ffmpeg(), "-hide_banner", "-nostats", "-y", "-i", narration,
           "-stream_loop", "-1", "-i", bgm, "-filter_complex", fc, "-map", "[out]",
           "-ar", str(SR), "-ac", "2", "-c:a", "pcm_f32le",
           "-t", f"{duration:.3f}", out_path]
    _run(cmd, what=f"BGM 支路（{'闪避' if sidechain else '无闪避'}）")
    return out_path


def _rms_db(x: np.ndarray) -> float:
    return 20.0 * math.log10(float(np.sqrt(np.mean(x ** 2) + 1e-12)) + 1e-12)


def _detect_onset(path: str, t_expected: float, search_s: float = 0.25) -> float:
    """在 [t-60ms, t+search] 的瞬态带（>400Hz）包络上找 30% 阈值穿越点。

    用高通后的包络是为了避开低频正弦（impact 的 sub）和双音提示音的第二音（notify）
    把"最大上升沿"抢走；返回相对预期的时间差（ms）。
    """
    from koubo.sfxgen import biquad, fft_filter

    x = _decode_stereo(path)
    mono = x.mean(axis=1)
    hp = fft_filter(mono, *biquad("hp", 400.0, 0.7))
    hop = int(0.002 * SR)
    a = max(0, int((t_expected - 0.06) * SR))
    b = min(len(hp), int((t_expected + search_s) * SR))
    seg = hp[a:b]
    n = len(seg) // hop
    env = np.sqrt(np.mean(seg[: n * hop].reshape(n, hop) ** 2, axis=1) + 1e-12)
    peak = float(np.max(env))
    k = int(np.argmax(env > 0.3 * peak)) if peak > 0 else 0
    onset = (a + k * hop) / SR
    return (onset - t_expected) * 1000.0


def selftest() -> int:
    from koubo.models import Cue
    from koubo.sfxgen import read_wav

    workdir = config.WORKSPACE / "_selftest" / "audio"
    workdir.mkdir(parents=True, exist_ok=True)
    print(f"[audio] 自检目录 {workdir}")

    narration = str(workdir / "narration.wav")
    _tts_narration(narration, workdir)
    from koubo.sfxgen import read_wav as _rw
    nw, _ = _rw(narration)
    print(f"[audio] edge-tts narration: {len(nw) / SR:.2f}s, {workdir / 'narration.wav'}")

    duration = 25.0
    lead_in = 1.2
    cues = [
        Cue(kind="sfx", name="whoosh", at=1.30, gain_db=-12.0),
        Cue(kind="sfx", name="pop", at=3.00, gain_db=-10.0),
        Cue(kind="sfx", name="ding", at=9.60, gain_db=-9.0),
        Cue(kind="sfx", name="swipe", at=13.00, gain_db=-11.0),
        Cue(kind="sfx", name="riser", at=18.00, gain_db=-12.0),
        Cue(kind="sfx", name="impact", at=21.50, gain_db=-8.0),
    ]
    mix_path = str(workdir / "mix.wav")
    t0 = time.time()
    mix(narration=narration, out_path=mix_path, duration=duration,
        bgm="tech", bgm_gain_db=-22.0, cues=cues, sfx_dir=str(config.SFX_DIR),
        style_key="knowledge", lead_in=lead_in, lead_out=0.6)
    mix_secs = time.time() - t0

    print("\n=== 1) 整体响度（ebur128，目标 -14 LUFS / TP <= -1.5）===")
    total = measure_loudness(mix_path)
    print(f"  integrated {total['lufs']:.2f} LUFS   true peak {total['true_peak_dbfs']:.2f} dBFS"
          f"   LRA {total['lra']:.2f} LU   混音耗时 {mix_secs:.2f}s")

    print("\n=== 2) 闪避证据：同一 BGM 支路，开/关 sidechain，在人声段量 RMS ===")
    ducked = str(workdir / "bgm_stem_ducked.wav")
    dry = str(workdir / "bgm_stem_dry.wav")
    _render_bgm_stem(narration, str(config.BGM_DIR / "tech.wav"), duration, -22.0, ducked,
                     sidechain=True, lead_in=lead_in)
    _render_bgm_stem(narration, str(config.BGM_DIR / "tech.wav"), duration, -22.0, dry,
                     sidechain=False, lead_in=lead_in)
    xd = _decode_stereo(ducked)
    xc = _decode_stereo(dry)
    speech = [(a + lead_in, b + lead_in) for a, b in speech_regions(narration)]
    print(f"  语音区间（成片时间轴）: {[(round(a, 2), round(b, 2)) for a, b in speech]}")
    # 只在"说话的那几段样本"上量，避免把句子之间的空档算进来稀释掉
    idx_parts = [np.arange(int(a * SR), min(int(b * SR), len(xd))) for a, b in speech]
    idx = np.concatenate(idx_parts) if idx_parts else np.arange(0)
    dd = _rms_db(xd[idx]) - _rms_db(xc[idx])
    print(f"  全部说话段合计: 有闪避 {_rms_db(xd[idx]):.2f} dBFS / "
          f"无闪避 {_rms_db(xc[idx]):.2f} dBFS → 压低 {abs(dd):.2f} dB")
    for a, b in speech:
        ia, ib = int(a * SR), int(b * SR)
        print(f"    段 {a:5.2f}-{b:5.2f}s: {_rms_db(xc[ia:ib]) - _rms_db(xd[ia:ib]):+5.1f} dB")
    ia, ib = int(15.0 * SR), int(17.0 * SR)
    print(f"  纯 BGM 段 15~17s（无闪避信号处）: 有闪避 {_rms_db(xd[ia:ib]):.2f} / "
          f"无闪避 {_rms_db(xc[ia:ib]):.2f} dBFS（应基本一致）")

    print("\n=== 3) 成片里人声段 vs BGM-only 段的电平 ===")
    for label, (a, b) in (("人声段 1.4~3.6s", (1.4, 3.6)), ("纯 BGM 段 15~17s", (15.0, 17.0))):
        seg = mix_path
        m = measure_loudness_segment(seg, a, b)
        print(f"  {label}: {m['lufs']:.2f} LUFS  TP {m['true_peak_dbfs']:.2f} dBFS")

    print("\n=== 4) 音效落点精度（静音人声 + 无 BGM，只放 6 个锐起音，量 onset 偏差）===")
    silence = str(workdir / "silence_25s.wav")
    from koubo.sfxgen import write_wav
    write_wav(silence, np.zeros(int(duration * SR)), sr=SR)
    cal_cues = [Cue(kind="sfx", name="click", at=2.0, gain_db=-6.0),
                Cue(kind="sfx", name="pop", at=5.0, gain_db=-6.0),
                Cue(kind="sfx", name="ding", at=8.0, gain_db=-6.0),
                Cue(kind="sfx", name="shutter", at=11.0, gain_db=-6.0),
                Cue(kind="sfx", name="notify", at=15.0, gain_db=-6.0),
                Cue(kind="sfx", name="impact", at=19.0, gain_db=-6.0)]
    cal = str(workdir / "cues_calibration.wav")
    mix(narration=silence, out_path=cal, duration=duration, bgm=None,
        cues=cal_cues, style_key="knowledge", lead_in=0.0, lead_out=0.0)
    worst = 0.0
    for c in cal_cues:
        off = _detect_onset(cal, c.at)
        worst = max(worst, abs(off))
        print(f"  {c.name:<9} 预期 {c.at:5.2f}s  实测偏差 {off:+6.2f} ms")
    print(f"  最大偏差 {worst:.2f} ms（要求 <= 10 ms）")

    print(f"\n产物：\n  {mix_path}\n  {ducked}\n  {dry}\n  {cal}")
    ok = (abs((total["lufs"] or 0) + 14.0) <= 1.0
          and (total["true_peak_dbfs"] or -99) <= -1.0
          and worst <= 10.0)
    print("自检结论：" + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def measure_loudness_segment(path: str, start: float, end: float) -> dict:
    """量一段区间的响度（ebur128，短区间用 400ms 窗口统计）。"""
    _require_ffmpeg()
    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-nostats", "-ss", f"{start:.3f}", "-t", f"{max(0.4, end - start):.3f}",
         "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
    if proc.returncode != 0:
        raise MixError("分段响度测量失败: " + proc.stderr.decode("utf-8", "replace")[-400:])
    return _parse_ebur128(proc.stderr.decode("utf-8", "replace"))


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="口播工坊 · 混音台")
    ap.add_argument("--selftest", action="store_true", help="端到端自检（edge-tts + BGM + 6 cue）")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
