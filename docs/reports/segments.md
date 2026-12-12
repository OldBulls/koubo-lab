# 按章节分段渲染 + 只重编改动章节（`koubo/segments.py`）

> 归属：agent **segments** ｜ 交付物：`koubo/segments.py`（新模块 + `--selftest`）、本报告、自检产物 `projects/_selftest/segments/`
> 未改任何他人文件（`render.py` / `pipeline.py` / `visuals.py` / `subtitles.py` 一行没动；`git status` 里只有新增的 `koubo/segments.py`）
> 状态：**已收尾**——`./.venv/bin/python -m koubo.segments --selftest` 一条命令跑完 **24/24 全绿**，退出码 0

---

## 0. TL;DR

**做了什么**：把成片的**画面**按章节切段，每段单独走"底片 + 叠加"，再用 `-f concat -c copy` 拼回去；
音频不切，最后整条 mux 一次。改一句稿子只重编**那一章**。

| 场景 | 现在（整段重编码） | 分段后 | 说明 |
|---|---|---|---|
| 冷渲染（clips 已热） | 19.4-26.5s | 20.9-28.4s | 冷渲染 CPU 多 **~6-8%**（段边界重叠镜重编 + concat 校验解码），换增量能力；wall 受机器负载影响大 |
| **改第 2 章一句（增量）** | 整条重跑 19-22s | **9.8-11.0s**（案例 B 三章：**8.3-8.5s**） | 只有那一章重编，其余段 0.00s 直接复用；CPU 是整段路径的 **36-50%** |
| 再跑一次（什么都没改） | 20-22s | **0.01s**（段）/ **1.3s**（含拼接+mux） | 全部命中缓存 |

两个案例都真跑验证过（数字见 §6）：

| 案例 | 片子 | 切段 | SSIM 均值 | SSIM 最低 | <0.99 帧 | 增量耗时 |
|---|---|---|---|---|---|---|
| A（主，自检快照） | 1080x1920 / 30.13s / **2 章** / sales·whip | 2 段 495+409 帧 | **0.99579** | 0.98093 | **4 / 900** | **9.8-11.0s**（整段 18.8-26.5s） |
| B | 1920x1080 / 35.65s / **3 章** / story·karaoke / 水印 | 3 段 372+309+389 帧 | **0.99622** | 0.9879 | **1 / 1067** | **8.3-8.5s**（整段 22.8-24.0s） |
| C（真项目，含 **3 个 webm 动效卡**） | 1080x1920 / 30.13s / 2 章 | 2 段 495+409 帧 | **0.99565** | 0.9809 | **4 / 900** | —（同 A 的粒度） |

- **接缝**：切点落在章节 fadeblack 黑场（切点帧亮度 6.2/255 与 12.6/255）；接缝前后各 3 帧与整段路径同帧的平均像素差
  **0.17-1.42 / 255**（案例 B 全部 ≤0.82）＝ 编码噪声级，没有黑帧/错帧/亮度跳变（拼图 `boundary_0.png`）。
- **音频**：整条只编码一次，两个案例的音频流都与整段路径**逐字节一致**，成片时长完全相等（30.055s / 35.595s）。
- **增量正确性**：没改的段逐帧 SSIM **1.00000**（复用同一份段文件），改过的段最低 0.9817 @第 567 帧 —— 正是改的那句字幕。
- **兜底**：注入故障后自动退回整段渲染，出完整片（`fallback=True`），绝不出半条片子。

---

## 1. 切点策略

### 1.1 先复刻整片底片的时间轴（`segments.timeline`）

`render_base` 用 `xfade` 串镜头，转场会把总长压短 `(n-1)*td`，所以每个镜头在**输出时间轴**上的起点是：

```
acc[0] = dur[0]
off[k] = max(0, acc[k-1] - td[k])          # render_base 里的 off，也是第 k 镜的起点
acc[k] = acc[k-1] + dur[k] - td[k]
td[k]  = fadeblack(min(0.5, max(0.28, T*1.5)))   # visuals 在章节首镜上打了 chapter_start
       = T                                      # 普通镜头，T = max(0.16, min(transition_seconds, min(dur)*0.45))
总长    = off[-1] + dur[-1]                  # render_base 会先把 (target-总长) 差值补到最后一镜
```

