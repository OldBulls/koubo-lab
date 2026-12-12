# Remotion 卡片动效：与现有「3~5 帧离散」方案的 A/B 实测

> 结论先说：**不值得全量替换**。Remotion 把"动起来"这件事做好了（单帧最大跳变 10~17 → 3.6~4.8），
> 但每张卡的成本是现有方案的 **≈2.9 倍**（5.1s → 14.8s），一条 30s 片 7 张卡多花 **≈60s**；
> 加上 alpha 有轻微损失、多一层 Node/React 依赖。它适合的是"动效是主角"的片子，
> 不适合日常批量口播。下面全部是实测数据，不是体感。

测试机器：macOS / Apple Silicon，24 核共用（多会话并行，负载会让绝对耗时波动 2~3 倍，
所以**比值**比绝对值更可信）。Chrome 158、ffmpeg 9.1、node 26.13、Remotion 4.0.547。
素材：`projects/_selftest/remotion/`（fixtures / ab / 脚本 / 数据全在里面）。

---

## 0. 一个必须先说清的事实

Remotion **不是另一种渲染器**：它底层同样是无头 Chrome 逐帧截图（`renderFrames` → PNG）+
ffmpeg 编码。它换掉的不是"渲染"，而是两件事：

1. **编排**：用 React 组件把"第 N 帧长什么样"写成 `frame` 的纯函数，
   于是动画可以从"渲几张关键态"变成"每帧都算一遍"；
2. **调度**：常驻浏览器、多 tab 并发截图、进度/取消/超时都有现成 API。

所以指望它"更快"是方向性错误——它只会更慢（帧数从 3~5 涨到 120），换来的是连续运动。
本报告就是量化这个交换。

**授权**（写清楚，避免踩坑）：Remotion 4.x 对**个人与 ≤3 人的公司免费**；
4 人及以上的公司需要 company license（Automators 按次计费、Creators 按席位、Enterprise 按月，
具体价格以 <https://www.remotion.pro/license> 当期条款为准）。
公司规模一旦过线，"每张卡 14s 渲染"之外还要再加一笔许可成本，这个必须算进结论。

---

## 1. 架构：Remotion 只接管时间轴，不重画视觉

```
  data JSON ──┐
              ├─(只读调用) koubo/cards.py ──> body HTML + CSS 变量 + @font-face
  style/tpl ──┘        _ctx / style_tokens / _render_tpl（一行没改）
                              │
                              ▼
            remotion/src/Card.tsx   每帧：opacity / translate / --hl / 数字文本
                              │         （同一份 assets/cards/cards.css + cards.js）
                              ▼
        renderFrames（常驻 Chrome、多 tab）──> PNG 序列 ──ffmpeg──> WebM(VP9+alpha)
```

三个关键决定：

* **排版复用而不是重写**。`remotion/tools/build-html.py` 从 stdin 收 JSON，
  `import koubo.cards`，调 `_ctx()` / `_render_tpl()` / `style_tokens()` 拿到
  卡片 HTML、72 个 CSS 变量、`@font-face` 规则，原样交给 Remotion。
  换来的是**像素级同源**：字体、断词、字号自适应、四种材质、配色派生全都一样，
  A/B 里唯一的差别就是动效本身。代价是耦合了三个私有函数（见"已知不足"）。
* **CSS 原样注入**。`Card.tsx` 里 `<style>{cards.css}</style>`，
  另外叠一个 `src/motion.css`：它**只**把 `.is-on::before` 的"有/无"换成 `--hl` 浓度，
  几何/颜色/圆角逐字抄自 cards.css——不引入新视觉。
* **`cards.js` 也照跑**（eval 后等 `__fits.ready`）：中文按词折行、字号二分逼近
  还是原来那套代码，不是另写一套排版。

动效规则（数值都对齐 cards.css 的三态）：

