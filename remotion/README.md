# 口播工坊 · Remotion 卡片动效渲染器（可选引擎）

把一张卡片渲成**带 alpha 的 WebM（VP9）**，用于 ffmpeg `overlay`；跟现有
「渲 3~5 张 PNG + ffmpeg 按时间硬切」并列，**不替换**它。

设计上有一件事是刻意的：**视觉仍然由 `koubo/cards.py` + `assets/cards/cards.css` 决定**，
Remotion 只接管"时间轴 + 编码"。这样两套方案的差别只剩下"离散 vs 连续"，
A/B 才有意义（见 `docs/reports/remotion.md`）。

---

## 用法

```bash
# 出片（默认 webm = VP9 + alpha，尺寸与现有 PNG 同宽：--width）
node remotion/render-card.mjs \
  --data /tmp/card.json --out /tmp/card.webm \
  --fps 30 --style knowledge --template steps --duration 4.0 \
  [--format webm|png|mp4] [--crf 28] [--timeout 60]

# 单帧 PNG（透明度保留，宽度=--width，用来跟现有 PNG 逐像素比）
node remotion/render-card.mjs --data /tmp/card.json --out /tmp/card.png --format png --frame 50

# 依赖
cd remotion && npm install       # .npmrc 已把 registry 固定到 npmmirror
```

`card.json`：

```json
{"template": "steps", "style": "knowledge", "width": 880, "duration": 4.0,
 "data": {"kicker": "HOW IT WORKS", "items": ["…", "…"],
          "_schedule": [0.0, 0.9, 1.8, 2.7]}}
```

`data` 与 `koubo/cards.py` 的 `TEMPLATES` 完全一致；动效相关只有两个额外键：

| 键 | 作用 |
|---|---|
| `data._schedule[i]` | 第 i 条点亮的时刻（秒）。缺省按 duration 均分 |
| `data.partial` | 数字滚到 `partial × 目标值` 就停（不填=滚到目标值） |
| `data.duration_roll` | 数字滚动时长（秒），默认 `min(1.2, duration*0.5)` |

**退出码**：`0` 成功 / `1` 通用失败 / `2` 超时 / `3` 输入非法 / `4` 环境缺失。
失败原因一律写 stderr，stdout 只有一行结果 JSON（成功时），上游据此回退。

---

## 输出约定

* **webm**：`VP9 + yuva420p + alpha`，宽度 = `--width`（880），高度按内容自适应，
  空白处全透明，可直接 `overlay` 到成片上。
* **png**：`--frame` 指定帧（默认"落定帧"，即淡出前最后一帧），RGBA，宽度 = `--width`。
* **mp4**：h264 **没有 alpha**，会铺 `--bg`（默认 `#0B1120`）底色，只适合预览。

### ffmpeg 解码：必须显式指定 libvpx-vp9

```bash
ffmpeg -c:v libvpx-vp9 -i card.webm ...       # ✅ alpha 正常
ffmpeg -i card.webm ...                        # ❌ ffmpeg 原生 vp9 解码器静默丢 alpha
```

WebM 里带着 `alpha_mode=1`，但 ffmpeg 内置 vp9 解码器**不产出 alpha 平面**
（`alphaextract` 会报 "Requested planes not available"），必须走 `libvpx-vp9`。
这是接线时最容易踩的坑。

---

## 接线（Python 侧要做的事）

1. 生成卡片：把 `o.template / o.data / o.width / style.key / 时长` 写成 JSON，
   调 `node remotion/render-card.mjs --data … --out … --timeout 60`；
   **退出码非 0 → 丢掉 webm、走现有 PNG 路径**（stderr 里有原因）。
2. `render.py` 的 overlay 分支：webm 用 `-c:v libvpx-vp9 -i x.webm` 输入，
   `setpts=PTS+start/TB` 对齐时间轴，`enable='between(t,start,end)'` 控制显隐；
   **不要再叠 fade in/out** —— WebM 自己带 spring 进场 + 淡出，重复淡会变"闪"。