这套公式和实物**逐帧对账通过**：案例 A 算出来 30.0300s = `base.mp4` 实测 901 帧 / 30.0333s（取整级别的差）。
分段用的子链偏移、trim 位置、段帧数全部由这条时间轴推出，**不再重算 T**。
> 关键坑：不能把段内镜头丢给 `render_base` 重算——它用"本批镜头的最短时长"归一 `T`，段内镜头集一变 `T` 就变，
> 时间轴立刻错位（案例 B 的镜头时长差 0.02s 就会让整段偏 1 帧）。

### 1.2 切点 = 章节 fadeblack 黑场正中，且"帧边界 + ASS 厘秒"双对齐

- 黑场来自 `visuals` 打在每个章节首镜上的 `chapter_start` → `render_base` 用 `fadeblack` 转场；
- 切点取该转场的**正中** `off[k] + td[k]/2`；
- 再吸附到 **`k/fps` 帧边界**（段帧数整数、拼接后总帧数 == 整片帧数、音频不漂移）
  **且 `t*100` 是整数（0.01s，ASS 的时间基）**——这样逐段裁 ASS 时 `Start/End - seg.start` 是**精确**的，
  不产生 10ms 级字幕抖动。30fps 下每 0.1s（3 帧）就有一个同时满足的点，黑场够宽够挑。
  - 案例 A：黑场 `[16.290, 16.710]`，中心 16.5000 = 第 495 帧 = 厘秒整数，**偏差 0ms**；
  - 案例 B：两个黑场中心 12.35 / 22.67，吸附到 12.400 / 22.700（第 372 / 681 帧），偏差 50ms / 30ms，仍在黑场里。
- 吸附窗口限制在黑场里（±min(td*0.35, 0.10)），不会挪出"接近全黑"的那一小段。

实测切点确实在黑场里（整片路径同帧亮度，0-255）：

| 案例 A 帧 | 492 | 493 | 494 | **495（段 1 首帧）** | 496 | 497 | 498 |
|---|---|---|---|---|---|---|---|
| 平均亮度 | 3.0 | 3.2 | 4.2 | **6.2** | 8.7 | 11.6 | 14.3 |

> 顺带记录一个 ffmpeg 事实：`fadeblack` **不是对称淡出**（彩条实验：td=0.5s 时先 2 帧快速压黑、
> 保持 7 帧全黑、再用后半段线性淡入）。所以"几何正中"常常落在淡入的起点上（亮度 6-13/255 ≈ 2-5%），
> 而不是全黑保持段的正中。**这仍然肉眼绝对看不出来**（相邻帧都在 15/255 以内），且两边是同一帧内容，
> 接缝处没有跳变（§6.3）。

### 1.3 没有章节黑场时

- `chapters` 为空、或 plan 里没有 `chapter_start`（比如 `transition="cut"` 的风格）→ 按目标时长均分：
  `n = round(总长/30)`，每段 25-35s；30s 以内的片子直接 1 段（不白切）。
- 自检里用 90s / 6 镜的合成 plan 验证：3 段、每段 25-35s、帧数守恒 ✓；30s 无章节短片验证：1 段 ✓。
- **段最短 1.5s**：畸形 plan（片头挂了一个 0.06s 空镜）会让切点算到第 1 帧，这种切点直接丢掉。

### 1.4 段与段的镜头重叠

每段拿的是"窗口碰到的**全部镜头**"（连续区间），跨切点的两镜都进两边子链，
xfade 偏移和整片完全一致——这是"画面逐帧可对"的前提。代价：每段多编 1-3s 重叠帧（冷渲染 CPU +8%）。

### 1.5 亚帧相位补偿

整片时间轴上"某一镜的起点"几乎都不落在帧边界上（如案例 A 的 `13.27s*30 = 398.1`）。
子链从 0 开始时这点相位就丢了 → xfade 的混合权重会差几个百分点（黑场/转场帧上最明显，实测能到 SSIM 0.94）。
做法：`delta = (local0*fps - round(local0*fps))/fps`（±0.5 帧内，可为负），
给第一个输入 `setpts=PTS+delta/TB` 并把所有 xfade offset 加 `delta`；
链尾 `setpts=PTS-STARTPTS` 会把负相位归零，所以 `trim` 的帧号映射不受影响。
案例 B 的两段分别是 −0.4 / −0.3 帧，补上后接缝处 SSIM 从 0.94 提到 0.997。

---

## 2. 时间偏移（`render_final` 吃绝对时间，这里喂段内时间）

