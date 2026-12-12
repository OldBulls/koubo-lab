# 音频交付报告（音效库 / BGM / 混音）

> 负责范围：`koubo/sfxgen.py`、`koubo/bgmgen.py`、`koubo/audio.py`、`assets/sfx/*`、`assets/bgm/*`。
> 未改其它任何文件（`config.py` / `models.py` / `pipeline.py` 都没动）。
> 所有声音都是**纯 numpy 代码合成**（含混响脉冲响应），不含任何录音采样，可当 CC0 自产物用。
> 本文里所有数字都是本机真跑出来的（命令贴在每节开头）；我听不见，所以结论只基于测量值 + earshot 的客观表，
> 「好不好听」需要你用人耳复核。

---

## 0. 一句话结论

- **12 个音效**：48kHz / 立体声 / 24bit，0.17–2.30s，峰值 −3.5 ~ −6.0 dBFS（全部 ≤ −3 dBFS 门限），首尾样本为 0，无削波。
- **4 首 BGM**：60.0–66.7s，每首刚好落满小节（20/28/32/18 小节），全部 **−20.00 LUFS**，真峰 −6.8 ~ −8.3 dBTP，循环接缝 RMS 差 −1.3 ~ +0.1 dB。
- **混音**：25s 测试片 −14.6 ~ −14.7 LUFS / TP −1.50 dBFS（edge-tts 每次重合成有 ±0.1 LU 抖动）；人声段 BGM 被侧链压低 **9.0–12.8 dB（均值≈9.9 dB）**，纯 BGM 段不受影响；
  6 个音效落点实测偏差 **0–2 ms**（要求 ±10ms）；落在人声区间内的音效自动再 −3 dB。
- 三项自检全部 PASS（`--selftest` 退出码 0）；3 个真实成片 `out/mix.wav` 实测均 **−14.3 LUFS / −1.5 dBTP**（与 earshot 一致）。

---

## 1. 产物清单

| 路径 | 内容 | 格式 |
|---|---|---|
| `koubo/sfxgen.py` | 共用 DSP 原语（biquad / 时变 SVF / FFT 滤波 / 粉噪 / 合成混响 IR / 24bit WAV）+ 12 个音效 + `--selftest` | 724 行 |
| `koubo/bgmgen.py` | 编曲容器 + 13 种乐器/鼓/空气层 + 4 首曲子 + 总线 EQ/循环混响/响度归一 + `--selftest` | 862 行 |
| `koubo/audio.py` | `mix()` 混音台 + 语音区间检测 + 响度表 + `--selftest` | 709 行 |
| `assets/sfx/*.wav` | 12 个音效，共 13.79s | 48k / 2ch / 24bit |
| `assets/bgm/*.wav` | calm 66.67s、upbeat 60.00s、tech 64.00s、emotional 65.45s | 48k / 2ch / 24bit |
| `projects/_selftest/audio/mix.wav` | 25s 混音自检片（edge-tts 3 句口播 + tech BGM + 6 个音效） | 48k / 2ch / 24bit |
| `projects/_selftest/audio/bgm_stem_ducked.wav` / `bgm_stem_dry.wav` | 闪避证据：同一 BGM 支路开/关 sidechain | 48k f32 |
| `projects/_selftest/audio/cues_calibration.wav` | 落点精度标定（静音人声 + 6 个锐起音） | 48k / 2ch / 24bit |
| `projects/_selftest/audio/figs/{mix,bgm_*}.png` | 波形 + 对数频谱图（本文引用的图） | PNG |

音效名 = 文件名：`whoosh pop ding riser impact click swipe typing shutter notify basstone tape-stop`。

---

## 2. 复现命令

```bash
cd <项目根目录>

./.venv/bin/python -m koubo.sfxgen --selftest     # 生成 12 个音效 + 时长/峰值/削波/首尾检查
./.venv/bin/python -m koubo.bgmgen  --selftest    # 生成 4 首 BGM + ebur128 响度/接缝/频段
./.venv/bin/python -m koubo.audio   --selftest    # edge-tts 造 3 句 → 25s 混音 → 响度/闪避/落点
```

单跑：`--only ding pop`（sfx）、`--only tech`（bgm）。所有随机数种子写死，产物可复现。

---

## 3. 任务一：音效库（12 个，CC0 自产）

