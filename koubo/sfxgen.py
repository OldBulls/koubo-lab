"""口播工坊 —— 音效库（纯 numpy 合成，CC0 可商用）。

产物：`assets/sfx/<name>.wav`，48kHz 立体声 24bit。
12 个音效的听感目标都是"干净、有质感、不像电子玩具"：

    干净  = 每个文件都过门限（peak <= -3 dBFS）、首尾余弦淡入淡出、无 DC、无削波；
    有质感 = 噪声走时变滤波器（不是白噪声硬切）、真实乐器的非谐波泛音、
             尾部用合成脉冲响应做卷积混响（纯 numpy，不采任何录音）。

DSP 原语（biquad / FFT 滤波 / 噪声色 / 合成混响 IR / WAV 写盘）放在本文件顶部，
`koubo/bgmgen.py` 直接复用，避免再造一份同名实现。

用法：
    ./.venv/bin/python -m koubo.sfxgen              # 生成 12 个
    ./.venv/bin/python -m koubo.sfxgen --selftest   # 生成 + 逐个打印时长/峰值/是否削波
    ./.venv/bin/python -m koubo.sfxgen --only ding pop
"""
from __future__ import annotations

import argparse
import math
import sys
import time
import wave
from pathlib import Path

import numpy as np

SR = 48000                      # 全库采样率
PEAK_CEIL_DB = -3.0             # 过门限：任何音效峰值不得高于 -3 dBFS
BIT_DEPTH = 24

# 每个音效的峰值目标（dBFS，全部 <= -3，给混音留 headroom）
PEAK_TARGET_DB: dict[str, float] = {
    "whoosh": -5.0,
    "pop": -5.5,
    "ding": -5.5,
    "riser": -5.0,
    "impact": -3.5,
    "click": -6.0,
    "swipe": -5.0,
    "typing": -6.0,
    "shutter": -5.5,
    "notify": -5.5,
    "basstone": -4.0,
    "tape-stop": -5.0,
}

# 时长合规区间（契约要求 0.15 ~ 2.5 s）
MIN_DUR = 0.15
MAX_DUR = 2.5


# ═══════════════════════════════════════════════════════════════════════
# 共用 DSP 原语（sfxgen / bgmgen 共享，纯 numpy）
# ═══════════════════════════════════════════════════════════════════════

def db_to_gain(db: float) -> float:
    return 10.0 ** (db / 20.0)


def amp_to_db(x: float) -> float:
    return 20.0 * math.log10(max(abs(float(x)), 1e-12))


def n_samples(dur: float, sr: int = SR) -> int:
    return int(round(dur * sr))


def t_axis(n: int, sr: int = SR) -> np.ndarray:
    return np.arange(n, dtype=np.float64) / sr


def white_noise(n: int, rng: np.random.Generator) -> np.ndarray:
    return rng.standard_normal(n)


def pink_noise(n: int, rng: np.random.Generator) -> np.ndarray:
    """FFT 整形白噪声 → 粉红噪声（1/sqrt(f)），无 IIR 递归，天然稳定。"""
    nfft = int(2 ** math.ceil(math.log2(max(n, 2))))
    spec = np.fft.rfft(rng.standard_normal(nfft))
    f = np.fft.rfftfreq(nfft, 1.0 / SR)
    shape = 1.0 / np.sqrt(np.maximum(f, 1.0))
    shape[0] = 0.0
    y = np.fft.irfft(spec * shape, nfft)[:n]
    return y / (np.max(np.abs(y)) + 1e-12)


def brown_noise(n: int, rng: np.random.Generator) -> np.ndarray:
    """1/f 棕噪声（低频更厚），用积分 + 高通去漂移。"""
    w = rng.standard_normal(n)
    y = np.cumsum(w)
    y -= np.linspace(y[0], y[-1], n)          # 去线性漂移
    return y / (np.max(np.abs(y)) + 1e-12)