| 层 | 怎么处理 |
|---|---|
| **底片** | 子链按 `_render_chain` 渲（xfade 全程一致）→ `trim=start_frame=…, tpad, trim=end_frame=…, setpts=PTS-STARTPTS`：段内时间天然从 0 开始，帧数**精确等于** `frame_end-frame_start`（链短 1-2 帧时 `tpad` 克隆末帧兜底） |
| **卡片 / 文字层** | `Overlay.start/end` 平移 `-seg.start`；多帧序列（`_frames` + `_schedule`）的 schedule **一起平移**；和段不相交的丢掉。从上一段**跨进来**的：`start` 夹到 0、入场动画置 `none`、**且不再重播淡入**（`_cut_in` 标记，否则段首 0.2s 卡片会半透明——实测能看见）、多帧的丢掉已播完的帧只留"段首正在显示"那帧；只有 `drift`（相位连续的浮动）保留原负 start |
| **段末** | 叠加层的 `end` **不夹到段末**：合成器用 `win_e` 算淡出时刻，夹了会让卡片在段尾提前淡出（实测 1.6s，单帧 SSIM 掉到 0.73）。只有当淡出点本来就落在段外时才把 end 收到段末 |
| **字幕** | **不重建 ASS**（重建要重跑 `build_ass` 的布局决策，字号/行距有跟整片不一致的风险）。做法：读整片 ASS，只改每条事件的 `Start/End`（减 `seg.start`、夹到 `[0, 段长]`、`End<=0` 丢弃），**事件体一个字节都不动**——`\fad` / `\t(0,110,…)` / `\c` 高亮 / 卡拉 OK 标签都是相对事件起点的，平移起点不影响它们 |
| **进度条** | 跨全片：段内画的时候喂 `bar_from=段起点, bar_total=整片时长`，表达式 `x='-w+w*clip((t+bar_from)/bar_total,0,1)'`（=render_final 的公式 + 全局偏移） |
| **装饰 / 水印** | 与整片同一套（几何/装饰/字体函数直接从 `render` 里 import），只按段时长生成输入 |
| **音频** | 不切。整条 `mix.wav` 最后 mux 一次 |

**跨切点的字幕事件**：案例 A 2 条、案例 B 若存在同样处理——`Start` 夹到 0，副作用是该事件内的 `\t` 缩放动画
会在段首重播 ≤0.11s，正好落在黑场淡入段（亮度 ≤15/255），肉眼不可见；SSIM 上体现为切点后 1-3 帧 0.984-0.988。

---

## 3. 编码参数与无缝拼接

### 3.1 一套参数，所有段共用（`_enc_args`）

```
-c:v libx264 -preset veryfast -crf 19 -profile:v high -pix_fmt yuv420p
-g 60 -keyint_min 60 -sc_threshold 0
-x264-params open-gop=0:force-cfr=1
-r <fps>            +  -frames:v <段帧数>（精确帧数）
```

- `open-gop=0` + 每段独立编码 ⇒ **每段第一帧必是 IDR**，段之间没有跨段参考，`-c copy` 拼不会花屏；
- `sc_threshold=0` + 固定 GOP ⇒ 段内 GOP 结构一致；
- 段编码**不加** `-movflags +faststart`（中间产物，省一次 mov 重写）；faststart 只加在拼接后的成片上；
- 中间底片也是 crf 19（`render.py` 的 `render_base` 是 crf 20）——分段路径的中间质量不降级。

### 3.2 `concat_segments`

1. 前置校验：每段 `codec / 分辨率 / 帧率` 必须一致（不一致直接抛错 → 触发兜底）；
2. `-f concat -safe 0 -c copy -map 0:v:0 -an -movflags +faststart`；
3. 事后校验：输出帧数 == 各段帧数之和（容器 `nb_frames`，不解码）；
4. **整条解码一遍**（`-f null -`，stderr 必须为空）——`-c copy` 拼接最容易在这儿翻车，宁慢 1s 也要验。

实测：拼接 0.9-1.5s（含校验解码），输出帧数 = 各段之和，解码零报错。

---

## 4. 缓存 key 构成（`segment_key`）

```
sha1( {
  v: "seg-v1",                       # 编码参数版本，改 ENC 就 +1，老缓存自动失效
  w, h, fps, style,                  # 画幅/帧率/风格
  seg:   [frame_start, frame_end],   # 段的帧窗口
  trim:  [start_frame, end_frame],   # 子链裁剪位置
  phase: delta,                      # 亚帧相位补偿量
  tds:   [每段转场时长],
  shots: [[镜头片段文件 sha1, 时长] …],
  ov:    [[模板, 段内 start, end, 动画, 锚点, PNG sha1, 多帧 PNG sha1…] …],
  ass:   该段裁好的 ASS 正文 sha1,
  bar:   [bar_from, bar_total] | null,   # null = 不画进度条
  sub_top, decor, wm
} )
```

