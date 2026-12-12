# 出片前质量闸门：整片审计 + 关键帧审看（`koubo/audit.py` / `koubo/frames.py`）

> 归属：agent **audit** ｜ 交付物：`koubo/audit.py`、`koubo/frames.py`（各带 `--selftest`）、
> `scripts/quality_gate.py`、本报告、自检产物 `projects/_selftest/audit/`
> 未改他人文件（`git diff --stat -- koubo/visuals.py koubo/pipeline.py koubo/render.py
> koubo/cards.py` 输出为空；本 agent 也没有执行任何 commit）。
> 注：lead 在 00:17 的提交 `3a423f0` 把本轮各 agent 的在制品一起提交了，所以
> `koubo/audit.py` / `koubo/frames.py` 现在是"已跟踪"状态；我后续对 `frames.py` 的
> 两处小修（输出目录不可写时返回失败、`source=layers` 忽略 `video`）留在工作区未提交。
> 状态：**已收尾** —— `python -m koubo.audit --selftest` **28/28 全绿**、
> `python -m koubo.frames --selftest` **18/18 全绿**，两条命令都是退出码 0

---

## 0. TL;DR

| 交付 | 做什么 | 一条命令 |
|---|---|---|
| `koubo/audit.py` | 出片前整片审计：16 条判据（12 条规格硬性 + 4 条兜底），每条 finding 带**成片时间码 + 人话 + 改法**，评分 0-100，不合格退出码 1 | `python -m koubo.audit --project <id>` |
| `koubo/frames.py` | 用当期真实文字/素材出**关键帧联系表**（时间码标注）+ 每帧单独 PNG + `review.md`（逐帧 时间/卡模板/字幕/可能的问题/批注栏），**不重渲整片** | `python -m koubo.frames --project <id> --per card` |
| `scripts/quality_gate.py` | 闸门包装：审计 + 联系表一条命令，产物落 `<项目>/out/quality/`，不通过退 1 | `python scripts/quality_gate.py <id>` |

三个真项目的审计结果（都带了成片，所以响度/黑场是真量的）：

| 项目 | score | error / warn / info | 主要 finding | 响度 I / TP | 黑场 |
|---|---|---|---|---|---|
| `261127-重塑验收2-2892` | **84** | 0 / 3 / 1 | steps 卡 31 字；metric 卡停 2.77s < 3.33s；cta 卡停 2.98s < 4.44s | -14.3 LUFS / -1.3 dBFS | 0 |
| `261126-剪映字幕太慢-…-df13` | **79** | 0 / 4 / 1 | flow 卡 52 字；keypoint 卡停 1.64s < 5.11s；cta 卡停 3.38s < 5.33s；title 卡停 2.61s < 4.00s | -14.2 / -1.3 | 0 |
| `261127-重说自动剪掉-dc75` | **88** | 0 / 2 / 2 | keypoint 卡停 1.72s < 2.89s；cta 卡停 3.27s < 4.89s；外加 1 个 0.06s 的微镜头 | -14.2 / -1.3 | 0 |

坏 plan vs 好 plan：**23 分（1 error / 12 warn / 2 info） → 99 分（0 error / 0 warn / 1 info）**，
finding 从 **15 条（12 种 code）**降到 **1 条**（数字见 §4）。

两个额外发现（都写进报告，不塞回别人的代码）：
1. **画面时间轴和字幕/卡片时间轴错位 2-2.7s**（`render_base` 的 xfade 压缩没有回填到
   `render_final` 的叠加层/字幕时间），审计把它作为 `info` 报出来（§6）。
2. 关键帧审看的两种素材来源在真项目上**像素级对得上**：`layers` 源（clips+cards 合成）与
   成片同时间码帧的灰度平均差只有 **2.74-4.03/255**，差的只有字幕/装饰层（§5.4）。

---

## 1. 检查项与阈值表

`audit()` 的判据全部集中在 `koubo/audit.py::DEFAULTS`，可用 `profile={"card_max_chars": 34}`
逐条覆盖（默认值只收不放）。