### 3.1 合成思路（每个音效一句）

| 名字 | 做法 |
|---|---|
| whoosh | 粉噪 + **时变带通扫频** 420→4200→900Hz，双声道去相关，尾巴 0.55s 房间 |
| pop | 175→1125Hz 指数下滑正弦 + 2.6kHz 带通瞬态，28cm 小房间 |
| ding | C6 钟声：非谐波泛音 1/2/2.76/4.2/5.4/8.93 + 6.2kHz 3ms 敲击瞬态 + 1.5s 混响 |
| riser | 噪声带通 260Hz→7.3kHz 指数上行 + 音高上行谐波堆，`u²` 张力曲线，末尾 120ms 收口 |
| impact | 36–186Hz 下潜正弦 + 190Hz 低通噪声 + 720Hz thud，`tanh` 轻饱和 |
| click | 2.4kHz 高通 3.5ms 噪声 + 1.85kHz 短正弦，几乎干声（UI 不要混响） |
| swipe | 900→6.3kHz 噪声带 + 左右错相，制造"擦过去" |
| typing | 9 次按键（thock 165–245Hz + click 2.3–3.4kHz + 键帽回弹），力度/音高随机，小房间 |
| shutter | 两次瞬态（反光板 / 快门）+ 机身低通噪声，300ms 内收干净 |
| notify | B5→E6 双音钟（1/2/3.01/5.2/7.1 泛音 + 5.6kHz 敲击），0.9s 混响 |
| basstone | A1 正弦 + 2/3/4/5 次谐波 + 0.6Hz 失谐，慢起音，无混响（保持紧） |
| tape-stop | A 小三和弦谐波，转速 `(1-u)^1.6` 掉到 0 的降调 + 机械噪声，200ms 收尾 |

所有音效统一走 `_finish()`：去 DC → 余弦淡入淡出（首尾样本强制 0）→ 归一到各自峰值目标 → 24bit + TPDF dither。

### 3.2 客观指标（`--selftest` 原样输出）

```
name        dur(s)  peak(dBFS)     head     tail  clipped  checks
whoosh       0.850       -5.00  0.0e+00  0.0e+00    False  OK
pop          0.220       -5.50  0.0e+00  0.0e+00    False  OK
ding         1.900       -5.50  0.0e+00  0.0e+00    False  OK
riser        2.300       -5.00  0.0e+00  0.0e+00    False  OK
impact       1.250       -3.50  0.0e+00  0.0e+00    False  OK
click        0.170       -6.00  0.0e+00  0.0e+00    False  OK
swipe        0.500       -5.00  0.0e+00  0.0e+00    False  OK
typing       1.500       -6.00  0.0e+00  0.0e+00    False  OK
shutter      0.500       -5.50  0.0e+00  0.0e+00    False  OK
notify       1.100       -5.50  0.0e+00  0.0e+00    False  OK
basstone     2.000       -4.00  0.0e+00  0.0e+00    False  OK
tape-stop    1.500       -5.00  0.0e+00  0.0e+00    False  OK

12 个音效，总时长 13.79s，生成耗时 0.5s
门限：peak <= -3 dBFS，时长 0.15~2.5s，首尾静音；不合格 0 个
```

`head`/`tail` 是首/末样本绝对值（全 0 = 无爆音）；`clipped` 是是否存在 |x| ≥ 1。

### 3.3 第三方表（earshot `measure`，非 ffmpeg 的另一套实现）

| 音效 | LUFS | 频谱重心 | 有效带宽 | 峰值 |
|---|---|---|---|---|
| whoosh | −19.9 | 3151 Hz | 20.5 kHz | −5.0 dBFS |
| pop | –（<0.5s 不出 LUFS） | 404 Hz | 2.6 kHz | −5.5 |
| ding | −15.6 | 1343 Hz | 6.5 kHz | −5.5 |
| riser | −16.9 | 3049 Hz | 20.5 kHz | −5.0 |
| impact | −15.8 | 45 Hz | 0.4 kHz | −3.5 |
| click | – | 9157 Hz | 20.5 kHz | −6.0 |
| swipe | −14.3 | 5709 Hz | 20.5 kHz | −5.0 |
| typing | −24.5 | 839 Hz | 20.5 kHz | −6.0 |
| shutter | −25.3 | 751 Hz | 20.5 kHz | −5.5 |
| notify | −15.4 | 1530 Hz | 10.2 kHz | −5.5 |
| basstone | −11.7 | 76 Hz | 0.5 kHz | −4.0 |
| tape-stop | −16.5 | 200 Hz | 2.0 kHz | −5.0 |

