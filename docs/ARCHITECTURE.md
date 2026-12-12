# 架构说明

## 一句话

**文案是唯一输入，时间轴是唯一真相，ffmpeg 是唯一执行器。**

```
script.txt ──script.py──► Line[]（带词级窗口、角色、关键词、画面提示）
                │
                ├──tts.py──► narration.wav + words.json（词级时间戳）──► Line.start/end/words 回填
                ├──subtitles.py──► subtitles.ass（卡拉OK，平台安全区）
                ├──visuals.py──► Shot[]（镜头）+ Overlay[]（卡片）+ Cue[]（音效）
                │        └──cards.py──► cards/*.png（HTML→Chrome→透明 PNG）
                ├──audio.py──► mix.wav（人声 + 闪避 BGM + 音效 + loudnorm）
                ├──render.py──► final.mp4（镜头并行渲染 → 转场拼接 → 叠加 → 混流）
                ├──cover.py──► cover_3x4 / 9x16 / 16x9.png
                └──publish.py──► publish.json + 发布清单.md（+ filler.py 填表不发布）
```

所有中间产物都是磁盘上的 JSON/媒体文件：`plan.json` 存整条片子的时间轴。因此
"重跑某一步"不需要重算前面的步骤，也方便人肉改参数（改完 `--from render`）。

## 关键决策

### 1. 为什么不用 Remotion / 视频模型

| 方案 | 装什么 | 一分钟片子渲染 | 结果确定性 |
|---|---|---|---|
| Remotion（FredTalk 用） | Node 22 + npm 依赖 + Chromium | 2-5 分钟 | 高（但版本漂移会变） |
| 视频模型（Sora/可灵类） | API + 钱 + 审核 | 几分钟 + 排队 | 低（每次不一样） |
| **本项目：ffmpeg + 表达式** | 只要 ffmpeg | **~1.5-2 分钟**（12 核 M 系） | 高（同参数同结果） |

口播视频的 90% 画面是"背景 + 文字 + 素材 + 动效"，这些用 ffmpeg 的 `gradients`、
`zoompan`、`overlay`、`xfade`、`ass` 全都能做，而且**能在几百条片子上批量复现**。
真正需要"创作"的部分（卡片排版）交给 HTML + headless Chrome，字体和排版质量反而更好。

### 2. 为什么字幕用 ASS 而不是叠 PNG

- libass 的排版、描边、阴影、`\t` 补间都是矢量的，缩放不糊。
- 词级高亮只需要改颜色标签，不需要逐帧渲染字幕图。
- 一条 3 分钟视频的 ASS 只有几百 KB，烧一次就能出多画幅版本。

### 3. 为什么卡片单独出图

卡片是"信息层"，生命周期比镜头长（一句话一张卡，跨 2-3 个镜头）。
先把卡片渲染成透明 PNG（HTML 排版 → Chrome 截图 → PIL 裁透明边），
再在最终一遍里用 `overlay + fade + y 位移` 做进场动画：
- 卡片改文案不用重渲染镜头；
- 一卡多用（9:16 / 3:4 / 16:9 各自缩放）；
- 排版质量交给浏览器，比在 ffmpeg 里画框写字强太多。

### 4. 为什么先分镜头再拼接

每个镜头单独编码（可并行、可缓存、hash 命中直接跳过），再用 `xfade` 串成底片。
好处：
- 改一个镜头只重渲染那一个（`clips/sh_<start>_<hash>.mp4`）；
- 渲染失败能定位到具体镜头；
- 镜头可以来自完全不同的源（生成背景 / 图片 / 视频 / 数字人成片），统一成同分辨率同帧率。

转场会吃掉时长（`(n-1) * T`），所以在 `render_base` 里把差值补到最后一个镜头上，
保证成片时长和音轨严格对齐 —— 否则会出现"最后一帧定住"的观感 bug。

### 5. 时间轴来源：TTS 的词级边界，不是 ASR