| # | code | 级别 | 判据 | 阈值 | 出处 / 理由 |
|---|---|---|---|---|---|
| 1 | `slow_push_streak` | warn | 连续 ≥4 个镜头同一种 `move`（push_in / pull_out / parallax） | 4 | FredTalk「一直在推 = 没有推」；`visuals` 本来就是推/拉/视差轮换 |
| 2 | `static_hold` | warn | 单镜 ≥4s 且 params 里没有任何运动键（move/layout/light/letterbox/whip/hold/punch/drift） | 4.0s | 定格凑时长 |
| 3 | `card_dwell` | warn | 实际停留 < 可读时间 ×0.85，可读时间 = 正文字数 ÷ 4.5 字/秒 | 4.5 字/s, 0.85 | FredTalk readability；4.5 字/s 是"看得懂"而不是"扫一眼" |
| 4 | `card_overload` | warn | 单卡正文 >30 字 | 30 | 一卡一意；>30 字在竖屏就是文字墙 |
| 5 | `text_only_streak` | warn | 连续 ≥3 张纯文字卡（keypoint/bullets/quote/quote-card/checklist/definition/myth/warning） | 3 | FredTalk 明令禁止"退成大字页" |
| 6 | `template_repeat` | warn | 同一模板占卡总数 >40%（卡 ≥3 张才统计） | 40% | 一套模板用到底＝没有视觉节奏 |
| 7 | `sfx_budget` | warn | 音效数 > max(8, 句数×1.5) | 8 / 1.5 | FredTalk：音效按整期限量 |
| 8 | `subtitle_speed` | warn | 任一字幕**页**每秒字数 >9（页时间轴来自 `subtitles.build_ass`，不是按句估） | 9 字/s | 读不过来 |
| 9 | `material_repeat` | warn | 同一素材（同路径）出现 >2 次，或两次出现时间点差 <6s | 2 次 / 6s | 素材复用在 6s 内会穿帮 |
| 10 | `sweep_budget` | **error** | 扫光（`params.light="sweep"`）>3 次 | 3 | 我们自己的规则；扫光是最贵的"廉价感"来源 |
| 11 | `loudness` | warn | 成片 I 偏离 -14 LUFS / TP 偏离 -1.5 dBTP 超过 1.5 | 1.5 LU | 平台二次压缩/削波 |
| 12 | `black_gap` | warn | 连续 >0.6s 平均亮度 ≤12/255，且不在章节 fadeblack 窗口、不在片头片尾 0.5s 内 | 0.6s / 12 | 抽帧找"渲染失败/素材缺失"的黑段 |
| 13 | `no_audio` | warn | 给了成片但没有音轨 | — | 口播视频没声音 |
| + | `micro_shot` | info | 单镜 <0.2s（观众看不见，多半是编排 bug） | 0.2s | 额外兜底 |
| + | `picture_timeline_drift` | info | 画面时间轴比稿子时间轴提前 >0.3s（xfade 压缩未回填） | 0.3s | 额外兜底；属于 render 层问题，不拦 |
| + | `empty_plan` | error | 没有 shots 或没有 lines | — | 防呆 |

评分：`100 + error×(-15) + warn×(-5) + info×(-1)`，夹到 0-100；
`ok = 无 error 且 score ≥ 70`（不合格就拦：CLI 退出码 1）。
**跳过**的检查（没给 video 时的 loudness/black_gap）不算 finding、不扣分，
只记在 `metrics.video_checks`，绝不假装量过。

为什么 `subtitle_speed` 用"页"而不是"句"：`subtitles.build_ass` 的 `report["timeline"]`
已经把每页的字数和起止时间算好了（跟烧进视频的事件同一份数据），比按句均分准；
一页 9 个字 / 0.8s 这种真实超速，按句算是看不出来的。

---

## 2. 时间码口径（很重要，决定了 finding 的 `at` 该信几个）

`render.py` 有两条不同步的时间轴：

* **画面**走 `render_base` 的 xfade 压缩时间轴：第 k 镜起点 = `Σdur[0..k-1] - Σtd[1..k]`
  （§6 里用像素对比验证过，第 9 镜画面 24.21s 就出现了，而稿子里它是 26.87s）；
