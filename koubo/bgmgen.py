"""口播工坊 —— BGM 生成（纯 numpy 合成，4 首可循环床底乐）。

产物：`assets/bgm/<mood>.wav`（mood ∈ calm / upbeat / tech / emotional），
48kHz 立体声 24bit，45~75s，每首 4~8 小节前奏。

设计上是"垫在口播下面"的音乐，不是实验噪音：
  * 调式与和声进行写死成音乐常识（calm: Cmaj7-Am7-Fmaj7-G；tech: 小调 arp + 侧链泵感；
    emotional: 慢速钢琴感 FM 音色；upbeat: 轻快拨弦 + 鼓点），不是随机音高；
  * 人声区留白：pad 走高通 190Hz，keys/arp 在 2kHz 做 -2~-2.5dB 削峰，鼓组压 2.5kHz，
    总线上再补一刀 1.8k dip —— 200Hz~4kHz 这一带尽量薄，避免糊住人声；
  * 循环点对齐小节：所有音符的尾巴按"循环"折叠回开头（事件尾巴 wrap + 混响循环卷积），
    所以首尾相接没有断点，也没有突然多出来的一段混响尾巴；
  * 响度统一 -20 LUFS（口播混音时还会再压），峰值留 headroom，不削波。

依赖：`koubo.sfxgen` 的 DSP 原语（biquad / FFT 滤波 / 合成混响 IR / WAV 写盘）。

用法：
    ./.venv/bin/python -m koubo.bgmgen              # 生成 4 首
    ./.venv/bin/python -m koubo.bgmgen --selftest   # 生成 + ebur128 量响度 + 检查循环点
    ./.venv/bin/python -m koubo.bgmgen --only calm tech
"""
from __future__ import annotations

import argparse
import math
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

from koubo.sfxgen import (
    SR,
    amp_to_db,
    biquad,
    db_to_gain,
    fft_filter,
    make_ir,
    convolve_ir,
    pink_noise,
    write_wav,
)

TARGET_LUFS = -20.0
TARGET_TOL = 2.0
PEAK_HEADROOM_DB = -1.0              # 最终真峰值上限
FFMPEG = "/opt/homebrew/bin/ffmpeg"

# ── 音名 → MIDI
_PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def _midi(name: str) -> int:
    """'C#4' / 'Bb3' / 'A1' → MIDI 号。"""
    name = name.strip()
    pc = _PC[name[0]]
    rest = name[1:]
    if rest and rest[0] in "#b":
        pc += 1 if rest[0] == "#" else -1
        rest = rest[1:]
    return 12 * (int(rest) + 1) + pc


def hz(x) -> float:
    """音名 → Hz；浮点/整数直接视为 Hz（贝斯常直接给频率）。"""
    if isinstance(x, str):
        return 440.0 * 2.0 ** ((_midi(x) - 69.0) / 12.0)
    return float(x)


def _smoothstep(u: np.ndarray) -> np.ndarray:
    u = np.clip(u, 0.0, 1.0)
    return u * u * (3.0 - 2.0 * u)


def _note_env(n: int, dur: float, attack: float, release: float,
              sr: int = SR) -> np.ndarray:
    """平滑起音 + 到点释放（release 可以越过 dur 到数组末尾）。"""
    t = np.arange(n) / sr
    env = _smoothstep(t / max(attack, 1e-4))
    tail = t > dur
    if np.any(tail):
        env[tail] *= 0.5 + 0.5 * np.cos(np.pi * np.clip((t[tail] - dur) / max(release, 1e-4), 0, 1))
    return env


# ═══════════════════════════════════════════════════════════════════════
# 乐器（全部带限加法 / FM，纯 numpy）
# ═══════════════════════════════════════════════════════════════════════

def inst_pad(freq: float, dur: float, vel: float = 0.5, *, sr: int = SR,
             attack: float = 0.5, release: float = 0.8, bright: float = 1.0) -> np.ndarray:
    """柔和 pad：带限加法（12dB/oct 滚降）+ 三路轻微失谐，无 LFO 抖动。"""
    n = int((dur + release) * sr)
    t = np.arange(n) / sr
    out = np.zeros(n)
    rng = np.random.default_rng(int(freq) % 9973 + 7)
    base = freq
    for det in (-5.0, 0.0, 6.0):
        f = base * 2.0 ** (det / 1200.0)
        ph0 = rng.uniform(0, 2 * np.pi)
        for h in range(1, 17):
            fh = f * h
            if fh > 12000:
                break
            amp = (1.0 / h ** 1.05) / (1.0 + (fh / (9000.0 * bright)) ** 2)
            out += amp * np.sin(2 * np.pi * fh * t + ph0 * h)
    out *= _note_env(n, dur, attack, release, sr) / 3.0
    return out * vel


def inst_ep(freq: float, dur: float, vel: float = 0.5, *, sr: int = SR,
            decay: float = 0.9, attack: float = 0.004) -> np.ndarray:
    """电钢/钟琴感：2-op FM，调制指数指数衰减 → 击弦亮度先亮后暗。"""
    n = int((dur + 0.9) * sr)
    t = np.arange(n) / sr
    w = 2 * np.pi * freq
    index = (3.2 * vel + 0.6) * np.exp(-t / 0.26)
    carrier = np.sin(w * t + index * np.sin(w * 2.0 * t + 0.4))
    body = 0.22 * np.sin(w * 1.003 * t) * np.exp(-t / (decay * 0.8))
    body += 0.07 * np.sin(w * 3.01 * t) * np.exp(-t / 0.10)
    body += 0.035 * np.sin(w * 4.02 * t) * np.exp(-t / 0.05)
    env = np.minimum(1.0, t / max(attack, 1e-4)) * np.exp(-t / decay)
    tail = t > dur
    if np.any(tail):
        env[tail] *= 0.5 + 0.5 * np.cos(np.pi * np.clip((t[tail] - dur) / 0.35, 0, 1))
    return (carrier * env + body) * vel