`edge-tts` 在返回音频的同时给出 `WordBoundary`（offset/duration，100ns 单位）。
直接用它当时间轴：
- 字幕和语音天然对齐，没有 ASR 的识别错误和 ±100ms 漂移；
- 卡点（切镜头、卡片进场、音效落点）全部落在字头上，节奏才准。

代价是必须用 TTS 生成人声。用真人录音时走 `--recorded-audio`（按字数比例挂时间轴，
精度够做字幕，精度不够做逐字卡点 —— 要更高精度就接 ASR，`tts._attach_recorded` 留了位置）。

### 6. 混音：闪避是必须的

口播 + BGM 最容易糊的地方是 1-3kHz。`audio.py` 的做法：
人声 → 高通 90Hz / 轻压缩 / 6-8k 微压；
BGM → 循环 + 1-3kHz -2dB + `sidechaincompress`（由人声触发，ratio≥8、attack 20ms、release 300ms）；
总线 → `loudnorm I=-14 TP=-1.5 LRA=11` + `alimiter`。
短视频平台基本都按 -14 LUFS 归一化，按这个交付不会一上平台就被压扁。

## 画面系统 v2（2026-11-26 重做）

v1 的问题是"一句一条字幕贴在渐变上"：31 秒里只有 3 张卡，中段全是空的，用户评价"很一般"。
v2 把它当"信息设计"来做，四层结构：

| 层 | 怎么生成 | 为什么这么做 |
|---|---|---|
| 章节 | `split_chapters` 每 3-5 句一章，不切断"第一/第二/第三"枚举；章首换底片色板 + 章节卡 + 进度点 | 人看短视频的心理单位是"一段话"，不是"一句话" |
| 镜头 | 每句按 2.2-4.2s 切（钩子快、正文稳、结尾收），切点吸附到词头；强调句加 4.5% 推近；章界用 dip-to-black | 切点落在字头上才"卡点"，章界要不一样才听得出翻页 |
| 底片 | PIL 生成"渐变 + 2-3 团柔光 + 斜向色带 + 暗角"，再叠点阵/斜线/纸纹/扫描线纹理 + 噪点 + 缓慢位移 | 纯 `gradients` 出来是一片死渐变，加了柔光和暗角才有"打光感" |
| 卡片 | 20 个 HTML 模板 × 4 材质，按语义触发（数字→stat/metric、枚举→steps/flow、反常识→warning/myth、列表→bullets/tagcloud…），上限每 3.8 秒一张 | 卡片是"信息落点"，但密度过高就变 PPT；上限保证节奏 |
| 文字层 | 6 种 PIL 直出 PNG：chip / corner / dots / bignum / stroke / label | 让"没有卡片的那几秒"也有东西，且不抢字幕 |
| 字幕 | 最后一遍才烧（v1 是先烧后被卡片盖住） | 字幕永远在最上层可读 |

动画：`fade / rise / slide-left / slide-right / pop(zoompan 逐帧缩放) / drift` 六种，按模板分配；
卡片进出场留 40px 以上安全边，缩放动画不会裁到内容。

## 真人录音链路（ASR + 自动剪辑）

```
recording.wav ──asr.transcribe()──► 词级时间（faster-whisper，独立 venv，子进程）
              ──asr.align()───────► 稿件字符级 LCS 对齐 → 句 start/end + 每句的词
              ──cutter.build_edl()─► 停顿/口癖剪切单（词表 → word_map）
              ──cutter.apply_edl()─► 剪后音轨 + 平移后的词表
              ──pipeline───────────► 稿件文本套到 ASR 时间上（保证 line.text == words 拼起来）
```

三个不显然的设计：
1. **词文本必须来自稿件，不能直接用 ASR 认出的词**。否则 `line.text` 和 `words` 对不上，字幕引擎只能退回"按字符均分"（第一版就这样，10 句里 6 句退化）。做法：把稿件字符按"对齐词的时间占比"切成 N 段，每段套一个 ASR 词的时间。
2. **whisper 的长静音污染**：静音后的首词时间戳会提前最多 1.6s。用 10ms RMS 包络把词边界吸到真实发声点，句首 P90 从 250ms 降到 60ms。
3. **剪完要重建句子时间**：`cutter` 返回 `word_map`（剪前词下标 → 剪后词下标），句子 start/end 用"该句第一个/最后一个没被剪的词"重算，不然字幕和画面会整体漂移。

