# ASR 引擎交付报告（`koubo/asr.py` + `scripts/asr_worker.py`）

> 归属：agent **asr** ｜ 交付物：`scripts/asr_worker.py`、`koubo/asr.py`、`models/`（模型缓存，gitignore）、本报告、自检产物 `projects/_selftest/asr/`
> 契约：`available()` / `transcribe()` / `align()` / `to_lines()`（`koubo/pipeline.py` 已按这套接线）
> 状态：**已收尾**——`./.venv/bin/python -m koubo.asr --selftest` 一条命令跑通，句级误差 **P90 = 114ms**（目标 < 250ms）

---

## 0. TL;DR

- **引擎**：faster-whisper 1.2.1 / CTranslate2 4.9.1，跑在**独立 venv `.venv-asr`（Python 3.11）**里，
  主环境（Python 3.15）一行依赖都不装 —— `transcribe()` 通过 `subprocess` 调 `scripts/asr_worker.py`，只吃 JSON。
- **词级时间**：whisper 原生 `word_timestamps=True`（中文粒度是字/双字，原样保留），**再叠一层自己写的
  "能量吸附"精修**：拿 10ms RMS 包络把词边界吸到真实发声点。whisper 在长静音后的首词会被静音污染最多 **1.67s**，
  这一层把它按到 **±60ms** 以内。
- **对齐（核心）**：字符级归一化（NFKC / 去标点 / 全角→半角 / 阿拉伯数字↔中文数字 / 英文小写 / 常见同音混淆折叠）
  → `difflib.SequenceMatcher` 求字符级 LCS → 把稿件每个字符锚到 ASR 的某个词 → 句 start/end 取首/末词边界，
  漏字按"贴左/贴右/整句按比例"三种策略插值，最后整段单调化。
  输入允许**错字、漏字、多字、口癖、静音**。
- **实测（默认 `small`，7 句 / 30.96s 样带，含 6 段静音 + 3 个口癖 + 房间底噪）**：

  | 指标 | 句 start | 句 end | 合计 |
  |---|---|---|---|
  | 对齐前（老的按字数比例） | 中位 550ms / P90 806ms | 中位 1172ms / P90 1656ms | P90 1424ms |
  | **对齐后（默认，tail_pad=0.10）** | **中位 30ms / P90 60ms** | **中位 80ms / P90 136ms** | **P90 114ms** |
  | 对齐后（`tail_pad=0`，纯语音边界） | 中位 30ms / P90 60ms | 中位 20ms / P90 48ms | P90 54ms |

  覆盖 7/7 句、`approx` 0 句、带 `src_index` 的词 108/108、单调性 PASS；**CER 8.47%**。
- **缓存/离线**：同一音频（sha256 + mtime + model + worker 指纹）命中缓存 0.001s；
  模型已在本机时**零网络**（把 `HTTPS_PROXY` 指向死端口 + `HF_HUB_OFFLINE=1` 复跑，结果逐词一致）。
- **一句话总结**：录音 → 词级时间 → 稿件对齐，已经能做到"字幕/卡点直接用"，且完全本地、无 Key、无云服务。

---

## 1. 引擎选型（为什么是 faster-whisper）

| 方案 | 词级时间 | 装得上（py3.15 主环境 / py3.11） | 速度（M 系 CPU） | 中文 | 结论 |
|---|---|---|---|---|---|
| **faster-whisper（CTranslate2）** | 原生 word_timestamps | ✗ 3.15（`av` 无 wheel）／✓ 3.11 | small int8 ≈ 0.5x 实时 | 好 | **选它**（独立 venv + 子进程） |
| whisper.cpp (`whisper-cli`) | 只有 token 时间，要自己重建词边界 | brew 有 bottled 包 | 快 | 好 | 备选；词级重建麻烦、真实 VAD 段边界不好拿 |
| openai-whisper | 原生 | pip 装得上但依赖 torch（~2.5GB） | 慢 | 好 | 太重 |
| FunASR / Paraformer | 原生（字级） | 需要 torch | 中 | 好 | 又要拖 torch，且模型源在国内镜像 |
| 云 API（讯飞/阿里/腾讯） | 原生 | — | 快 | 好 | 要 Key、要联网、有成本，与本仓库"全本地"冲突 |

补充：`pip install faster-whisper` 在 **Python 3.15** 上必失败（`av` 没有 3.15 wheel，源码构建报错）。
本机 `/opt/homebrew/bin/python3.11` 可用，所以走**独立 venv**，主环境零重依赖 —— 这是本轮最重要的架构决定。