def biquad(kind: str, f0: float, q: float = 0.7071, gain_db: float = 0.0,
           sr: int = SR) -> tuple[np.ndarray, np.ndarray]:
    """RBJ cookbook 双二阶系数。kind ∈ lp hp bp peak hshelf lshelf。"""
    f0 = min(max(f0, 10.0), sr * 0.49)
    w0 = 2.0 * math.pi * f0 / sr
    cw, sw = math.cos(w0), math.sin(w0)
    alpha = sw / (2.0 * q)
    A = 10.0 ** (gain_db / 40.0)
    if kind == "lp":
        b = [(1 - cw) / 2, 1 - cw, (1 - cw) / 2]
        a = [1 + alpha, -2 * cw, 1 - alpha]
    elif kind == "hp":
        b = [(1 + cw) / 2, -(1 + cw), (1 + cw) / 2]
        a = [1 + alpha, -2 * cw, 1 - alpha]
    elif kind == "bp":                       # 0 dB 峰值增益
        b = [alpha, 0.0, -alpha]
        a = [1 + alpha, -2 * cw, 1 - alpha]
    elif kind == "peak":
        b = [1 + alpha * A, -2 * cw, 1 - alpha * A]
        a = [1 + alpha / A, -2 * cw, 1 - alpha / A]
    elif kind == "hshelf":
        sq = 2.0 * math.sqrt(A) * alpha
        b = [A * ((A + 1) + (A - 1) * cw + sq),
             -2 * A * ((A - 1) + (A + 1) * cw),
             A * ((A + 1) + (A - 1) * cw - sq)]
        a = [(A + 1) - (A - 1) * cw + sq,
             2 * ((A - 1) - (A + 1) * cw),
             (A + 1) - (A - 1) * cw - sq]
    elif kind == "lshelf":
        sq = 2.0 * math.sqrt(A) * alpha
        b = [A * ((A + 1) - (A - 1) * cw + sq),
             2 * A * ((A - 1) - (A + 1) * cw),
             A * ((A + 1) - (A - 1) * cw - sq)]
        a = [(A + 1) + (A - 1) * cw + sq,
             -2 * ((A - 1) + (A + 1) * cw),
             (A + 1) + (A - 1) * cw - sq]
    else:
        raise ValueError(f"unknown biquad kind: {kind}")
    b = np.asarray(b, dtype=np.float64) / a[0]
    a = np.asarray(a, dtype=np.float64) / a[0]
    return b, a


def fft_filter(x: np.ndarray, b: np.ndarray, a: np.ndarray,
               circular: bool = False) -> np.ndarray:
    """把 biquad 变成频域乘法：超长白噪/整首 BGM 也只要一次 FFT。

    circular=True 时做循环卷积 —— 对 BGM 循环点最友好（尾→头无缝）。
    """
    n = len(x)
    if circular:
        nfft = n
    else:
        nfft = int(2 ** math.ceil(math.log2(n + 4)))
    z = np.exp(-2j * math.pi * np.fft.rfftfreq(nfft, 1.0 / SR) / SR)
    num = b[0] + b[1] * z + b[2] * z * z
    den = a[0] + a[1] * z + a[2] * z * z
    y = np.fft.irfft(np.fft.rfft(x, nfft) * (num / den), nfft)
    return y[:n]


def svf_sweep(x: np.ndarray, cutoff: np.ndarray, q: float = 0.9,
              mode: str = "bp") -> np.ndarray:
    """时变状态变量滤波器（逐样本 TPT SVF）。

    扫频用：cutoff 是每样本目标频率数组。规模只在几十万样本的量级，
    纯 Python 循环可接受（一处 ~0.1s）。
    """
    n = len(x)
    cutoff = np.clip(np.asarray(cutoff, dtype=np.float64), 30.0, SR * 0.45)
    g = np.tan(math.pi * cutoff / SR)
    k = 1.0 / max(q, 0.05)
    a1 = 1.0 / (1.0 + g * (g + k))
    a2 = g * a1
    a3 = g * a2
    out = np.empty(n, dtype=np.float64)
    ic1 = ic2 = 0.0
    xa = x.tolist()
    a1l, a2l, a3l = a1.tolist(), a2.tolist(), a3.tolist()
    for i in range(n):
        v0 = xa[i]
        v3 = v0 - ic2
        v1 = a1l[i] * ic1 + a2l[i] * v3
        v2 = ic2 + a2l[i] * ic1 + a3l[i] * v3
        ic1 = 2.0 * v1 - ic1
        ic2 = 2.0 * v2 - ic2
        if mode == "lp":
            out[i] = v2
        elif mode == "hp":
            out[i] = v0 - k * v1 - v2
        else:                                # band-pass
            out[i] = v1
    return out


def fade_edges(x: np.ndarray, fade_in_s: float = 0.003, fade_out_s: float = 0.05,
               sr: int = SR) -> np.ndarray:
    """余弦淡入淡出（首尾必须无爆音）。返回新数组，支持 (n,) / (n,2)。"""
    y = np.array(x, dtype=np.float64, copy=True)
    n = len(y)
    ni = min(n_samples(fade_in_s, sr), n)
    no = min(n_samples(fade_out_s, sr), n)
    if ni > 0:
        ramp = (0.5 - 0.5 * np.cos(np.linspace(0, math.pi, ni)))
        y[:ni] *= ramp if y.ndim == 1 else ramp[:, None]
    if no > 0:
        ramp = (0.5 + 0.5 * np.cos(np.linspace(0, math.pi, no)))
        y[-no:] *= ramp if y.ndim == 1 else ramp[:, None]
    if n:
        y[0] = 0.0
        y[-1] = 0.0
    return y