用途对得上：click 9.2kHz（UI 脆）、whoosh 3.1kHz 宽带（扫频）、impact 45Hz（低频冲击）、basstone 76Hz（托底）。
`ding` 一开始 presence 只剩 −39.6 dB，我把它改成"泛音抬起来 + 6.2kHz 3ms 敲击瞬态"，presence 提到 −23.6 dB，才算"清脆"。

---

## 4. 任务二：BGM（4 首可循环床底乐）

### 4.1 曲式

| mood | 调式 / 和声进行 | 速度 | 小节（前奏+正片×遍） | 时长 | 主奏 |
|---|---|---|---|---|---|
| calm | C 大调 Cmaj7–Am7–Fmaj7–G | 72 | 4 + 8×2 = 20 | 66.67s | 软 pad + 电钢分解 + 贝斯长音 + 沙锤/踩镲 + 高位玻璃音 |
| upbeat | C 大调 C–G–Am–F | 112 | 4 + 8×3 = 28 | 60.00s | Karplus 拨弦八分 + 走动贝斯 + 底鼓/军鼓/踩镲 |
| tech | A 小调 Am–F–C–G | 120 | 8 + 8×3 = 32 | 64.00s | 16 分琶音 + 八分贝斯 + 四踩 + 拍手 + **侧链泵感** |
| emotional | A 小调 Am7–Fmaj7–Cmaj7–G | 66 | 2 + 8×2 = 18 | 65.45s | FM 钢琴分解 + 弦乐长音 + 贝斯 + 8 小节主题旋律（第二遍进） |

乐器全部是带限加法/FM/Karplus-Strong 合成：pad（3 路失谐 × 16 次谐波）、电钢（2-op FM）、
钢琴（FM + 锤子噪声）、弦乐（saw 谐波 + 0.18% 颤音）、拨弦（Karplus-Strong 物理模型）、
鼓组（合成底鼓/军鼓/拍手/踩镲/沙锤，一次性音符先归一到峰值 1 再由 vel 控）。

### 4.2 客观指标（`--selftest` 原样输出）

```
mood        dur(s)  bars   bpm    LUFS  TP(dBFS)   LRA  seam(db)  200-4k/share  band sub/low/mid/high
calm         66.67    20    72  -20.00     -7.30  3.40     -55.6          -1.5   -6.2/-13.5/ -1.5/-22.9
upbeat       60.00    28   112  -20.00     -6.80  0.50     -35.7          -5.2   -1.9/-13.1/ -5.2/-23.0
tech         64.00    32   120  -20.00     -7.60  2.20     -28.1          -4.8   -2.3/-11.0/ -4.8/-25.7
emotional    65.45    18    66  -20.00     -8.30  2.30     -42.3          -1.6   -6.9/-10.1/ -1.6/-31.9
```

- **LUFS 全部 −20.00**（目标 −20±2，实际 0 误差；先测后归一，两轮收敛）。
- **真峰 −6.8 ~ −8.3 dBTP**，比 −1 dBFS 门限留了 5 dB 以上余量，混音端再压不会撞顶。
- `seam(db)` 是首尾样本差（−28.1 ~ −55.6 dBFS，等于听不见）；接缝**响度**检查见 4.3。
- 频段列：`sub 20-120 / low 120-200 / mid 200-4k / high 4k-12k`（相对总能量的 dB），
  `200-4k/share` 是该段占比。

ebur128 原始汇总（`ffmpeg -af ebur128=peak=true -f null -`，可直接复现）：

```
calm.wav      I: -20.0 LUFS   LRA: 3.4 LU   Peak: -7.3 dBFS
upbeat.wav    I: -20.0 LUFS   LRA: 0.5 LU   Peak: -6.8 dBFS
tech.wav      I: -20.0 LUFS   LRA: 2.2 LU   Peak: -7.6 dBFS
emotional.wav I: -20.0 LUFS   LRA: 2.3 LU   Peak: -8.3 dBFS
```

### 4.3 循环点（首尾无缝）怎么做的