- **镜头片段按文件内容 sha1**（不是 clip key）：片段内容一样就复用；片段本身仍由 `render.render_shot`
  的内容寻址缓存管理（和现有 `clips/sh_*.mp4` 是同一批文件，冷启动不重复渲染）。
- **字幕按"该段裁好的 ASS 正文"** 哈希：别的章改字不会动这一段的正文 → key 不变；本段改字
  （或字号布局被撑到要缩号）→ 正文变 → key 变。比"整份 ASS 的 sha1"增量的多，也比"只哈希本段文案"安全。
- 落到 `projects/<id>/.cache/segments/<key>.mp4`，走 `koubo.cache`（尊重 `KOUBO_NO_CACHE=1`）。
- `seg["key"]`（`plan_segments` 返回的）是**纯内存的 plan 级 key**（稿子/镜头/画幅/风格），
  只用来肉眼比对"哪一章变了"；真正决定复用的是 `segment_key`。

---

## 5. 自检怎么跑（数字可复现）

```bash
./.venv/bin/python -m koubo.segments --selftest     # 一条命令：全部 12 个环节 + 24 项断言 + 表格 + report.json
./.venv/bin/python -m koubo.segments --plan         # 只看切段计划
./.venv/bin/python -m koubo.segments --freeze       # 重新拍自检快照
```

**自检跑在"快照"上，不跑在活项目上**（`projects/_selftest/segments/fixture/`）。
原因：真实项目随时会被别的流程重跑（本轮自检就撞上了 `plan.json` 在两次运行之间被重写，
时间轴/叠加层/段 key 全变，数字对不上）。`--freeze` 拍一份 plan/project/cards/texts/clips/ass/mix 的快照。

> 机器说明：跑自检时这台机器上还有别的 agent 在渲染，load average 在 20-46 之间波动，
> **wall 时间抖得厉害**（同一段 6.8s~19s 都出现过）。所以报告里同时给**子进程 CPU 时间**
> （`getrusage(RUSAGE_CHILDREN)`，与负载无关）和 wall；比例结论以 CPU 为准。

---

## 6. 验证结果

### 6.0 两个案例

| | 案例 A（主） | 案例 B |
|---|---|---|
| 项目 | `261127-增量重跑测试-7045` | `261126-我把口播视频的活儿全交给了代码-47c3` |
| 画幅 / 帧率 | 1080x1920@30 | **1920x1080@30** |
| 时长 | 30.13s | 35.65s |
| 章节 / 镜 / 叠加层 | 2 / 10 / 10 | **3** / 10 / **16** |
| 风格（字幕） | sales（pop）· whip 转场 | **story（karaoke）** · fade 转场 · **带水印** |
| 切段 | 2 段：495 帧@0-16.5 + 409 帧@16.5-30.13 | 3 段：372@0-12.4 + 309@12.4-22.7 + 389@22.7-35.67 |

另有一个**真实项目**（案例 C，就是 A 的活项目，卡片层已换成 3 个 Remotion webm 动效卡）：
整段 18.73s / 48.34s CPU，分段 20.49s / 52.57s CPU（+8.8%），**SSIM 均值 0.99565、最低 0.9809、<0.99 四帧**
（和案例 A 同一批位置：切点帧 495-497 + 813），音频 sha1 一致，段边界帧 mean\|d\| 0.09-1.42。
**说明 webm（alpha 动效卡）叠加层在分段路径里也正常**（不是被静默丢掉——丢掉的话 steps/metric 卡窗口 SSIM 会崩）。

### 6.1 耗时

| 指标 | 案例 A | 案例 B |
|---|---|---|
| 整段渲染（底片+叠加+mux） | 18.84-26.54s wall / **49.6-50.3s CPU**（最后一轮 20.35s / 49.74s） | 22.8-24.0s wall / **57.8-58.9s CPU** |
| 分段冷渲染（含拼接+校验+mux） | 20.82-28.35s wall / **53.0-54.6s CPU**（+6~8%，最后一轮 20.82s / 53.67s） | 24.7-24.8s wall / **62.3-62.4s CPU**（+7.8%） |
| **改一章一句（增量）** | **9.79-11.03s wall / 24.9-25.8s CPU（50-52%，最后一轮 9.90s / 25.38s = 51%）** | **8.29-8.50s wall / 20.8s CPU（35-36%）** |
| 全缓存重跑（段） | 0.01s | — |
| `render_film` 全缓存（拼接+mux） | 1.2-1.3s | — |