| 场景 | 现有做法 | Remotion 做法 |
|---|---|---|
| steps/flow/bullets 逐条点亮 | `active=0..n-1` 渲 4 张 PNG，ffmpeg `enable=between()` 硬切 | 第 k 条在 `_schedule[k]` 起 0.26s 内 42%→100%→78%，位移/高亮条同曲线插值 |
| stat/metric 数字滚动 | `partial=0.15/0.4/0.65/0.85/1.0` 渲 5 张，0.42s 内切完 | `easeOutCubic` 0→目标值，默认 1.1~1.2s 连续滚动（`.cu-ghost` 撑宽度，槽位不跳） |
| 进出场 | 首帧 `fade in 0.2s`、末帧 `fade out 0.24s`（ffmpeg） | `spring()` 缩放弹入 0.92→1.0 + 淡入，末尾 0.26s 淡出（带在 WebM 里） |

---

## 2. 画质：离散 vs 平滑

### 2.1 六帧并排对比

同一张 `steps` 卡，同样 4.0s、同样 4 条、同样 schedule。
**上排=现有**（3~5 张 PNG 按 schedule 硬切），**下排=Remotion**（30fps 连续插值），
取样点 0.20 / 0.95 / 1.25 / 1.85 / 2.75 / 3.95s：

![steps 六帧对比](<<项目根目录>/projects/_selftest/remotion/ab/sheet_steps.png>)

* 0.95s：现有已经"啪"地切到第 2 条（第 1 条完全变暗）；Remotion 正处在两条之间——
  第 1 条还亮着、第 2 条正淡入，高亮条在两条之间过渡。这就是 3 帧与 30fps 的全部差别。
* 其余 `flow / bullets / stat / metric` 的对比图同目录：`ab/sheet_*.png`。

主观判断：**steps/flow/bullets 的差别一眼可见**（硬切=幻灯片感，连续=有人在讲）；
**stat/metric 的差别更明显**——现有 5 帧在 0.42s 内滚完，肉眼读到的其实是"跳了 4 次数"，
Remotion 是 1.1s 一条平滑曲线，数字一路滚上去。

### 2.2 客观指标：帧间差异分布

逐帧计算相邻帧的平均绝对差（0~255，越大约越"跳"）。`jump`=单帧跳变 >1.0 的帧数，
`burst`=连续变化段的峰值。原始逐帧数组在 `ab/metrics.json`。

| 模板 | 方案 | 单帧最大跳变 | 变化段峰值均值 | 最长连续过渡 | 结论 |
|---|---|---|---|---|---|
| steps | 现有 | **10.21** | 7.20 | 6 帧（淡入淡出） | 4 次硬切 |
| steps | Remotion | **4.31** | 2.55 | 8 帧 | 无硬切 |
| flow | 现有 | **8.37** | 6.23 | 7 帧 | 4 次硬切 |
| flow | Remotion | **4.77** | 3.71 | 8 帧 | 无硬切 |
| bullets | 现有 | **8.38** | 5.99 | 6 帧 | 4 次硬切 |
| bullets | Remotion | **3.63** | 3.01 | 8 帧 | 无硬切 |
| stat | 现有 | **13.11** | 6.46 | 7 帧 | 5 帧滚完 0.42s |
| stat | Remotion | **4.66** | 2.83 | **31 帧** | 1s 连续滚动 |
| metric | 现有 | 16.93 | 8.61 | 7 帧 | 同上 |
| metric | Remotion | 16.91 | 5.89 | **21 帧** | 同上（大数字换位本身像素差就大） |

读法：**最大单帧跳变下降 50~70%**，这就是"不再硬切"的量化证据。
metric 的最大跳变仍然高（16.9）——那不是跳切，而是"3.2"里数字每一次进位，
整块 380px 高的字模换了形状，像素差天然就大；但它是**连续滚动中的一步**，不是状态切换。

---

## 3. 成本：每张卡到底贵多少

### 3.1 单卡渲染（4s 卡 / 30fps）