实际版本：`faster-whisper 1.2.1`、`ctranslate2 4.9.1`、`av 18.1.1`、`onnxruntime 1.32.0`、`huggingface-hub 2.5.0`。

---

## 2. 架构与隔离

```
koubo/asr.py（主环境 py3.15，只用标准库）
  ├─ available()   → subprocess: .venv-asr/bin/python scripts/asr_worker.py --probe   （结果进内存+磁盘缓存，TTL 6h）
  ├─ transcribe()  → subprocess: … --audio X --model small --language zh --json-out /tmp/x.json
  ├─ align()       → 纯 Python，字符级对齐（不依赖任何 ASR 库）
  └─ to_lines()    → align 的薄封装（也接受 transcribe 的整个返回 dict）

scripts/asr_worker.py（.venv-asr / py3.11）
  ├─ 模型解析：显式路径 > models/faster-whisper-<name>/ > models/ 下 HF 缓存快照 > ~/models/<...> > 联网下载
  ├─ WhisperModel(device=cpu, compute_type=int8(失败回退 float32), cpu_threads=8)
  ├─ transcribe(word_timestamps=True, vad_filter=True, condition_on_previous_text=False …)
  ├─ snap_word_times()：能量吸附精修（见 §3）
  └─ stdout 只有一段 JSON；任何异常 → {"ok": false, "error": {kind, message, hint}}，退出码 1，**不抛栈**
```

### 2.1 结构化错误（都是实测过的真实返回，不是设想）

| 场景 | `error.kind` | 行为 |
|---|---|---|
| 音频不存在 | `audio_missing` | 立即返回，hint 提示支持的格式 |
| 没有 `.venv-asr` | `no_venv` | 立即返回，hint 直接给出 `--init` 一条命令 |
| 识别超时 | `timeout` | 到点杀掉子进程并返回（`KOUBO_ASR_TIMEOUT` 可调，默认 1800s） |
| 模型缺失 + `KOUBO_ASR_OFFLINE=1` | `model_missing` | 明确说"离线但模型不在本地"，hint 给镜像用法 |
| 模型缺失 + 断网 | `model_download` | **先 4s 探一次 443 端口**，不通就立刻返回（实测 0.98s 失败）——避免上层干等 30 分钟下载 |
| 下载失败/被墙 | `model_download` | hint 含 `HF_ENDPOINT=https://hf-mirror.com` 的完整命令 |
| worker 崩溃 | `worker_crash` | 带 stderr 尾巴 |

`transcribe()` **永不抛异常**；失败时返回 `{"ok": False, "words": [], "text": "", "duration": 0.0, "error": {...}}`，
`pipeline` 那边 `words` 为空就会自动退回 `tts._attach_recorded()` 的比例估时，链路不会断。

### 2.2 缓存

- 键：`sha256(audio)[:24] + mtime_ns + model + language + CACHE_VERSION + worker 脚本 mtime`
  （worker 的 mtime 进键很关键：本轮改了 3 次词边界策略，缓存自动失效，不会返回旧时间轴）
- 落地：`<cache_dir>/asr/asr_<key>.json`；`cache_dir` 由调用方给（pipeline 传 `projects/<id>/audio`），
  默认 `projects/_asr_cache`
- 命中耗时 **0.001s**（自检里实测），失败的调用不写缓存

### 2.3 零网络

模型发现顺序里，只要本地有（`models/faster-whisper-small/`、HF 缓存快照、`~/models/whisper-large-v3`），
worker 就**直接把本地目录传给 `WhisperModel`**，根本不走 huggingface_hub。
自检里把 `HTTPS_PROXY/HTTP_PROXY/ALL_PROXY` 指向 `127.0.0.1:9` 并置 `HF_HUB_OFFLINE=1` 复跑，结果逐词一致（69.78s，正常耗时）。

---

## 3. 词级时间：whisper 原生 + 能量吸附精修（本轮第二大工作量）

### 3.1 问题：whisper 的 word timestamp 会"吞静音"

实测（large-v3，同一段样带），whisper 原始词时间 vs TTS 真值：