def inst_piano(freq: float, dur: float, vel: float = 0.5, *, sr: int = SR,
               decay: float = 1.5) -> np.ndarray:
    """慢速"钢琴感"：FM 比率 1 + 轻微失谐副音，长衰减。"""
    n = int((dur + 1.4) * sr)
    t = np.arange(n) / sr
    w = 2 * np.pi * freq
    index = (1.5 * vel + 0.3) * np.exp(-t / 0.5)
    x = np.sin(w * t + index * np.sin(w * t + 0.2))
    x += 0.18 * np.sin(w * 2.001 * t) * np.exp(-t / 0.35)
    x += 0.35 * np.sin(w * 0.5 * t) * np.exp(-t / (decay * 0.5)) * (freq < 400)
    # 锤子噪声：极短的高频瞬态，让钢琴不闷
    hammer = fft_filter(pink_noise(n, np.random.default_rng(int(freq) % 7919)),
                        *biquad("bp", 6800.0, 0.8)) * np.exp(-t / 0.008)
    x = x + 0.22 * hammer
    env = np.minimum(1.0, t / 0.004) * np.exp(-t / decay)
    tail = t > dur
    if np.any(tail):
        env[tail] *= 0.5 + 0.5 * np.cos(np.pi * np.clip((t[tail] - dur) / 0.4, 0, 1))
    return x * env * vel


def inst_strings(freq: float, dur: float, vel: float = 0.4, *, sr: int = SR) -> np.ndarray:
    """弦乐感 pad：saw 式谐波（1/h）+ 500Hz 以上快速滚降 + 慢起音 + 轻颤音。"""
    n = int((dur + 1.2) * sr)
    t = np.arange(n) / sr
    vib = 1.0 + 0.0018 * np.sin(2 * np.pi * 4.4 * t)
    out = np.zeros(n)
    for det in (-4.0, 4.0):
        f = freq * 2.0 ** (det / 1200.0)
        for h in range(1, 14):
            fh = f * h
            if fh > 7500:
                break
            amp = (1.0 / h) / (1.0 + (fh / 3800.0) ** 1.25)
            out += amp * np.sin(2 * np.pi * fh * t * vib + h * 0.7)
    out *= _note_env(n, dur, 0.85, 0.9, sr) / 2.0
    return out * vel


def inst_bass(freq: float, dur: float, vel: float = 0.55, *, sr: int = SR,
              attack: float = 0.008) -> np.ndarray:
    """贝斯：基频 + 少量二次/三次谐波，轻微软削，专注 240Hz 以下。"""
    n = int((dur + 0.25) * sr)
    t = np.arange(n) / sr
    x = (np.sin(2 * np.pi * freq * t)
         + 0.28 * np.sin(2 * np.pi * freq * 2 * t + 0.3)
         + 0.10 * np.sin(2 * np.pi * freq * 3 * t + 0.9))
    x = np.tanh(x * 1.15) / math.tanh(1.15)
    env = _note_env(n, dur, attack, 0.12, sr)
    return x * env * vel


def inst_pluck(freq: float, dur: float, vel: float = 0.5, *, sr: int = SR,
               t60: float = 1.1, bright: float = 4200.0) -> np.ndarray:
    """Karplus-Strong 拨弦：物理模型，比加法合成更"木质"，不塑料。"""
    n = int((dur + 0.5) * sr)
    N = max(2, int(round(sr / freq)))
    rng = np.random.default_rng(int(freq * 13) % 100003 + 3)
    exc = pink_noise(N, rng)
    exc = fft_filter(exc, *biquad("lp", bright, 0.7))
    exc = exc / (np.max(np.abs(exc)) + 1e-9)
    out = np.zeros(n)
    out[:N] = exc[:min(N, n)]
    period = N / sr
    g = math.exp(-6.9078 * period / max(t60, 0.02))
    start = N
    while start < n:
        end = min(start + N, n)
        idx = np.arange(start, end)
        a = out[idx - N]
        b = np.where(idx - N - 1 >= 0, out[np.maximum(idx - N - 1, 0)], 0.0)
        out[idx] = g * 0.5 * (a + b)
        start = end
    # 拨片瞬态
    pick_n = min(220, n)
    out[:pick_n] += 0.25 * np.random.default_rng(5).standard_normal(pick_n) * np.linspace(1, 0, pick_n) ** 3
    out *= _note_env(n, dur * 1.4, 0.001, 0.25, sr)
    return out * vel


def inst_arp(freq: float, dur: float, vel: float = 0.4, *, sr: int = SR) -> np.ndarray:
    """科技感琶音音色：奇次谐波 + 快速衰减，带限到 2.4k，留给口播。"""
    n = int((dur + 0.3) * sr)
    t = np.arange(n) / sr
    x = np.zeros(n)
    for h in (1, 3, 5, 7, 9, 11):
        fh = freq * h
        if fh < 5000:
            x += (1.0 / h) * np.sin(2 * np.pi * fh * t)
    x *= np.exp(-t / 0.16) * np.minimum(1.0, t / 0.002)
    tail = t > dur
    if np.any(tail):
        x[tail] *= 0.5 + 0.5 * np.cos(np.pi * np.clip((t[tail] - dur) / 0.12, 0, 1))
    return np.tanh(x * 1.1) * vel


# ── 鼓组（全部合成，不采样）