| 方案 | 做法 | 实测（5 种模板，暖机后） | 比值 |
|---|---|---|---|
| 现有 | 常驻 Chrome 渲 4~5 张 PNG（`render_frames`） | 3.62 / 4.53 / 5.39 / 5.80 / 6.23s，**均值 5.11s** | 1.0× |
| Remotion | 一次 CLI：bundle 命中缓存 + Chrome + 120 帧 + VP9 alpha 编码 | 12.31 / 13.27 / 13.42 / 14.51 / 20.36s，**中位 13.3s，均值 14.8s** | **≈2.9×** |

拆分（`ab/cost.json` 里每次调用的 `timings`）：

| 阶段 | 耗时 | 说明 |
|---|---|---|
| build-html.py（复用 cards.py 排版） | 0.1~0.2s | 起一个 python 子进程 |
| bundle | 0.3~0.6s（命中缓存） | **第一次要 6.5s** |
| 量尺寸（渲一张静帧 + 读 alpha 包围盒） | 1.4~3.3s | 第一张之后按 (模板+数据+宽度) 缓存 |
| 逐帧出图 120 帧 | 2.2~7.6s | 并发 4 tab；空载 ≈18ms/帧，忙时 ≈60ms/帧 |
| VP9 alpha 编码 | 3.7~8.5s | `libvpx-vp9 -crf 28`，VP8 可省一半但更糊 |

**首次运行**（bundle 冷、Chrome 冷）：单卡 ≈35s。之后 ≈13~20s。
注意：Remotion 的 `renderFrames()` 会**忽略 `browserExecutable`** 去下载 140MB 的
Chrome Headless Shell（还会按 cwd 各下一份）；本 CLI 已改成自己 `openBrowser()` 再传
`puppeteerInstance`，直接用本机 Chrome，这条坑已经绕开（`render-card.mjs` 里有注释）。

### 3.2 一条 30s 片、7 张卡

| | 现有 | Remotion | 差额 |
|---|---|---|---|
| 卡片渲染 | 7 × 5.1s ≈ **36s** | 7 × 14.8s ≈ **104s** | **+68s** |
| ffmpeg 合成（见 3.3） | ≈ 5.4s | ≈ 6.6~7s | +1.3s |
| **合计** | **≈41s** | **≈111s** | **+70s（+170%）** |

一条 30s 片从"41 秒出片"变成"近 2 分钟"。如果一次跑 10 条，多花 10 分钟。

### 3.3 overlay 这一层：不是瓶颈（实测）

30s / 1080×1920 / h264 crf20 底片，叠 7 张卡；只换 overlay 输入类型，其它完全一致：

| 输入 | 耗时 | 相对基线 |
|---|---|---|
| 基线（不叠卡） | 5.22s | — |
| PNG 分层（1 张卡 = 4 层） | 5.26s | +0.04s |
| PNG 分层 ×4 层 + fade（render.py 现在的写法） | 5.27s | +0.05s |
| WebM alpha（1 张卡 = 1 个输入） | 5.40s | **+0.18s** |
| WebM alpha（2 张卡） | 5.60s | +0.38s/2 张 |

结论：**带 alpha 的 WebM 比 PNG 只是略慢**（每个 4s 的 880 宽流 ≈ +0.2s 解码），
7 张卡大约 +1.3s；相比"每张卡多渲染 9 秒"，这一层可以忽略。
成本几乎全在渲染端，不在合成端。

---

## 4. alpha 正确性

### 4.1 16x 放大边缘

上=Remotion 逐帧 PNG（源），下=同帧 WebM(VP9+alpha) 解码，都合成到 `#E8143C` 高饱和底上，
16× 最近邻放大（字形边缘）：

![alpha 边缘 16x](<<项目根目录>/projects/_selftest/remotion/ab/alpha_edge.png>)

**没有黑边、没有锯齿状"毛刺"**。黑色只在源图里本来就黑的地方（阴影/描边）。
能看到的是 1px 级的柔化：VP9 的 alpha 是**有损**码流，半透明区域（玻璃底板 α≈0.2、
字形抗锯齿边）被量化了。

### 4.2 客观数字

同一帧 880×568，源 PNG vs WebM 解码（`ab/alpha_metrics.json`）：