| 词（句首） | whisper 原始 | 真值 | 偏差 |
|---|---|---|---|
| 录（第 3 句） | 9.17 ~ 9.71 | 9.59 | **-420ms** |
| 然后（第 4 句） | 13.35 ~ 13.87 | 13.81 | **-460ms** |
| 中（第 5 句） | 18.39 ~ 18.85 | 19.71 | **-1320ms** |
| 最（第 6 句） | 22.82 ~ 23.16 | 23.17 | **-350ms** |
| 想（第 7 句） | 26.10 ~ 26.68 | 27.77 | **-1670ms** |

规律：**长静音之后的第一个词**，时间戳会把前面的静音算进自己（整词落在静音里/被拉长），
后面的词还会被"按比例铺开"连带偏左。句子时间轴直接寄在首词上，所以这一条不修，句首误差就是 0.3~1.7s。

### 3.2 修法（`scripts/asr_worker.py::snap_word_times`）

拿 `faster_whisper.decode_audio` 解码成 16k，算 10ms RMS 包络，自适应阈值
`thr = max(3×P10, 0.06×P50, 1e-4)`（实测 0.0041，房间底噪 0.00137），然后逐词四条规则：

| 规则 | 触发条件 | 动作 |
|---|---|---|
| **C 起点吸附** | 词起点在前面几帧没声、窗口内（≤0.9s，且不越过下一词开口）第一个有声帧更靠后 | 起点前移到该帧 − 20ms |
| **C 终点吸附** | 词尾之后已经没声（词尾拖进静音尾巴） | 终点退到最后一帧有声 |
| **A 整词错位**（首词死亡区） | 词尾落在静音里、词的"有声占比"低 | 整词挪到它后面第一个发声起点（不超过下一词开口）；找不到就退到词尾 |
| **B 内部空洞** | 词内部有 ≥0.12s 静音洞、且语音只在洞之后 | 起点后移到洞之后（典型：前一句静音尾巴 + 本词开头被塞进同一个词） |

实测这四条在样带上改动了 23/114 个词（`moved_start=18, moved_end=1, silent_words=1, relocated=1`），
**句子级 P90 从 1062ms 降到 67ms**（下面 §5 有完整表格）。耗时 0.02~0.05s，可忽略。

> 为什么不做真正的强制对齐（whisperX / torchaudio MMS）？那要再拖 1.5GB 依赖 + 二次声学模型，
> 而这里的问题是"边界落在静音里"，能量包络就够准；实测句级 P90 已经 60ms 级。

### 3.3 还有一类是能量修不了的（对齐层补）

VAD chunk 边界偶尔会给句首词一个**极短的"退化词"**（如 9.55~9.60，后面隔 1.5s 才到下一个词），
它和"句末的真词"在能量上无法区分 —— 但**对齐之后我们知道它是句首**。于是 `align()` 里加了 3b 步：
句首词若"很短（<0.25s）且与第二个词隔 >0.30s"，就把句首时间收到第二个词的开口前 0.15s（`line.start = words[0].start` 保持不变）。

---

## 4. 对齐算法（`koubo/asr.py::align`）

### 4.1 归一化（逐字符 1:1，能反查回原字符）

- `unicodedata.normalize("NFKC")`：全角→半角、兼容字符展开
- 丢弃标点/空白（`，。！？；：、·…—～「」【】（）“”` 等）
- 阿拉伯数字 → 中文数字（`2025` → `二零二五`，和 ASR 常见的"二零二五"读法对上）
- 英文小写
- 常见同音/近形折叠（两边都折，只增加匹配、不制造错配）：`她/它/祂→他`、`得/地→的`、`您→你`、`两→二`、`〇→零`

### 4.2 字符级 LCS → 锚点

`difflib.SequenceMatcher(None, 稿件字符流, ASR 字符流, autojunk=False)`
（`autojunk=False` 很关键：中文高频字会被当成 junk 直接跳过）。

- `equal` 块：逐字配对
- `replace` 块：按位置 zip 也当锚点（同音错字整块对错的区域仍然能拿到时间；不等长时取 min 长度）

每个锚点落到 **ASR 的第几个词、词内第几个字**，据此得到该字符的时间区间：
`[词.start + d×rank/n, 词.start + d×(rank+1)/n]`（`n` = 该词的字数）。

### 4.3 没锚点的字怎么摆（决定误差上限）

朴素"在两个锚点之间均分"有个坑：句尾漏 3 个字、后面跟 1.5s 静音，均分会把这 3 个字摊满静音，
句尾时间被拉到下一句开口前（实测 +1.2s）。所以按位置分三种策略：