3. 卡片尺寸以 ffprobe 实际尺寸为准（宽度=width，高度随内容变），
   不要假设跟 PNG 一样高；现有的 `scale = min(1, w*0.86/cw)` 逻辑可以直接复用。
4. 第一次调用会在 `remotion/.cache/bundle/<hash>` 建 bundle（≈6s），之后命中缓存；
   别在卡片之间清掉它。`src/` 变了 hash 会变，自动重建。
5. `remotion/public/fonts` 是指向 `assets/fonts` 的软链，CLI 会自动建；
   需要 `remotion/` 目录可写。
6. 本机 Chrome 直接复用（`/Applications/Google Chrome.app/...`），不会下载 140MB
   的 Chrome Headless Shell；Linux 上给 `KOUBO_CHROME` 或 `CHROME_PATH`。

---

## 目录

```
remotion/
  render-card.mjs        CLI：读 JSON → 排版 → 逐帧截图 → ffmpeg 编码
  src/Card.tsx           组合：按帧写 inline style（opacity/transform/--hl/数字）
  src/Root.tsx           Composition + calculateMetadata（尺寸/时长随 props 变）
  src/motion.ts          纯函数：点亮时刻 → 三态连续值；数字滚动曲线
  src/motion.css         只加"浓度"钩子，几何/颜色逐字抄自 cards.css
  tools/build-html.py    只读调用 koubo/cards.py 的排版层（不修改它）
  public/fonts           → ../../assets/fonts（软链，CLI 自动建）
  .cache/                bundle / 尺寸缓存（已 gitignore）
```

## 动效规则（与 cards.css 的三态对齐）

* **逐条点亮**（steps / flow / bullets / timeline / proscons）：第 k 条在
  `_schedule[k]` 开始过渡，0.26s 内 42% → 100%（当前条）→ 78%（被下一条顶掉）；
  位移 `-8px·(--s)` 按同一曲线淡入淡出；高亮条用 `--hl` 连续插值而不是 class 硬翻。
* **数字滚动**（stat / metric）：`easeOutCubic` 从 0 滚到目标值，默认 1.1~1.2s；
  DOM 用 cards.py 的 `.cu-ghost`（隐形宽度尺）+ `.cu-live`（中间值），槽位不跳。
* **进出场**：`spring()` 缩放弹入（0.92→1.0，damping 13）+ 淡入；末尾 0.26s 淡出。

## 已知不足

* 排版仍依赖 `koubo/cards.py` 的私有函数（`_ctx` / `_render_tpl` / `style_tokens`）。
  它们若改签名，`tools/build-html.py` 要跟着改；也可以用 `--html <build-html.py 的 JSON>`
  绕开这一步（pipeline 里已有现成的 build_html）。
* 只给上面 5 类"会动"的模板做了逐帧动效；其余模板能渲（静态 + 进出场），但没有逐条/滚动。
* 中文数字（"二十"）没有可滚的中间态，跟现有 Python 行为一致（原样显示）。
* VP9 alpha 是**有损**的：同一帧原图 vs 解码，alpha 平均误差 ≈3/255；
  合成到高饱和底色上 PSNR ≈26dB，细字形边缘有 1px 级柔化，但没有黑边。
  要更干净用 `--crf 18`（编码更久、文件更大）。
* 首次运行慢（bundle 6.5s + Chrome 冷启动），之后每卡 ≈13~20s（本机实测，负载会放大 2~3 倍）。
* **超时的边界**：看门狗能中断浏览器/逐帧阶段；但 ffmpeg 编码是同步 `spawnSync`，
  会阻塞事件循环，所以编码阶段可能比 `--timeout` 多跑几秒才退出（实测 +2~4s）。
  默认 60s 时不会触发；如果你把 timeout 调到 15s 以内，请按"编码时长 + 余量"设。