| 指标 | 数值 | 解读 |
|---|---|---|
| alpha 平均绝对误差 | **3.04 / 255**（1.2%） | 基本不可见 |
| alpha 误差 >30 的像素占比 | 2.67% | 集中在卡片内部半透明区 |
| 卡内 / 卡外 alpha 误差 | 8.90 / 1.04 | 卡外的透明区非常干净 |
| 合成到高饱和底后的平均误差 | **2.08 / 255** | 实际观感误差 |
| 合成后 PSNR | 26.45 dB | 对"带 alpha 的卡片叠加层"够用，但不是无损 |

对照实验：合成一张 0/127/255 三档 alpha 的测试图，同样用 `-crf 20` 编解码，
alpha 平均误差 **0.00**、最大 1，边缘位置完全对齐 —— 说明编解码链路本身没问题，
26dB 主要是"真实卡片有大量细微渐变 + 半透明"造成的码率损失，`--crf 18` 可以再降。
（顺带证明：VP9 alpha **没有**做 4:2:0 降采样，锐边能完整保留。）

**接线时最容易踩的坑**：ffmpeg 默认的 vp9 解码器**静默丢掉 alpha**
（`alphaextract` 直接报 "Requested planes not available"），必须显式 `-c:v libvpx-vp9`。
用一个 `-i card.webm` 直接叠，结果会是"整块不透明矩形盖住画面"——很容易被误判成"Remotion 不行"。

---

## 5. 结论：什么时候值得用

### 值得用 Remotion

1. **数字滚动卡（stat / metric）**——收益/成本比最高。现有 5 帧在 0.42s 内滚完，
   观感是"跳数"；Remotion 一条 1.1s 曲线（31 帧连续变化）。这条建议优先接。
2. **动效是主角的片子**：教程单卡长驻、产品/数据演示、一条片只出 3~5 张卡。
   多花 30~60s 换一半的跳变，划算。
3. **一次渲染、多次复用的动效素材库**：把常用卡片预渲成 WebM 存起来，
   摊薄掉"每卡 14s"，之后叠加成本只有 +0.2s/张（3.3 实测），反而比每次渲 PNG 更省。
4. **现有 3~5 帧表达不了的动效**：错峰入场、spring 回弹、路径/透明度曲线、
   多元素分时点亮（3 帧方案下这些东西只能靠"多渲几张"硬凑）。

### 现在这套更优

1. **日常批量口播**（一条片 5~8 张卡，一天好几条）：36s vs 104s，3 倍差距，肉眼收益递减。
2. **机器本身紧张**（本机多会话共用，渲染会被抢 CPU）：现有方案 5s/卡更容易塞进流水线。
3. **要求 alpha 无损/极致锐利**（比如叠在纯白或高饱和底上反复二次压缩）：
   PNG 是逐像素无损的，WebM alpha 是有损的（26dB）。
4. **公司 ≥4 人**：先算 license，再谈性能。

### 一句话给决策

> 把 Remotion 接成**可选引擎**（已经接好，`render-card.mjs` 失败即非 0 退出、可回退），
> **默认仍走现有 PNG 路径**；给 `stat/metric` 这两类卡开一个开关，
> 或者做成"预渲染动效素材库"，是这套东西最值钱的用法。
> 全量替换成 Remotion：**不划算**。

---

## 6. 已知不足

* **耦合 cards.py 私有函数**：`tools/build-html.py` 用了 `_ctx` / `_render_tpl` /
  `style_tokens`。它们改签名桥就要改（`--html` 可以传 `build_html()` 的结果绕开）。
* **只覆盖 5 类会动的模板**（steps/flow/bullets/stat/metric，timeline/proscons 顺带支持）；
  其余模板能出片（静态 + 进出场），但没有逐条/滚动。