* **卡片 / 字幕 / 音效**按 `Overlay.start` / `Line.start` / `Cue.at` 的**稿子绝对时间**烧
  （`render_final` 直接拿绝对时间叠，`audio.mix` 的 cue 也是绝对时间）。

所以本模块给的 `at` 按"缺陷所在轨道"取：卡片/字幕/音效类 finding 用稿子绝对时间
（= 成片里真的能看到它的时间），镜头类 finding 用压缩后的画面时间。
测试里两种都核过（§3.3、§5.4）。

---

## 3. 三个真实项目的审计结果

跑法（都带成片，真量响度和黑场）：

```bash
.venv/bin/python -m koubo.audit --project <id> \
    --json projects/_selftest/audit/audit_<id>.json \
    --md   projects/_selftest/audit/audit_<id>.md
```

### 3.1 汇总

| 项目 | 片长 | 镜 / 卡 / 音效 | score | error | warn | info |
|---|---|---|---|---|---|---|
| 261127-重塑验收2-2892 | 30.49s | 10 / 6 / 13 | **84** | 0 | 3 | 1 |
| 261126-剪映字幕太慢-…-df13 | 31.21s | 9 / 7 / 13 | **79** | 0 | 4 | 1 |
| 261127-重说自动剪掉-dc75 | 29.04s | 12 / 6 / 13 | **88** | 0 | 2 | 2 |

指标（`metrics`）里除了 findings，还能直接看到：

| 项目 | 字幕最速 字/秒 | 卡最大字数 | 音效/上限 | 扫光 | 响度 I / TP / LRA | 黑场 | 画面错位 |
|---|---|---|---|---|---|---|---|
| 2892 | 8.57 | 31 | 13 / 15 | 1 | -14.3 / -1.3 / 2.2 | 0 | 2.66s |
| df13 | 7.14 | 52 | 13 / 13.5 | 0 | -14.2 / -1.3 / 2.5 | 0 | 2.38s |
| dc75 | 8.55 | 26 | 13 / 18 | 0 | -14.2 / -1.3 / 2.5 | 0 | 2.12s |

注意 `8.57` 和 `8.55`：都贴近 9 字/秒但没超，所以**没有 warn**——这条判据没有为了好看放宽
（阈值就是 9），只是这三条片子的字幕节奏本来就踩在线上。
素材复用、纯文字连排、模板重复这三条在三个真项目上都没触发：它们的卡型确实换得够勤
（2892 六张卡六种模板），不是审计漏了。

### 3.2 全部 findings（原样）

**2892**

| 级别 | code | at | 说明 |
|---|---|---|---|
| warn | `card_overload` | 00:03.80 | steps 卡正文 31 字（>30） |
| warn | `card_dwell` | 00:12.64 | metric 卡 15 字，可读 3.33s，实停 2.77s（差 0.06s） |
| info | `picture_timeline_drift` | 00:24.21 | 画面比稿子提前 2.66s |
| warn | `card_dwell` | 00:26.99 | cta 卡 20 字，可读 4.44s，实停 2.98s（差 0.80s） |

**df13**

| 级别 | code | at | 说明 |
|---|---|---|---|
| warn | `card_dwell` | 00:00.15 | title 卡 18 字，可读 4.00s，实停 2.61s |
| warn | `card_overload` | 00:14.92 | flow 卡正文 52 字（>30） |
| info | `picture_timeline_drift` | 00:25.33 | 画面比稿子提前 2.38s |
| warn | `card_dwell` | 00:26.13 | keypoint 卡 23 字，可读 5.11s，实停 1.64s（差 2.70s） |
| warn | `card_dwell` | 00:27.83 | cta 卡 24 字，可读 5.33s，实停 3.38s（差 1.15s） |

**dc75**

| 级别 | code | at | 说明 |
|---|---|---|---|
| info | `micro_shot` | 00:00.00 | 第 1 镜只有 0.06s |
| warn | `card_dwell` | 00:11.85 | keypoint 卡 13 字，可读 2.89s，实停 1.72s（差 0.74s） |
| info | `picture_timeline_drift` | 00:23.17 | 画面比稿子提前 2.12s |
| warn | `card_dwell` | 00:25.42 | cta 卡 22 字，可读 4.89s，实停 3.27s |