def remove_dc(x: np.ndarray) -> np.ndarray:
    return x - np.mean(x, axis=0, keepdims=True)


def make_ir(rt60: float = 0.8, sr: int = SR, seed: int = 7,
            damp_hz: float = 6000.0, predelay_s: float = 0.012,
            width: float = 1.0) -> np.ndarray:
    """合成混响脉冲响应（立体声，去相关），不采任何录音。

    做法：粉红噪声 × 指数衰减包络 → 高频阻尼低通 → 加几个早期反射 →
    能量归一化（这样 mix 参数才有物理意义）。
    """
    rng = np.random.default_rng(seed)
    n = max(n_samples(rt60, sr), 64)
    t = t_axis(n, sr)
    env = np.exp(-6.9078 * t / rt60)            # -60 dB 定在 rt60
    ir = np.zeros((n, 2), dtype=np.float64)
    for ch in range(2):
        noise = pink_noise(n, rng)
        d = fft_filter(noise, *biquad("lp", damp_hz, 0.6), circular=False)
        ir[:, ch] = d * env
    # 早期反射：几根稀疏 tap，让空间有前墙感
    for delay_ms, gain in ((11.0, 0.35), (19.0, 0.22), (31.0, 0.14)):
        idx = n_samples(delay_ms / 1000.0, sr)
        if idx < n - 1:
            ir[idx, 0] += gain
            ir[idx + 1, 1] += gain
    pd = n_samples(predelay_s, sr)
    if pd:
        ir = np.vstack([np.zeros((pd, 2)), ir])[:n]
    # 左右轻微去相关（width<1 时更窄）
    ir[:, 1] = width * ir[:, 1] + (1.0 - width) * ir[:, 0]
    energy = math.sqrt(float(np.sum(ir ** 2)) + 1e-12)
    return ir / energy


def convolve_ir(x: np.ndarray, ir: np.ndarray, circular: bool = False) -> np.ndarray:
    """逐声道 FFT 卷积。x 可以是 (n,) 或 (n,2)。"""
    if x.ndim == 1:
        x = x[:, None]
    n, ch = x.shape
    ir_ch = ir.shape[1]
    out = np.zeros((n, ch), dtype=np.float64)
    for c in range(ch):
        src = x[:, c]
        r = ir[:, c % ir_ch]
        m = len(r)
        if circular:
            nfft = max(n, m)
            y = np.fft.irfft(np.fft.rfft(src, nfft) * np.fft.rfft(r, nfft), nfft)[:n]
        else:
            nfft = int(2 ** math.ceil(math.log2(n + m)))
            y = np.fft.irfft(np.fft.rfft(src, nfft) * np.fft.rfft(r, nfft), nfft)[:n]
        out[:, c] = y
    return out


def reverb(x: np.ndarray, ir: np.ndarray, mix: float = 0.2,
           circular: bool = False) -> np.ndarray:
    """干/湿混合。ir 已做能量归一化，mix=0.2 大致是"有一点房间"。"""
    wet = convolve_ir(x, ir, circular=circular)
    dry = x if x.ndim == 2 else x[:, None]
    return (1.0 - mix) * dry + mix * wet


def stereoize(mono: np.ndarray, width: float = 0.15,
              tilt_db: float = 0.0) -> np.ndarray:
    """单声道 → 立体声：极短延迟去相关 + 轻微高频倾斜，避免"正中一根针"。"""
    n = len(mono)
    d = n_samples(0.0007, SR)                    # 0.7ms Ha§as 差
    if d <= 0 or n <= d:
        return np.stack([mono, mono], axis=1)
    left = mono
    right = np.concatenate([np.zeros(d), mono[:-d]]) * (1.0 - width) + mono * width
    if tilt_db:
        right = fft_filter(right, *biquad("hshelf", 7000.0, 0.7, tilt_db))
    return np.stack([left, right], axis=1)


def soft_clip(x: np.ndarray, drive: float = 1.0) -> np.ndarray:
    return np.tanh(x * drive) / math.tanh(drive)


def normalize_peak(x: np.ndarray, peak_db: float) -> np.ndarray:
    p = float(np.max(np.abs(x))) + 1e-12
    return x * (db_to_gain(peak_db) / p)