实测：10 句 / 37.3s（4 段长停顿 + 3 口癖）→ 32.7s，成片句长误差中位 30ms / P90 50ms，误剪 0。

## 两遍剪辑（重说 → 停顿/口癖）

真人录音的剪切要跑两遍，每遍都产出自己的 `word_map`，中间重新对齐一次词级时间：

```
录音 ──ASR+稿件对齐──► words
     ──retake.build_edl──► 剪掉 重说/半截起句/连说两遍 ──apply_edl──► 中间音轨
     ──重新 to_lines──► 新的句级时间
     ──cutter.build_edl──► 剪掉 长停顿/口癖 ──apply_edl──► 成片音轨
```

为什么不能一次剪完：两类 cut 的判据不同源（一个靠"文本与稿件的匹配"，一个靠"静音与口癖词"），
同一份 `word_map` 混两种来源极易互相错位；分两遍、各自重算时间，是唯一稳妥的做法。

实测（38.6s 样带：2 处整句重说 + 2 处半截起句 + 1 处"然后然后" + 3 段长停顿）：
**38.57s → 28.19s（-27%）**，12 句文本与稿件**逐字一致**，正文误剪 0。

## 素材库与 B-roll 分配

```
素材目录 ──stock.scan──► 索引（tags / 画幅 / 主色 / 时长 / sha1，缓存可失效）
台词     ──stock.pick_for_lines──► 每句的素材（打分 + 多样性约束 + 占比上限）
         ──visuals.build_shots──► 素材镜（fit=cover|pad）+ 生成背景镜
```

三个约束：**占比 ≤45%**（其余留给卡片与生成背景，避免素材拼盘）、**同素材 ≤2 次且间隔 ≥6s**、
**画幅不匹配走 pad**（模糊铺底 + 居中完整画面，不硬裁）。素材镜会压暗 6%，保证卡片/字幕可读。
没有用户素材时用 `brollgen` 的 6 主题抽象动态素材兜底，仍不够才回纯生成背景。

## 多画幅与语义配镜

```
一条稿 ──script/tts/subs──► 主平台成片（9:16）
       └─ 变体画幅（3:4 / 16:9）：
            visuals 重排（镜头按画幅）
            cards.render_card / textlayer.render_layer **按变体宽度重出 PNG**
            subtitles.build_ass(platform_key) 重排字幕安全区
            并行渲染 2 路 → mux 共用音轨
```

为什么不能拉伸主片：卡片字号、字幕安全区、镜头裁切都是按画幅算的；把 1080 的卡片拉到 1920 会糊，
把 9:16 的字幕位置套到 16:9 会被压到画面外。所以变体走"重出素材"而不是"缩放素材"。

配镜这边：`LLM.broll`（或规则同义词）→ `stock.scan` 索引 → `stock.pick_for_lines`（打分 + 多样性 + 45% 上限）
→ `visuals.build_shots`。语义命中的名额先占，代码生成的氛围素材只能用剩下的，不会把命中的挤掉。

## 批量队列

```
稿子目录 ──plan_jobs──► [{sha, title, project_id, state:new|reuse|skip}]
         ──run_queue──► 1-2 路并发跑 run_project（各自持锁）
                     失败重试 1 次 → 记 error 继续
                     到预算就停（正在跑的不打断）
                     ──► projects/_batch/<ts>/report.{json,md}
```

续跑判据是"稿子 sha + 项目状态"：sha 变了就必须重跑整条（词级时间、卡片、字幕全变了）；
sha 没变但状态不是 done，就从 meta 里的 stage 继续。

## 增量重跑（内容寻址缓存）