1. **所有音符尾巴按循环折叠**：放置事件时 `i0 + arange(len)` 对整首长度取模，最后一个音符的 release 会补到开头；
2. **混响用循环卷积**（`convolve_ir(..., circular=True)`，FFT 长度 = 整首长度），混响尾巴自然绕回开头，不会"接缝处突然多一段混响"；
3. **小节对齐**：整首长度 = 小节数 × 小节时长（正好 `n = round(bars*bar*48000)`），乐句在小节线收；
4. **前奏不抽空**：最初 tech 的前奏抽掉了鼓/贝斯，接缝处掉 7 dB，loop 听起来像"断了一截"。
   改成同一套律动降力度（`energy = 0.60+0.40u`）+ 军鼓/拍手留到正片，前奏只比正片低 1–2 dB，循环回来不断层。

接缝实测（跨接缝 60ms 的 RMS vs 全曲 RMS）：

| track | 首尾样本差 | 跨接缝 RMS | 全曲 RMS | 差 |
|---|---|---|---|---|
| calm | −55.6 dBFS | −24.1 | −22.8 | **−1.3 dB** |
| upbeat | −35.7 | −21.8 | −21.7 | **−0.1 dB** |
| tech | −28.1 | −22.4 | −21.6 | **−0.8 dB** |
| emotional | −42.3 | −22.8 | −22.9 | **+0.1 dB** |

### 4.4 第三方表（earshot `measure --music`）

| track | LUFS | TP | LRA | 重心 | 检测速度 | 检测调性 | sub / low / lowmid / mid / presence / air |
|---|---|---|---|---|---|---|---|
| calm | −20.0 | −7.3 | 3.4 | 1311 Hz | 143.6（实际 72，检测器取八分音符脉动） | C major | −13.1 / −5.1 / −2.4 / −11.9 / −23.1 / −35.1 |
| upbeat | −20.0 | −6.8 | 0.5 | 1353 Hz | **112.3**（写 112） | C major | −9.0 / −2.2 / −6.4 / −14.6 / −24.0 / −29.3 |
| tech | −20.0 | −7.6 | 2.1 | 1292 Hz | **120.2**（写 120） | C major | −6.5 / −2.8 / −6.6 / −14.7 / −26.8 / −31.4 |
| emotional | −20.0 | −8.3 | 2.2 | 1051 Hz | 132.5（实际 66，检测器取八分音符） | C major | −34.3 / −3.9 / −2.6 / −14.0 / −32.4 / −41.1 |

调性检测对 A 小调返回关系大调 C major（正常的检测器行为，不是写错调）。

### 4.5 中频留白（200Hz–4kHz 让人声）

- **pad 总线两次 190Hz 高通**（≈24dB/oct），低频全交给贝斯/底鼓；
- **keys 在 2.0kHz 削 −2.5dB、arp 在 2.0kHz 削 −2.0dB**（Q≈0.85 的宽坑，不挖出"电话音"）；
- **鼓组在 2.5kHz 削 −2dB**，8kHz 以上收掉（踩镲不刺）；
- **主总线 1.8kHz 再削 −1.0dB**，3.6kHz 抬 +1.2dB 给"音乐存在感"（避开 1–3k 峰值区）；
- **mix 阶段 BGM 再走 `equalizer=f=2000:t=q:w=1:g=-2`**，并且整条 BGM 在 −22dB 位置 + 侧链闪避。

数据上：`200-4k` 段仍是占比最大的频段（−1.5 ~ −5.2 dB share）——这是"床底乐必须有中频身体"的必然结果，
但它是被上面 5 道 EQ 削过的，且整体在语音下方 13 LU（见 5.3），不会糊人声。真正的"留白"体现在 1–3k 没有峰值、
以及 BGM-only 段的 presence（−23 ~ −32）远低于人声段的 −17.8。

### 4.6 图（波形 + 对数频谱）

![tech BGM](projects/_selftest/audio/figs/bgm_tech.png)

另见 [bgm_calm.png](projects/_selftest/audio/figs/bgm_calm.png)、[bgm_upbeat.png](projects/_selftest/audio/figs/bgm_upbeat.png)、[bgm_emotional.png](projects/_selftest/audio/figs/bgm_emotional.png)、[mix.png](projects/_selftest/audio/figs/mix.png)：
波形是稳定律动（不是忽大忽小的实验音），频谱底部是贝斯/底鼓，竖条纹是 16 分/8 分律动，
emotional 是持续的钢琴+弦乐纹理（慢歌包络平是正常的）。