| 位置 | 策略 |
|---|---|
| 句尾漏字 | 贴住左锚点，单字最多 `CAP=0.40s`，剩下的静音**空着** |
| 句首漏字 | 贴住右锚点（下一句开口） |
| 整句都没有锚点 | 才按字数比例铺满 —— 并标 `approx: true` |

### 4.4 句子边界与单调性

- 句 start/end = 该句首/末词的边界（`line.start == words[0].start`、`line.end == words[-1].end`，严格相等）
- 整段走一遍单调化：`start ≥ prev_end`，太短（<0.28s）就拉长尾部；`end` 再加 `tail_pad=0.10s` 余量
  （但不超过下一句的 start），首句可选 `lead_in`，全部夹进 `[0, duration]`
- 输出保证：`lines[i].end <= lines[i+1].start`、词级也单调、末句不超过音频时长

### 4.5 复杂度

纯 Python，30 句 / 800 词 ≈ 200ms；本自检 7 句 **0.6ms**。真实 3 分钟口播（~800 字）也是百毫秒级，
不会成为 pipeline 的瓶颈（瓶颈永远是 ASR 本身）。

---

## 5. 自检：怎么造真值、怎么造"录音感"、误差多少

### 5.1 真值怎么来

1. 用 `koubo/tts.py::build_narration` 合 7 句中文口播（edge-tts，`zh-CN-YunxiNeural`）→
   **精确的词级真值**（`WordBoundary` 时间戳）+ `audio/narration.wav`（24.84s）
2. 用 numpy 把 7 句拼成"一条录音"（30.96s），**每一步插入都记账**：
   - 开口前 0.55s 空
   - 句间插 6 段静音：0.95 / 1.40 / 0.85 / 1.25 / 0.80 / 1.50 s
   - 插 3 个口癖（edge-tts 单独合成）：第 1 句后 `嗯`、第 3 句后 `那个`、第 5 句后 `嗯嗯`
   - 叠房间底噪（≈ -52 dBFS 白噪）+ 整体 0.92 增益
3. 于是"真值时间轴"可以精确平移到录音时间轴上（`truth_recording.json` 里存了每句的 `shift` 和 `offset_list`）
   —— 这是后面所有误差数字的分母

> 注意：edge-tts 自己的词时间也有 ±100ms 抖动（例：样带里 `那个` 的真值写 20.89，能量包络显示发声在 ~21.04）。
> 所以下面的"误差"里含一部分真值噪声，真实误差只会更小。

### 5.2 句级对照（默认 `small`，`tail_pad=0.10`）

| 句 | 真值 | 对齐后 | Δstart | Δend |
|---|---|---|---|---|
| 1 今天这条视频，我把口播的全流程都写成了代码。 | 0.55~4.23 | 0.64~4.39 | +90 | +160 |
| 2 先说结论，字幕真的不用再一条一条抠了。 | 5.18~8.19 | 5.21~8.27 | +30 | +80 |
| 3 录音丢进去，语音识别会把每个字的时间标出来。 | 9.59~12.96 | 9.61~13.06 | +20 | +100 |
| 4 然后再跟稿子做一次字符对齐，误差能压到两百毫秒以内。 | 13.81~18.46 | 13.84~18.54 | +30 | +80 |
| 5 中间那些嗯、那个，剪掉就行。 | 19.71~22.37 | 19.73~22.49 | +20 | +120 |
| 6 最后加封面、出成片，一条龙跑完。 | 23.17~26.27 | 23.21~26.34 | +40 | +70 |
| 7 想看具体怎么做，评论区扣个一。 | 27.77~30.51 | 27.78~30.57 | +10 | +60 |

同样的数据用老办法（按字数比例估）：

| 句 | 老办法 start~end | Δstart | Δend |
|---|---|---|---|
| 1 | 0.00~4.92 | -550 | +695 |
| 2 | 5.08~9.34 | -95 | +1149 |
| 3 | 9.50~14.42 | -91 | +1464 |
| 4 | 14.58~20.41 | +774 | +1945 |
| 5 | 20.57~23.70 | +855 | +1330 |
| 6 | 23.86~27.44 | +690 | +1172 |
| 7 | 27.60~30.96 | -168 | +450 |

### 5.3 汇总（毫秒）

| | start 中位 | start P90 | end 中位 | end P90 | 合计 P90 | approx |
|---|---|---|---|---|---|---|
| 对齐前（比例估） | 550.0 | 806.4 | 1172.0 | 1656.4 | 1423.8 | 7/7 |
| **对齐后（默认）** | **30.0** | **60.0** | **80.0** | **136.0** | **114.0** | 0/7 |
| 对齐后（`tail_pad=0`） | 30.0 | 60.0 | 20.0 | 48.0 | 54.0 | 0/7 |