def inst_air(_freq: float = 0.0, dur: float = 1.0, vel: float = 0.05,
             *, sr: int = SR) -> np.ndarray:
    """空气层：5~12kHz 极轻噪声 + 0.6Hz 呼吸，只给"亮"，不给"响"。"""
    n = int((dur + 0.4) * sr)
    t = np.arange(n) / sr
    nz = pink_noise(n, np.random.default_rng(int(dur * 1000) % 9973 + 17))
    nz = fft_filter(nz, *biquad("hp", 5000.0, 0.7))
    nz = fft_filter(nz, *biquad("lp", 12000.0, 0.6))
    env = _note_env(n, dur, 0.25, 0.4, sr)
    breath = 0.75 + 0.25 * np.sin(2 * np.pi * 0.6 * t + 1.1)
    return nz * env * breath * vel


def drum_kick(_freq: float = 0.0, _dur: float = 0.0, vel: float = 0.9, *, sr: int = SR) -> np.ndarray:
    n = int(0.42 * sr)
    t = np.arange(n) / sr
    f = 48.0 + 95.0 * np.exp(-t / 0.035)
    phase = 2 * np.pi * np.cumsum(f) / sr
    body = np.sin(phase) * np.exp(-t / 0.17)
    click = pink_noise(n, np.random.default_rng(101))
    click = fft_filter(click, *biquad("hp", 2800.0, 0.8)) * np.exp(-t / 0.004)
    x = np.tanh((body + 0.18 * click) * 1.4)
    return x / (np.max(np.abs(x)) + 1e-9) * vel


def drum_snare(_freq: float = 0.0, _dur: float = 0.0, vel: float = 0.35, *, sr: int = SR) -> np.ndarray:
    n = int(0.3 * sr)
    t = np.arange(n) / sr
    nz = pink_noise(n, np.random.default_rng(102))
    nz = fft_filter(nz, *biquad("bp", 1900.0, 0.7)) * np.exp(-t / 0.10)
    tone = np.sin(2 * np.pi * 188.0 * t) * np.exp(-t / 0.06)
    x = nz + 0.5 * tone
    return x / (np.max(np.abs(x)) + 1e-9) * vel


def drum_clap(_freq: float = 0.0, _dur: float = 0.0, vel: float = 0.3, *, sr: int = SR) -> np.ndarray:
    n = int(0.32 * sr)
    t = np.arange(n) / sr
    rng = np.random.default_rng(103)
    x = np.zeros(n)
    for off in (0.0, 0.009, 0.018):
        i = int(off * sr)
        m = n - i
        tt = np.arange(m) / sr
        burst = fft_filter(pink_noise(m, rng), *biquad("bp", 1400.0, 0.9)) * np.exp(-tt / 0.008)
        x[i:] += burst
    tail = fft_filter(pink_noise(n, rng), *biquad("bp", 1600.0, 0.6)) * np.exp(-t / 0.11)
    y = x * 0.8 + 0.4 * tail
    return y / (np.max(np.abs(y)) + 1e-9) * vel


def drum_hat(_freq: float = 0.0, _dur: float = 0.0, vel: float = 0.12, *, open_: bool = False, sr: int = SR) -> np.ndarray:
    dur = 0.22 if open_ else 0.07
    n = int(dur * sr)
    t = np.arange(n) / sr
    nz = pink_noise(n, np.random.default_rng(104 if not open_ else 105))
    nz = fft_filter(nz, *biquad("hp", 6000.0, 0.7))
    x = nz * np.exp(-t / (0.10 if open_ else 0.022))
    return x / (np.max(np.abs(x)) + 1e-9) * vel


def drum_shaker(_freq: float = 0.0, _dur: float = 0.0, vel: float = 0.06, *, sr: int = SR) -> np.ndarray:
    n = int(0.09 * sr)
    t = np.arange(n) / sr
    nz = fft_filter(pink_noise(n, np.random.default_rng(106)), *biquad("bp", 5000.0, 0.8))
    x = nz * np.exp(-t / 0.035)
    return x / (np.max(np.abs(x)) + 1e-9) * vel


# ═══════════════════════════════════════════════════════════════════════
# 编曲容器
# ═══════════════════════════════════════════════════════════════════════

# 相对电平微调（口播床底乐的经验值：低频别抢、镲片给一点空气感）
LEVEL_TRIM = {"bass": 0.78, "kick": 0.85, "hat": 1.35, "shaker": 1.25}

INSTR = {
    "pad": inst_pad, "ep": inst_ep, "piano": inst_piano, "strings": inst_strings,
    "bass": inst_bass, "pluck": inst_pluck, "arp": inst_arp,
    "air": inst_air,
    "kick": drum_kick, "snare": drum_snare, "clap": drum_clap,
    "hat": drum_hat, "shaker": drum_shaker,
}