---

## 5. 任务三：混音（`koubo/audio.py`）

### 5.1 签名（与 CONTRACTS 一致，pipeline 可直接调）

```python
def mix(*, narration: str, out_path: str, duration: float, bgm: str | None = None,
        bgm_gain_db: float = -22.0, cues: list[Cue] | None = None,
        sfx_dir: str | None = None, style_key: str = "knowledge",
        lead_in: float = 0.0, lead_out: float = 0.6) -> str
```

`pipeline.py` 里的调用（`narration / out_path / duration / bgm / bgm_gain_db / cues / sfx_dir / style_key`）
正好命中，无需 lead 改任何东西。

### 5.2 信号链

```
narration ─ highpass 90 ─ acompressor(-18dB/2.6) ─ 320Hz -1.2dB ─ 7kHz -2.5dB(齿音)
            ─ apad/atrim=duration ─ adelay(lead_in) ─ asplit ─┬─→ 总线
                                                                └─→ ×key_gain ─→ sidechain key
bgm      ─ 2kHz -2dB ─ fade in 0.8s ─ fade out 1.5s ─ volume(-22dB) ─ sidechaincompress
            (threshold .05 / ratio 8 / attack 20ms / release 300ms / RMS)
sfx[i]   ─ atrim ─ volume(cue 增益，落在人声区间再 -3dB) ─ adelay(cue.at, 毫秒级)
──────────────── amix(normalize=0) ─ loudnorm 两遍(I=-14,TP=-1.5,LRA=11,linear)
                 ─ alimiter(-1dBFS, latency=true) ─ 48k/2ch/24bit wav
```

参数全部集中在文件顶部常量区（`VOICE_*` / `BGM_*` / `LOUDNORM_*` / `LIMITER` / `SFX_IN_SPEECH_DB`），每步 `print` 耗时，失败抛
`MixError`（带命令与 stderr 尾部）。

### 5.3 自检证据（`--selftest` 某一次运行的原样输出；25s：3 句 edge-tts 口播 + tech BGM + 6 个音效。TTS 重合成会有 ±0.1 LU 抖动）

```
[audio] 人声 10.00s @ 1.20s，语音区间 5 段，侧链 key 增益 +8.0dB，音效 6 个（其中 3 个落在人声段 -3dB）
[audio]   whoosh    @  1.300s  -15.0 dB  人声段     （基准 -12，人声段 -3）
[audio]   pop       @  3.000s  -13.0 dB  人声段     （基准 -10，人声段 -3）
[audio]   ding      @  9.600s  -12.0 dB  人声段     （基准  -9，人声段 -3）
[audio]   swipe     @ 13.000s  -11.0 dB  空档
[audio]   riser     @ 18.000s  -12.0 dB  空档
[audio]   impact    @ 21.500s   -8.0 dB  空档
[audio] 输出 mix.wav  总耗时 1.76s  LUFS -14.70  TP -1.50 dBFS  LRA 12.70 LU
```

**（1）整体响度**

```
integrated -14.70 LUFS   true peak -1.50 dBFS   LRA 12.70 LU
```

（这次跑出 −14.70；上一次 −14.60。差异来自 edge-tts 重新合成，不是混音不稳定。）

预混实测 `input_i=-22.55 / input_tp=-5.38 / input_lra=19.70`：要抬到 −14 需要 +8.55dB，但那样 TP 会到 +3.17dB，
被 `TP=-1.5` 挡住，loudnorm 落到受 TP 约束的模式，最终 **−14.70 LUFS**（earshot 用 pyloudnorm 读 −14.6，两套 BS.1770 实现差 0.1 LU 属正常）。这是"TP 优先"的正确行为（不是没执行 loudnorm）：
自检片本身只有 40% 时间是说话的，峰值事件（impact/riser）把 TP 顶满，实测 −14.70；真实成片人声更连续时会落在 −14.0 附近。

**真实成片实测（lead 已出的 3 个项目，只读测量，没有改它们的文件）**