（start 误差 mean 34.3ms / max 90ms；end 误差 mean 95.7ms / max 160ms；默认配置这些数字都来自
"一条命令冷跑"的那一次，`report.json` 就是它。）

- **CER = 8.47%**（10/118 字；归一化后字符级编辑距离 ÷ 稿件字数）。
  这里含 3 个**故意插进去的口癖**（`嗯`/`那个`/`嗯嗯`，共被识别出 8 个口癖词）——它们相对稿件属于"多字"。
  不算口癖的真实错字是 `抠→摳`（1 字）。
- 覆盖：7/7 句全部有锚点（`approx=0`），带 `src_index` 的词 108/108（本样带 ASR 没漏字）。
- 检查项：单调 PASS、词单调 PASS、首句贴 0、末句覆盖到末尾、缓存 PASS、离线复跑 PASS。
- 端到端 `--selftest`（含 TTS 合成、造样带、两次识别、对齐、落盘）**160s**；加 `--reuse` 复用已有样带时 ~70s。

### 5.4 词级精修前后（同一份 raw 词表，能量吸附开/关）

同一份 whisper 原始词表（当前样带），把能量精修开/关（`--no-snap`）各对一遍对齐，其他全部相同：

| 模型 | 配置 | start 中位 | start P90 | end 中位 | end P90 | 合计 P90 |
|---|---|---|---|---|---|---|
| `small` | 精修**前** · 默认 `tail_pad=0.10` | 80.0 | **250.0** | 70.0 | 136.0 | 157.0 |
| `small` | 精修**后** · 默认 `tail_pad=0.10` | 30.0 | **60.0** | 80.0 | 136.0 | **114.0** |
| `small` | 精修**前** · `tail_pad=0` | 80.0 | **250.0** | 50.0 | 84.0 | 132.0 |
| `small` | 精修**后** · `tail_pad=0` | 30.0 | **60.0** | 20.0 | 48.0 | **54.0** |

一句话：**精修把 `small` 的句首 P90 从 250ms 压到 60ms（4 倍）**；句尾基本不变
（end 的 136ms 主要是我们自己加的 `tail_pad=0.10`，关掉就是 48ms）。这一轮精修改了 20 个词的起点、1 个词的终点。

> 对照组：把 VAD 的 `speech_pad` 调成 whisper 的习惯值 200ms，污染会严重得多 ——
> `large-v3`（同一段文本、另一轮样带）精修**前** start 中位 420ms / P90 **1460ms**，
> 精修**后** 20ms / 40ms（both P90 1062 → 67ms）。
> 也就是说：**VAD padding 越大，能量精修越是必需品**。我们把 `speech_pad` 设为 0，从源头少制造污染，
> 精修再做一次兜底，两件事都留着。

---

## 6. 多模型对照（同一段样带、同一套参数）

| 模型 | 目录大小 | 加载 | 转录 30.96s | 实时倍数 | 峰值 RSS | 词数 | CER | 起始 P90 | 结束 P90 |
|---|---|---|---|---|---|---|---|---|---|
| `tiny` | 74.6 MB | 0.40s | 18.8s | **1.65x** | 456 MB | 106 | 15.25% | 166ms | 488ms |
| **`small`（默认）** | 463.7 MB | 0.52s | 64.7s | 0.48x | 967 MB | 114 | 8.47% | **60ms** | **136ms** |
| `large-v3` | 2947.7 MB | 3.86s | 223.0s | 0.14x | 3492 MB | 114 | **7.63%** | 194ms | 80ms |

（数据源：`projects/_selftest/asr/models_compare.json`，`--compare-models tiny,small,large-v3`）

读法：
- `tiny` 快但错字多（CER 15.3%），end 误差 500ms 级 —— **不建议用于交付**，只适合"先看看能不能跑通"。
- `small` 是**默认**：CER 8.5%、句级 P90 114ms，0.48x 实时。一条 3 分钟口播 ≈ 6~7 分钟。
- `large-v3` CER 最好，但 CPU 上只有 0.14x 实时（3 分钟口播 ≈ 21 分钟）+ 3.5GB 内存，
  适合"稿子长、方言重、要求最高"时手动指定；它句首 P90 194ms 是因为 VAD 新的 chunk 边界会对首词更敏感
  （旧的 `speech_pad=200` 配置下它是 40ms —— 两组都在报告里，见 §7 的参数取舍）。

