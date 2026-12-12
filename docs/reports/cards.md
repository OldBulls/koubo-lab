# 卡片视觉引擎自检报告（koubo/cards.py）

> agent: cards ｜ 交付：`koubo/cards.py`、`assets/cards/{cards.css,cards.js,templates/*.html}`、本报告
> 自检：`./.venv/bin/python -m koubo.cards --selftest`
> 产物：`projects/_selftest/cards/`（`_report.json` 是机器可读证据）

## 1. 交付内容

```python
def render_card(template: str, data: dict, *, width: int, style_key: str, out_path: str) -> str
def list_templates() -> list[str]
def template_schema(template: str) -> dict
# 附加（非契约，可选）：validate(template, data) -> list[str]、last_meta() -> dict
```

* **12 个模板**：title / keypoint / stat / quote / steps / compare / terminal /
  chapter / bullets / lower-third / cta / warning。
* **四种材质**：`config.STYLES[style_key].card_theme` = glass / paper / neon / bold，
  配色取 `accent` / `text` / `bg_from`，渲染前按 WCAG 校准（文字 vs 底板 ≥ 4.5:1）。
  现有 5 个风格里只有 `minimal` 显式写了 `card_theme="paper"`，其余是 glass；
  为了能用同一套配色跑通 neon / bold，`style_key` 额外支持 `"knowledge@neon"`、
  `"sales@bold"`、直接写 `"neon"`/`"bold"` 这种写法（不改 config，纯扩展语法）。
* **字体**：`@font-face` 直接引用 `assets/fonts/MiSans-*.otf`（四档字重映射
  `100-450 Regular / 451-550 Medium / 551-750 Semibold / 751-1000 Heavy`），
  字体族顺序 `Style.sub_font(MiSans) → Hiragino Sans GB → Heiti SC → sans-serif`；
  霞鹜文楷只给纸感引用卡（`--font-kai`）。`font-synthesis: none` 关掉假粗体。
* **中文断行**：页面内 `Intl.Segmenter('zh-CN')` 切词，每词包 `white-space:nowrap`，
  `，。、！？：；` 等收尾标点并到前词、`（《「“` 并到后词，`**高亮**` 词组整体不折行；
  字号二分逼近（`data-max-lines` / `data-min-size`），实在放不下才截断兜底，并把
  `data-overflow` 写到 DOM 上供自检读取。
* **出图**：headless Chrome（`--default-background-color=00000000` 真透明）+
  `--force-device-scale-factor=2` 超采样 → PIL 按 alpha 裁边 → 预乘 alpha 缩回
  `width` → 擦掉 alpha ≤ 8 的振铃像素（防下游编码器出彩色花边）。
  输出 PNG 宽度严格 == `width`（880/900/920/1060/1240 都测过），高度由内容撑开。
* **性能**：常驻 warm Chrome（CDP），字体只解析一次；单张 **p50 1.18s / 平均 1.33s**
  （机器负载 45~60，多会话共用；冷启动 2.1s 不计入单张）。CDP 不可用时自动降级
  `chrome --screenshot`（~2.5s/张，稳但慢），自检里会打印当前后端。

### 数据入参（按 lead 约定，额外 key 都是可选）

| 模板 | 必填 | 可选 |
|---|---|---|
| title | `title` | `kicker` `sub` `align`(left/center) |
| keypoint | `text` | `kicker` `note` |
| stat | `items[{value,label}]` 1–3 项（自适应 1/2/3 列） | `note`、item 内 `unit` |
| quote | `text` | `who` `role` |
| steps | `items[str]` 2–6 条 | `kicker` |
| compare | `left_label` `left` `right_label` `right` | — |
| terminal | `lines[str]`（`$`/`❯`/`>` 开头按命令高亮） | `title` `command` |
| chapter | `no` `title` | `label` `sub` |
| bullets | `items[str]` 3–6 条 | `kicker` |
| lower-third | `name` | `role` `brand` |
| cta | `text` | `sub` `btn` `handle` |
| warning | `text` | `sub` `label` |

`template_schema(tpl)` → `{template, cn, anchor, width_default, required[], optional[], sample}`；
每项含 `key/type/desc/example`（可选字段带 `default`/`values`），`sample` 可直接喂给
`render_card`。前端/pipeline 可在渲染前调 `validate(tpl, data)` 拿到中文错误列表。

## 2. 视觉设计（四种材质怎么区分）

