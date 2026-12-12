# 文字质感层 `koubo/textlayer.py`

> 交付人：agent `textlayer` ｜ 兄弟模块：`koubo/cards.py`（Chrome 出图的卡片层）
> 一句话：给成片补上「关键词气泡 / 角标 / 章节点 / 巨数字 / 手绘下划线 / 小标签」这一层细碎但要命的东西，
> 纯 PIL 直接画，单张中位 **18ms**（实测，见下），全部输出透明 PNG。

---

## 1. 接口（视觉侧只需要这三个函数）

```python
from koubo.textlayer import render_layer, list_kinds, layer_schema

render_layer(kind, data, *, width: int, style_key: str, out_path: str) -> str
list_kinds() -> list[str]                 # chip corner dots bignum stroke label
layer_schema(kind) -> dict                # data 必填/可选 key + 类型 + 示例 + 默认值
validate(kind, data) -> list[str]         # 可选：渲染前自查数据（未知 key 只告警，缺必填抛 ValueError）
contrast_report() -> list[dict]           # 可选：WCAG 对比度明细（自检与文档共用）
```

约定（与 `cards.py` 一致，但更严格）：

| 项 | 值 |
|---|---|
| 出图宽度 | **严格等于 `width`**（自检 96 张逐张断言） |
| 高度 | 按内容；`corner` 额外含 7.5% 顶部安全区 |
| 像素格式 | RGBA PNG，四角 alpha=0，无整块底板 |
| 宽度范围 | 240–2400，字号/内边距按 `width/880` 线性缩放，文字**最小 22px** |
| 风格 | 只认 `config.STYLES[style_key]`；兼容 `"knowledge@neon"` 写法；未知 key 退回 knowledge |
| 颜色 | 100% 由 `accent / text / bg_from / bg_to` 派生，无写死色值 |
| 可复现 | 旋转角、手绘噪声都由 `crc32(text)` 派生 —— 同文案每次出图逐像素一致 |

---

## 2. 六个 kind 的设计取向

### `chip` 关键词气泡 —— 贴纸，不是 UI 组件
主色**压深后的竖向渐变**（保持色相饱和，白字 5:1）+ 白字 Semibold + 字距 +0.02em +
一圈原色亮边 + 左侧菱形标记 + **右侧一段短引线带端点**（像标签"贴"上去并指向内容）+ 整体轻旋
（默认按文案哈希取 -3.2°~+3.2°，`data.rotate` 可覆盖）。

- 高度 = 字号 × 2.35（`width=560` 时 ≈72px；`width=1080` 时胶囊高 ≈139px）
- `style: solid | outline`；outline = 14% 主色薄底 + 2.6px 主色描边 + 可读字色
- 为什么把底压深而不是直接用亮 accent：亮青 `#64D2FF` 上白字只有 **1.72:1**。
  压深到 `#0077A7` 后白字 **5.00:1**，再用 `#64D2FF` 描边把"劲儿"找回来 —— 白字与 WCAG 同时成立。

### `corner` 角标 —— 自带安全区，贴 (0,0) 就能用
一行栏目名/期号 + 一根强调色短竖线（或小圆点）+ 细分隔线 + 小一号的 `sub`（字距 +0.08em）。
**图层自带安全区**：内容左/右距边 = 画布宽 ×5.5%，距顶 = 画布宽 ×7.5%（`data.inset` 可调，0 = 贴顶）。
真机实测（1080×1920 帧）：成片自带装饰内框线在 y=48、自带角标文字在 y=156–184，
本图层内容落在 y=81–137，正好夹在两者之间不打架。

- `side: left|right`，`mark: bar|dot`，`sub` 超过 10 字**整条不显示**（不截成半句）
- 文字带柔和投影，压在真人/亮帧上也读得清

### `dots` 章节进度点 —— 手机上一眼能数
直径 18px（880 基准，1080 下 22px）、点间距 = 直径 ×2、整组高 66px（1080）；
当前章：强调色实心 + 白高光 + 外发光；已走过：55% 实心；未到：1.9px 空心环 + 55%；
背后一条 18% 的轨道线把点串起来；可选 `label`（如 `03/06`）。内容宽 200–500px 随手数自适应。

### `bignum` 巨数字气氛层 —— 描边字，垫在字幕后面
**只描边不填充**（`mode: outline` 默认，`solid` 备用），透明度默认 0.20（18–24% 区间），
字形高 ≈ PNG 高的 **52%**（符合"填满画布高 45–55%"），默认 `align: right`（也可 left/center）
压在画面一侧，避开居中的卡片和字幕；描边自带 2px 边距不会被画布切掉。
solid 模式走"上浓下淡"的竖向渐变。字形本身 500–1100px，FreeType 直接给抗锯齿覆盖，
所以这一层用 1x 画布（2x 超采样在这个尺寸没有收益，反而 4 倍内存）。

### `stroke` 手绘下划线 —— 噪声笔画，不是一根直线
中心线 = 两个不同频率正弦叠加的抖动 + 整体 tilt，笔宽用 `sin(πt)^0.72` 收锋，
主笔 + 一根 40% 的干笔补笔（错位 5%），边缘再 0.55px 高斯柔化 —— 看着像马克笔划的。
`width_ratio` 默认 0.60、`tilt` 默认按种子取 ±2.2°、`seed` 固定时笔画完全复现。