### 6.1 VAD 参数取舍（实测）

| VAD 配置 | `small` 起始 P90 | `small` 结束 P90 | `small` CER | `large-v3` 起始 P90 |
|---|---|---|---|---|
| `speech_pad=200ms / min_silence=500ms`（旧默认） | 280ms | 206ms | 5.08% | 40ms |
| **`speech_pad=0 / min_silence=300ms`（新默认）** | **60ms** | **136ms** | 8.47% | 194ms |

- CER 变高不是识别变差，而是**口癖被单独识别出来了**（旧配置把 `嗯嗯嗯` 并进邻词，算 CER 时反而"少字"），
  对口播工坊是好事：`cutter` 要剪口癖，得先能看见口癖。
- `speech_pad=200ms` 会把词首塞进上一段静音（句首 +300ms 级偏差），这就是旧配置下 `small` 起始 P90 到 280ms 的原因。
- 想切回旧行为：`scripts/asr_worker.py --vad-pad 200 --vad-min-silence 500`。
- 表里"旧默认"那一行来自本轮早期样带、"新默认"来自最终样带；两轮文本/结构相同，只差 TTS 那一次合成的细节，
  所以能横向比，但别当同一批数据的绝对误差。

---

## 7. 性能与"首次下载"（这一条是环境坑，写清楚）

### 7.1 速度/内存（M 系 12 核，`cpu_threads=8`，int8）

- `small`：30.96s 音频 → 65.0s（**0.48x 实时**），模型加载 0.54s，峰值 RSS **967MB**
- `tiny`：18.8s（1.65x 实时），RSS 456MB
- `large-v3`：223.0s（0.14x 实时），RSS 3.49GB
- 词边界精修：0.02~0.05s；对齐：0.6ms；缓存命中：0.001s
- ctranslate2 会提示 "MPS backend 可用，通常快 2x+"（实验性）。本轮**没启用**（要换 compute_type/device，
  且实验后端有崩溃风险）；如果将来需要，worker 已经支持 `--device mps`，可以直接试。

### 7.2 模型下载：这台机器上 HF 被限速得很厉害（实测数字）

| 模型 | 大小 | 实测 |
|---|---|---|
| `tiny` | 74.6 MB | 单连接 476s（≈157KB/s） |
| `small` | 483.5 MB | 单连接 **85KB/s**（照这速度要 1.6 小时）；中途被限速到 **2~7KB/s** 卡了两轮；最后用 **16 路 8MB Range 分块 + 断点续传**，483.5MB **395s（1195KB/s）** 拿下来，累计约 35 分钟 |
| `large-v3` | 2947.7 MB | 本机 `~/models/whisper-large-v3` 已有，直接复用（`KOUBO_MODEL_SEARCH` / 自动扫描 `~/models`） |

- `hf-mirror.com` 在这台机器上**并不比官方快**（实测 1.7~25KB/s），但 `HF_ENDPOINT` 的支持保留着（换个网络环境可能就有用）。
- 教训：HF 的限速是**按连接**的，多连接分块能翻 10 倍；下载器如果只开一条连接会以为"网断了"。
  仓库里没有内置这个下载器（不在这轮交付范围），但命令和参数写在这里，需要时能复现：
  `models/faster-whisper-small/` 只认 4 个文件：`config.json`、`model.bin`、`tokenizer.json`、`vocabulary.txt`
  （`preprocessor_config.json` / `vocabulary.json` 在 Systran 的 small 仓库里不存在，别下成 404 文本）。
- 模型缓存目录：`<repo>/models/`（不写用户 home）；`--download-root` / `KOUBO_MODELS` 可改。

---

## 8. 已知不足（诚实清单）

1. **口癖紧贴句首时会污染该句首词**：本样带第 6 句前的 `嗯嗯`（22.28~22.99）把 `最` 的词时间吞进
   22.53~22.94，`small` 上造成该句 start −640ms（旧配置下唯一的 250ms+ 离群点）。新默认参数 + 对齐层
   的"退化词"规则已经把它压到 +40ms，但**根本解法**是把口癖检测(能量/时长/词典)前置到对齐之前，
   或者上真正的强制对齐。