| 项目（`out/mix.wav`） | ebur128 I | LRA | 真峰 |
|---|---|---|---|
| `projects/261126-剪映字幕太慢-我把口播全流程写成代码-df13` | **−14.3 LUFS** | 2.5 LU | −1.5 dBFS |
| `projects/261126-我把口播视频的活儿全交给了代码-47c3` | **−14.3 LUFS** | 2.8 LU | −1.5 dBFS |
| `projects/261126-这个枕头我劝你先别买-0806` | **−14.3 LUFS** | 1.9 LU | −1.5 dBFS |

第三条用 earshot 独立验了一遍（和 lead 给的数字一致）：

```
mix.wav: 31.115 s, peak -1.5 dBFS (TP -1.5 dBTP); -14.3 LUFS, LRA 2.5 LU; 底噪 -39.4 dBFS,
         重心 1539 Hz, 带宽 16.2 kHz; bands sub -14.5 / low -5.1 / lowmid -2.7 / mid -10.0 /
         presence -21.3 / air -20.9 dB
```

人声铺满全片时（LRA 1.9–2.8）确实是 **−14.3 LUFS / TP −1.5**，自检片那个 −14.7 只是"40% 时间说话 + 峰值事件"的特例。
两条都符合 `loudnorm=I=-14:TP=-1.5` 的意图。

**关于那行 `LUFS -70.0` 的日志（已修，附复现证明；只改了日志解析与兜底复核，信号链/混音结构未动）**

- **根因**：`ebur128` 的逐帧日志形如 `t: 0.1 M: -70.0 S: -70.0 I: -70.0 LUFS`，**开头几帧永远是 −70**。
  旧实现用 `re.search` 取整个 stderr 的**第一个** `I:`，于是把一条正常成片读成 −70.0（真实数值在末尾的 `Summary:` 段里）。
- **修法**：`_parse_ebur128()` 现在只认 `Summary:` 之后的字段；**没有 `Summary:` 就返回 `None`（打印 `n/a`），绝不回退到逐帧值**。
  另外 `mix()` 末尾加了一道兜底：若 ebur128 结果是 `None` 或 ≤ −69 LUFS，就用 `loudnorm` 的 JSON（只吐一个块）复核后再打印，避免再误导。
- **复现证明**（用 df13 项目的真实 plan/narration 原样调 mix，写 `/tmp`，不动成片）：

  ```
  [audio] 输出 /tmp/repro_mix.wav  总耗时 2.24s  LUFS -14.30  TP -1.50 dBFS  LRA 2.50 LU
  ```

  与 earshot 测同一份 31.1s 成片的 −14.3 LUFS / −1.5 dBTP / 2.5 LU 完全对上。
  解析器单测：喂"只有逐帧 −70 日志"→ 返回 `None`；喂"逐帧 −70 + Summary −14.3"→ 返回 `-14.3`。

**附注（真实项目的 −3dB 行为）**：成片口播几乎铺满时间轴（25 段语音覆盖 31s），
所以示例项目里 **10/10 个 cue 都落在人声区间、全部再 −3dB**（`gain_db` −10 → −13、−14 → −17 …）。
这是契约要求的正确行为；如果觉得音效偏轻，调 `style.sfx_gain_db`（或单个 cue 的 `gain_db`）比改规则更直接。

**（2）侧链闪避（同一 BGM 支路，开/关 sidechain，只统计"说话的那几段样本"）**

```
全部说话段合计: 有闪避 -55.42 dBFS / 无闪避 -45.56 dBFS → 压低 9.86 dB
  段 1.46- 3.02s:  +9.0 dB
  段 4.66- 5.46s: +12.8 dB
  段 5.64- 6.60s:  +8.4 dB
  段 8.10- 8.66s:  +9.5 dB
  段 8.90-10.32s: +10.9 dB
纯 BGM 段 15~17s（无闪避信号处）: 有闪避 -42.87 / 无闪避 -42.87 dBFS（完全一致）
```

关键实现：**侧链 key 先规一到固定电平**（`compute_key_gain_db` 把说话段 RMS 拉到 −14 dBFS，这次 +8.0dB）。
不这么做的话，TTS 音量小的句子 key 低于 threshold，闪避几乎不动作（实测只有 2–4dB）。规一后 8–13dB 稳定。

**（3）成片里人声 vs BGM 的比例**

```
人声段 1.4~3.6s: -12.60 LUFS  TP -1.50 dBFS
纯 BGM 段 15~17s: -25.60 LUFS  TP -13.80 dBFS   → 相差 13.0 LU
```