### `label` 小标签条 —— 方角 + 拉开字距
高 56px（880 基准；1080 下 69px），字距 +0.14em，圆角只给 6px（要"块"感不要"胶囊"感）。
`tone: accent`（默认，主色压深渐变 + 白字 + 亮边）/ `dark`（深底白字 + 主色短竖条）/ `light`（浅底深字 + 细边）。

---

## 3. 技术实现（为什么边缘干净、为什么快）

1. **超采样 + 预乘 alpha**：2x 画布作画 → 转预乘（RGB×A）→ `Image.reduce(2)`（严格 2x 时 2×2 盒式低通，
   比 LANCZOS 快 8 倍且无振铃）→ 反预乘 → **alpha<3 的像素 RGB 清零**。
   因此缩放到视频上不会出现黑边/彩边（LANCZOS 在透明区会把 RGB 混成黑色，这是常见坑）。
2. **旋转先裁后转**：`chip` 旋转前裁到内容包围盒，再在预乘空间 BICUBIC 旋转，最后 box 降采样，
   省掉大片空白画布的旋转开销（旋转耗时从 ~26ms 降到 ~8ms）。
3. **阴影/发光一律走"蒙版涂色"**：`paint(mask, color, alpha, blur)`，纯色层 + alpha 蒙版，
   不会把颜色渗进透明区。
4. **字体**：`assets/fonts/MiSans-{Regular,Medium,Semibold,Heavy}.otf`，按 kind 选字重
   （chip/label=SemiBold，corner=Medium/Regular，bignum=Heavy，dots 标签=SemiBold）。
   缺字检测用"渲染出的位图 == `.notdef` 豆腐块"判定（32px 取样缓存），逐字符回退
   `Hiragino Sans GB`；字距用逐字绘制实现。
5. **不做的事**：不启 Chrome、不联网、不新增依赖（只要 pillow + numpy）、不写别人的文件。

---

## 4. 自检（真跑：`./.venv/bin/python -m koubo.textlayer --selftest`）

命令：`./.venv/bin/python -m koubo.textlayer --selftest` → 96 张 PNG + 联系表 + 22 张成片叠加图。
最后一次完整运行：**96/96 断言全部通过 ✅**，总耗时 18.0s。

### 4.1 断言项（每张都查）

| 断言 | 结果 |
|---|---|
| PNG 宽度 == 入参 width（880/900/1060/1240） | 96/96 通过 |
| 四角 alpha == 0（3×3 角块） | 96/96 通过 |
| 覆盖率区间：chip 5–35%、dots 2–20%、stroke 1–15% | 32.1–32.6% / 11.7–11.8% / 14.0–14.6%（全在区间内） |
| 无整块底色：最大连通不透明块 ≤ 画布 60% | 最大 33%（chip），其余 ≤25% |
| 有内容（alpha 峰值 > 0） | 96/96 通过 |
| 单张 < 120ms | 中位 **18.1ms**，均 25.7ms，最慢 82.8ms |
| label/chip/corner 文字对比度 ≥ 4.5:1 | 见 4.3，全部 ≥5.00 |

> 计时说明：机器被并行任务压满（load 30–65）时，单张计时降级为"告警"并在输出里打印负载，
> 只有中位耗时仍断言（>80ms 才算失败）。上面这组是 12 核负载 44 下测得的。

### 4.2 各宽度下的出图高度（px，四种风格一致，只有配色不同）

| kind | 880 | 900 | 1060 | 1240 | 覆盖率 | 最大连通块 |
|---|---|---|---|---|---|---|
| chip | 163 | 166 | 195 | 227 | 32.1–32.6% | 33% |
| corner | 119 | 122 | 144 | 168 | 14.3–14.6% | 8% |
| dots | 54 | 55 | 64 | 75 | 11.7–11.8% | 15% |
| bignum | 816 | 833 | 983 | 1149 | 3.6–3.9% | 3% |
| stroke | 56 | 58 | 68 | 79 | 14.0–14.6% | 18% |
| label | 66 | 68 | 80 | 93 | 23.1–23.6% | 25% |

### 4.3 WCAG 2.1 对比度（字号都 ≥ 实测值，全部 ≥ 4.5:1）

| kind | 变体 | 字色 | 底色 | 对比度 |
|---|---|---|---|---|
| chip | solid（knowledge） | #FFFFFF | #0077A7 | **5.00** |
| chip | solid（story） | #FFFFFF | #AC5900 | **5.02** |
| chip | solid（sales） | #FFFFFF | #DE003F | **5.03** |
| chip | solid（news） | #FFFFFF | #946700 | **5.00** |
| chip | outline（knowledge） | #FFFFFF | #244062 | **10.58** |
| label | accent / dark / light（knowledge） | #FFFFFF / #FFFFFF / #0B0F16 | #0077A7 / #05080E / #B2BACB | **5.00 / 20.05 / 9.85** |
| label | accent（sales） | #FFFFFF | #DE003F | **5.03** |
| corner | main / sub（knowledge） | #FFFFFF / #64D2FF | #192849（风格背景中值） | **14.57 / 8.47** |
| corner | main / sub（sales） | #FFFFFF / #FF5C8A | #3C0024 | **17.25 / 5.87** |
| corner | main / sub（story, news） | — | — | 15.32/8.99、15.54/10.78 |