案例 A 冷渲染拆解（最后一轮）：段 0 = 10.93s、段 1 = 8.64s、拼接+校验 0.93s、mux 0.32s。
现状对照：`./.venv/bin/python -m koubo.cli run 261127-增量重跑测试-7045 --from render` 实测 **22.4s / 22.8s**（两次）。
**改一句稿子：原来要整条重跑（渲染段 20-22s），现在 9.4-11.0s；三章片子 8.5s。**
冷渲染多出来的 ~8% CPU 是"段边界重叠那一镜要重编 + concat 事后解码校验"，一次性成本。

### 6.2 画质对照（逐帧 SSIM / PSNR，分段成片 vs 整段成片）

| 指标 | 案例 A | 案例 B |
|---|---|---|
| 对比帧数 | 900（末尾 4 帧是克隆帧，`ssim` 滤镜不计） | 1067 |
| **SSIM 均值** | **0.99579** | **0.99622** |
| **SSIM 最低** | 0.98093（第 813 帧） | 0.9879 |
| SSIM < 0.99 的帧 | **4 个**：495/496/497（0.984-0.988）+ 813 | **1 个** |
| 边界 ±3 帧均值 | 0.99137 | 0.9968 / 0.9980 |
| **切点帧本身** | **0.98377** | 0.9969 / 0.9978 |
| PSNR 均值 / 最低 | 50.25 dB / 27.03 dB | — |

低分帧逐个说明（都不在接缝上，都在**黑场/暗部**）：

- **案例 A 第 495-497 帧（16.50-16.57s，切点帧及其后 2 帧）**：黑场淡入段，画面接近全黑。
  (a) 这是第 2 段**新编码的第一个 GOP**，码率控制还没有上下文（切点前 490-495 帧属第 1 段，SSIM 0.9955-0.9960）；
  (b) 画面接近全黑时 SSIM/PSNR 都会失真（信号本身≈0，噪声占比放大 → 27dB 不代表画质差）。
  同一位置的平均像素差只有 1.3-1.4/255（切点帧 0.9838 是全片最低之一，但它的亮度只有 6.2/255）。
- **案例 A 第 813 帧（27.1s）**：普通一帧（cta 卡片+字幕），亮度完全相同、平均差 2.2/255、
  max 255 = 文字边缘一两个像素的量化差异；不在接缝上。
- **案例 B 唯一的低分帧（第 735 帧 = 24.5s）**：卡片淡出时刻，平均差 0.96/255；
  不在接缝上（案例 B 两个接点帧 SSIM 0.9956 / 0.9975）。
- 对照组（证明"分段本身几乎不掉画质"）：把整段成片用**同一套参数**重新编码成"一整条"和"两段再 concat"，
  两边逐帧 SSIM 均值 **0.99914、最低 0.9962、无帧 < 0.99** —— `-c copy` 拼接本身几乎无损。

### 6.3 拼接处证据（要求："没有黑帧/错帧/音频停顿"）

拼图：`projects/_selftest/segments/boundary/boundary_0.png`（案例 A）、
`.../case2-47c3/boundary_0.png`、`boundary_1.png`（案例 B，两个切点）

案例 A（切点 frame 495）：

| 帧 | 492 ◀段尾 | 493 | 494 | **495 段首▶** | 496 | 497 | 498 |
|---|---|---|---|---|---|---|---|
| 平均亮度 | 3.0 | 3.2 | 4.2 | **6.2** | 8.7 | 11.6 | 14.3 |
| 与整段同帧 mean\|d\| | — | — | 0.17 | **1.42** | 1.29 | — | — |
| SSIM vs 整段 | 0.9955 | 0.9959 | 0.9960 | **0.9838** | 0.9857 | 0.9884 | 0.9943 |

案例 B（两个切点，各 7 帧）：

| 切点 | 段尾 2 帧 mean\|d\| / SSIM | **切点帧** | 段首 2 帧 mean\|d\| / SSIM |
|---|---|---|---|
| frame 372（12.4s） | 0.13 / 0.9984、0.28 / 0.9969 | **0.59 / 0.9956** | 0.82 / 0.9945、0.72 / 0.9937 |
| frame 681（22.7s） | 0.30 / 0.9982、0.36 / 0.9978 | **0.39 / 0.9975** | 0.39 / 0.9979、0.60 / 0.9975 |

- 亮度沿黑场单调变化，没有闪白/黑帧插入；接缝两侧像素差 0.1-1.4/255（案例 B ≤0.82）= 与"同一内容两次编码"同量级。
- 音频：段文件全是 `-an`（无音轨），`concat` 带 `-an`，音轨由最后 `mux` 一次性写入 → **不存在音频停顿/二次编码**。