### 3.3 人工核对 3 条（贴证据）

**(1) df13 `card_overload` @00:14.92 —— 真问题。** flow 卡（"三步走"）三个 item：

```
字幕逐词高亮，不用手调。                       12 字
画面自动配素材，没有素材就用代码生成背景。       21 字
封面和三版标题一起生成，你只管点发布。           19 字
                                   合计       52 字 > 30
```

联系表 #05（`00:15.52`）里能直接看到：三行小字挤在一张 860px 宽的卡上，竖屏根本没地方读
（卡停 11.15s 也救不了，问题不是停留是字数）。
图：`projects/_selftest/audit/review_261126-…-df13/contact_sheet_card.png` 第 5 格。

**(2) 2892 `card_dwell` @00:26.99（cta）—— 真问题。** 卡正文 20 字
（"链接在左下角，闭眼入" + "关注一下，下期接着讲"），可读需 `20/4.5=4.44s`，
按 0.85 系数至少要停 `3.78s`，实际 `26.99→29.97 = 2.98s`，相当于 **6.7 字/秒**。
边界抽帧证据（`evidence/2892_cta_dwell.png`，四帧 `26.95 / 27.59 / 29.90 / 30.05`）：
26.95s 还没入场、27.59s 完全显示、29.90s 已经在淡出、30.05s 没了 ——
停留就是 2.98s，不是审计算错。

**(3) dc75 `micro_shot` @00:00.00 —— 真问题（编排 bug）。** 第 1 镜只有 **0.06s**（30fps 下不到 2 帧），
而且压缩时间轴上 `starts[0]=0.00`、`starts[1]=0.00`：`fadeblack/fade` 的 offset 是 0，
第 1 镜直接跟第 2 镜从第 0 帧开始交叠，等于**根本没露过脸**（占全片 0.21%）。
这不是"风格"，`visuals` 也不会生成 0.06s 的镜头，是这份 plan 的脏数据 —— 和
`docs/reports/segments.md` 里提到的"畸形 plan 片头挂了个 0.06s 空镜"是同一处。

**判据偏严的两个边界（诚实记录，不放宽）**：
* df13 `title` 卡 18 字 / 2.61s 被 warn。大字标题本来就能"一眼读完"，4.5 字/秒对纯大字卡偏严；
  但规格就是"卡片正文字数 / 4.5"，宁可多一条 warn 也不为标题卡开后门（要改请改 `profile`）。
* 2892 `steps` 卡 31 字，只超阈值 1 个字。规则是 >30 就报，边界上的这 1 个字照报。

---

## 4. 坏 plan / 好 plan 对比（自检里跑，数字来自 `--selftest`）

坏 plan 按"把能踩的判据踩一遍"构造：连续 5 个 push_in、5.5s 定格镜、0.15s 微镜头、
同一素材连用 3 次（间隔 0.2s）、4 次扫光、3 张连着的 keypoint、0.8s 的 51 字卡、
18 个音效、一句 40+ 字的长句。

**坏 plan：score 23 / 100（1 error / 12 warn / 2 info）**

| 级别 | code | at | 抓到什么 |
|---|---|---|---|
| warn | `slow_push_streak` | 00:00.00 | 连续 5 个镜头都是 push_in |
| warn | `template_repeat` | 00:03.00 | keypoint 占 4/7 张卡（57% > 40%） |
| warn | `card_dwell` | 00:12.00 | 51 字卡只停 0.80s（可读需 11.33s） |
| warn | `card_overload` | 00:12.00 | 51 字 > 30 |
| warn | `text_only_streak` | 00:12.00 | 连续 3 张纯文字卡 |
| warn | `sfx_budget` | 00:12.10 | 18 个音效 > 上限 13.5 |
| warn | `static_hold` | 00:20.20 | 5.50s 没有运动参数 |
| info | `micro_shot` | 00:25.54 | 0.15s 的镜头 |
| warn | `material_repeat` | 00:26.87 | 同素材两次只隔 1.34s |
| warn | `subtitle_speed` | 00:28.20 | 20 字 / 1.31s = 15.3 字/秒 |
| warn | `material_repeat` | 00:28.21 | 同素材出现 3 次 |
| warn | `subtitle_speed` | 00:29.51 | 20 字 / 1.24s = 16.1 字/秒 |
| warn | `subtitle_speed` | 00:30.75 | 15 字 / 0.86s = 17.4 字/秒 |
| **error** | `sweep_budget` | 00:31.17 | 第 4 次扫光（超预算） |
| info | `picture_timeline_drift` | 00:31.17 | 画面比稿子提前 2.08s |