（完整 28 行在自检输出里；`corner` 的底色是"透明层背后的假想底"= `bg_from`/`bg_to` 中值。）

### 4.4 1080 宽实测（成片 1080 宽、图层 1:1 叠加时真正用到的尺寸）

| kind | PNG | 内容 bbox | 覆盖率 | 说明 |
|---|---|---|---|---|
| chip | 1080×198 | 490×181 | 32.4% | 胶囊高 139px（字 59px） |
| corner | 1080×146 | 626×61 | 14.2% | 文字块高 61px，顶部安全区 81px |
| dots | 1080×66 | 372×66 | 11.7% | 点径 22px，间距 44px |
| bignum | 1080×1000 | 808×539 | 4.0% | 字形高 539 = PNG 高 54% |
| stroke | 1080×69 | 628×33 | 14.2% | 笔画厚 ~19px（含抖动） |
| label | 1080×81 | 264×79 | 23.5% | 条高 69px |

---

## 5. 产物路径

| 内容 | 路径 |
|---|---|
| 96 张自检图（6 kind × 4 风格 × 4 宽度） | `projects/_selftest/textlayer/<kind>__<style>__<width>.png` |
| 1080 宽单层（可直接叠加用） | `projects/_selftest/textlayer/_1080-<kind>.png` |
| **联系表**（一行一个 kind，四列四种风格） | `projects/_selftest/textlayer/_contact.png` |
| **成片叠加验收图**（3 帧 × 6 kind） | `projects/_selftest/textlayer/_onframe-<kind>-<1|2|3>.png` |
| 六层全叠 | `projects/_selftest/textlayer/_onframe-all-<1|2|3>.png` |
| 叠加大图（行=kind，列=帧） | `projects/_selftest/textlayer/_onframe-grid.png` |
| 抽帧底图 | `projects/_selftest/textlayer/frames/frame-<1|2|3>.png` |

底片：`projects/261126-剪映字幕太慢-我把口播全流程写成代码-df13/out/final_douyin.mp4`
抽 4s / 12s / 24s 三帧（1080×1920），图层按 **1080 宽 1:1** 叠加，位置见 `_POS`。

---

## 6. 给 visuals 的接入建议

* 所有 kind 的内容都是**居中**（chip/label/dots/stroke），`corner` 贴边、`bignum` 按 `align`。
  叠加时按 PNG 尺寸居中对齐即可；`corner` 直接贴 `(0, 0)`（安全区已经在图里）。
* 叠放顺序建议：`bignum` → `corner` → `stroke` → `chip` → `label` → `dots`。
* 时间轴：`chip` 跟关键词时间，`dots` 跟章节时间，`corner` 常驻，`bignum` 跟"数字句"，
  `label` 跟"结论/实测"句，`stroke` 跟被强调的那半句 —— 全部落在字幕带上方（约画幅 62% 以内）。
* 动画：本模块只出静帧；`rise/fade/pop` 交给 `render.py` 的叠加层做。
* 想换配色不用改代码：加一个 `Style` 就自动生效（所有颜色都是从 4 个字段推的）。

---

## 7. 已知不足

1. **亮色强调上必须压深底**：`chip`/`label(accent)` 用的是"主色压深 + 白字 + 亮边"，
   不是"原色实底 + 白字"（后者在亮青/亮粉上只有 1.7–2.4:1，过不了 WCAG）。
   想要更跳的观感，要么放宽对比度要求，要么改成深字（`outline` 变体已经很跳）。
2. **透明度敏感**：`bignum` 在纯黑底（#000）上 0.20 几乎看不见，深蓝底最好；
   如需更亮可传 `opacity: 0.24`（上限 0.35）。
3. **`corner` 的 `sub` 超过 10 字直接不显示**，不会自动换行（按 lead 要求，宁缺不截）。
4. **回退字体只覆盖系统里有的中文字面**：emoji / 彩色字 / 生僻扩展 B 区可能出豆腐块，
   这些字符目前无人使用；真要支持得往 `assets/fonts/` 加字体（属于 lead 的资源）。
5. **`stroke` 只有下划线形态**，没有"手绘圈注"（圈住一个词）——数据结构里留了 `seed/tilt`，
   要加 `mode: loop` 是下一步的事，本轮没做。
6. **`chip` 的引线方向固定在右侧**；如果关键词要贴在画面右侧，引线会指到画外
   （可以先镜像 canvas，或在 visuals 侧用 `slide-left` 动画淡出）。
7. **计时受机器负载影响**：12 核被压满时单张会飙到 120–150ms（自检已降级成告警），
   `bignum` 在 1240 宽最慢（约 83ms@空载），因为它一次要画 ~1100px 的描边字号。