### 6.4 音频与音画同步

| 检查 | 案例 A | 案例 B |
|---|---|---|
| 音频流 sha1（分段 vs 整段） | `d271a2c6936f…` **完全一致** | **完全一致** |
| 成片时长 | 30.055s = 30.055s（差 0ms） | 35.595s = 35.595s |
| video_only 帧数 | 904 = 904 | 1070 = 1070 |
| 切点后「字幕/卡片带」局部 SSIM（7 帧采样） | 0.9820（最低 0.9727） | — |

帧数守恒是同步的根：`sum(段帧数) == round(plan.duration*fps)`，音频按整片长度 mux，`-shortest` 之后
与整段路径**同一帧数、同一时长**，所以第 567 帧在两条路径上是同一个时间点——见 §6.5 的增量正确性：
改动前后的差异正好落在改的那句字幕窗口里。

### 6.5 增量场景（改第 2 章一句话）

**案例 A**（`家里有小孩宠物也不怕。` → `家里有小孩宠物都不怕。`）：

```
段 0 [  0.00- 16.50] cached=true   0.00s  key=5d392fb1500f
段 1 [ 16.50- 30.13] cached=false  8.64s  key=e66b4ea0f369
增量总耗时 9.90s（CPU 25.38s）；整段渲染 20.35s（CPU 49.74s）
```

**案例 B**（三章片子，改第 2 章第一句）：

```
段 0 [ 0.00-12.40] cached=true   0.00s
段 1 [12.40-22.70] cached=false  6.97s
段 2 [22.70-35.67] cached=true   0.00s
增量总耗时 8.45s（CPU 20.77s，整段的 36%）
```

- **只有改的那一章重编**（plan 级 key 变化 == render key 变化 == 那一段）。
- 正确性（案例 A）：未改的第 1 段（含切点帧，496 帧）逐帧 SSIM **1.00000**（复用的就是同一个段文件），
  改过的第 2 段整体 0.99898、**最低 0.9817 @第 566 帧 = 18.9s** —— 正是改的那句字幕所在的 1.9s 窗口。即"新稿生效、旧段不动"。
- 现状对照：线上"改一句"= 整条重跑 22.4s（`--from render` 实测 22.4s / 22.8s），其中渲染段 20-22s。

### 6.6 进度条 / 水印 / 装饰（跨段一致）

1s 纯色底片 + 三个不同"段起点"分别合成，量进度条右端：

| 段起点占全片 | 理论右端 x | 实测 x |
|---|---|---|
| 25%（整片 30.13s 里的 7.53s） | 288px | **287px** |
| 60%（18.08s） | 666px | **665px** |
| 90%（27.12s） | 990px | **989px** |

（差 1px 是 overlay 坐标取整。）水印「口播工坊」在段内渲染里存在（右上角 640 个亮像素），
装饰层与整片同一张 PNG；案例 B 带真实水印（`口播工坊 · 故事示例`）也验证过。⇒ 进度条仍是**全片进度**，不归零。

### 6.7 兜底

`selftest` 里把 `_render_chain` 换成"必定抛错"，再走 `render_film`（用空缓存目录确保真的会渲染）：

```
fallback=True  原因：selftest 注入的故障
兜底成片 fallback_final.mp4 30.05s
```

兜底路径 = 完全走 `render.py` 的 `render_base + render_final + mux`（和 `stage_render` 一致），
返回 `{"fallback": True, "path": …}` + 失败原因 + 已渲染成功的段列表（方便上层提示）。

---

## 7. 接口

```python
plan_segments(plan, chapters) -> list[dict]
# [{"index","start","end","frame_start","frame_end","frames","duration","lines",
#   "chain","cut_from","cut_source","key"} …]
# 切点：章节 fadeblack 中心（帧+厘秒对齐）；没有章节 → 25-35s 均分

render_segment(plan, seg, *, out_path, w, h, fps, style, overlays, clips_dir,
               ass_path=None, sub_top=None, decor=None, watermark="", progress=None,
               cache_dir=None, jobs=3, on_event=None) -> dict
# {"path","key","cached","elapsed","frames","duration","ass":{events,kept,crossing,dropped,sha1},"index"}
# progress: {"from": 段起点秒, "total": 整片时长} | None（自动）| False（不画进度条）

concat_segments(segs, out_path, *, video_only=True, verify=True) -> str
segment_key(plan, seg, *, w, h, fps, style, overlays, clips_dir, ass_path=None,
            ass_text=None, watermark="", sub_top=None, decor=None, progress=None) -> str

# 便利入口（自检用；接线也能直接用）
render_film(plan, *, ass_path, overlays, clips_dir, out_dir, mix_path, w, h, fps, style,
            sub_top=None, decor=None, watermark="", progress=None, cache_dir=None,
            chapters=None, jobs=3, on_event=None, verify=True) -> dict
# {"fallback": False, "path": mux 后的成片, "video_only", "segments":[...], "elapsed", "frames"}
# 或 {"fallback": True, "path": 整段渲染出的成片, "reason": ...}

freeze_project(proj_id_or_path, dst=None) -> Path      # 自检快照
```