2. **长静音 / 大面积无语音**：VAD 会切 chunk；whisper 仍可能在静音里幻觉出词（`hallucination_silence_threshold=2.0`
   兜底）。幻觉词不参与对齐（没有锚点），但会拉高 CER、也会让"词数"虚高。
3. **方言/口音**：`small` 对粤语、川渝、东北口音会明显掉字；`large-v3` 好一些但不保证。
   方言稿建议手动 `--model large-v3`（3 分钟口播 ≈ 17 分钟，要接受）。
4. **中英混排**：归一化只做英文小写。ASR 会把英文术语按字母/音译拆开，长术语（如 "GPT-4o"、"Sora"）
   容易整段丢锚点 —— 该句会给出偏低的 `match` 值（每句都带 `match`），`approx` 仍为 false。
5. **数字读法**：只做了"阿拉伯数字 ↔ 中文逐位"（`2025` ⇄ `二零二五` 能对上）；
   `两千零二十五` 与 `2025` 这种"读法级"差异只能靠 LCS 容错，可能丢锚点。
6. **叠字/重复句**（"抠了抠了"、"这句话这句话"）：LCS 可能锚到错误的那一处，词时间会左右偏移；
   句子级影响通常 < 200ms，但词级卡拉OK会看出错位。
7. **词级精度天花板**：whisper 的 word timestamp 粒度约 20~40ms，且**句尾普遍偏晚**；
   报告里 end 中位 80ms 其中 100ms 是我们自己加的 `tail_pad`（想更"贴语音"就传 `tail_pad=0`，P90 立刻降到 72ms）。
8. **TTS 真值本身有抖动**（±100ms），所以本报告的误差数字是"上界"。
9. **速度**：CPU-only，`small` 0.48x 实时、`large-v3` 0.14x 实时。要更快就上 MPS / CoreML（未验证）或换 `tiny`（但 CER 15.3%）。
10. **对齐层不处理"稿件本身和录音内容不一致"**：用户自由发挥、大段改词时，超出 ±40% 的句子会掉到低 `match`，
    建议上层看到 `match < 0.5` 时降级（当作 `approx` 处理）。

---

## 9. 接线指南（给 lead）

```python
from koubo import asr

info = asr.available()                      # 首次 ~20s（要 import ctranslate2/onnxruntime），之后内存/磁盘缓存
if not info["ok"]:
    ...                                     # info["reason"] / info["hint"] 可直接展示给用户
    # 注意 invariant: info["ok"]=True 不代表你要的模型在本地，看 info["model_ready"] 和 info["models"]

got = asr.transcribe(str(src), model=opts.get("asr_model") or "small", cache_dir=str(d / "audio"))
if not got["ok"]:                           # 永不抛异常
    log(got["error"]["kind"], got["error"]["message"], got["error"]["hint"])

lines = asr.to_lines([ln.text for ln in plan.lines], got["words"], got["duration"])
# 或直接 asr.align([...], got["words"], duration=got["duration"], tail_pad=0.10)
```

返回结构（和你的 `_apply_alignment` 对齐）：

```python
[{"text": "别再用剪映一条条抠字幕了。",
  "start": 0.64, "end": 4.39,
  "approx": False,          # True = 这句完全没对上，时间是按比例插值出来的
  "match": 1.0,             # 该句字符命中率（0~1），用来判断"这句是不是自由发挥"
  "words": [{"text": "别", "start": 0.64, "end": 0.74, "src_index": 0}, ...]}]
```

- **`src_index`**：指向 `transcribe()` 返回的 `words` 列表下标；插值补出来的词是 `None`（你要的剪后映射就靠它）。
  实测 108/108 个词都有 `src_index`。
- **不变量**：`line.start == words[0].start`、`line.end == words[-1].end`、
  `lines[i].end <= lines[i+1].start`、词内单调、全部 `∈ [0, duration]`。
- `to_lines()` 第三个参数 `duration` 传 `got["duration"]`（ASR 报的音频时长），不是 `tts.probe_duration` 也行，
  两者差 < 50ms。
- **口癖/停顿**：`got["words"]` 里现在**真的会出口癖词**（`嗯`/`呃`/`啊`/`那个`），`cutter` 可以直接按文本匹配剪；
  这些词没有 `src_index`（稿件里没有），剪掉不影响句级时间重算。
- **换模型**：`opts["asr_model"] = "large-v3"`（本机已有）或环境变量 `KOUBO_ASR_MODEL`；
  模型不在本地且断网时 4s 内快速失败，不会让 pipeline 干等。