口播在上、床底乐在下 13 LU，属于正常口播片的配比（常用 10–15 LU）。

**（4）音效落点精度**（静音人声 + 无 BGM，6 个锐起音，2ms 包络的 30% 阈值穿越检测）

```
click   @ 2.00s  +0.00 ms      shutter @11.00s  +0.00 ms
pop     @ 5.00s  +0.00 ms      notify  @15.00s  +2.00 ms
ding    @ 8.00s  +2.00 ms      impact  @19.00s  +0.00 ms
最大偏差 2.00 ms（要求 <= 10 ms）
```

2ms 是检测精度下限（1ms 包络 + 2ms hop），实际放置误差来自 `adelay` 的毫秒取整（≤1ms）。
**另一个坑**：`alimiter` 默认 `latency=false` 会带 5ms lookahead 延迟，一开始实测所有音效整体晚 5ms；
加 `latency=true` 后归零（脉冲测试：有/无补偿 = +5.00ms / 0.00ms）。

**（5）第三方表（earshot `measure` on mix.wav）**

```
25.000 s, peak -1.5 dBFS (TP -1.5 dBTP); -14.6 LUFS, LRA 12.7 LU; 底噪 -40.0 dBFS,
频谱重心 1333 Hz, 带宽 20.5 kHz
bands: sub -8.1 / low -4.9 / lowmid -4.2 / mid -9.5 / presence -17.9 / air -23.5 dB
```

对比纯 BGM（presence −23 ~ −32），混音后 presence 到 −17.9，说明人声把该频段撑起来了 —— BGM 没有占住人声的位置。
（同一份文件 ffmpeg ebur128 读 −14.70、earshot/pyloudnorm 读 −14.6，0.1 LU 是两套实现的门限/窗口差异。）

**（6）边界情况（快速冒烟测试，都跑过）**

| 场景 | 结果 |
|---|---|
| 只有人声、无 BGM、无 cue | 正常出 24bit wav；预混几乎静音时 loudnorm 会量出 `-inf`，**自动跳过 loudnorm 直出**（否则 ffmpeg 报 `measured_I out of range`） |
| 有人声 + BGM、无 cue | 正常 |
| `Cue.gain_db` 用 dataclass 默认值 −6.0（= 未指定） | 取 `style.sfx_gain_db`：sales 风格 → **−9.0 dB** ✓ |
| 显式 `gain_db=-2.0` | −2.0 ✓ |
| 显式 −2.0 且落在人声区间 | −5.0（再 −3dB）✓ |
| 人声结束 + lead_out 超出 duration | 告警并裁切，不报错 |

---

## 6. 设计取舍

1. **零采样、全合成**：仓库要求 CC0、不联网下素材；所以音效用噪声整形 + 物理模型（Karplus） + 合成 IR 卷积混响，
   BGM 用带限加法/FM。代价是"真人录音感"弱，收益是授权干净、可无限重生成。
2. **BGM 的"泵感"在生成阶段做**（tech 用 kick 触发的指数包络压 pad/arp/bass），
   混音阶段的 sidechain 只负责人声闪避 —— 两层压缩职责分开，参数不会互相打架。
3. **循环无缝靠"循环卷积"而不是交叉淡化**：交叉淡化会让首尾各损失几十毫秒、还会在小节线上留一个"变薄"的痕迹；
   循环卷积 + 事件 wrap 是数学上真无缝。
4. **侧链 key 规一**：口播 TTS 的电平在不同音色/句子之间差 10dB 以上，固定 threshold 会导致闪避忽深忽浅。
   规一到 −14 dBFS 后 depth 稳定（实测 8.4–12.8 dB），代价是极安静的旁白也会被同样深度闪避（可以接受）。
5. **loudnorm 两遍 + limiter 延迟补偿**：单遍 loudnorm 是动态的，会在长句里抽吸；两遍 linear 只在 TP 允许时静态增益，
   剩下 overshoot 交给 alimiter。`latency=true` 是必须的（见 5.3(4)）。
6. **人声内音效 −3dB 用波形检测而不是外部时间轴**：`mix()` 只拿到 narration 文件，没有 lines 时间；
   用 20ms RMS + 自适应阈值（floor+8dB，下限 −55dBFS）+ 填 ≤150ms 小缝，得到语音区间，
   再判断 cue 是否与之重叠（±30ms 容差）。实测 5 段语音识别稳定，3/6 个 cue 正确降 3dB。