### 接线状态

Lead 已经在 `stage_render` 里接好（`plan_segments` + `render_segment` + `concat_segments` + 原有 `mux`），
自检之外又单独验证过：真项目 `261127-增量重跑测试-7045`（含 3 个 webm 动效卡）

```
$ python -m koubo.cli run 261127-增量重跑测试-7045 --from render
[76] 分段渲染：2 章（改一章只重编一章）
[82] 第 1/2 段 10.6s    [86] 第 2/2 段 8.6s
[88] 分段拼接完成（-c copy）    [93] 成片完成：final_douyin.mp4   （20.5s，未退回整段）
```

### 备选接线（`render_film` 一把梭，自带兜底）

```python
from . import segments as seg_mod
...
chapters = visuals.split_chapters(plan.lines)      # stage_visuals 已经算过一次，建议存进 meta 复用
res = seg_mod.render_film(plan, ass_path=ass, overlays=overlays, clips_dir=cl,
                          out_dir=d / "out", mix_path=mix, w=w, h=h, fps=plan.fps,
                          style=style, sub_top=sub_top,
                          watermark="" if has_corner else opts.get("watermark", ""),
                          cache_dir=d, chapters=chapters, on_event=relay)
if res["fallback"]:
    _emit(on_event, "render", 90, f"分段渲染失败，已退回整段渲染：{res['reason']}", "warn")
final = Path(res["path"])       # 默认 out/segment_final.mp4；要保留 final_<platform>.mp4 就改名
```

要点：
- `on_event` 收到的是**字符串**进度消息（和 `render.render_base` 的既有约定一致，`pipeline` 的 `ev(msg)` 可以直接用；段落是否命中缓存体现在消息文本里）；
- `mix_path=None` 时只出 `video_only`，由调用方自己 mux；
- 段文件缓存根用 `cache_dir=d`（= `projects/<id>`），落 `projects/<id>/.cache/segments/`；
- `render_film` 内部已经做了"任何异常 → 退回整段渲染"，上层只需把 `fallback` 打一条 warn。

---

## 8. 验证中踩到并修掉的坑（都已修，留档）

这些是本地图画面对照/边界拼图一帧一帧看出来的，不是推演出来的——列出来是因为它们都是"整片路径看不出来、
分段路径才暴露"的坑：

1. **子链按 plan 时间判相交** → 漏掉跨黑场的章节首镜，整段黑场丢失（切点前后亮度对不上）。改成按输出时间轴判。
2. **段内 ASS 解析吃掉 Layer 字段**（`Dialogue: 0,…`）→ 事件时间全错位。已修。
3. **多帧叠加层的 `_schedule` 忘了平移** → 卡片停在第一帧不推进（案例 A 第 24.5s 后一直显示"要点"卡片）。
4. **叠加层 `end` 夹到段末** → 卡片在段尾提前淡出（案例 B 单帧 SSIM 0.735，肉眼能看出"卡片提前变淡"）。
   改成：只在"淡出点本来就在段外"时才收尾。
5. **跨段叠加层在段首重播 `fade` 淡入** → 段首 0.2s 卡片半透明（案例 B 切点帧整张卡片消失）。
   加 `_cut_in` 标记抑制淡入。
6. **亚帧相位**（0.1~0.7 帧）→ 转场混合权重差几个百分点（案例 B 接缝 SSIM 0.94）。加 ±0.5 帧相位补偿后 0.997。
7. **畸形 plan**（片头 0.06s 空镜）→ 切点算到第 1 帧、段时长 0.0s。加"段最短 1.5s" + `off=max(0,acc-td)` 夹取。
8. **活项目会被别的流程重跑** → 自检数字不可复现。改成跑 `fixture` 快照（`--freeze`）。
9. **`render_final` 后来长了 webm 分支**（Remotion alpha 动效卡）：`_compose` 一开始不认 `.webm`，
   `Image.open()` 直接抛错 → 整条退回整段渲染（真项目上就是这么翻的，接线后第一次跑就退回）。
   已按 `render_final` 的 webm 分支对齐（`-c:v libvpx-vp9 -i` + `scale/format=rgba` + `setpts`），
   并额外支持"跨段的 webm 用 `-ss` 跳过已经播掉的一段"（避免动效重播）。

