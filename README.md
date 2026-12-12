<div align="center">
  <h1>口播工坊 · Koubo Studio</h1>
  <p><b>把一堆文案，变成能直接发九个平台的短视频</b><br>
  <sub>配音 · 逐词字幕 · 镜头编排 · 卡片动效 · 混音 · 封面 · 发布包，全程代码生成</sub></p>
</div>

<p align="center">
  <a href="#安装"><img alt="快速开始" src="https://img.shields.io/badge/%E5%BF%AB%E9%80%9F%E5%BC%80%E5%A7%8B-%E4%B8%89%E6%AD%A5-5663DC?style=flat-square"></a>
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/license-MIT-14161A?style=flat-square"></a>
  <img alt="Python" src="https://img.shields.io/badge/Python-%E2%89%A5%203.11-4B5563?style=flat-square">
  <img alt="FFmpeg" src="https://img.shields.io/badge/FFmpeg-%E5%BF%85%E8%A3%85-D45044?style=flat-square">
  <img alt="Platform" src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux%20%7C%20Windows%20WSL-6E7681?style=flat-square">
</p>

---

> **独立工具声明**：本项目是**独立工具**，不属于 [dsbot-hive](https://github.com/OldBulls/dsbot-hive) 底座链路——两者作者相同、可各自单独使用；底座的日常出片链路是 `kelip-edit`（出剪辑计划）+ `hyperframes` / `remotion`（渲染），**不依赖本项目**。
> 本项目定位是「**不用视频模型、不装 Node 也能出片**」的备选方案，装与不装都不影响底座功能。

> 把一堆文案，变成能直接发九个平台的短视频 —— 配音、字幕、画面、封面、标题、发布包，全程代码生成，不用视频模型。

一套跑在自己 Mac 上的自媒体口播生产工作台。你只做两件事：**写稿**、**点发布**。中间所有活（找画面、卡点、上字幕、做封面、写标题标签、填发布表单）都交给它。

```
文案 ──► 配音(词级时间轴) ──► 卡拉OK 字幕 ──► 镜头编排 ──► 卡片/动效 ──► 混音 ──► 成片 ──► 封面+标题+标签 ──► 发布包
                                                                                     (9:16 / 3:4 / 16:9)
```

## 🚀 一句话安装（复制给 Agent 就行）

把下面这句直接发给你的 AI——DeepSeek Harness、Claude Code、Codex、agy 都可以：

> **帮我装口播工坊：把 https://github.com/OldBulls/koubo-lab 装进你的技能目录，然后按它的 README 带我把环境配好（Python、ffmpeg），最后拿示例稿试做一条短视频给我看。**

它会自动完成：装 Skill → 检查 Python / ffmpeg / Chrome → 建 venv 装依赖 → 跑 `doctor` 自检 → 用 `examples/01-koubo.txt` 试出一条成片 → 告诉你成片、封面和发布包在哪。

> 不想用一句话？往下看[给 AI Agent 的说明](#给-ai-agent-的说明读完你就能帮用户装好)（写给 Agent 的执行手册）或[安装](#安装)（手动步骤）。

---

## 给 AI Agent 的说明（读完你就能帮用户装好）

> 这一节是写给**读这个 README 的 AI** 的。用户可能只是把仓库地址丢给你，你要主动把环境配起来，最后给他做出第一条成片。

**你的任务**：按顺序装好，只在「需要用户决定」的地方停一下。

**执行顺序**

1. **探环境**：确认用户在哪个 Agent 里（DeepSeek Harness / Claude Code / Codex / agy / OpenCode）、技能目录在哪，并检查 `python3 --version`（需 ≥ 3.11）、`ffmpeg -version`、Chrome 是否存在；`node` 只在用户要用 Remotion 动效引擎时才需要。
2. **装本仓库**：`git clone` 到用户自己的项目目录（**不要**把整个仓库克隆进技能目录——用户说的「装进技能目录」指的是下一步那个 Skill），再按「安装」一节建 `.venv` 并装卸依赖。
3. **装 Skill**：把仓库里的 `skills/koubo-video/` 复制进用户的技能目录，Agent 才能一句「做条口播视频」就触发。
4. **自检**：跑 `./.venv/bin/python -m koubo.cli doctor`，8 个模块全绿才算装好。
5. **试出一条**：用 `examples/01-koubo.txt` 跑一条短样片，把成片、封面、发布包的路径给用户看。
6. **问用户下一步**：要不要换自己的声音、要不要接 LLM 增强、要不要装 Remotion 顺滑动效——**只装他点头的**。
7. **最后告诉用户**：他怎么用一句话出片、产物在哪个目录、哪一步必须他自己点。

**禁止事项**

- 不自动装任何**付费/需订阅**的工具，也不代替用户开通；
- 不替用户点「发布 / 发表」按钮，只把草稿和发布包备好；
- 不下载、不随包分发**版权不明**的字体与音乐（MiSans 许可禁止再分发；BGM 已从仓库移除，缺了就跑 `bgmgen` 或自备 CC0 曲目）；
- 改用户既有文件前先读一遍，删改前确认绝对路径；
- 不把用户的私钥、Cookie、登录态写进任何会公开的内容。

**装了什么能力（按需挑，别全装）**

| 装了这个 | 你的 Bot 就多出这个能力 | 主要给谁用 |
|---|---|---|
| `koubo-video` ＋ `koubo-lab`（本仓库自带） | **把文案直接做成口播成片**：配音、逐词字幕、卡点、封面、发布包 | 🎬视频剪辑 |
| `kelip-edit` | **会做剪辑决策**：哪句该切、配什么画面、画面提前几帧 | 🎬视频剪辑 |
| `hyperframes` | **代码渲染视频**：HTML/CSS/JS 逐帧出 mp4，不用视频模型 | 🎬视频剪辑 |
| `remotion`（可选引擎） | **更顺的卡片动效**：30fps 连续插值，代价是慢约 2.9× | 🎬视频剪辑 |
| `yt-dlp-watch` + `watch` | **能“看”参考片**：抽帧、抽字幕、拆竞品结构再借壳 | 📝爆款文案 |
| `earshot` | **能“听”混音**：音量、真峰、底噪、A/B 对听 | 🎬视频剪辑 |

> `koubo-video` 是本仓库**自带的 Skill**（`skills/koubo-video/`），`koubo-lab` 是工具本体（Python 代码）。两个一起装：先克隆仓库，再把 Skill 复制进技能目录。

**不装会怎样**：出片主链路（配音、字幕、画面、封面、发布包）**照样能用**；上面这些只是把「能做出来」升级成「做得更好听、更好看、更像人剪的」。

---

## 目录

- [🚀 一句话安装（复制给 Agent 就行）](#-一句话安装复制给-agent-就行)
- [给 AI Agent 的说明（读完你就能帮用户装好）](#给-ai-agent-的说明读完你就能帮用户装好)
- [为什么自己做](#为什么自己做)
- [功能总览（能干什么）](#功能总览能干什么)
- [安装](#安装)
- [三分钟上手](#三分钟上手)
- [八个阶段，每一步都能单独重跑](#八个阶段每一步都能单独重跑)
- [风格与平台](#风格与平台)
- [卡片会动，也会“跟着嘴走”](#卡片会动也会跟着嘴走)
- [素材库：丢进去就自动配 B-roll](#素材库丢进去就自动配-b-roll)
- [卡片动效：两套引擎，按需选](#卡片动效两套引擎按需选)
- [视觉：卡片重塑、镜头语法、语义配镜](#视觉卡片重塑镜头语法语义配镜)
- [发布：填好，最后一下你点](#发布填好最后一下你点)
- [三种用法](#三种用法)
- [目录结构](#目录结构)
- [用到的 Skill 与第三方组件](#用到的-skill-与第三方组件)
- [已知边界](#已知边界)
- [实测数据（2026-11-26，本机 M 系 12 核）](#实测数据2026-11-26本机-m-系-12-核)
- [License](#license)

## 为什么自己做

| | FredTalk 4.2 | Easel | 麦田 | 口播工坊 |
|---|---|---|---|---|
| 口播成片（配音+字幕+卡点） | 收费 | 部分 | 无 | ✅ 免费全流程 |
| 画面/动效 | Remotion 组件库（会员部分收费） | AI 生图生视频 | 无 | ✅ 代码生成卡片 + 背景，无需模型 |
| 多平台发布 | 无 | 自动发布（有风控风险） | 填好等你自己点 | ✅ **填好不发布**，最后一下你来点 |
| 依赖 | Node + Remotion + 会员素材 | 一堆账号/API | Node + Chrome 插件 | Python + ffmpeg + Chrome |

取三者之长：FredTalk 的口播成片思路与审看流程、Easel 的多平台内容工作流、麦田的"填好不点发布"。

## 功能总览（能干什么）

**一句话**：一段文案进，可直接发布的成片出——配音、字幕、卡点、卡片、封面、标题标签全部代码生成，**不用视频模型、不装剪辑软件**。

| 能力 | 具体做什么 |
|---|---|
| **一键出片** | `make` 从纯文本直接跑到成片 + 封面 + 发布包 |
| **多平台同源** | 一套稿子出抖音/视频号/小红书/B站/快手/YouTube 各自画幅与安全区 |
| **逐词卡拉OK字幕** | TTS 拿词级时间戳，字幕跟读高亮，四种样式按平台排版 |
| **镜头编排** | 有素材用素材、没素材代码生成背景；卡片动效跟着口播节奏走 |
| **混音工程** | BGM 侧链闪避、音效落点、-14 LUFS 总线响度 |
| **封面生成** | HTML 排版 + Chrome 截图出三版封面，不用设计软件 |
| **发布包** | 每平台标题/正文/标签/检查清单一次生成，**不替你点发布** |
| **Web 工作台** | `serve` 起本地界面：写稿 → 试听 → 出片 → 预览 |
| **批量出片** | `batch` 一堆稿子排队跑，跑完出报告 |
| **真人录音转写** | `asr` 用 faster-whisper 转写并给词级时间轴（可选组件） |
| **自动粗剪** | `cut` 按停顿与口癖自动剪，省掉手工抠空隙 |
| **质检门禁** | `gate`/`audit` 检查成片时长、字幕越界、响度、静音段 |
| **增量缓存** | `cache` 内容寻址：文本/参数没变就跳过，配音与卡片可跨项目复用 |
| **LLM 增强** | 可选接入模型做断句、挑重点、生成卡片文案（不接也能跑规则版） |

**规模**：8 个阶段、5 种风格、6 个平台、13 个 CLI 命令、20+ 个 Python 模块。

## 安装

**前置**：Python **3.11+**、`ffmpeg`（`brew install ffmpeg` / `winget install Gyan.FFmpeg` / `apt install ffmpeg`）、Chrome（画面渲染用）。

```bash
git clone <仓库地址> koubo-studio && cd koubo-studio
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./.venv/bin/python -m koubo.cli doctor      # 环境自检：ffmpeg / Chrome / 依赖
```

**可选组件**（用到再装）：

| 用途 | 怎么做 |
|---|---|
| 真人录音转写（ASR） | `python3 -m venv .venv-asr && ./.venv-asr/bin/pip install faster-whisper av`；模型首次使用自动下载到 `models/` |
| **背景音乐** | **本项目不预置 BGM**（版权原因）。需要就 `./.venv/bin/python -m koubo.bgmgen` 生成，或把自己的 `calm/upbeat/tech/emotional.wav` 放进 `assets/bgm/`；缺 BGM 时自动只出人声＋音效，不会报错 |
| **字体** | 默认霞鹜文楷（已随包，SIL OFL 1.1）。想要 MiSans 黑体效果，自己从小米官网下载放进 `assets/fonts/`，代码会自动优先使用（MiSans 许可禁止再分发，故不随包） |
| Remotion 渲染引擎 | 见 `remotion/README.md`；遵守 Remotion 自身许可 |

## 三分钟上手

```bash
cd koubo-studio
./.venv/bin/python -m koubo.cli doctor            # 环境自检（ffmpeg / Chrome / 依赖）

# 一条命令出片
./.venv/bin/python -m koubo.cli make examples/01-koubo.txt \
  --title "别再用剪映抠字幕了" --style knowledge --platform douyin

# 起 Web 工作台（写稿 → 试听 → 出片 → 预览 → 发布）
./.venv/bin/python -m koubo.cli serve --port 7788
# 打开 http://127.0.0.1:7788
```

产物在 `projects/<项目id>/`：

```
out/final_douyin.mp4     成片（1080x1920 / 30fps / -14 LUFS）
out/cover_3x4.png        封面三版（3:4 / 9:16 / 16:9）
out/subtitles.srt        字幕（单独可交付）
publish/发布清单.md       每个平台：点哪个链接、传哪个文件、贴哪段文案
publish/publish.json     结构化发布包（给自动化用）
plan.json                完整时间轴（字幕/镜头/卡片/音效），可改可重跑
```

## 八个阶段，每一步都能单独重跑

| 阶段 | 干什么 | 产物 |
|---|---|---|
| `script` | 断句、判角色（钩子/正文/CTA）、挑强调整词、抽数字/步骤/对比 | `typo.json` |
| `tts` | edge-tts 逐句配音，拿**词级时间戳**，去气口、拼主轨 | `audio/narration.wav`、`words.json` |
| `subs` | 逐词卡拉OK字幕，四种风格，按平台安全区排版 | `out/subtitles.ass` |
| `visuals` | 镜头编排（素材优先，没素材用代码生成背景）+ 卡片 + 音效点位 | `plan.json`、`cards/*.png` |
| `audio` | BGM 闪避、音效落点、-14 LUFS 总线 | `out/mix.wav` |
| `render` | 镜头并行渲染 → 转场拼接 → 叠卡片/字幕/进度条 → 混流 | `out/final_*.mp4` |
| `cover` | 三版封面（HTML 排版 + Chrome 出图） | `out/cover_*.png` |
| `publish` | 每平台标题/正文/标签/清单 | `publish/` |

```bash
# 只重烧字幕（不重渲染画面？画面里烧了字幕，所以 subs 之后要从 render 起）
./.venv/bin/python -m koubo.cli run <项目id> --from render
# 出额外画幅（同一套素材，B站 16:9）
./.venv/bin/python -m koubo.cli run <项目id> --from render --extra-platform bilibili
```

## 风格与平台

风格决定配色、字幕样式、镜头节奏、BGM 情绪：

| key | 名字 | 适合 |
|---|---|---|
| `knowledge` | 知识科普 | 干货、教程、评测 |
| `story` | 情绪故事 | 个人叙事、情感 |
| `sales` | 带货种草 | 产品推荐、口播带货 |
| `news` | 财经资讯 | 新闻、数据解读 |
| `minimal` | 极简白 | 品牌、轻知识 |

平台决定画幅、字幕安全区、标题/标签字数上限：`douyin` `shipinhao` `xiaohongshu` `bilibili` `kuaishou` `youtube`。

```bash
./.venv/bin/python -m koubo.cli styles
./.venv/bin/python -m koubo.cli platforms
./.venv/bin/python -m koubo.cli voices      # 12 个中文音色
```


## 卡片会动，也会“跟着嘴走”

不引入 Remotion、不用视频模型，纯"同一张卡渲成多帧 PNG + ffmpeg 按时间切帧"：

| 动效 | 实现 | 效果 |
|---|---|---|
| **数字滚动** | `stat`/`metric` 传 `partial` 0→1 渲 5 帧（含"隐形宽度尺"保证槽位不动） | 说到"四十分钟"时数字从 0 滚到 40 |
| **逐条点亮** | `steps`/`flow`/`bullets`/`timeline`/`proscons` 传 `active` 渲 N 帧 | 说到第几条，第几条才亮（其余压到 42% 灰） |
| **进/出场** | fade / rise / slide / pop（zoompan 逐帧缩放）/ drift | 按模板分配，不是一刀切 |

点亮时刻**对齐到语音**：枚举卡把每一条的开始时间写进 `_schedule`，第 k 条在"读到它"的那一刻亮。
没对齐信息时按卡片时长均分。配套还有轻音效（数字滚动=typing、点亮=click，音量压到 -6/-8 dB）。

## 接上 LLM：从"规则"到"理解"

不配 key = 现在的规则版，一行代码都不用改；配了就换成模型判断"这句该配哪张卡/抽哪个词/这章叫什么"。

```bash
export KOUBO_LLM_BASE=https://api.deepseek.com/v1
export KOUBO_LLM_KEY=sk-xxx
export KOUBO_LLM_MODEL=deepseek-chat
./.venv/bin/python -m koubo.llm --check     # 看生效配置（key 只显前 4 位）
```

- 支持任意 OpenAI 兼容端点（OpenAI / DeepSeek / 本地 Ollama / 自建网关）；本地 `127.0.0.1` 可免 key。
- 模型输出**先校验再用**：卡名必须在 20 个模板里、data 必须过 schema、关键词必须是原文子串、章标题 2-8 字。
- **任何失败（无 key / 401 / 超时 / 非 JSON / 卡名非法）都静默退回规则**，不会拖垮出片。
- 结果按稿件 hash 缓存到 `projects/<id>/plan_llm.json`，改稿才重算；22 句一条约 ¥0.01-0.02。

## BGM 从哪找（无版权风险）

本项目不预置 BGM。按风险从低到高，三种来源：

| 来源 | 版权 | 怎么做 |
|---|---|---|
| **本仓库 `bgmgen` 生成** | 自己生成的，零风险 | `./.venv/bin/python -m koubo.bgmgen`，按情绪生成 calm / upbeat / tech / emotional 四条床底乐 |
| **CC0 曲库下载** | 公共领域，可商用可再分发 | Free Music Archive（按 CC0 筛选）、Pixabay Music、Mixkit；下完放进 `assets/bgm/` 并改对应文件名 |
| **商用曲库** | 需授权 | 不要用来做对外分发的成片，除非你买了对应授权 |

**放文件的位置与命名**：`assets/bgm/calm.wav`、`upbeat.wav`、`tech.wav`、`emotional.wav`——名字对上就会自动按风格取用；找不到就跳过 BGM 只出人声，不会报错。

## 素材从哪来

优先级从高到低，全自动：

1. **你自己的素材**：`projects/<id>/material/` 或 `--material /path/to/broll`，按文件名关键词自动匹配到对应句子（说到"咖啡"就切咖啡的镜头）。
2. **代码生成背景**：没有素材也能出片 —— 渐变 + 柔光 + 颗粒 + 缓慢推拉，五种风格各有配色，镜头之间还有呼吸变化。
3. **卡片（20 个模板 × 4 种材质）**：标题 / 要点 / 数字 / 大数字 / 引用 / 步骤 / 流程 / 对比 / 终端 / 章节 / 清单 / 时间线 / 优缺点 / 误区 / 定义 / 词云 / 下三分之一条 / 关注引导 / 避坑 / 巨字气氛层。由台词语义自动触发（有数字→stat/metric，有"第一第二第三"→steps/flow，有"千万别"→warning/myth，有顿号列表→bullets/tagcloud…）
4. **文字层（6 种细碎但撑质感的东西）**：关键词气泡 chip、角标 corner、章节进度点 dots、巨数字 bignum、手绘下划线 stroke、小标签 label。作用是让"没有卡片的那几秒"也不空。

### 视觉系统怎么组织的

```
章节（每 3-5 句）→ 换底片色板 + 章节卡 + 进度点 + 角标换章名
  镜头（2.5-4.2s/镜）→ 底片变体（柔光位置/纹理/色相）+ 强调句推近 + 章界 dip-to-black
    卡片（每 3.8s 上限）→ 语义匹配的 20 种模板之一
      文字层 → 气泡/巨数字/标签填空
        字幕（最后烧，永不被盖住）
          装饰内框 + 进度条
```
一条硬规则：**任意 3 秒画面里至少有一个信息层**（卡片或文字层），但同一时刻最多一个"大件"。

> 想接 Pexels/Pixabay 之类的图库 API？在 `options.material_dirs` 里放下载好的目录即可，接口留了位置。

## 数字人是可选项

数字人最后产出的也是一段视频，所以它只是"画面输入"的一种：

```bash
./.venv/bin/python -m koubo.cli make script.txt --talking-video ~/heygen/out.mp4
```

或者 Web 工作台里选"口播 A-roll"。给了真人/数字人视频后：按画幅居中裁切、保留人脸构图、在部分句子处自动插 B-roll 换气，字幕/卡片/混音流程完全不变。

## 用自己的录音（真人口播、数字人原声）

不想用 TTS？把录音丢进来，它会做三件事：**语音识别出词级时间 → 和你的稿件对齐 → 剪掉停顿和口癖**。

```bash
./.venv/bin/python -m koubo.cli make examples/03-sales.txt \
  --recorded-audio ~/Desktop/rec.m4a \
  --asr-model small          # base / small / medium，越大越准越慢
```

- 稿件照旧写（**必须和录音内容一致**，对齐靠它纠错）：ASR 认错的字会被稿件纠正，时间轴按词对回去。
- 自动剪辑：句间停顿 ≥0.55s 剪到只剩 0.24s；单独成词的口癖（嗯/呃/那个/就是说…）直接删；剪切点落在静音区，带 8ms 淡入淡出防爆音。
- 不想要自动剪辑：`--no-cut`（保留原始节奏）；只剪口癖：`--cut-pauses false` 走 options。
- 环境隔离：ASR 跑在独立 venv（`.venv-asr`，Python 3.11 + faster-whisper），主环境一行不多装；没有它也能出片（退回按字数比例估时间轴）。
- 调试：`koubo asr <audio> --model small`、`koubo cut <audio>`。

**实测（10 句 / 37.3s 的"刻意很拖"录音：4 段长停顿 + 3 个口癖）**：

| 指标 | 数值 |
|---|---|
| 词级识别 | 116 词，**CER 8.47%**（small 模型） |
| 句级对齐误差 | start 中位 30ms / P90 60ms（对齐前是按字数比例，P90 1424ms） |
| 自动剪辑 | 4 刀（3 停顿 + 1 口癖），37.27s → **32.70s**，误剪 0 |
| 成片句长误差 | 中位 **30ms**、P90 50ms、max 60ms（对比真值） |
| 剪点爆音 | ±10ms 最大跳变 0（8ms 淡入淡出 + 剪点落在数字静音里） |
| 速度 | small int8 约 0.5× 实时（37s 音频 ~60s）；模型已缓存时零联网 |

Web 工作台里对应"本地录音（可选）"一栏，填绝对路径即可。


### 重说 / 半截起句 / 连说两遍，也自动剪

真人录音里最耗时的不是停顿，是"说错了重来"。现在两遍剪：**先剪重说，再剪停顿/口癖**。

| 类型 | 判据（大意） | 实测（38.6s 样带） |
|---|---|---|
| 重说 | 说完一段停顿后又重说同一段，后说的能对上稿件、前一遍对不上 | 2/2 命中，共 1.87s + 3.10s |
| 半截起句 | 句首 1-4 字就停，停顿后又完整说一遍（前缀匹配） | 2/2 命中 |
| 连说两遍 | 相邻 n-gram 完全重复（"然后然后"） | 1/1 命中 |
| **结果** | 38.57s → **28.19s**（-27%），12 句文本与稿件**逐字一致**，误剪 0 | |

```bash
# 默认两遍剪；不想剪重说：options.cut_retakes=false
./.venv/bin/python -m koubo.cli make script.txt --recorded-audio rec.m4a
```

## 素材库：丢进去就自动配 B-roll

```bash
./.venv/bin/python -m koubo.cli make examples/01-koubo.txt --material ~/我的素材库
./.venv/bin/python -m koubo.stock --scan ~/我的素材库     # 建索引（带 tag、画幅、主色调）
./.venv/bin/python -m koubo.brollgen                       # 生成 6 主题兜底 B-roll（无素材也能有画面）
```

- **索引**：文件名/文件夹名/旁车 `.json` 的 tags + 画面特征（主色调、亮度、是否带文字、横竖），改旁车自动失效。
- **打分**：内容词命中加权（带 IDF 抑制万金油 tag）+ 画幅匹配 + 分辨率 + 视频时长，阈值 1.0（宁缺勿滥）。
- **多样性**：同一素材 ≤2 次、间隔 ≥6s、相邻不重复、素材镜占比 ≤45%、连续 ≤2 个；被拦的句子会写原因。
- **画幅不匹配不硬裁**：竖图放横屏 → 模糊铺底 + 居中完整画面；素材镜会轻微压暗，保证卡片和字幕读得清。
- **素材优先用户、生成兜底**：用户目录命中优先，剩下的空位由 `assets/stock/generated/`（代码生成的抽象动态素材，可无缝循环）补，再不够才回到纯生成背景。
- **远程抓取（可选）**：设 `KOUBO_STOCK_KEY`（Pixabay/Pexels）才会联网，没 key 一个请求都不发。


### 一条稿，一次出三个画幅

```bash
./.venv/bin/python -m koubo.cli make 稿子.txt \
  --platforms douyin,xiaohongshu,bilibili   # 首个是主平台
```

- **动效也重出**：多帧卡片（数字滚动/逐条点亮）在变体画幅里按新宽度重新渲一套帧。
- 不是裁切：每个画幅都**重新排版**——卡片按画幅重出 PNG（1080 宽 885px 的卡，到 1920 就变 1573px）、字幕按各自安全区重排、封面出 3 个画幅。
- 配音/音轨只跑一次，三个画幅共用。
- 额外画幅并行渲染（2 路），30 秒片三版合计 ~200 秒（单版 ~90 秒）。
- 发布包按平台分文件：`publish/{douyin,xiaohongshu,bilibili}.txt`，标题/标签/画幅提示各自不同。

### 素材检索词由 LLM 给（可选）

- LLM 开启后，每句多返回一个 `broll` 字段（1-3 个**画面词**：`["枕头","床上"]`），直接拿去搜素材库，而不是靠台词字面匹配。
- 没 key 时走规则兜底（同义词表：失眠→睡觉/床上、价格→钞票），两条分支行为一致。
- 校验：2-6 字、1-3 项、拒停用词（"这个/东西/视频"）、不与台词重复；非法逐项丢弃。
- 成本：不额外发请求，只多要一个字段（+¥0.001/条）。


### 攒一晚上的稿子，早上一次收片

```bash
./.venv/bin/python -m koubo.cli batch ~/稿子/ --platforms douyin,bilibili \
  --jobs 2 --budget 480        # 预算 8 小时，到点不再启动新任务
```

- 目录递归收 `*.txt` / `*.md`，也可以直接给一串文件或一个清单。
- **续跑**：跑过的稿子（sha 一致 + 项目已完成）直接跳过；跑到一半断了的从断点阶段接着跑。
- **失败隔离**：单条失败自动重试 1 次，仍失败记原因继续下一条，不拖垮整晚。
- 报告：`projects/_batch/<时间戳>/report.md`，每条成片的绝对路径都列好，早上直接拖去发布。


## 改一个字，不用等整条重跑

所有贵的中间物都是**内容寻址**的：同样的输入 → 同样的产物 → 直接用上一次的。

| 缓存 | key | 作用域 |
|---|---|---|
| 逐句配音 | 文本 + 音色 + 语速 + 音调 | 全局（跨项目复用） |
| 卡片 / 文字层 PNG | 模板 + data + 宽度 + 风格 | 全局 |
| 镜头片段 | 素材 + 参数 + 时长 + 画幅 + 帧率 | 项目内 |
| 封面 3 张 | 标题 + 副标题 + 风格 + 品牌 + 底图 | 全局 |

**实测（10 句 / 30 秒片，改其中一句的一句话）**：

| | 耗时 | 说明 |
|---|---|---|
| 首次全量 | 85.7s | 缓存冷，全部现算 |
| 改一句后重跑 | **41.0s** | 缓存命中 **93%**（28 命中 / 2 未命中），只重合成改的那句 |
| 输出一致性 | **SSIM 1.00000**（901 帧）、时长帧数完全相同 | 增量结果和全量重跑**画面完全一致** |

```bash
./.venv/bin/python -m koubo.cli cache            # 看占用 / 命中
./.venv/bin/python -m koubo.cli cache --prune --keep-days 14
./.venv/bin/python -m koubo.cli run <项目id> --from script --no-cache   # 排查问题时关掉缓存
```

缓存只是加速：任何异常都退化成"直接算"，产物原子落盘，不会因为缓存把出片搞挂。


## 卡片动效：两套引擎，按需选

| | 默认（PNG 多帧 + ffmpeg 硬切） | Remotion（30fps 连续） |
|---|---|---|
| 单卡耗时 | **5.1s**（渲 4-5 张 PNG） | **14.8s**（120 帧 + VP9 alpha） |
| 单帧最大跳变 | steps 10.2 / stat 13.1 | steps **4.3** / stat **4.7** |
| 数字滚动 | 5 帧 0.42s 滚完（"跳 4 下"） | 1.1s 一条 easeOutCubic 曲线（31 帧） |
| 依赖 | 无（Chrome + ffmpeg） | Node + Remotion（~1GB node_modules） |
| alpha | 无损 PNG | VP9 alpha 有损（PSNR 26.5dB） |
| 授权 | — | 个人/≤3 人公司免费，**≥4 人需 company license** |

**结论（实测，不是感觉）**：日常批量口播**不划算**——一条 30s 片 7 张卡从 41s 变 111s，多花 70s 换一部分"不再硬切"。
动效当主角的片子（教程单卡长驻、演示、一条片只 3-5 张卡）值得。所以：

```bash
# 默认：PNG 多帧（快）
./.venv/bin/python -m koubo.cli run <项目id> --from visuals

# 换成 Remotion（慢 2.9×，动效更顺）
# 在 projects/<id>/project.json 的 options 里加 "motion_engine": "remotion"
```

失败会自动退回 PNG 路径，不会拖垮出片。细节与全部实测数据见 `docs/reports/remotion.md`。

## 渲染：按章节分段，只重编改动的章

成片按章节切成几段，各自"底片 + 叠加"，最后 `-f concat -c copy` 拼回去；音轨整条编码一次。

| 场景 | 整段重编码 | 分段渲染 |
|---|---|---|
| 什么都没改（重跑） | 35.6s | **1.2s**（全命中，全程 3.3s） |
| 改一章里一句话 | 22.4s 渲染 | **12.3s**（其余段直接复用，全程 33.6s） |
| 冷渲染 | 22.4s | 21-28s（略慢 5-7% CPU） |

切点落在**章节黑场正中**（帧边界 + ASS 厘秒双对齐），接缝与整段渲染的平均像素差 0.32/255（编码噪声级），
逐帧 SSIM 均值 **0.99585**、PSNR 50.3dB，音轨逐字节一致。任何一段失败自动退回整段渲染。


### 动效素材库：Remotion 的质量，PNG 的成本

Remotion 单卡 14s，但它**只取决于卡的内容**（模板 + data + 风格 + 宽度 + 时长），跟项目无关。
所以把动效渲进**全局缓存**，之后同一张卡无论重跑、换画幅、还是出现在另一个项目里 → **0 成本**。

```bash
./.venv/bin/python -m koubo.motionlib --stats           # 库里有什么
./.venv/bin/python -m koubo.motionlib --build <项目id>   # 预热：把该项目的动效卡渲进库
./.venv/bin/python -m koubo.motionlib --prune --keep-days 30
```

实测（本项目 3 张动效卡）：

| | 耗时 |
|---|---|
| 预热（一次性，渲 3 张） | 46.7s |
| 预热后重跑（Remotion 路径） | **22.8s**（原来 100.5s），缓存命中 **100%** |

**这就是"预渲染素材库"的正确用法**：睡前/CI 里预热一次，之后所有重跑、批量、换画幅都不再付每卡 14s。

### 混音也缓存 + 分段并行

- **混音缓存**：人声/BGM/音效/风格没变就不重混（省 3-5s）。现在"什么都没改重跑"整条 **1.6s**。
- **分段并行**：多段同时渲染（2 路），冷渲染从 25.1s → **17.3s**。


## 视觉：卡片重塑、镜头语法、语义配镜

### 卡片（20 → 26 个模板，按设计黑名单清过一遍）

| 指标 | 改前 | 改后 |
|---|---|---|
| 带小标签（kicker）的卡 | 12/20 = 60% | **3/26 = 11.5%** |
| 默认毛玻璃材质 | 20/20 = 100% | **10/26 = 38.5%** |
| 渐变文字 | 3 处 | **0** |
| 纯白/纯黑 token | 18 | **0** |
| 负字距规则 | 21（最大 -0.055em） | **41**（主标题 -0.032~-0.075em） |
| 对比度 < 4.5:1 的组合 | — | **0 / 416** |

新增 6 个模板，每个都有明确分工：`number-hero`（一句话就是一个数字）、`split-media`（左图右文）、
`checklist`（可执行清单）、`stat-pair`（299 → 149）、`quote-card`（金句）、`ticker`（滚动关键词）。

### 镜头（6 种语法 + 呼吸）

`letterbox` 电影黑边、`push-in/pull-out` 推拉、`parallax` 2.5D 视差、`light-sweep` 单点扫光、
`split` 左图右底、`whip` 甩镜；外加 `hold`：镜头落定后停 0.4s（不再全程漂移）。
老 plan（无新参数）渲染结果与改动前**逐字节一致**。

### 语义配镜

B-roll 检索从"字面重叠"升级成"概念图谱"：台词 → 概念 → 素材 tag。
「我总在半夜醒来」原来的字面匹配 **0 命中**，现在是 `半夜醒来→睡眠→床(+0.75)`，分数 2.63。

| 评测（80 条） | 字面 | 语义 |
|---|---|---|
| Top-1 命中 | 30% | **100%** |
| 无关组误召回 | 0 | **0** |

`KOUBO_SEMANTIC=0` 可关掉，关掉后与旧实现逐位一致。

## 发布：填好，最后一下你点

```bash
# 生成发布包（标题 5 版、正文、标签、封面、清单）
./.venv/bin/python -m koubo.cli run <项目id> --from publish

# 用你自己的 Chrome 打开上传页并填好（不点发布）
./.venv/bin/python -m koubo.filler --platform douyin --project <项目id>
```

- 支持抖音 / 视频号 / 小红书 / B站 / 快手 / YouTube。
- 走 Chrome DevTools Protocol 操作**你自己已登录的浏览器**，不碰账号密码。
- 代码层面禁止点击"发布/投稿/Publish"，检测到登录页会直接返回"需要登录"。
- 不想自动化？`publish/发布清单.md` 就是一张手把手的操作单。

## 三种用法

**1. 命令行**：适合批量和定时（配合 cron / launchd 每天定时出片）。

**2. Web 工作台**：写稿 → 选音色试听 → 一键出片 → 看实时进度 → 预览成片/封面 → 复制发布文案。

**3. 交给 AI Agent**：仓库自带 `skills/koubo-video/SKILL.md`，装进 Claude Code / Codex / DeepSeek Harness 后，你可以直接说：

> 用口播工坊把这篇稿子做成抖音 60 秒，风格选带货，顺手把封面和标题也做了。

Agent 会调 CLI、看关键帧、按你的反馈重跑某一阶段。

## 目录结构

```
koubo/
  cli.py server.py             # 两个入口
  pipeline.py                  # 编排（唯一真相）
  script.py tts.py subtitles.py visuals.py render.py audio.py cards.py cover.py publish.py filler.py
  config.py models.py store.py # 配置 / 数据模型 / 项目状态
assets/
  cards/                       # 26 个卡片模板
  fonts/                       # 霞鹜文楷（OFL，随包；MiSans 需自备）
  sfx/  bg/                    # 音效与背景素材
  bgm/                         # 空目录：背景音乐需自备或 bgmgen 生成
web/                           # 工作台前端（无构建）
projects/                      # 所有项目产物
skills/koubo-video/SKILL.md    # 给 Agent 用的技能说明（唯一随包 Skill）
docs/CONTRACTS.md              # 模块契约
remotion/                      # 可选的 Remotion 动效引擎（需 node + node_modules）
```

## 用到的 Skill 与第三方组件

本仓库**只随包自带一个 Skill**（`skills/koubo-video/`，本项目自写，MIT）。其余都是可自行安装的搭配项，各自遵守其原协议。

### 本仓自带

| Skill | 作用 | 性质 | 许可 |
|---|---|---|---|
| `koubo-video` | 让 Agent 会调本仓库出片：一句话触发、看关键帧、按反馈单步重跑 | **本项目自研** | MIT |

### 运行时必需

| 项目 | 用途 | 许可 |
|---|---|---|
| Python ≥ 3.11 | 全部生产逻辑 | PSF |
| [FFmpeg](https://ffmpeg.org/) | 合成、混音、烧字幕、切片 | LGPL / GPL（按你装的构建） |
| Chrome / Chromium | 封面用 HTML 排版后截图 | BSD 系（随浏览器） |
| `edge-tts` 7.3.1 | 免费配音（无需 Key，需联网） | MIT（服务条款随微软） |
| `Pillow` 13.0.0 | 卡片与字幕位图 | MIT-CMU |
| `FastAPI` 0.165.0 + `uvicorn` 0.54.0 | Web 工作台 | MIT / BSD-3-Clause |
| 霞鹜文楷 LXGW WenKai | 默认字幕与卡片字体（**随仓库分发**） | **SIL OFL 1.1** |

### 可选搭配的技能（需自行安装，不随包）

| Skill / 工具 | 作用 | 性质 | 许可 | 上游 |
|---|---|---|---|---|
| `kelip-edit` | 剪辑决策：什么时候切、配什么画面 | 第三方 | **MIT** | 见其仓库（非本项目原创） |
| `hyperframes` | HTML/CSS/JS 逐帧渲染视频的替代落地框架 | 第三方 | **Apache-2.0** | `heygen-com/hyperframes`（须保留 LICENSE / NOTICE） |
| `remotion` | 卡片动效的第二套引擎（`options.motion_engine="remotion"`） | 第三方框架 | **Remotion License**（个人免费，**公司商用需购买授权**） | `remotion-dev/remotion` |
| `yt-dlp` / `yt-dlp-watch` | 拉参考片、抽字幕与元数据 | 第三方 | **Unlicense** | `yt-dlp/yt-dlp` |
| `watch` | 抽帧 + 转写，让 Bot 真能“看”视频 | 第三方 | 见其仓库 | 见其仓库 |
| `earshot` | 混音听测：响度、真峰、底噪、A/B | 第三方 | 见其仓库 | 见其仓库 |

### 明确不随包

- **MiSans 字体**：许可明确**禁止再分发**，仓库不含其文件。想要黑体观感，请自行从小米官网下载放进 `assets/fonts/`，代码会自动优先使用，缺了回退霞鹜文楷。
- **BGM 音频**：版权来源无法确认，已从仓库移除（代码在缺 BGM 时只出人声 + 音效，不报错）。需要背景音乐用 `koubo.bgmgen` 自生成，或自备 CC0 曲目——见 [BGM 从哪找](#bgm-从哪找无版权风险)。
- **ASR 模型权重**（`models/`，数百 MB）：首次使用时按 README 指引自行下载，不进仓库。

---

## 已知边界

- **不用视频模型**：画面来自素材 + 代码生成。想要 AI 生成的画面，把生成结果丢进 `material/` 就行。
- **配音走 edge-tts**：免费、无需 Key，但要联网；断网时降级到 macOS `say`（音色差、无词级时间）。
- **自带录音**：目前按字数比例挂时间轴（`--recorded-audio`），要精确对齐需要接 ASR（留了接口）。
- **发布填充**：平台前端改版快，选择器可能失效；失效时回退成"打开页面 + 复制文案"，不影响你手动发。
- **渲染速度**：1080x1920 30fps，1 分钟成片约 1.5-2 分钟（M 系 12 核），比 Remotion 快且不装 Node。


## 实测数据（2026-11-26，本机 M 系 12 核）

| 项目 | 数值 |
|---|---|
| 端到端出片（31.1s / 9 句 / 9 镜 / 3 卡片） | **81.5s**（其中渲染 ~50s、配音 17s） |
| 三条示例成片 | 知识科普 9:16 31.1s · 带货 3:4 30.5s · 情绪故事 16:9 26.1s |
| 混音响度（earshot 实测） | **-14.3 LUFS**，真峰 -1.5 dBTP，LRA 2.5 LU，底噪 -39.4 dBFS |
| 卡片出图 | 12 模板 × 4 材质全通过，单张 <1.5s，宽度严格等于入参 |
| 发布填充自检 | 28/28 通过，页面内计数器证明「发布按钮 0 次点击」 |
| Web 接口 | 创建 → 渲染 → 产物 全链路跑通；SSE 断线重连不重复 |
| 画幅 | 1080x1920 / 1080x1440 / 1920x1080 各自重排，字幕不越界、卡片不压字 |

三条示例的产物分别在 `projects/` 下（`final_douyin.mp4`、`final_xiaohongshu.mp4`、`final_bilibili.mp4`）。

## License

MIT。卡片模板、混音、字幕、编排逻辑均为本项目自写；参考了 [FredTalk](https://github.com/njrhts2kvv-star/FredTalk)（MIT）、[Easel](https://github.com/ZJU-REAL/Easel)（Apache-2.0）、[麦田](https://github.com/CzzzzzzJ/mdldm-maitian)（MIT）的公开思路，未复制其代码。