7. **BGM 前奏"降力度"而不是"抽乐器"**：短视频 30–60s，如果前 8–16s 没有床底乐，开头会很空；
   所以前奏保留全部律动、只压 20–40% 力度并抽掉军鼓/拍手，既有"进正片"的感觉又不空。
8. **24bit + TPDF dither**：混音和素材都留 24bit，避免 16bit 量化在低电平尾音上出现颗粒。
9. **Cue 默认增益语义**：`models.Cue.gain_db` 默认 −6.0，无法区分"没填"和"要 −6"；沿用 sentinel 判断
   （`abs(gain_db+6.0)<1e-9` → 用风格默认），并写进注释。若 lead 以后给 Cue 加 `gain_db: float | None = None`，
   我会改成判 None（更干净）。

---

## 7. 风险 / 需要你用耳朵复核的点

1. **BGM 整体偏暗（最需要听感复核）**：频谱重心 1051–1353 Hz，earshot 的 presence/air 在 −23 ~ −41 dB。
   这是刻意的"把人声位置让出来"（1–3k 削 2–2.5dB、pad 高通 190Hz），但 calm / emotional 两首可能听起来偏闷。
   若你听完觉得闷，最小改动：`koubo/bgmgen.py` 的 `LEVEL_TRIM` 上方 air 层 vel（现 0.11–0.16）调到 0.2–0.25，
   或主总线 `("hshelf", 9500.0, 0.6, 1.0)` 改 +2.5dB。
2. **tech 可能偏忙**：120BPM 16 分踩镲 + 四踩 + 泵感，在"安静知识讲解"里可能抢注意力；
   如果嫌吵，把 `style` 换 `calm`（news/minimal 已经是 calm），或降 `LEVEL_TRIM["hat"]`（现 1.35）到 1.0。
3. **upbeat 的底鼓/军鼓在手机外放上偏"实"**：`kick` vel 0.60×0.85 trim，加闪避后一般够用；
   若发布后觉得吵，`LEVEL_TRIM["kick"]` 0.85 → 0.65。
4. **emotional 的低频只在 60–250Hz**（sub 段 −34dB share）：小喇叭上会显得薄。这是为了避免低频轰鸣糊人声；
   需要"影院感"的话得加 40–60Hz 的正弦层，但手机外放反而更差。
5. **混音响度**：自检片 −14.70 LUFS（40% 时间说话 + 峰值事件顶满 TP，被 TP 约束），3 个真实成片都是 **−14.3 LUFS / TP −1.5**
   —— 都在 `loudnorm=I=-14:TP=-1.5` 的意图内。如果要求绝对 −14.0，需要放宽 TP 到 −1.0 或让 limiter 更狠（牺牲瞬态）。
6. **没人耳/语义复核**：earshot 的 `describe/realness` 需要下载 1.1GB 模型（本机未缓存），我没有擅自下载；
   所以"音效听起来像不像真的、BGM 有没有音乐性"只有测量值支撑，最终要你听。
7. **音效峰值偏保守**（impact −3.5、ding/notify −5.5）：给混音留 headroom 是对的，但单独听会比商业音效轻一点，
   播放器里别开最大音量对比。
8. **依赖 ffmpeg 版本行为**：`alimiter` 会 4× 过采样（输出 192k），靠命令末尾的 `-ar 48000` 拉回；
   如果以后有人改命令顺序（把 `-ar` 放前面），要重新验一次采样率和落点。

---

## 8. 接口与"没动别的文件"声明

- 只写了：`koubo/sfxgen.py`、`koubo/bgmgen.py`、`koubo/audio.py`、`assets/sfx/*.wav`、`assets/bgm/*.wav`、本文件。
- `koubo/models.py` 的 `Cue` 字段语义完全按原样使用（`kind/name/at/gain_db/duration`）。
- `koubo/config.py` 只读：`STYLES[key].sfx_gain_db / bgm_gain_db / bgm_mood / sfx`、`SFX_DIR / BGM_DIR / WORKSPACE`。
- `koubo/pipeline.py` 的 `stage_audio()` 调用与 `mix()` 签名对齐，不需要 lead 改动。
- 没有 git commit。