---

## 9. 已知不足 / 后续

1. **切点只在有 fadeblack 黑场时最优**。没有章节或风格是 `cut` 时按 25-35s 均分：内容仍然连续
   （子链重叠保证画面正确），但切点不在黑场上，编码器在那儿重置一次 GOP，暗部噪点可能有一丝差异。
   真要上这种风格，建议让 `visuals` 给分段点位补一个短 `fadeblack`。
2. **段粒度 = 章**。一章超过 ~60s 时缓存粒度就粗（改一个字重编整章）。想做更细可以改成
   "章节黑场 + 章节内 ≥20s 的镜头边界"两级切点（接口支持任意切点，只是 `plan_segments` 目前只产出章节切点）。
3. **`_compose` 是 `render_final` 的复刻**（只为多一个"进度条全局偏移"参数，其余逐行照抄——包括
   Remotion webm 动效卡分支；代码里以 `# =render_final` 标出）。`render_final` 以后改了合成图，`_compose` 必须同步；
   几何/装饰/字体等纯函数是直接 import 的（`render._card_geometry / _decor_png / _escape_drawtext / _pick_font`），
   保证像素级一致。这是本模块唯一的耦合风险，已写在文件头注释里。
4. **跨切点的字幕事件**会被夹到段首（案例 A 2 条），其 `\t` 动画在段首重播 ≤0.11s。落在黑场里看不见；
   根治要字幕模块支持"按段生成事件"（`build_ass(plan, window=…)`），那需要改 `subtitles.py`（不在我范围）。
5. **冷渲染有 ~8% 固定开销**：段边界重叠的一镜要重编（~1.5s）+ `concat` 事后校验解码（~1s）。
   后者可以 `concat_segments(verify=False)` 关掉（不建议：会让"接缝翻车"变成静默失败）。
6. **观察（不是本次引入）**：`render_base` 的 xfade 会把画面时间轴整体压短（本片 9 次转场共 2.66s），
   只在片尾把长度补回来，所以**画面比 plan 时间轴提前**：章节黑场落在输出 16.5s，而 plan 上第 2 章第一句是 18.11s。
   因此切点切在了第 1 章最后一句的字幕中间（2 条事件跨切点）。分段路径与整片路径这条时间轴**完全一致**，
   不影响接缝质量；但要修"画面提前"这个老问题得改 `render_base`（不在我范围），
   修完后 `segments.timeline` 的公式要跟着改（这段逻辑只在一个函数里）。
7. **段文件默认出在** `out/segments/seg_XX.mp4` + `out/segments/concat.mp4` + `out/segment_final.mp4`；
   接线的同学要保留 `out/final_<platform>.mp4` 这个既有约定的话，自己 mux 或改名（一行）。

---

## 10. 产物清单

```
projects/_selftest/segments/
├── fixture/                     # 自检快照（plan/project/cards/texts/clips/ass/mix）
├── report.json                  # 所有数字
├── baseline/                    # 整段渲染（base / video_only / final）—— 对照组
├── cold/                        # 分段冷渲染（seg_00 / seg_01 / concat / final）
├── incremental/                 # 改一句：subtitles_v2.ass / seg_01 / concat / final
├── boundary/boundary_0.png      # 切点前后各 3 帧拼图（案例 A）
├── overlay_smoke/               # 进度条/水印合成冒烟（25% / 60% / 90%）
├── fallback/                    # 兜底整段渲染产物
├── film/                        # render_film 正常路径（分段→拼接→mux）产物
├── case2-47c3/                  # 案例 B（16:9 / 3 章 / karaoke / 水印）
│   ├── boundary_0.png           # 12.4s 切点
│   ├── boundary_1.png           # 22.7s 切点
│   ├── segment_film_cold.mp4    # 分段冷渲染成片（与 final_full.mp4 逐帧对比）
│   └── final_full.mp4           # 整段渲染成片
└── case3-motion/                # 案例 C（真项目 + 3 个 webm 动效卡）
    ├── boundary_0.png
    ├── segment_film_cold.mp4
    └── final_full.mp4
```