# ─────────────────────────────────────────────────────────── WAV 读写

def write_wav(path: str | Path, x: np.ndarray, sr: int = SR,
              bit_depth: int = BIT_DEPTH, dither: bool = True) -> str:
    """写 PCM WAV。x: (n,) 或 (n,2)，值域 [-1,1]（超出会硬削后再报错由调用方检查）。"""
    x = np.asarray(x, dtype=np.float64)
    if x.ndim == 1:
        x = x[:, None]
    n, ch = x.shape
    x = np.clip(x, -1.0, 1.0)
    if bit_depth == 16:
        scale = 32767.0
        dtype = "<i2"
    elif bit_depth == 24:
        scale = 8388607.0
        dtype = "<i4"
    else:
        raise ValueError("bit_depth 只支持 16 / 24")
    if dither:
        rng = np.random.default_rng(1234)
        x = x + (rng.random(x.shape) - rng.random(x.shape)) / scale * 0.5
    q = np.round(x * scale).astype(dtype)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if bit_depth == 24:
        # int32 小端取低 3 字节 = 24bit PCM
        raw = q.astype("<i4").view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
    else:
        raw = q.tobytes()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(bit_depth // 8)
        w.setframerate(sr)
        w.writeframes(raw)
    return str(path)


def read_wav(path: str | Path) -> tuple[np.ndarray, int]:
    """读 PCM WAV → (float64 (n,ch), sr)。"""
    with wave.open(str(path), "rb") as w:
        ch, sw, sr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if sw == 2:
        x = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
    elif sw == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        v = np.where(v >= 1 << 23, v - (1 << 24), v)
        x = v.astype(np.float64) / 8388608.0
    elif sw == 4:
        x = np.frombuffer(raw, dtype="<i4").astype(np.float64) / 2147483648.0
    else:
        raise ValueError(f"不支持的位深: {sw * 8}bit")
    return x.reshape(-1, ch), sr


# ═══════════════════════════════════════════════════════════════════════
# 12 个音效
# ═══════════════════════════════════════════════════════════════════════

def _finish(x: np.ndarray, name: str, fade_out: float = 0.06,
            fade_in: float = 0.002) -> np.ndarray:
    """统一收尾：去 DC → 淡入淡出 → 归一到该音效的峰值目标。"""
    x = remove_dc(np.asarray(x, dtype=np.float64))
    x = fade_edges(x, fade_in, fade_out)
    return normalize_peak(x, PEAK_TARGET_DB[name])


def sfx_whoosh() -> np.ndarray:
    """噪声扫频：cutoff 先升后落，双声道去相关，尾巴带一点房间。"""
    dur = 0.85
    n = n_samples(dur)
    t = t_axis(n)
    nz = pink_noise(n, np.random.default_rng(11))
    nz2 = pink_noise(n, np.random.default_rng(12))
    cut = np.interp(t, [0.0, 0.42 * dur, 0.72 * dur, dur], [420, 4200, 2600, 900])
    cut2 = np.interp(t, [0.0, 0.40 * dur, 0.74 * dur, dur], [380, 4700, 2400, 800])
    band_l = svf_sweep(nz, cut, q=1.15, mode="bp")
    band_r = svf_sweep(nz2, cut2, q=1.15, mode="bp")
    body = svf_sweep(pink_noise(n, np.random.default_rng(13)), cut * 0.45,
                     q=0.6, mode="lp")
    amp = np.sin(np.pi * np.clip(t / dur, 0, 1)) ** 1.5
    amp *= np.interp(t, [0.0, 0.15 * dur, 0.55 * dur, dur], [0.35, 0.75, 1.0, 0.5])
    x = np.stack([band_l * 1.0 + body * 0.55, band_r * 1.0 + body * 0.55], axis=1)
    x *= amp[:, None]
    x = reverb(x, make_ir(rt60=0.55, seed=3, damp_hz=5000, width=0.8), mix=0.16)
    return _finish(x, "whoosh", fade_out=0.12, fade_in=0.006)


def sfx_pop() -> np.ndarray:
    """短促弹点：正弦快速滑音 + 2ms 带宽噪声瞬态，带一点点房间。"""
    dur = 0.22
    n = n_samples(dur)
    t = t_axis(n)
    f = 175.0 + 950.0 * np.exp(-t / 0.018)
    phase = 2 * math.pi * np.cumsum(f) / SR
    tone = np.sin(phase) * np.exp(-t / 0.040)
    tone += 0.22 * np.sin(2 * phase) * np.exp(-t / 0.02)
    click = fft_filter(white_noise(n, np.random.default_rng(21)),
                       *biquad("bp", 2600.0, 1.1)) * np.exp(-t / 0.0018)
    x = np.stack([tone, tone], axis=1) + np.stack([click, click], axis=1) * 0.6
    x = reverb(x, make_ir(rt60=0.28, seed=5, damp_hz=5500, width=0.9), mix=0.10)
    return _finish(x, "pop", fade_out=0.05, fade_in=0.001)


def sfx_ding() -> np.ndarray:
    """清脆提示音：非谐波泛音（钟/玻璃）+ 各自指数衰减 + 高音区混响。"""
    dur = 1.9
    n = n_samples(dur)
    t = t_axis(n)
    f0 = 1046.5                                    # C6
    # (频率比, 振幅, 衰减时间常数)
    partials = [(1.000, 1.00, 1.15), (2.000, 0.55, 0.72), (2.760, 0.46, 0.46),
                (4.200, 0.30, 0.30), (5.400, 0.22, 0.20), (8.930, 0.12, 0.10)]
    x = np.zeros(n)
    for k, (ratio, amp, tau) in enumerate(partials):
        det = 0.35 * k                        # 一点点失谐 → 轻微拍频，去塑料感
        for sign in (1, -1):
            f = f0 * ratio + sign * det
            x += amp * 0.5 * np.sin(2 * math.pi * f * t) * np.exp(-t / tau)
    # 敲击瞬态（4~8k，3ms）：钟槌打在金属上的"叮"头
    strike = fft_filter(white_noise(n, np.random.default_rng(19)),
                        *biquad("bp", 6200.0, 0.9)) * np.exp(-t / 0.0025)
    x = x + 0.45 * strike
    x *= np.minimum(1.0, t / 0.0015)          # 1.5ms 起音，不"啪"
    st = stereoize(x, width=0.25, tilt_db=0.6)
    st = reverb(st, make_ir(rt60=1.5, seed=9, damp_hz=6500, width=0.85), mix=0.30)
    return _finish(st, "ding", fade_out=0.35, fade_in=0.003)


def sfx_riser() -> np.ndarray:
    """上升张力（章节前）：噪声扫频 + 音高上行的带限锯齿，末尾快速收。"""
    dur = 2.3
    n = n_samples(dur)
    t = t_axis(n)
    u = np.clip(t / dur, 0, 1)
    cut = 260.0 * (28.0 ** u)                      # 260Hz → ~7.3kHz（指数）
    nz_l = pink_noise(n, np.random.default_rng(31))
    nz_r = pink_noise(n, np.random.default_rng(32))
    band_l = svf_sweep(nz_l, cut, q=1.4, mode="bp")
    band_r = svf_sweep(nz_r, cut * 1.04, q=1.4, mode="bp")
    # 音高上行的谐波堆（带限加法，最高到 4k，避免齿音区刺）
    f0 = 82.0 * (5.2 ** u)
    phase = 2 * math.pi * np.cumsum(f0) / SR
    tone = np.zeros(n)
    for h in range(1, 9):
        if f0.max() * h < 4200:
            tone += np.sin(h * phase) / (h ** 1.15)
    tone *= 0.35
    # 张力：u^2 抬升 + 最后 120ms 收
    env = u ** 2.2
    env *= np.clip((dur - t) / 0.12, 0, 1)
    x = np.stack([band_l, band_r], axis=1) * 0.9 + tone[:, None] * env[:, None]
    x *= env[:, None]
    x = reverb(x, make_ir(rt60=0.7, seed=4, damp_hz=5200, width=0.7), mix=0.14)
    return _finish(x, "riser", fade_out=0.10, fade_in=0.010)


def sfx_impact() -> np.ndarray:
    """低频冲击：下潜正弦 + 低通噪声 + 中频 thud，轻微饱和出颗粒。"""
    dur = 1.25
    n = n_samples(dur)
    t = t_axis(n)
    f = 36.0 + 150.0 * np.exp(-t / 0.10)
    phase = 2 * math.pi * np.cumsum(f) / SR
    sub = np.sin(phase) * np.exp(-t / 0.42)
    sub += 0.25 * np.sin(2 * phase) * np.exp(-t / 0.18)
    body = fft_filter(pink_noise(n, np.random.default_rng(41)),
                      *biquad("lp", 190.0, 0.8)) * np.exp(-t / 0.16)
    thud = fft_filter(white_noise(n, np.random.default_rng(42)),
                      *biquad("bp", 720.0, 1.2)) * np.exp(-t / 0.028)
    x = sub * 1.0 + body * 1.4 + thud * 0.5
    x = soft_clip(x, 1.35)
    st = stereoize(x, width=0.08)
    st = reverb(st, make_ir(rt60=0.55, seed=6, damp_hz=4200, width=0.9), mix=0.15)
    return _finish(st, "impact", fade_out=0.30, fade_in=0.001)


def sfx_click() -> np.ndarray:
    """UI 点击：4ms 高通噪声 + 短正弦，几乎干声（软件界面不要大混响）。"""
    dur = 0.17
    n = n_samples(dur)
    t = t_axis(n)
    tick = fft_filter(white_noise(n, np.random.default_rng(51)),
                      *biquad("hp", 2400.0, 0.9)) * np.exp(-t / 0.0035)
    tone = (np.sin(2 * math.pi * 1850.0 * t) * np.exp(-t / 0.0075) * 0.45
            + np.sin(2 * math.pi * 420.0 * t) * np.exp(-t / 0.006) * 0.18)
    x = tick + tone
    st = stereoize(x, width=0.05)
    st = reverb(st, make_ir(rt60=0.16, seed=8, damp_hz=7000, width=0.6), mix=0.05)
    return _finish(st, "click", fade_out=0.045, fade_in=0.0008)


def sfx_swipe() -> np.ndarray:
    """转场擦过：中频扫过的噪声带 + 左右错位，短而干净。"""
    dur = 0.5
    n = n_samples(dur)
    t = t_axis(n)
    u = np.clip(t / dur, 0, 1)
    cut = 900.0 * (7.0 ** u)
    nz_l = white_noise(n, np.random.default_rng(61))
    nz_r = white_noise(n, np.random.default_rng(62))
    bl = svf_sweep(nz_l, cut, q=1.6, mode="bp")
    br = svf_sweep(nz_r, cut * 1.08, q=1.6, mode="bp")
    # 尾巴再给一点低频"擦"的厚度
    lo = fft_filter(pink_noise(n, np.random.default_rng(63)),
                    *biquad("bp", 900.0, 0.7)) * np.exp(-t / 0.10)
    env = np.interp(t, [0, 0.06 * dur, 0.55 * dur, dur], [0.0, 1.0, 0.85, 0.0])
    # 左右轻微错相：先左后右，制造"擦过去"
    pan_l = np.clip(1.0 - (u - 0.15) * 0.9, 0.35, 1.0)
    pan_r = np.clip(1.0 - (0.85 - u) * 0.9, 0.35, 1.0)
    x = np.stack([(bl + lo * 0.45) * env * pan_l,
                  (br + lo * 0.45) * env * pan_r], axis=1)
    x = reverb(x, make_ir(rt60=0.35, seed=10, damp_hz=5600, width=0.75), mix=0.12)
    return _finish(x, "swipe", fade_out=0.09, fade_in=0.004)


def _key_hit(rng: np.random.Generator, dur: float, f_lo: float) -> np.ndarray:
    """一次按键：低频 thock + 高频 click + 键帽回弹，用参数随机化。"""
    n = n_samples(dur)
    t = t_axis(n)
    click_f = rng.uniform(2300, 3400)
    click = fft_filter(white_noise(n, rng), *biquad("bp", click_f, 1.3)) \
        * np.exp(-t / rng.uniform(0.0015, 0.003))
    thock = (np.sin(2 * math.pi * f_lo * t) * np.exp(-t / rng.uniform(0.016, 0.030))
             + 0.35 * np.sin(2 * math.pi * f_lo * 2.1 * t) * np.exp(-t / 0.014))
    up = np.zeros(n)
    idx = n_samples(rng.uniform(0.028, 0.045))
    if idx + 200 < n:
        up[idx:] = fft_filter(white_noise(n - idx, rng), *biquad("bp", click_f * 0.8, 1.5)) \
            * np.exp(-np.arange(n - idx) / SR / 0.002) * rng.uniform(0.10, 0.22)
    return (click * rng.uniform(0.7, 1.0) + thock * rng.uniform(0.35, 0.55) + up)


def sfx_typing() -> np.ndarray:
    """键盘几下：6~7 次按键，随机音高/力度/间隔，加小房间。"""
    dur = 1.5
    n = n_samples(dur)
    x = np.zeros(n)
    rng = np.random.default_rng(71)
    offsets = [0.00, 0.115, 0.245, 0.375, 0.44, 0.66, 0.83, 1.02, 1.20]
    for off in offsets:
        start = n_samples(off)
        hit = _key_hit(rng, 0.14, rng.uniform(165, 245))
        seg = hit[: max(0, n - start)]
        x[start:start + len(seg)] += seg
    st = stereoize(x, width=0.10)
    st = reverb(st, make_ir(rt60=0.32, seed=12, damp_hz=5000, width=0.65), mix=0.14)
    return _finish(st, "typing", fade_out=0.12, fade_in=0.001)


def sfx_shutter() -> np.ndarray:
    """相机快门：反光板起 + 快门合，两次瞬态 + 机身机构噪声。"""
    dur = 0.5
    n = n_samples(dur)
    t = t_axis(n)
    x = np.zeros(n)
    # 第一次：反光板抬起（高频短促）
    for off, gain, cut in ((0.000, 1.0, 4200.0), (0.072, 0.85, 3000.0)):
        start = n_samples(off)
        m = n - start
        tt = t_axis(m)
        z = fft_filter(white_noise(m, np.random.default_rng(81 + start)),
                       *biquad("bp", cut, 1.4)) * np.exp(-tt / 0.0018)
        z += 0.5 * np.sin(2 * math.pi * 155.0 * tt) * np.exp(-tt / 0.012)
        x[start:] += z * gain
    # 机构摩擦：短促低通噪声
    body = fft_filter(pink_noise(n, np.random.default_rng(83)),
                      *biquad("lp", 900.0, 0.7)) * np.exp(-t / 0.020)
    x += body * 0.4
    st = stereoize(x, width=0.07)
    st = reverb(st, make_ir(rt60=0.22, seed=13, damp_hz=5800, width=0.6), mix=0.10)
    return _finish(st, "shutter", fade_out=0.16, fade_in=0.001)


def sfx_notify() -> np.ndarray:
    """消息提示：双音上行（B5→E6），钟感泛音 + 中短混响。"""
    dur = 1.1
    n = n_samples(dur)
    t = t_axis(n)
    x = np.zeros(n)
    for off, freq, amp in ((0.0, 987.77, 1.0), (0.145, 1318.51, 0.8)):
        start = n_samples(off)
        m = n - start
        tt = t_axis(m)
        for ratio, a, tau in ((1.0, 1.0, 0.42), (2.0, 0.48, 0.26),
                              (3.01, 0.26, 0.15), (5.2, 0.14, 0.08), (7.1, 0.07, 0.05)):
            x[start:] += amp * a * np.sin(2 * math.pi * freq * ratio * tt) * np.exp(-tt / tau)
        strike = fft_filter(white_noise(m, np.random.default_rng(84 + start)),
                            *biquad("bp", 5600.0, 0.9)) * np.exp(-tt / 0.002)
        x[start:] += amp * 0.25 * strike
        x[start:] *= 1.0
    st = stereoize(x, width=0.22, tilt_db=0.4)
    st = reverb(st, make_ir(rt60=0.9, seed=14, damp_hz=6000, width=0.8), mix=0.24)
    return _finish(st, "notify", fade_out=0.28, fade_in=0.003)


def sfx_basstone() -> np.ndarray:
    """低频托底：A1 正弦+谐波，慢起音，轻微饱和与失谐，用来垫住段落底部。"""
    dur = 2.0
    n = n_samples(dur)
    t = t_axis(n)
    f = 55.0
    x = np.zeros(n)
    for ratio, amp in ((1.0, 1.0), (2.0, 0.34), (3.0, 0.13), (4.0, 0.06), (5.0, 0.03)):
        x += amp * np.sin(2 * math.pi * f * ratio * t)
    x += 0.35 * np.sin(2 * math.pi * (f + 0.6) * t)      # 轻微失谐 → 呼吸感
    x = soft_clip(x * 0.8, 1.25)
    env = np.minimum(1.0, t / 0.035) * np.exp(-np.maximum(t - 0.35, 0) / 1.4)
    x *= env
    st = stereoize(x, width=0.0)
    return _finish(st, "basstone", fade_out=0.35, fade_in=0.004)


def sfx_tape_stop() -> np.ndarray:
    """磁带停（结尾用）：转速掉到 0 的降调 + 机械噪声，最后自然消失。"""
    dur = 1.5
    n = n_samples(dur)
    t = t_axis(n)
    u = np.clip(t / dur, 0, 1)
    rate = np.clip(1.0 - u, 0, 1) ** 1.6                 # 转速曲线
    rate = rate + 0.02 * np.sin(2 * math.pi * 7.0 * t)   # wow/flutter
    rate = np.clip(rate, 0, 1.2)
    x = np.zeros(n)
    for f, amp, h in ((220.0, 1.0, 1), (277.18, 0.7, 1), (329.63, 0.6, 1),
                      (440.0, 0.25, 1), (554.37, 0.2, 1)):
        for hh in range(1, h + 4):
            if f * hh < 9000:
                phase = 2 * math.pi * np.cumsum(f * hh * rate) / SR
                x += amp * (0.55 ** (hh - 1)) * np.sin(phase)
    x *= rate ** 0.5                                     # 转速降 → 音量降
    mech = fft_filter(pink_noise(n, np.random.default_rng(91)),
                      *biquad("bp", 1200.0, 0.6)) * (rate ** 1.5) * 0.12
    x = x + mech
    x *= np.clip((dur - t) / 0.20, 0, 1)                 # 尾巴 200ms 收干净
    st = stereoize(x, width=0.12)
    st = reverb(st, make_ir(rt60=0.4, seed=15, damp_hz=4000, width=0.6), mix=0.10)
    return _finish(st, "tape-stop", fade_out=0.18, fade_in=0.006)


# 音效清单（名字 = 文件名）
SFX: dict[str, callable] = {
    "whoosh": sfx_whoosh,
    "pop": sfx_pop,
    "ding": sfx_ding,
    "riser": sfx_riser,
    "impact": sfx_impact,
    "click": sfx_click,
    "swipe": sfx_swipe,
    "typing": sfx_typing,
    "shutter": sfx_shutter,
    "notify": sfx_notify,
    "basstone": sfx_basstone,
    "tape-stop": sfx_tape_stop,
}


def build_all(out_dir: str | Path | None = None, only: list[str] | None = None) -> list[dict]:
    """生成音效库，返回每个文件的客观指标（时长/峰值/是否削波）。"""
    from koubo import config
    out = Path(out_dir) if out_dir else config.SFX_DIR
    out.mkdir(parents=True, exist_ok=True)
    names = only or list(SFX)
    rows: list[dict] = []
    for name in names:
        if name not in SFX:
            raise KeyError(f"未知音效 {name!r}，可选：{', '.join(SFX)}")
        t0 = time.time()
        x = SFX[name]()
        path = write_wav(out / f"{name}.wav", x)
        dur = len(x) / SR
        peak = float(np.max(np.abs(x)))
        head = abs(float(x[0, 0]))
        tail = abs(float(x[-1, 0]))
        has_clip = bool(np.any(np.abs(x) >= 1.0 - 1e-9))
        rows.append({
            "name": name, "path": path, "dur": dur,
            "peak_db": amp_to_db(peak), "head": head, "tail": tail,
            "clip": has_clip, "ok_dur": MIN_DUR <= dur <= MAX_DUR,
            "ok_peak": amp_to_db(peak) <= PEAK_CEIL_DB + 1e-6,
            "secs": time.time() - t0,
        })
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="口播工坊 · 音效库生成器")
    ap.add_argument("--selftest", action="store_true", help="生成并打印客观指标")
    ap.add_argument("--out", default=None, help="输出目录（默认 assets/sfx）")
    ap.add_argument("--only", nargs="*", default=None, help="只生成指定音效")
    args = ap.parse_args(argv)

    t0 = time.time()
    rows = build_all(out_dir=args.out, only=args.only)
    if args.selftest:
        print(f"{'name':<10} {'dur(s)':>7} {'peak(dBFS)':>11} "
              f"{'head':>8} {'tail':>8}  {'clipped':>7}  checks")
        bad = 0
        for r in rows:
            checks = []
            if not r["ok_dur"]:
                checks.append("DUR!")
            if not r["ok_peak"]:
                checks.append("PEAK!")
            if r["clip"]:
                checks.append("CLIP!")
            if r["head"] > 1e-3 or r["tail"] > 1e-3:
                checks.append("EDGE!")
            if checks:
                bad += 1
            print(f"{r['name']:<10} {r['dur']:>7.3f} {r['peak_db']:>11.2f} "
                  f"{r['head']:>8.1e} {r['tail']:>8.1e}  {str(r['clip']):>7}  "
                  f"{'OK' if not checks else ' '.join(checks)}")
        total = sum(r["dur"] for r in rows)
        print(f"\n{len(rows)} 个音效，总时长 {total:.2f}s，"
              f"生成耗时 {time.time() - t0:.1f}s，写出 {Path(rows[0]['path']).parent if rows else '-'}")
        print(f"门限：peak <= {PEAK_CEIL_DB:.0f} dBFS，时长 {MIN_DUR}~{MAX_DUR}s，"
              f"首尾静音；不合格 {bad} 个")
        return 1 if bad else 0
    for r in rows:
        print(f"{r['path']}  {r['dur']:.2f}s  {r['peak_db']:.1f} dBFS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