class Song:
    """一小节一小节地往上码音符；事件尾巴按循环折叠（wrap），保证首尾无缝。"""

    def __init__(self, mood: str, bpm: float, intro_bars: int, body_bars: int,
                 repeats: int, sr: int = SR):
        self.mood = mood
        self.bpm = bpm
        self.sr = sr
        self.beat = 60.0 / bpm
        self.bar = 4.0 * self.beat
        self.intro_bars = intro_bars
        self.body_bars = body_bars
        self.repeats = repeats
        self.total_bars = intro_bars + body_bars * repeats
        self.dur = self.total_bars * self.bar
        self.n = int(round(self.dur * sr))
        self.buses = {k: np.zeros((self.n, 2)) for k in
                      ("pad", "keys", "arp", "bass", "drums", "fx", "air")}
        self._kicks: list[tuple[int, float]] = []

    # ── 时间
    def t(self, bar: float, beat: float = 0.0) -> float:
        return (bar * 4.0 + beat) * self.beat

    def bar_index(self, bar: int) -> int:
        """小节在"和声进行"里的下标（前奏取 0..intro-1，正片按 body 循环）。"""
        if bar < self.intro_bars:
            return bar % self.body_bars
        return (bar - self.intro_bars) % self.body_bars

    def is_intro(self, bar: int) -> bool:
        return bar < self.intro_bars

    # ── 放置
    def _place(self, bus: str, sig: np.ndarray, t: float, pan: float = 0.0) -> None:
        n = self.n
        i0 = int(round(max(0.0, t) * self.sr)) % n
        theta = (np.clip(pan, -1, 1) + 1.0) * 0.25 * np.pi
        gl, gr = math.cos(theta), math.sin(theta)
        seg = np.stack([sig * gl, sig * gr], axis=1)
        m = len(seg)
        end = i0 + m
        buf = self.buses[bus]
        if end <= n:
            buf[i0:end] += seg
        else:
            k = n - i0
            buf[i0:] += seg[:k]
            buf[: end - n] += seg[k:]

    def play(self, bus: str, inst: str, note, t: float, dur: float,
             vel: float = 0.5, pan: float = 0.0, **kw) -> None:
        sig = INSTR[inst](hz(note), dur, vel, sr=self.sr, **kw)
        trim = LEVEL_TRIM.get(inst)
        if trim is not None:
            sig = sig * trim
        self._place(bus, sig, t, pan)

    # ── 鼓点时间表（侧链泵感要用）
    def kick_times(self) -> list[float]:
        return [self.t(b, beat) for b, beat in self._kicks]


# ═══════════════════════════════════════════════════════════════════════
# 四首曲子
# ═══════════════════════════════════════════════════════════════════════

def compose_calm() -> Song:
    """calm: 72 BPM，C 大调，Cmaj7-Am7-Fmaj7-G，20 小节（66.7s）。"""
    s = Song("calm", bpm=72.0, intro_bars=4, body_bars=8, repeats=2)
    chords = [
        (["C4", "E4", "G4", "B4"], "C2"),
        (["A3", "C4", "E4", "G4"], "A1"),
        (["F3", "A3", "C4", "E4"], "F2"),
        (["G3", "B3", "D4", "A4"], "G2"),
    ] * 2
    _kicks: list[tuple[int, float]] = []
    for bar in range(s.total_bars):
        ch, root = chords[s.bar_index(bar)]
        t0 = s.t(bar)
        intro = s.is_intro(bar)
        # pad：全小节
        for nm in ch:
            s.play("pad", "pad", nm, t0, s.bar * 0.96, 0.40 if not intro else 0.32,
                   attack=0.55, release=0.8)
        # 贝斯：根音长音
        s.play("bass", "bass", root, t0, s.bar * 0.92, 0.30 if not intro else 0.20)
        # 电钢琴分解和弦（八分音符）
        pat = [0, 2, 1, 3, 2, 1, 0, 1]
        for k in range(8):
            if intro and k not in (0, 4):
                continue
            nm = ch[pat[k]] if pat[k] < len(ch) else ch[0]
            vel = (0.30 if k % 4 == 0 else 0.22) * (0.85 if not intro else 0.7)
            s.play("keys", "ep", nm, t0 + k * 0.5 * s.beat, s.beat * 0.9, vel,
                   pan=(-0.18 if k % 2 else 0.18), decay=1.0)
        # 空气层（正片才有，很轻）
        if not intro and bar % 2 == 0:
            s.play("air", "air", "C6", t0, s.bar * 2.0, 0.13, pan=(-0.3 if bar % 4 else 0.3))
        # 沙锤（正片才有，很轻）
        if not intro:
            for k in range(8):
                s.play("drums", "shaker", "C6", t0 + k * 0.5 * s.beat, 0.08,
                       0.22 + (0.08 if k % 2 else 0.0), pan=0.15)
                s.play("drums", "hat", "C6", t0 + k * 0.5 * s.beat, 0.05,
                       0.13 if k % 2 else 0.09, pan=-0.2)
        # 偶尔一个高位钟音做记忆点
        if bar in (s.intro_bars, s.intro_bars + 8) and not intro:
            s.play("keys", "ep", ch[-1], t0, s.beat * 2.5, 0.20, decay=1.8)
        # 高位玻璃音：细碎的空气层，口播下面只闻其"亮"不闻其"响"
        if not intro and bar % 2 == 0:
            s.play("keys", "ep", (_midi(ch[-1]) + 24), t0 + 0.5 * s.beat,
                   s.beat * 3.0, 0.10, pan=0.28, decay=2.2)
    s._kicks = _kicks
    return s