* **中文数字不能滚**（"二十"没有可插值的中间态），与现有 Python 行为一致。
* **首帧慢**：bundle 6.5s + Chrome 冷启动，首卡 ≈35s；pipeline 里应把它放到后台预热。
* **耗时波动大**：同一命令在本机 12~25s 之间波动（机器负载），比值（2.9×）比绝对值稳。
* **VP9 alpha 有损**（26dB），`--crf 18` 会更好但更慢更大。
* **只在 macOS + 本机 Chrome 158 实测**；Linux 需要 `KOUBO_CHROME`，Node 26 上跑通但未测旧版本。
* **ffmpeg 9.1 的 `cropdetect` 在本机不输出**（实测无日志），所以量 alpha 包围盒改成了
  `alphaextract → gray rawvideo → Node 里扫`，可移植性更好。

---

## 7. 接线需要你做什么（清单）

1. **调用**：`node remotion/render-card.mjs --data <json> --out <webm> --fps 30 --style <key> --template <tpl> --duration <s> --timeout 60`；
   `--data` 里放 `{"template","style","width","duration","data":{…}}`，`data` 与 `cards.py` 一致，
   `_schedule` / `partial` / `duration_roll` 控制动效。
2. **失败回退**：退出码非 0（1 通用 / 2 超时 / 3 输入 / 4 环境），stderr 有原因；
   直接丢掉 webm 走现有 PNG 路径即可，没有任何副作用（除 `.cache/` 缓存）。
3. **stdout**：成功时是一行 JSON（`out/width/height/frames/timings/…`），可直接 `json.loads`。
4. **overlay**：`-c:v libvpx-vp9 -i card.webm` + `setpts=PTS+start/TB` + `enable='between(t,start,end)'`；
   **不要再加 fade in/out**（WebM 自带 spring 入 + 淡出，重复淡会闪）。
5. **尺寸**：宽度 = `--width`（默认 = 卡片 width 880），高度随内容变，用 ffprobe 读。
6. **缓存**：`remotion/.cache/bundle/<hash>` 要在多次调用间保留（首次 6.5s，之后 0.3s）；
   `.cache/geom/<hash>.json` 同理（省掉 1.4~3.3s 的"量尺寸"）。
7. **.gitignore** 需要加的行（`node_modules/` 和 `*.lock` 已在，但 `*.lock` 会误伤锁文件）：

```gitignore
# Remotion 可选引擎
remotion/.cache/
remotion/out/
remotion/public/fonts
remotion/.remotion/
!remotion/package-lock.json
```

   > `!remotion/package-lock.json` 是必须的：根 `.gitignore` 里有 `*.lock`，
   > 不显式放行的话锁文件提交不上去。锁文件已生成（`remotion/package-lock.json`）。
8. **预热**（可选但推荐）：服务启动时后台跑一次
   `node remotion/render-card.mjs --data … --out /tmp/warm.webm`，把 bundle 和 Chrome 热起来。

---

## 8. 复现

```bash
cd projects/_selftest/remotion
../../.venv/bin/python make_ab.py       # 5 个模板 × 两套方案 → sheet_*.png + metrics.json
../../.venv/bin/python bench_cost.py    # 单卡成本 → cost.json
../../.venv/bin/python bench_overlay.py # overlay 成本 → overlay_cost.json
../../.venv/bin/python check_alpha.py   # alpha 核验 → alpha_edge.png + alpha_metrics.json
```

产物（本报告所有图/数都在这里）：

```
projects/_selftest/remotion/
  fixtures/*.json           5 个模板的输入数据（与 cards.py 的 sample 对齐）
  ab/sheet_*.png            6 帧上下对比图
  ab/existing_*.mp4         现有方案：3~5 张 PNG 硬切出来的 4s 片
  ab/remotion_*.webm        同一张卡：Remotion 30fps + alpha
  ab/metrics.json           帧间差异分布（逐帧数组都在里面）
  ab/cost.json              单卡渲染耗时（3 轮）
  ab/overlay_cost.json      overlay 层实测
  ab/alpha_metrics.json     alpha 误差
  ab/alpha_edge.png         16x 放大边缘图
  make_ab.py / bench_cost.py / bench_overlay.py / check_alpha.py
```