| 材质 | 底板 | 描边/投影 | 文字 | 高亮 | 特征 |
|---|---|---|---|---|---|
| glass | 半透明深色磨砂（深底 rgba 0.58 + 155° 白 15%→3.5% 渐变 + 径向高光） | 1px 白 26% + 内高光/内阴影 + 72px 投影 | 白 | 强调色 + 暗色投影 | 叠 B-roll 保留背景层次；title/chapter 无底板，用 100° 暗角 + 双层文字阴影 |
| paper | 实底米白（`bg_from` 提亮）+ feTurbulence 纸纹 5.5% + 内嵌细线 | 1px 墨 18% + 20px 软影 + 10px 硬偏移（印刷感） | 墨黑 | 荧光笔色带（用 `sub_highlight_color`） | 引用卡用霞鹜文楷 |
| neon | 深冷底（rgba 0.74）+ 扫描线 + 四角括号 | 强调色 55% 描边 + 48px 外发光 + 内阴影 | 白 | 强调色 + 双层辉光 | kicker/终端用等宽字体，数字用强调色渐变 |
| bold | 强调色实底大字报（accent 亮→色块底+近黑字；暗→深墨底+浅字） | 3px 墨线 + 14px 硬投影，圆角压到 0.34× | 结构墨色 | 墨块反白 | 全部 Heavy/Semibold，靠字重和色块压住画面 |

排版骨架共用：安全内边距 56px（按 `width/880` 缩放）、圆角取 `Style.card_radius`、
kicker 字距 .22em、行高标题 1.1 / 正文 1.4-1.5。所有尺寸都用 `--s = width/880`
换算，因此 880 / 900 / 1060 / 1240 任意宽度布局都一致，不做单一宽度微调。

## 3. 自检做了什么

1. 12 模板 × 4 材质 = **48 张** → `projects/_selftest/cards/<tpl>__<theme>.png`，
   另按契约命名复制一份 glass 版本 `<tpl>.png`。
2. 逐张断言：宽度 == 880、四角 alpha == 0、透明像素占比合理、页面 JS 排版完成、
   `data-overflow` 为空（不压字/不溢出）、主/次文字对比度 ≥ 4.5、
   **裁边前内容四周留有余量**（raw_margin ≥ 2px，真正"不出画"，不是靠裁掉）。
3. 压力测试：12 个模板各一份"超长文案/最大条目数"数据（`*__stress.png`），同样断言。
4. 横屏 1240 抽样：title / stat / compare（`_wide_*.png`）。
5. **steps 折行回归**（lead 真机反馈的 bug，见 §5）：`_steps-wrap-1.png`（lead 的复现数据，
   920 宽）、`_steps-wrap-2.png`（3 条 × 30 字极端数据，880 宽），断言无溢出。
6. 深色测试底叠加：glass keypoint / paper quote / bold stat / neon chapter 合成到
   `#0F172A→#2B1055` + 190 万像素噪声 + 柔光 + 暗角的 1080×1920 底片上
   → `_onbg-1.png` … `_onbg-4.png`。
7. Contact sheet：12 行（模板）× 4 列（材质）拼到深色底 → `_contact.png`。
8. 全部结果写 `_report.json`（尺寸/耗时/透明占比/对比度/溢出/失败项/后端）。

## 4. 实测结果（2026-11-26，`--selftest` 原样输出）

```
口播工坊 · 卡片自检  (12 模板 × 4 材质 = 48 张)
后端: chrome-cdp (warm)   单张耗时: 平均 1.326s / p50 1.18s / 最慢 2.821s
（浏览器冷启动 2.13s，不计入单张）   总计 72.44s   机器负载 52.5

steps 折行回归（序号列 flex + 连接线自适应）:
  _steps-wrap-1.png  w=920  (920, 520)   溢出=无  2.309s
  _steps-wrap-2.png  w=880  (880, 607)   溢出=无  2.312s

横屏 1240 抽样:
  title          (1240, 862)  溢出=无
  stat           (1240, 569)  溢出=无
  compare        (1240, 531)  溢出=无

✅ 自检全部通过：尺寸/透明/留边/对比度/无溢出/耗时 均达标
```

关键指标（`_report.json` 汇总）：

* 48 张全部：宽度正确、四角全透明、`raw_margin` 82–240px、`ready=true`、
  `data-overflow=[]`、透明像素占比 0.08%–17.8%（bold/neon 是实底块，占比低是设计）。
* 对比度（主文字 / 次文字，对叠加后的实际底板）：glass 18.68 / 10.91、
  paper 16.80 / 7.90、neon 19.63 / 11.28、bold 7.15 / 5.36 —— 全部 ≥ 4.5:1。
* 压力测试 12/12 无溢出，最高卡片 645px（880 宽），竖屏叠加不会顶满画面。
* 单张 p50 1.18s；机器空闲时（早先独立测过 warm 浏览器）0.6–0.9s/张。