```
文本 ─sha1(文本,音色,语速,音调)─► 逐句 wav（全局 assets/.cache/tts）
卡片 ─sha1(模板,data,宽,风格)───► PNG（全局 assets/.cache/cards）
镜头 ─sha1(素材,参数,时长,画幅)─► mp4（项目内 .cache/clips）
封面 ─sha1(标题,副标题,风格)────► PNG（全局）
```

三条不显然的约定：
1. **片段 key 不含绝对时间**——改稿只会让后面的镜头整体平移，画面没变，片段可以复用。
2. **命中后必须走和首次完全相同的后处理**——曾经只 restore 波形忘了 `trim_silence`，整条长了 9 秒（每句都带上首尾静音）。
3. **缓存只是加速**：任何异常退化成本地计算，产物原子 rename，绝不让缓存把出片搞挂。

实测：改一句重跑 41.0s vs 全量 85.7s（2.1×），输出 SSIM 1.00000 / 901 帧完全一致。

## 性能

一条 31 秒 1080x1920 的片子（9 句台词 / 9 镜头 / 3 卡片）：

| 阶段 | 耗时 |
|---|---|
| script | 0.02s |
| tts（9 次网络请求） | 17s |
| visuals（含卡片出图） | 5-8s |
| audio（含两次 loudnorm 测量） | 3s |
| render（9 镜头并行 + 2 次全片编码） | 45-55s |
| cover（3 张 1080p 截图） | 2-3s |
| publish | 0.2s |
| **合计** | **~80s** |

优化点（按收益排序）：`-preset` 换 `veryfast`→`ultrafast` 省 20%；卡片 PNG 缓存；
TTS 并发请求（注意限流）；镜头编码用 `h264_videotoolbox`。

## 扩展点

| 想加什么 | 改哪 |
|---|---|
| 新风格（配色/字幕/节奏） | `config.STYLES` 加一条 |
| 新平台（画幅/字数/上传页） | `config.PLATFORMS` 加一条 |
| 新卡片模板 | `assets/cards/templates/*.html` + `cards.py` 注册 |
| 新音色 | `tts.VOICES`（服务端会自动拉 edge-tts 全量列表） |
| 图库 API（Pexels 等） | 在 `visuals.scan_materials` 前面插一层下载到 `material/` |
| 数字人 | `--talking-video`，产物当 A-roll 输入 |
| 发布自动化 | `filler.py` 的 `PLATFORM_SPECS` 换选择器；`publish.json` 直接喂 `fill()` |
| 多语言 | `script.py` 换分词 + `tts` 换音色 + `subtitles` 换断行规则 |

## 目录约定

```
projects/<id>/
  script.txt     原文（改这里再 --from script）
  project.json   状态/参数/产物索引
  typo.json      断句/角色/关键词（审看用）
  plan.json      时间轴（镜头/卡片/音效/音频）—— 全片唯一真相
  audio/         s000.mp3 / s000.wav / narration.wav / words.json / tts_info.json
  cards/         卡片 PNG + _index.json
  clips/         单镜缓存（hash 命名，可安全删除）
  out/           base.mp4 / video_only.mp4 / final_*.mp4 / mix.wav / subtitles.ass|srt / cover_*.png
  publish/       publish.json / 发布清单.md / <platform>.txt
  material/      用户丢进来的素材（按文件名关键词自动匹配到句子）
```

## 已知技术债

1. `visuals._suggest_card` 是启发式（数字/步骤/对比/警告/引用），没有语义模型；
   想更准就在 `script` 阶段接一次 LLM 打标（结构已经支持 `line.hints`）。
2. 多画幅是"重排重渲染"，不是"一次渲染裁切"——因为字幕和卡片要按画幅重新排版。
   3 分钟片子出 3 个画幅大约 4-6 分钟，可以接受但不是最优。
3. `filler.py` 的选择器没在登录态真机上逐条验证（平台 DOM 会变）。设计上是"失败就降级成清单"，不会卡流程。
4. 卡片和封面都依赖 headless Chrome；没有 Chrome 的环境会退回纯 ffmpeg 背景（没有卡片）。