def compose_upbeat() -> Song:
    """upbeat: 112 BPM，C 大调，C-G-Am-F，28 小节（60s），轻快拨弦 + 简单鼓点。

    前奏不靠"抽掉乐器"，而是同一套律动压低力度/减掉军鼓 —— 床底乐要从第 1 秒就在，
    否则 30 秒的短视频前 8 秒是空的。
    """
    s = Song("upbeat", bpm=112.0, intro_bars=4, body_bars=8, repeats=3)
    prog = [
        (["C4", "E4", "G4"], "C2", "G3"),
        (["B3", "D4", "G4"], "G2", "D4"),
        (["A3", "C4", "E4"], "A2", "E3"),
        (["F3", "A3", "C4"], "F2", "C4"),
    ] * 2
    kicks: list[tuple[int, float]] = []
    for bar in range(s.total_bars):
        ch, root, fifth = prog[s.bar_index(bar)]
        t0 = s.t(bar)
        intro = s.is_intro(bar)
        u = 1.0 if not intro else (bar + 1.0) / s.intro_bars
        energy = 0.62 + 0.38 * u
        chord_notes = [ch[0], ch[1], ch[2], ch[0]]
        # 轻 pad 铺底
        for nm in ch:
            s.play("pad", "pad", nm, t0, s.bar * 0.9, 0.22 * energy,
                   attack=0.18, release=0.4)
        # 拨弦琶音（八分音符）
        pat = [0, 2, 1, 2, 0, 1, 2, 1]
        for k in range(8):
            nm = chord_notes[pat[k] % len(chord_notes)]
            vel = (0.34 if k % 4 == 0 else 0.22) * (0.72 + 0.28 * u)
            s.play("arp", "pluck", nm, t0 + k * 0.5 * s.beat, s.beat * 0.45, vel,
                   pan=(-0.25 if k % 2 else 0.25), t60=0.55, bright=6000.0)
        # 贝斯：八分音符走动（前奏后半段进）
        if not intro or u > 0.45:
            bass_pat = [root, root, root, fifth, root, root, root, fifth]
            for k in range(8):
                if k % 4 == 3 and not intro:
                    continue
                s.play("bass", "bass", bass_pat[k], t0 + k * 0.5 * s.beat,
                       s.beat * 0.42, 0.28 * energy)
        if not intro and bar % 2 == 0:
            s.play("air", "air", "C6", t0, s.bar * 2.0, 0.12, pan=(-0.3 if bar % 4 else 0.3))
        # 鼓：底鼓 + 踩镲从第一拍就在（前奏轻一点），军鼓留到正片
        for beat in (0.0, 2.0):
            s.play("drums", "kick", "C2", t0 + beat * s.beat, 0.3, 0.60 * energy)
            kicks.append((bar, beat))
        if bar % 4 == 3:
            s.play("drums", "kick", "C2", t0 + 3.5 * s.beat, 0.3, 0.42 * energy)
            kicks.append((bar, 3.5))
        if not intro:
            for beat in (1.0, 3.0):
                s.play("drums", "snare", "C3", t0 + beat * s.beat, 0.25, 0.32)
        for k in range(8):
            s.play("drums", "hat", "C6", t0 + k * 0.5 * s.beat, 0.07,
                   (0.26 if k % 2 == 0 else 0.16) * energy, pan=0.2)
        if bar % 2 == 1 and not intro:
            s.play("drums", "hat", "C6", t0 + 3.5 * s.beat, 0.12, 0.13, pan=0.2, open_=True)
    s._kicks = kicks
    return s