## 5. steps 折行 bug 修复（lead 2026-11-26 反馈）

**问题**：条目文字折成两行时，序号竖线是绝对定位（`::after` + `top:62px; bottom:-24px`），
不跟行高走，出现"悬空短线/压字"；卡片高度也没有随行数重算。

**修法**（`assets/cards/templates/steps.html` + `cards.css`）：

* 每条 `li.step` = `display:flex; align-items:flex-start; gap`；
* 序号列 `.step-rail` = `flex:0 0 auto; align-self:stretch; display:flex; flex-direction:column`，
  里面是 `.step-no`（`flex:0 0 auto`）+ `.step-line`（`flex:1 1 auto; width:2px;
  margin-bottom:-gap`），连接线高度由"这一条的实际行高"自动决定，跨过 item gap 接到下一个序号；
  最后一条不渲染连接线（Python 侧给 `line=false`）。
* 文字列 `.step-text` = `flex:1 1 auto; min-width:0`，正常折行（不再 nowrap 整块），
  行高 1.5，`data-max-lines=2` + `data-min-size=20` 自动缩字号兜底。
* 卡片高度纯内容撑开（无固定 height），`.card` 内边距 56×--s。

**验证**（`projects/_selftest/cards/`）：

| 文件 | 数据 | 宽度 | 尺寸 | data-overflow |
|---|---|---|---|---|
| `_steps-wrap-1.png` | lead 复现数据（第 1 条 22 字折两行） | 920 | 920×520 | `[]` |
| `_steps-wrap-2.png` | 极端：3 条 × 30 字 | 880 | 880×607 | `[]` |

另外按 lead 说的宽度规格补测：`steps` 在 880 / 900 / 920 / 1060 四种宽度下
均无溢出、序号列与首行对齐、连接线接到下一颗序号。

## 6. 已知不足 / 建议

1. **机器负载导致的耗时波动**：本轮自检时机器 load 45~60（多会话共用），p50 1.18s、
   个别卡片 2.8s；空闲机器上实测 warm 浏览器 0.6–0.9s/张。真机验收时如果并发跑
   别的东西，单张可能超过 1.5s，这属于环境而不是渲染路径的问题。
2. **字体成本**：MiSans 四档共 ~26MB，每个 Chrome 进程首次要解析一遍（冷启动 1.5–2s）。
   要再快只能做字体子集化（需要 fonttools，仓库里没有，也不让装）。
3. **中文断行是"词级贪心"**：`Intl.Segmenter` 切词 + 标点收敛，能保证不切碎词、标点不落行首，
   但不做"整段最优折行"。长定语标题可能出现"剪辑不是 / 手艺，是可以被 / 代码化的流程"
   这种略生硬的断点；要更好需要词库/断行评分（jieba 等，未安装）。
4. **neon / bold 没有对应的 Style**：现在靠 `style_key@theme` 后缀或直接写材质名。
   建议 lead 在 `config.STYLES` 里补两个风格（例如 `neon`/`bold`），或者接受后缀写法；
   我没有改 config。
5. **stat 最多 3 项、steps/bullets 最多 6 条**：超出会截断（静默），如果前端要报错可以先用
   `validate()` 或 `template_schema()` 校验。
6. **无动画**：按契约只出静态 PNG；淡入/位移由 render.py 的叠加动画负责。
7. **glass 的 backdrop-filter 在 PNG 里没有可模糊的背景**，观感靠"深色 tint + 高光 + 描边"
   撑着；如果 webui 需要直接预览 HTML（而不是 PNG），blur 会按真实背景生效。
8. 没有 commit（按 lead 要求），`assets/cards/` 下新增文件需要 lead 一起提交。
9. 模板 HTML 用的是迷你 mustache（`{{key}}`/`{{{raw}}}`/`{{#section}}`），只支持本项目需要的子集。

## 7. 给 lead 的接口提醒（不改别人的文件，仅说明）

* 模板命名与 `Overlay.template` 一致；`Overlay.width`（880/1060/900）直接传给 `width` 即可。
* `Overlay.anchor` 与 schema 里的 `anchor` 默认值对齐：lower-third 默认 `lower-third`、
  cta 默认 `bottom`、其余 `center`（仅作建议值，位置换算由 render.py 决定）。
* `render_card` 失败会抛 `ValueError`（缺必填 key）或 `RuntimeError`（Chrome 起不来），
  pipeline 里建议 try/except 后跳过这张卡片，不要让整片失败。
* 出图宽度就是最终叠加宽度；PNG 已按 alpha 紧裁，**没有额外留白**（阴影也包含在内）。