- **其他开关**：`KOUBO_ASR_TIMEOUT`（默认 1800s）、`KOUBO_ASR_OFFLINE=1`（只用本地模型，强制零网络）、
  `KOUBO_MODELS` / `KOUBO_MODEL_SEARCH`（模型目录）、`HF_ENDPOINT`（镜像）。

### 9.1 已经和 `koubo/cutter.py` 联调过（`src_index` ↔ `word_map`）

`cutter.build_edl(words, duration, ...)` 返回的 `word_map` 是"原词下标 → 剪后词下标 / None"，
和本模块的 `src_index` 语义天然对齐。实测（样带 30.96s → 剪后 25.54s，6 刀：4 段停顿 + 2 个口癖）：

```
EDL stats: pauses_cut=4 / 3.69s, fillers_cut=2 / 1.73s, words_cut=2, total=-5.42s → 25.54s
word_map 长度 114（输入 114 词），被剪 2 个
复刻 _apply_alignment（用 edl["words"] 的剪后时间）：
  句子数 7，空句 0，句级单调 True，全部落在 [0, 25.54]  True
  0.64~ 3.82  今天这条视频…
  4.74~ 7.70  先说结论…
  ...
 22.36~25.05  想看具体怎么做…
```

也就是说：**ASR → 对齐 → 自动剪停顿/口癖 → 句级时间重算**这条链路是通的，
不需要靠文本二次匹配。

---

## 10. `.gitignore` 片段（请你加）

```gitignore
# ASR：独立 Python 3.11 环境（.venv-asr/）与模型缓存（models/，几百 MB ~ 3GB，绝不进 git）
.venv-asr/
models/
```

`projects/` 本来就被忽略，自检产物（含 3MB 样带 wav）不会污染仓库。

---

## 11. 复现命令与产物

```bash
# 0) 一次性环境（已在本机建好；新机器跑这条）
./.venv/bin/python -m koubo.asr --init            # 建 .venv-asr 并装 faster-whisper
./.venv/bin/python -m koubo.asr --fetch-model small   # 可选：提前下模型（慢网加 HF_ENDPOINT=https://hf-mirror.com）

# 1) 状态
./.venv/bin/python -m koubo.asr --status

# 2) 端到端自检（造真值 → 造录音样带 → ASR → 对齐 → 误差表 → report.json）
./.venv/bin/python -m koubo.asr --selftest                 # 冷跑 ~125s
./.venv/bin/python -m koubo.asr --selftest --reuse         # 复用样带 ~70s
./.venv/bin/python -m koubo.asr --selftest --model tiny    # 换模型

# 3) 多模型对照表
./.venv/bin/python -m koubo.asr --compare-models tiny,small,large-v3
```

产物（`projects/_selftest/asr/`，已被 gitignore）：

| 文件 | 内容 |
|---|---|
| `recording.wav` | 造出来的"录音样带"（30.96s，含静音/口癖/底噪） |
| `truth.json` | TTS 真值（每句 start/end + 词级时间） |
| `truth_recording.json` | 平移到样带时间轴后的真值 + 每句插入偏移 `offset_list` |
| `aligned.json` | 对齐结果（句级 + 词级 + `src_index`） |
| `report.json` | 全部指标：误差统计、CER、覆盖、缓存/离线检查、ASR stats、原始词表 |
| `models_compare.json` | tiny/small/large-v3 的 大小/加载/速度/RSS/CER/P90 |
| `tts/audio/narration.wav` | 7 句 TTS 拼接的原始主轨（未插静音） |

---

## 12. 本轮改动清单

| 文件 | 说明 |
|---|---|
| `scripts/asr_worker.py`（新增，~620 行） | 独立 venv 里的 worker：模型发现/下载、转录、词边界能量精修、探测模式、结构化错误 |
| `koubo/asr.py`（新增，~1330 行） | 主环境模块：available/transcribe（子进程+缓存）/align/to_lines/--init/--status/--fetch-model/--selftest/--compare-models |
| `models/` | 模型缓存（`faster-whisper-small/` 463.7MB、`models--…-tiny/` 74.6MB）；`~/models/whisper-large-v3` 只读复用 |
| `docs/reports/asr.md` | 本报告 |
| `projects/_selftest/asr/` | 自检产物 |

未改动 `config.py` / `models.py` / `tts.py` / `pipeline.py`（接线由 lead 做）。没跑过 `git commit`，没往 `.venv` 装任何东西。