def compose_tech() -> Song:
    """tech: 120 BPM，A 小调，Am-F-C-G，32 小节（64s），16 分琶音 + 四踩 + 侧链泵感。

    前奏 8 小节：pad/琶音/踩镲/软底鼓全程在，贝斯和拍手正片才满上；泵感只压 pad/arp/bass。
    """
    s = Song("tech", bpm=120.0, intro_bars=8, body_bars=8, repeats=3)
    prog = [
        (["A3", "C4", "E4"], "A2", ["A3", "C4", "E4", "A4"]),
        (["A3", "C4", "F4"], "F1", ["A3", "C4", "F4", "C4"]),
        (["G3", "C4", "E4"], "C2", ["G3", "C4", "E4", "G4"]),
        (["G3", "B3", "D4"], "G1", ["G3", "B3", "D4", "B3"]),
    ] * 2
    kicks: list[tuple[int, float]] = []
    for bar in range(s.total_bars):
        ch, root, arp_notes = prog[s.bar_index(bar)]
        t0 = s.t(bar)
        intro = s.is_intro(bar)
        u = 1.0 if not intro else (bar + 1.0) / s.intro_bars
        energy = 0.60 + 0.40 * u
        # pad 铺底（侧链泵感作用在这一层）
        for nm in ch:
            s.play("pad", "pad", nm, t0, s.bar * 0.98, 0.30 * energy,
                   attack=0.12, release=0.3, bright=0.7)
        # 16 分琶音（整首都走）
        pat = [0, 2, 1, 3, 0, 2, 1, 2]
        for k in range(16):
            nm = arp_notes[pat[k % len(pat)] % len(arp_notes)]
            if k % 4 == 0:
                nm = arp_notes[k // 4 % len(arp_notes)]
            vel = (0.26 if k % 4 == 0 else 0.17) * (0.65 + 0.35 * u)
            s.play("arp", "arp", nm, t0 + k * 0.25 * s.beat, s.beat * 0.22,
                   vel, pan=(-0.3 if k % 2 else 0.3))
        # 贝斯：八分律动（前奏后半段进）
        if not intro or u > 0.45:
            for k in range(8):
                nm = root if k % 2 == 0 else hz(root) * 2.0
                s.play("bass", "bass", nm, t0 + k * 0.5 * s.beat,
                       s.beat * 0.38, 0.30 * energy)
        if not intro and bar % 2 == 0:
            s.play("air", "air", "C6", t0, s.bar * 2.0, 0.11, pan=(-0.3 if bar % 4 else 0.3))
        # 鼓组：四踩 + 踩镲全程；拍手只在正片
        for beat in (0.0, 1.0, 2.0, 3.0):
            s.play("drums", "kick", "C2", t0 + beat * s.beat, 0.3, 0.62 * energy)
            kicks.append((bar, beat))
        if not intro:
            for beat in (1.0, 3.0):
                s.play("drums", "clap", "C3", t0 + beat * s.beat, 0.25, 0.28)
        for k in range(16):
            base = 0.24 if k % 4 == 0 else (0.14 if k % 2 == 0 else 0.08)
            s.play("drums", "hat", "C6", t0 + k * 0.25 * s.beat, 0.06,
                   base * energy, pan=0.25)
        if bar % 4 == 3 and not intro:
            s.play("drums", "hat", "C6", t0 + 3.5 * s.beat, 0.14, 0.12, pan=0.25, open_=True)
    # 前奏末尾的噪声上行（暗示 drop）
    n_swell = int(s.bar * 2 * s.sr)
    t = np.arange(n_swell) / s.sr
    nz = pink_noise(n_swell, np.random.default_rng(77))
    nz = fft_filter(nz, *biquad("bp", 1200.0, 0.7)) * (t / t[-1]) ** 2.2
    s._place("fx", nz, s.t(s.intro_bars - 2), pan=0.0)
    s._kicks = kicks
    return s


def compose_emotional() -> Song:
    """emotional: 66 BPM，A 小调，Am7-Fmaj7-Cmaj7-G，18 小节（65.5s），慢速钢琴感。"""
    s = Song("emotional", bpm=66.0, intro_bars=2, body_bars=8, repeats=2)
    prog = [
        (["A3", "C4", "E4", "G4"], "A2"),
        (["F3", "A3", "C4", "E4"], "F2"),
        (["C3", "E3", "G3", "B3"], "C2"),
        (["G3", "B3", "D4", "G4"], "G2"),
    ] * 2
    # 8 小节主题旋律（A 小调五声），只在第二遍正片出现
    melody = {
        0: [(0.0, "E5", 2.0), (2.0, "D5", 1.5)],
        1: [(0.0, "C5", 2.0), (2.5, "A4", 1.5)],
        2: [(0.0, "E5", 1.5), (1.5, "G5", 2.5)],
        3: [(0.0, "E5", 3.0)],
        4: [(0.0, "D5", 1.5), (2.0, "C5", 2.0)],
        5: [(0.0, "A4", 3.0)],
        6: [(0.0, "C5", 1.5), (2.0, "E5", 2.0)],
        7: [(0.0, "D5", 3.5)],
    }
    for bar in range(s.total_bars):
        ch, root = prog[s.bar_index(bar)]
        t0 = s.t(bar)
        intro = s.is_intro(bar)
        # 弦乐长音
        for nm in ch:
            s.play("pad", "strings", nm, t0, s.bar * 0.98, 0.34 if not intro else 0.24)
        # 贝斯根音（长音）
        s.play("bass", "bass", root, t0, s.bar * 0.9, 0.26 if not intro else 0.18)
        # 钢琴分解和弦（八分音符，上行再下行）
        pat = [0, 1, 2, 3, 2, 1, 2, 3]
        for k in range(8):
            if intro and k not in (0, 3):
                continue
            nm = ch[pat[k] % len(ch)]
            vel = (0.34 if k % 4 == 0 else 0.24) * (0.8 if intro else 1.0)
            s.play("keys", "piano", nm, t0 + k * 0.5 * s.beat, s.beat * 0.95,
                   vel, pan=(-0.15 if k % 2 else 0.15), decay=1.6)
        # 第二遍正片加旋律
        body_pos = (bar - s.intro_bars) if not intro else -1
        if body_pos >= s.body_bars:
            mel_bar = body_pos % s.body_bars
            if mel_bar in melody:
                for beat, nm, beats in melody[mel_bar]:
                    s.play("keys", "piano", nm, t0 + beat * s.beat,
                           beats * s.beat, 0.22, pan=0.05, decay=1.8)
        if not intro and bar % 2 == 0:
            s.play("air", "air", "C6", t0, s.bar * 2.0, 0.16, pan=(-0.3 if bar % 4 else 0.3))
        # 高位泛音：每两小节一枚，给慢歌一点空气
        if not intro and bar % 2 == 1:
            s.play("keys", "piano", (_midi(ch[2]) + 24), t0 + 2.0 * s.beat,
                   s.beat * 2.0, 0.09, pan=-0.2, decay=2.4)
        # 极轻的低频"心跳"（每小节第一拍，只给一点身体感）
        if not intro and bar % 4 == 0:
            s.play("drums", "kick", "C2", t0, 0.25, 0.16)
    s._kicks = [(b, 0.0) for b in range(s.intro_bars, s.total_bars) if b % 4 == 0]
    return s


COMPOSERS = {
    "calm": compose_calm,
    "upbeat": compose_upbeat,
    "tech": compose_tech,
    "emotional": compose_emotional,
}


# ═══════════════════════════════════════════════════════════════════════
# 总线处理
# ═══════════════════════════════════════════════════════════════════════

def _bus_filter(x: np.ndarray, specs: list[tuple], circular: bool = True) -> np.ndarray:
    """对 (n,2) 总线逐声道套一串双二阶（频域实现，BGM 用循环卷积）。"""
    y = x
    for kind, f0, q, g in specs:
        b, a = biquad(kind, f0, q, g)
        y = np.stack([fft_filter(y[:, c], b, a, circular=circular) for c in range(y.shape[1])],
                     axis=1)
    return y


BUS_CHAIN: dict[str, list[tuple]] = {
    # pad：高通 190Hz（口播频段的低频让给贝斯/人声），1~3k 收一点
    "pad": [("hp", 190.0, 0.62, 0.0), ("hp", 190.0, 0.62, 0.0),
            ("peak", 2100.0, 0.9, -1.5), ("lp", 9000.0, 0.6, 0.0)],
    # keys：钢琴/电钢，2k 削 -2.5dB，避免和人声抢位置
    "keys": [("hp", 120.0, 0.7, 0.0), ("peak", 2000.0, 0.85, -2.5),
             ("lp", 9000.0, 0.6, 0.0)],
    # arp：拨弦/琶音，往 2.4k 以上就砍
    "arp": [("hp", 150.0, 0.7, 0.0), ("peak", 2000.0, 0.85, -2.0),
            ("lp", 6500.0, 0.6, 0.0)],
    # bass：只留 240Hz 以下的身子，不抢人声
    "bass": [("hp", 42.0, 0.7, 0.0), ("lp", 200.0, 0.7, 0.0)],
    # drums：鼓点可以脆，但 2.5k 削一刀，8k 以上收掉
    "drums": [("hp", 35.0, 0.7, 0.0), ("peak", 2500.0, 0.9, -2.0),
              ("lp", 9000.0, 0.6, 0.0)],
    "fx": [("hp", 220.0, 0.7, 0.0), ("lp", 6500.0, 0.6, 0.0)],
    "air": [("hp", 4200.0, 0.7, 0.0), ("lp", 13000.0, 0.6, 0.0)],
}

BUS_REVERB = {"pad": 0.34, "keys": 0.26, "arp": 0.18, "drums": 0.06, "fx": 0.12,
              "bass": 0.0, "air": 0.22}


def _pump_envelope(n: int, kick_times: list[float], depth: float = 0.5,
                   tau: float = 0.11, sr: int = SR) -> np.ndarray:
    """侧链泵感：每个底鼓之后把 pad/arp/bass 按指数压下去再回来。"""
    env = np.ones(n)
    for kt in kick_times:
        i0 = int(kt * sr)
        if i0 >= n:
            continue
        m = min(n - i0, int(0.6 * sr))
        tt = np.arange(m) / sr
        g = 1.0 - depth * np.exp(-tt / tau)
        env[i0:i0 + m] = np.minimum(env[i0:i0 + m], g)
    return env


def render(song: Song) -> np.ndarray:
    """总线：EQ → 混响（循环卷积）→ 求和 → 主 EQ。"""
    ir_long = make_ir(rt60=2.2, seed=21, damp_hz=5200, predelay_s=0.018, width=0.95)
    ir_short = make_ir(rt60=0.45, seed=31, damp_hz=6000, predelay_s=0.006, width=0.8)
    out = np.zeros((song.n, 2))
    pump = None
    if song.mood == "tech":
        pump = _pump_envelope(song.n, song.kick_times(), depth=0.5, tau=0.11)

    for bus, buf in song.buses.items():
        if not np.any(buf):
            continue
        y = _bus_filter(buf, BUS_CHAIN.get(bus, []), circular=True)
        if bus in ("pad", "keys", "arp", "bass") and pump is not None:
            y *= pump[:, None]
        wet = BUS_REVERB.get(bus, 0.0)
        if wet > 0:
            ir = ir_short if bus == "drums" else ir_long
            y = convolve_ir(y, ir, circular=True) * wet + (1.0 - wet) * y
        out += y

    # 主总线：次声去除 + 1.8k 让位口播 + 高频略收（不刺耳，适合长听）
    master_chain = [("hp", 32.0, 0.7, 0.0),
                    ("peak", 1800.0, 0.8, -1.0),      # 口播位留白
                    ("peak", 3600.0, 0.7, 1.2),       # 音乐存在感（避开 1~3k）
                    ("hshelf", 9500.0, 0.6, 1.0)]
    out = _bus_filter(out, master_chain, circular=True)
    return out


def _loudness(path: str) -> dict:
    from koubo.audio import measure_loudness
    return measure_loudness(path)


def _process_f32(x: np.ndarray, af: str) -> np.ndarray:
    """把 (n,2) float32 过一遍 ffmpeg 滤镜再读回来（用于 limiter）。"""
    cmd = [FFMPEG, "-hide_banner", "-v", "error", "-f", "f32le", "-ac", "2",
           "-ar", str(SR), "-i", "-", "-af", af, "-f", "f32le", "-ac", "2",
           "-ar", str(SR), "-"]
    proc = subprocess.run(cmd, input=x.astype("<f4").tobytes(),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg 处理失败: " + proc.stderr.decode("utf-8", "replace")[-500:])
    y = np.frombuffer(proc.stdout, dtype="<f4").reshape(-1, 2).astype(np.float64)
    return y


def _band_shares(x: np.ndarray, sr: int = SR) -> dict[str, float]:
    """各频段能量占比（dB，相对总能量），用于证明 200Hz~4kHz 是薄的。"""
    mono = x.mean(axis=1)
    spec = np.abs(np.fft.rfft(mono)) ** 2
    f = np.fft.rfftfreq(len(mono), 1.0 / sr)
    total = float(np.sum(spec)) + 1e-12
    bands = {"sub_20_120": (20, 120), "low_120_200": (120, 200),
             "voice_200_4k": (200, 4000), "high_4k_12k": (4000, 12000),
             "air_12k_20k": (12000, 20000)}
    return {k: 10 * math.log10((float(np.sum(spec[(f >= a) & (f < b)])) + 1e-12) / total)
            for k, (a, b) in bands.items()}


def finalize(x: np.ndarray, out_path: Path, *, target_lufs: float = TARGET_LUFS,
             sr: int = SR) -> dict:
    """把长循环压到目标响度：测 → 加增益 → 需要就 limit → 稳定在 ±0.3 LUFS 内。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp.wav")
    # 先给一个保守的峰值起点，避免量化/削波
    peak = float(np.max(np.abs(x))) + 1e-12
    y = x / peak * db_to_gain(-6.0)
    write_wav(tmp, y, sr=sr)
    measured = _loudness(str(tmp))
    if measured["lufs"] is None:
        raise RuntimeError(f"{out_path.name}: 无法测量响度（文件可能过短或静音）")
    gain = target_lufs - float(measured["lufs"])
    y = y * db_to_gain(gain)
    limited = False
    if amp_to_db(float(np.max(np.abs(y)))) > PEAK_HEADROOM_DB:
        y = _process_f32(y, f"alimiter=limit={db_to_gain(PEAK_HEADROOM_DB):.4f}"
                            ":attack=5:release=60:level=0")
        limited = True
    write_wav(tmp, y, sr=sr)
    measured = _loudness(str(tmp))
    # 第二轮：limiter 会掉一点响度，补一次
    gain2 = target_lufs - float(measured["lufs"])
    if abs(gain2) > 0.05:
        y = y * db_to_gain(gain2)
        if amp_to_db(float(np.max(np.abs(y)))) > PEAK_HEADROOM_DB:
            y = _process_f32(y, f"alimiter=limit={db_to_gain(PEAK_HEADROOM_DB):.4f}"
                                ":attack=5:release=60:level=0")
            limited = True
        write_wav(tmp, y, sr=sr)
        measured = _loudness(str(tmp))
    write_wav(out_path, y, sr=sr)
    tmp.unlink(missing_ok=True)
    return {
        "lufs": measured["lufs"], "true_peak_dbfs": measured["true_peak_dbfs"],
        "lra": measured["lra"], "limited": limited,
        "peak_db": amp_to_db(float(np.max(np.abs(y)))),
        "seam": _seam_report(y),
        "bands": _band_shares(y),
    }


def _seam_report(x: np.ndarray, sr: int = SR) -> dict:
    """循环点检查：首尾样本差 + 跨接缝 60ms 的 RMS 是否和整体一致（有无断口/爆音）。"""
    mono = x.mean(axis=1)
    jump_db = amp_to_db(abs(float(mono[0] - mono[-1])))
    k = int(0.06 * sr)
    seam = np.concatenate([mono[-k:], mono[:k]])
    rms_seam = 20 * math.log10(float(np.sqrt(np.mean(seam ** 2))) + 1e-12)
    rms_all = 20 * math.log10(float(np.sqrt(np.mean(mono ** 2))) + 1e-12)
    return {"step_db": jump_db, "seam_rms_db": rms_seam, "all_rms_db": rms_all,
            "seam_vs_all_db": rms_seam - rms_all}


def build_one(mood: str, out_dir: Path | None = None) -> dict:
    from koubo import config
    if mood not in COMPOSERS:
        raise KeyError(f"未知 mood {mood!r}，可选：{', '.join(COMPOSERS)}")
    out_dir = Path(out_dir) if out_dir else config.BGM_DIR
    t0 = time.time()
    song = COMPOSERS[mood]()
    mix = render(song)
    info = finalize(mix, out_dir / f"{mood}.wav")
    info.update({"mood": mood, "path": str(out_dir / f"{mood}.wav"),
                 "dur": song.dur, "bars": song.total_bars, "bpm": song.bpm,
                 "secs": time.time() - t0})
    return info


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="口播工坊 · BGM 生成器（numpy 合成）")
    ap.add_argument("--selftest", action="store_true", help="生成并用 ebur128 验响度/削波/循环点")
    ap.add_argument("--out", default=None, help="输出目录（默认 assets/bgm）")
    ap.add_argument("--only", nargs="*", default=None, choices=list(COMPOSERS),
                    help="只生成指定 mood")
    args = ap.parse_args(argv)
    from koubo import config
    out_dir = Path(args.out) if args.out else config.BGM_DIR
    moods = args.only or list(COMPOSERS)
    rows = []
    t_all = time.time()
    for mood in moods:
        rows.append(build_one(mood, out_dir))
    if args.selftest:
        print(f"{'mood':<10} {'dur(s)':>7} {'bars':>5} {'bpm':>5} "
              f"{'LUFS':>7} {'TP(dBFS)':>9} {'LRA':>5} {'seam(db)':>9} "
              f"{'200-4k/share':>13} {'band sub/low/mid/high':>22}")
        bad = 0
        for r in rows:
            ok_lufs = abs(r["lufs"] - TARGET_LUFS) <= TARGET_TOL
            ok_tp = (r["true_peak_dbfs"] is None) or r["true_peak_dbfs"] <= -1.0
            ok_dur = 45.0 <= r["dur"] <= 75.0
            ok_seam = abs(r["seam"]["seam_vs_all_db"]) <= 3.0
            if not (ok_lufs and ok_tp and ok_dur and ok_seam):
                bad += 1
            b = r["bands"]
            print(f"{r['mood']:<10} {r['dur']:>7.2f} {r['bars']:>5} {r['bpm']:>5.0f} "
                  f"{r['lufs']:>7.2f} {r['true_peak_dbfs']:>9.2f} {r['lra']:>5.2f} "
                  f"{r['seam']['step_db']:>9.1f} "
                  f"{b['voice_200_4k']:>13.1f} "
                  f"{b['sub_20_120']:>6.1f}/{b['low_120_200']:>5.1f}/"
                  f"{b['voice_200_4k']:>5.1f}/{b['high_4k_12k']:>5.1f}")
            flags = []
            if not ok_lufs:
                flags.append("LUFS!")
            if not ok_tp:
                flags.append("TP!")
            if not ok_dur:
                flags.append("DUR!")
            if not ok_seam:
                flags.append("SEAM!")
            if r["limited"]:
                flags.append("limited")
            if flags:
                print(f"           {' '.join(flags)}  seam_rms {r['seam']['seam_rms_db']:.1f} "
                      f"vs all {r['seam']['all_rms_db']:.1f} dBFS")
        print(f"\n{len(rows)} 首，总耗时 {time.time() - t_all:.1f}s，输出 {out_dir}")
        print(f"目标 {TARGET_LUFS:+.1f}±{TARGET_TOL:.0f} LUFS / TP <= -1 dBFS / "
              f"45~75s / 循环接缝 RMS 差 <= 3dB；不合格 {bad} 首")
        return 1 if bad else 0
    for r in rows:
        print(f"{r['path']}  {r['dur']:.1f}s  {r['lufs']:.1f} LUFS  "
              f"TP {r['true_peak_dbfs']:.1f} dBFS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