**改好的 plan：score 99 / 100（0 error / 0 warn / 1 info）**

- 镜头推/拉/视差交替（`push_in, drift, pull_out, drift, parallax…`），最长的同 `move` 连排 1 个；
- 6 张卡 6 种模板（title / stat / compare / keypoint / steps / cta），最大 15 字，纯文字连排 1 张；
- 卡停留全部 ≥ 可读时间 ×0.85；
- 音效 7 个（上限 max(8, 8×1.5)=12）；扫光 1 次；字幕最速 4.25 字/秒；
- 唯一 info 还是那条 render 层的 `picture_timeline_drift`（不属于 Plan 缺陷，改不了 Plan）。

自检断言（`python -m koubo.audit --selftest`，**28/28**）里除了断言上面的 11 个 code，
还覆盖了：评分夹紧 0-100、findings 字段完整、无 video 时不假装量过、
合成坏片能抓到 `black_gap`（中段黑 1.2s）和 `loudness`（-46.8 LUFS / -42.4 dBTP）、
章节 fadeblack 不误报黑场、无音轨判 `no_audio`、空 plan 判 `empty_plan`、`profile` 覆盖生效。

---

## 5. 关键帧审看（`koubo/frames.py`）

### 5.1 三种维度

| `per` | 取帧时间 | 用在哪 |
|---|---|---|
| `card` | 每张卡 `start + 0.6s`（入场动画走完、完全显示） | 看卡本身：字数/停留/排版/遮挡 |
| `shot` | 每镜中点（**压缩后**的画面时间轴） | 看画面：是不是每镜都有信息层、有没有空镜 |
| `segment` | 每章 开头 12% / 中段 50% / 结尾 88% | 看章节节奏：一章里有没有起伏 |

帧按时间排序，`max_frames` 超了就均匀抽稀（保留首尾）。多帧卡（数字滚动/逐条点亮）
按 `_index.json` 的 `_schedule` 选"已经亮到第几帧"，不会拿入场帧糊弄。

### 5.2 两种素材来源

| `source` | 用什么 | 什么时候 |
|---|---|---|
| `video` | `out/final_*.mp4` / `out/video_only*.mp4` 抽帧 | 成片已合好，最真实（含字幕、装饰、进度条） |
| `layers` | `clips/sh_<key>.mp4` 抽底片帧 + 按 `render._card_geometry` 贴 `cards/*.png` | **整片还没渲**，只有分镜片段和卡片图 —— 这正是"开渲之前先看图" |
| `auto`（默认） | 有 video 用 video，没有退 layers，都没有就 `ok=False` | — |

`layers` 源跟 `render_final` 走同一套几何（卡片宽度上限 0.86×画幅、`_card_geometry` 的
anchor/安全区夹取、`txt:bignum` 垫底 / 卡片 / 角标分层的顺序），所以能"预演"成片构图。
旧项目如果 clip 命名规则变了（df13/dc75 是旧版 `sh_0000000_xxx`），会明确报
`缺镜头片段 clips/sh_xxx.mp4`，不会拿别的片段乱贴。

### 5.3 产物

```
projects/_selftest/audit/review_<id>/
├── contact_sheet_card.png     # 联系表：每格「帧 + #编号 + 成片时间码 + 卡模板」，有问题的格子打 ⚠N
├── review.md                  # 逐帧：时间码 / 卡模板 / 字幕 / 字数 / 停留 / 可读时长 / 可能的问题 / 批注栏
└── frames/f01_0000.75s.png …  # 每帧单独 PNG（文件名自带时间码）
```

`review.md` 里每帧的"可能的问题"会算：卡片字数 >30、停留 < 可读时间、卡片下沿压字幕安全区、
卡片占屏 >55%、该段字幕 >9 字/秒、这一帧平均亮度 <12/255（全黑）。
人只需要在 `批注：☐ 通过 ☐ 要改：____` 上打勾。

### 5.4 联系表样张（三张真项目 + 一张 layers 预演）

**2892**（6 张卡，时间码 = 卡 start+0.6，`#03` 和 `#06` 打了 ⚠）：

![2892 联系表](../../projects/_selftest/audit/review_261127-重塑验收2-2892/contact_sheet_card.png)

**df13**（7 张卡，`#05` flow 卡 52 字、`#06` keypoint 停 1.64s 都打了 ⚠）：

![df13 联系表](../../projects/_selftest/audit/review_261126-剪映字幕太慢-我把口播全流程写成代码-df13/contact_sheet_card.png)

**dc75**（3:4 画幅也正常排版）：

![dc75 联系表](../../projects/_selftest/audit/review_261127-重说自动剪掉-dc75/contact_sheet_card.png)

**layers 源（未合片的预演）**：同一时间码抠出来跟成片对比，灰度平均差 **2.74-4.03/255**
（差的只有字幕/装饰/进度条，卡片位置和底片完全对上）：

![layers vs video](../../projects/_selftest/audit/evidence/2892_layers_vs_video.png)

人工核对结论：三张联系表的时间码、卡模板、字幕都对得上（例：2892 `#04 00:18.61 chapter`
出的就是 18.01s 出现的"01 重点是价格"章节卡；`#06 00:27.59 cta` 出来的是
"链接在左下角，闭眼入"卡，与 plan 里 26.99s 开始、29.97s 结束的 CTA 卡吻合）。
`per=shot`（10 帧）和 `per=segment`（2 章 × 3 帧）的联系表也在
`projects/_selftest/audit/review_261127-重塑验收2-2892/{shots,segments}/`。

### 5.5 失败路径（不假装成功）

```python
contact_sheet(plan, out_path=..., project_dir="/tmp/empty", source="layers")
# -> {"ok": False, "reason": "找不到已渲素材：既没有 out/final_*.mp4 / out/video_only*.mp4，
#     也没有 clips/ + cards/（可能还没渲染）。先跑 stage_visuals/render，或用 --source video 指定成片。"}
```

自检里断言了：失败结果**不会**留下 sheet 文件、非法 `per` 明确报错、
`max_frames=2` 只出 2 帧、layers 合成帧的底片颜色确实是第 1 镜（rgb 31/46/77 vs 32/48/80）、
卡片区域亮度 239（图层真的贴上去了）。

---

## 6. 额外发现：画面 vs 字幕/卡片的 2-2.7s 错位

这不是我改的模块，但审计和联系表都绕不开它，必须留证。

`render_base` 用 xfade 串镜头，第 k 镜输出起点 = `Σdur[0..k-1] - Σtd[1..k]`（每镜提前一个转场），
而 `render_final` 把 `Overlay.start` / ASS 事件按**绝对时间**叠上去。两者差一积累就是 2-2.7s。

**像素证据**（2892，成片 `final_douyin.mp4`）：

| 对比 | 差值（灰度平均绝对差） |
|---|---|
| 成片 25.01s 帧 vs 第 9 镜片段 @0.80s（压缩时间轴） | **3.44** |
| 成片 25.01s 帧 vs 第 9 镜片段 @3.46s（稿子时间轴） | **30.49** |

也就是说：稿子里 26.87s 才开始的第 9 镜，成片里 **24.21s** 就出现了（提前 2.66s）。
同一份证据反过来验证了本模块的取帧口径：卡片帧按稿子时间取（27.59s 能看到 CTA 卡），
镜头帧按压缩时间取（第 9 镜在 24.21s）——两边都是对的，错的是 render 层。

处理方式：审计只报 `info`（`picture_timeline_drift`，-1 分），因为**改不了 Plan**，
不属于"这份 plan 不合格"；修法建议写在 finding 的 hint 里（xfade offset 用稿子时间，
或把叠加层/字幕整体左移同样的量）。三个真项目都有这条（2.66 / 2.38 / 2.12s）。

---

## 7. 已知不足（诚实清单）

1. **读不出主观美感**：构图、配色、情绪、镜头"好不好看"完全不在能力范围内。
   审计只管"坏味道"（一直在推/定格/字太多/读不完/模板单一/扫光滥用…）。
2. **字数按可见字符粗算**（CJK 记 1、拉丁/数字 0.55，全角标点按 1 格算），
   没有按真实字体的换行/行数测量；字幕那条是精确的（用的是 `build_ass` 的页时间轴）。
3. **镜头运动只看 `Shot.params`**，不解析成片里的实际运动量。如果 render 忽略了某个
   key（比如单词拼错），审计会认为"有运动"；反向也可能误判"无运动"。
4. **声音只判响度**（LUFS / TP / LRA）。爆音、齿音、人声清晰度、BGM 盖人声都不判。
5. **`black_gap` 是 10fps 低分辨率灰度采样**：<0.1s 的闪黑抓不到；
   暗底风格（`bg_from` 本身很暗）理论上可能误报，需要人看一眼。片头片尾 0.5s 强制豁免。
6. **`layers` 源依赖 clip 文件名 key 与当前 `render._clip_key` 一致**：
   旧项目（df13/dc75）的片段是旧版命名，layers 源会明确失败并让人用成片源。
7. **4.5 字/秒对纯大字标题偏严**（§3.3 已记录），`title/chapter` 卡可能被多报；
   没有为它们开后门，需要的话用 `profile` 调。
8. **`picture_timeline_drift` 只能报不能拦**，也修不了——要修得改 `render.py`，
   不在本次授权范围。
9. `subtitle_speed` 用的是 `plan.style` 的字幕页切分（与烧制一致）；
   传 `style_key` 只影响转场/节奏类判据，这个在 docstring 里写明了。

---

## 8. 怎么跑

```bash
# 整片审计（不带成片：只看 Plan；带上成片：真量响度/黑场）
.venv/bin/python -m koubo.audit --project 261127-重塑验收2-2892
.venv/bin/python -m koubo.audit --project <id> --json out.json --md out.md
.venv/bin/python -m koubo.audit --plan projects/<id>/plan.json --profile '{"card_max_chars": 34}'

# 关键帧联系表（三选一维度；--source layers 可在整片渲之前跑）
.venv/bin/python -m koubo.frames --project <id> --per card
.venv/bin/python -m koubo.frames --project <id> --per shot --max-frames 12
.venv/bin/python -m koubo.frames --project <id> --per segment --source layers

# 闸门（审计 + 联系表，产物落 <项目>/out/quality/，不合格退 1）
.venv/bin/python scripts/quality_gate.py <id>

# 自检（各一条命令）
.venv/bin/python -m koubo.audit --selftest    # 28/28
.venv/bin/python -m koubo.frames --selftest   # 18/18
```

退出码约定：`audit` / `quality_gate` 通过 0、不通过 1、用法/文件问题 2；
`frames` 出图成功 0、没素材/取帧失败 1。可以直接接在 pipeline 的出片前一步做拦截。

---

## 9. 文件清单

| 路径 | 说明 |
|---|---|
| `koubo/audit.py` | 审计主模块（13 条判据 + 评分 + CLI + `--selftest`） |
| `koubo/frames.py` | 联系表 + review.md（3 维度 × 2 来源 + CLI + `--selftest`） |
| `scripts/quality_gate.py` | 闸门包装（audit + frames 一条命令） |
| `projects/_selftest/audit/` | 自检产物：`selftest.json`、`bad_plan.json` / `good_plan.json` + 两份审计结果、`frames_selftest*`、三个真项目的 `audit_<id>.{json,md}` / `review_<id>/`、`layers_<id>/`、`evidence/` |
| `docs/reports/audit.md` | 本报告 |
