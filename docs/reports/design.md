# 卡片视觉设计报告（v4 · 20 → 26 模板）

> agent: design ｜ 交付：`assets/cards/templates/*.html`、`assets/cards/cards.css`、`assets/cards/cards.js`、
> `koubo/cards.py`（只加了新模板 schema / 材质配比 / 自检项，`render_card` / `render_frames` 签名未动）、本报告
>
> 自检：`./.venv/bin/python -m koubo.cards --selftest`
> 审计：`./.venv/bin/python projects/_selftest/design/audit.py`
> 产物：`projects/_selftest/design/`（`before/` 改前、`after/` 改后、`cmp-*.png` 同内容对照、`audit.json` 全部数字）
>
> 没有动：`koubo/visuals.py`、`koubo/pipeline.py`、`koubo/render.py`（接线由 lead 做）。
> 没有 pip install，没有 git commit。

---

## 0. 一句话结论

工程底子是好的——中文按词折行、字号二分自适应、WCAG 对比度校准、透明出图、多帧中间态，
这几件比大多数"模板库"扎实。**问题不在能不能出图，在视觉语言停在"AI 生成的 PPT 组件"那一层**：
每张卡都挂眉标、全都是毛玻璃、数字都是白→强调色渐变、字都是 800 上下一个字重、行高松、留白少。
这一轮把**黑名单逐条清掉**，并把口播里 6 种"现有 20 个模板讲不好"的表达补成新模板。

---

## 1. 现状诚实评估（改之前）

### 1.1 最好看的三张（改之前，不要改坏）

| 模板 | 为什么好 |
|---|---|
| `timeline` 时间线 | 唯一一张"结构自己会说话"的卡：左列 mono 时间右对齐 + 导轨圆点 + 正文，读起来是信息而不是装饰。 |
| `lower-third` 人名条 | 全库信息最少的一张（193px 高），所以最干净；方头 + 名字 + 角色，没有一处多余。 |
| `myth` 误区 | "划掉 → 正解"的结构有说服力，是全库唯一一张**用排版讲逻辑**而不是用图标堆逻辑的卡。 |

### 1.2 最廉价的三张（改之前）

| 模板 | 廉价 tell |
|---|---|
| `chapter` 章节号 | **`CHAPTER` + `02 / 05` + 幽灵巨数字三件套同时上**。三件装饰都在说"我是章节卡"，等于一件都没说。 |
| `stat` 数字 | glass / neon 下数字是 `linear-gradient(#FFFFFF → accent)` + `background-clip:text` + `drop-shadow` 发光；三列同构（数字 + 两行说明 ×3）。 |
| `flow` 流程 | 纵向模式下 **4 个一模一样的圆角 chip 盒子**，就是"3 个同构小卡"那条黑名单的正面撞车；卡高 707px（h/w 0.80），内容顶格。 |

### 1.3 逐张问题表（20 张，不客气）

| # | 模板 | 现状问题 | 廉价 tell | 改法 |
|---|---|---|---|---|
| 1 | `title` | 标题字距只有 -0.021em、行高 1.06，方块字排下来是"一行行贴上去"；副标 500 字重和主标抢 | 眉标 + 高光小横杠；强调词的记号笔底色是 accent 混 `#FFC53D`（黄）= 第二个色相 | 字距 -0.038em / 行高 .95；记号笔底色改成 accent 同色相浅调；副标降到 330 做"900 对 330"对撞 |
| 2 | `keypoint` | **kicker 是硬编码默认值 `"KEY POINT"`，不传也一定渲染**——"每条卡都挂小标签"的元凶；正文 800 字重 + **正**字距 + 1.26 行高 | 左上角发光竖条 `kp-bar`；`KEY POINT 01` 这种编号 | kicker 默认不渲染；正文 900 / -0.03em / 1.08；竖条去光晕 |
| 3 | `stat` | 数字是渐变文字 + 发光；三列同构网格；列间分隔线 1px @16% 几乎看不见 | **白→强调色渐变字**（最典型的一招）；三列"数字+说明"复制三份 | 删渐变（改实色）；900 / -0.048em / 行高 .92；材质默认改 `bold`（大字报色块，三列数字反而更稳） |
| 4 | `quote` | 引号 210px 但 opacity .16 压右上角 = 等于没有；正文 700 / 51px / 1.44 行高，像"一段正文"而不是金句 | 作者行前面那根发光 accent 短横 | 正文 900 / -0.028em / 1.12；引号去发光 |
| 5 | `steps` | 序号圆 52px + 强调色光晕；**"第一步"用实心 accent 圆是静态样式**，和 `data.active` 的语义打架（不点亮时第一步也亮着） | 眉标 `HOW IT WORKS`；发光序号 | 去掉静态第一步高亮（只在 `is-live` 时点亮）；kicker opt-in；正文 1.30 行高 |
| 6 | `compare` | 中间 62px "VS" 圆盘是"对比卡"最模板化的写法；左栏用 `--cmp-label: neg`（红）= 第二个色相；左右完全镜像同构 | VS 圆盘 + 红/青双色 | 左栏标签退回中性 `--text-3`；正文 -0.02em / 1.26 |
| 7 | `terminal` | 红黄绿交通灯点是 cliché（但这是终端卡，功能优先可接受）；**整卡满幅实底，留白只有 0.6%**，内容贴边 | 三色圆点 | 这属于"天生满幅"，自检里列为豁免并在本报告承认（见 §5） |
| 8 | `chapter` | `CHAPTER` + `02 / 05` + 幽灵数字三件套；标题 76px / 行高 1.14 / 字距 -0.018em 不够紧；副标 500 | **编号当装饰**（lead 报告 #3 点名的同一件事） | `label` 与 `counter` 都改 opt-in（默认只有 `no` + 标题 + 短线）；标题 84 / .98 / -0.035em；副标 320 |
| 9 | `bullets` | 菱形点 + 4 行文字，和 `steps` 几乎同构（只差序号）；行高 1.42 太松 | 眉标默认带；发光菱形点 | kicker opt-in；38px / 700 / 1.24 / -0.02；材质默认改 `paper` |
| 10 | `lower-third` | 姓名 850 字重 + **正**字距 .01em（中文字距为正会显得"散"） | 无（全库最干净的一张） | 900 / -0.028em / 1.02 |
| 11 | `cta` | 按钮 + `@handle` + 副标题三层，信息密度偏高；正文 880 / 1.22 不够紧 | 按钮上的 `＋` 前缀；发光投影 | 900 / 1.06 / -0.032em；副标 330 |
| 12 | `warning` | **`label` 硬编码默认 `"避坑"`**；**`--warn` = accent 混 `#FF9F1C` 的橙 = 第二个高饱和色**；斜纹 + 图标 + label 三层重复 | 危险斜纹 + 感叹号 + 标签，三重同义 | warn 锁到 accent（bold 用墨色）；label opt-in；正文 900 / 1.10 / -0.03em |
| 13 | `metric` | neon 下 `m-num` 也是渐变文字；`m-label` 是 700 字重 → 和 232px 数字抢重量，没有"900 对 300"的对撞 | 渐变字 + 发光细线 | 删渐变；数字 240 / 0.86 / -0.06；label 降到 360 |
| 14 | `timeline` | 正文 700 / 1.4 行高 / **正**字距；眉标默认带 | 眉标 | 35px / 700 / 1.28 / -0.018；kicker opt-in |
| 15 | `proscons` | 左右镜像同构；**左栏 `--neg` 红 + 右栏 accent = 两个高饱和色**；条目用短横做符号，和 bullets 的菱形重复 | 红/青双色 | 左栏退到中性灰（单色相）；条目 32 / 1.28 / -0.014 |
| 16 | `myth` | ✕ 红 + ✓ 青 = 两个色相；`误区` chip 也是红的 | 红叉 + 红 chip | ✕ / 删除线 / `误区` chip 全部退到中性；✓ 保留 accent |
| 17 | `definition` | kicker 默认 `"术语"`；词条 78px 但字距只 -0.022em；定义正文 600 字重 / 1.55 行高，像"小字注释" | 眉标 `术语` | kicker opt-in；词条 80 / 1.0 / -0.042；正文 380 / 1.42 |
| 18 | `flow` | 纵向 4 个同构 chip 盒子；卡高 707px、留白只剩 16%；眉标默认带 | **同构小卡网格** | kicker opt-in；材质改 `paper`；行高收紧后卡高 611px（留白 19%） |
| 19 | `tagcloud` | 结构其实是对的（主词实底 chip + 分级字号），但眉标默认带；字号阶梯 82/56/40/28 跳得硬；主词 chip 带发光 | 眉标 + 光晕 | kicker opt-in；材质 `paper`；词块行高 1.0 / -0.04em；去光晕 |
| 20 | `bignum-bg` | 11% 透明度做背景层是合理用途；但 `bn-sub` 的强调色短线 + 光晕是多余装饰；`127` 用 text 色 11% 在深底上几乎看不见 | 发光短线 | 材质改 `neon`（描边/发光在这个用途上反而成立）；字距 -0.075em |

**改前计数**：20 张卡里 **12 张带 kicker / label**（60%）——`title` `keypoint` `steps` `chapter` `bullets`
`warning` `metric` `timeline` `myth` `definition` `flow` `tagcloud`；**20 张默认全是 glass**（100%）；
**3 条 gradient-text 规则**（覆盖 `stat` × 2 材质 + `metric` × 1 材质）；CSS 里 **6 处纯 `#FFFFFF` 字面**；
标题行高 1.06 / 1.1 / 1.14；负字距最大只到 -0.055em（且只用在 metric 一个数字上）。

---

## 2. 改了什么（逐条对应黑名单）

| # | 设计准则 / 黑名单 | 改前 | 改后 | 证据 |
|---|---|---|---|---|
| 1 | **没有纯 `#fff` / `#000`**，中性色往品牌色偏 3-8 点 | CSS 6 处 `#FFFFFF` 字面；`--text: #FFFFFF`；bold 材质的结构墨色被 `_ensure_contrast` 推到纯 `#000000`；`--on-accent` 也是纯白 | 新增 `_tint_neutral()`：近白/近黑/无彩一律往 accent 偏 **5.5%**（纸墨 4.5%、终端底 7%），偏完再复核对比度。**全库 5 风格 × 4 材质 × 全部 token 扫一遍：纯白/纯黑 token = 0**，CSS 里字面 = 0 | `audit.json → contrast`；`cards.py` 的 `NEUTRAL_TINT` / `_tint_neutral` |
| 2 | **排版要有张力**：负字距 -0.02~-0.045em、行高 0.92-1.0、900 对 300 | 负字距规则 21 条，最大 -0.055em（只给 metric 数字）；标题行高 1.06/1.1/1.14；正文清一色 700-880 字重 | 负字距规则 **41 条**；主标题 -0.032 ~ -0.075em；标题行高 **0.86 / 0.95 / 0.98 / 1.0**；每张卡建立"900 主 / 330-380 辅"的对撞（`--kicker-weight` 从 650 降到 **400**，副标 500→330，`metric` label 700→360） | `cmp-same-theme.png`；`grep -c "letter-spacing: -"` = 41 |
| 3a | **每张卡都挂 kicker** → ≤1/3 | **12/20 = 60%**（其中 `keypoint`/`chapter`/`warning`/`myth`/`definition` 是 Python 里的硬编码默认值，不传也渲染） | **3/26 = 11.5%**（只剩 `title` 的 `EP.01`，以及 `warning`/`myth` 的 `避坑`/`误区`——这两个是"怎么读这张卡"的语义标签，不是装饰眉标）。字段全部保留，只是默认不渲染；`{{#kicker}}` 条件化 | `audit.json → after.kicker_ratio = 0.1154`；`_report.json → design_audit.default_rows[].kicker` |
| 3b | **`01·02·03` 当默认装饰** | `chapter` 默认 `CHAPTER` + `02 / 05` | `label` / `counter` 都改 opt-in，只有 `data.counter=true` 才显示计数；默认只有 `no`（幽灵数字）+ 标题 + 短线 + 副标 | `templates/chapter.html`；`_edge-chapter-nototal.png` |
| 3c | **渐变文字** 一律去掉 | 3 条 `background-clip:text` 规则（`stat` glass/neon、`metric` neon） | **0 条**。数字靠字号/字重/负字距撑冲击力 | `grep -c "background-clip: text"` = 0 |
| 3d | **默认毛玻璃** → glass ≤40% | 20/20 = **100%**（knowledge 的 `card_theme` 是 glass，所有卡都吃它） | 新增 `THEME_PLAN`：glass **10/26 = 38.5%**、paper 8、bold 4、neon 4。语义分工：glass = 浮在画面上的知识卡；paper = 被读到的编辑卡；bold = 砸出来的单点；neon = 界面/氛围卡 | `audit.json → after.glass_ratio = 0.3846`、`theme_plan`；`_plan-sheet.png` |
| 3e | **同构网格** | `flow` 纵向 4 个同构 chip；`stat` 三列同构；`proscons` 左右镜像 | **新模板**一律做结构差异：`checklist` 是描边方框 + 行分隔线（不是圆点）、`stat-pair` 是上下两行大小悬殊、`ticker` 是两条反向滚动条带、`number-hero` 是居中巨字 + 细字重句子。**老模板**：`stat` 改走 bold 色块（三列铺在整块色上更像"数据板"而不是三张小卡）、`proscons` 左栏退到中性灰 + 中缝细分隔线（镜像感弱化）。`flow` 的 chip 结构**没真正改掉**，见 §5 第 1 条 | `new-templates-widths.png`；`after/flow__*.png` |
| 3f | **信息密度与呼吸**：一卡一事、正文 ≤3 行、标题 ≤2 行、留白 ≥18% | `flow` 707px（留白 16%）、`warning` 留白 15.5% | 新增自检项：从 cards.js 几何探针量 `(内容上留白+下留白)/卡高`。**26 张里 24 张 ≥18%**（最低 = `title` 18.06% / `stat-pair` 18.10%；`terminal`/`ticker` 天生满幅，列为豁免）。行高收紧后多数卡变矮：`flow` 707→611、`tagcloud` 411→301、`timeline` 513→433、`steps` 556→458 | `_report.json → design_audit.default_rows[].whitespace` |
| 4 | **强调色锁定**：一张卡只用一个强调色 | `warning` 橙（accent 混 `#FF9F1C`）、`proscons` 红+青、`myth` 红+青、记号笔黄 | `--warn` 直接等于 accent（bold 用墨色）；`myth` 的 ✕/删除线/`误区` chip 退到中性灰；`proscons` 左栏退到中性灰；记号笔底色改 accent 同色相浅调。`--neg`/`--pos` 保留为 accent 同色相别名（外部还在读，不删） | `myth__*.png` / `proscons__*.png` / `warning__*.png` |
| 5 | **对比度 ≥4.5:1** | 主/次文字最低 7.15 / 5.36（都在 bold 材质上） | 全表 **26 模板 × 4 材质 × 4 文字角色 = 416 个组合，低于 4.5 的 = 0 个**，最低 **4.64**（bold 材质的三级文字）；默认材质下最低：正文 6.70 / 次要 4.84 / 三级 4.64 / 强调 4.75 | `audit.json → contrast`、`contrast-table.md` |

> 注：`text-2` 的最低值从 5.36 掉到 4.84 —— 因为中性色现在会往 accent 偏 5.5%，
> 亮度会挪一点，偏完统一再 `_ensure_contrast(…, 4.8)` 兜一次。**仍高于 4.5**，这是偏色换来的代价，如实记录。

---

## 3. 新模板一览（6 个，都有明确场景）

| 模板 | 场景 | 结构（和谁不重复） | 中间态 |
|---|---|---|---|
| **`number-hero`** 单数字英雄 | "三分钟""四十分钟""127 条"这种**一个数字就是一句话** | 数字居中、占 ~55% 卡高、900 字重 -0.075em；单位 0.17em 从属且只吃强调色；下面一句 340 细字重。**和 `metric` 的分工**：metric 是左对齐的"指标卡"（数字 + 细线 + 解释 + 脚注），number-hero 是居中的"一锤定音"（没有细线、没有脚注、没有眉标） | `partial` 数字滚动 |
| **`split-media`** 左图右文 | 有真实素材/B-roll 的镜头，图文并排 | 左 44% 图片（`aspect-ratio` + `object-fit:cover`，本地文件由 `inline_image()` 转 base64，headless 也读得到）+ 右正文 900 字重。**没有图时自动退化成整宽大字**，不留空框。`side` 可换边、`ratio` 可换裁切比 | 无（静态构图） |
| **`checklist`** 可执行清单 | "发布前四件事""这周要做完的" | 描边方框 + 行分隔线 + 逐条勾选。**和 `bullets` 的分工**：bullets 是"要点"（菱形点、松行距），checklist 是"待办"（方框、紧行距、勾选态） | `active` 逐条点亮（当前 = 强调描边 + 打勾，已过 = 实心 + 反白勾，未到 = 灰框） |
| **`stat-pair`** 两数对比 | "原价 299 → 现价 149""三小时 → 八分钟" | 上排小号 + 灰 + 删除线，下排 208px + 强调色 + 负字距；中间一个箭头 + 差额。**和 `compare` 的分工**：compare 是左右两栏**文字**对比，stat-pair 是上下两个**数字**对比 | `partial` 两个数字一起滚 |
| **`quote-card`** 金句卡 | 一句能被记住的话 | 左侧页边一枚 148px 强调色引号（块级 + 负下边距，不压字）+ 62px / 900 / -0.036em 正文 + 右对齐出处线。**和 `quote` 的分工**：quote 是"引一段话"（淡引号 + 作者行），quote-card 是"一句金句"（实心引号 + 更重的字 + 强调色出处线） | 无 |
| **`ticker`** 滚动关键词条 | 一期的关键词、"这一期反复出现" | 两条**反向**滚动的条带：上条 accent 实底 + 反白字，下条描边字。**和 `tagcloud` 的分工**：tagcloud 是一次性铺开的词云，ticker 是**会动的**条带（30fps 感） | `progress` 0→1：`--tick` 驱动 `translateX`，走满一遍正好无缝循环（轨道 = 两遍词表） |

新模板全部：
* 通过 `cards.validate()`（`--selftest` 的 26×4 矩阵 + 压力 + 边界用例都覆盖了）；
* 在 880 / 1560 两种卡片宽度下都不折行错乱、无溢出、字号压缩比 0.999~1.0（见 `new-templates-widths.png`）；
* `number-hero` / `stat-pair` / `checklist` 支持中间态，并进了动效自检。

---

## 4. 自检数字（都是真跑出来的）

命令：`./.venv/bin/python -m koubo.cards --selftest` → **✅ 全部通过**
（`projects/_selftest/cards/_report.json` 是机器可读证据；`projects/_selftest/design/after/` 是本次快照）

### 4.1 出图矩阵

| 项 | 数量 | 结果 |
|---|---|---|
| 模板 × 材质矩阵（26 × 4） | 104 张 | 宽度严格 == 880、四角全透明、画布留边 ≥40px、JS 排版 ready、无溢出、对比度达标 |
| 默认材质配比（不写 `@theme`） | 26 张 | 见 `_plan-sheet.png`（每张卡的材质 / 尺寸 / 留白占比都标在缩略图下面） |
| 压力测试（超长文本 / 5-6 项 / 中英混排 / 数字带单位） | 26 张 | 无溢出 |
| 边界用例（1 项 / 6 项 / 中文数字 / 无图 / 图右 / 滚动 50% / 28 字标题 …） | 26 张 | 无溢出，宽度都对 |
| 宽度扫描（880 / 900 / 1060 / 1240） | 104 张 | **溢出宽度数 = 0**（26 个模板全部），最小字号压缩 **0.999** |

### 4.2 对比度（WCAG 相对亮度，写进自检）

**全表 26 模板 × 4 材质 × 4 文字角色 = 416 个组合，低于 4.5:1 的 0 个。**
按"材质 × 角色"去重后最低的 5 个（同材质下所有模板共用一套 token，所以不按模板去重会得到 5 行一样的）：

| # | 材质 | 文字角色 | 前景 | 底板 | 对比度 |
|---|---|---|---|---|---|
| 1 | bold | 三级文字 `--text-3` | `#501C2B` | `#FF5C8A` | **4.64** |
| 2 | bold | 强调色 `--accent-ink` | `#4C1C29` | `#FF5C8A` | 4.75 |
| 3 | bold | 次要文字 `--text-2` | `#4B1A28` | `#FF5C8A` | 4.84 |
| 4 | paper | 三级文字 `--text-3` | `#6A6765` | `#FAF8F3` | 5.29 |
| 5 | bold | 正文 `--text` | `#15070B` | `#FF5C8A` | 6.70 |

> 全部最低值都落在 **bold（大字报）材质**上——因为它的底板是一整块高饱和强调色，
> 天花板本来就只有 ~7:1。**默认材质**（真出片时会用到的组合）下的最低值：
> 正文 **6.70**、次要 **4.84**、三级 **4.64**、强调 **4.75**。
> 完整 416 行见 `contrast-table.md`。

### 4.3 kicker / glass 占比（改前 vs 改后）

| 指标 | 改前 | 改后 | 要求 |
|---|---|---|---|
| 带 kicker / label 的卡 | **12 / 20 = 60%** | **3 / 26 = 11.5%** | ≤ 1/3 ✅ |
| 默认材质是 glass 的卡 | **20 / 20 = 100%** | **10 / 26 = 38.5%** | ≤ 40% ✅ |
| 材质分布 | glass 20 | glass 10 / paper 8 / bold 4 / neon 4 | — |
| gradient-text 规则 | 3 | **0** | 0 ✅ |
| 纯白 / 纯黑 token | 18（扫描 5 风格 × 4 材质） | **0** | 0 ✅ |
| 负字距规则数 | 21（最大 -0.055em） | **41**（主标题 -0.032 ~ -0.075em） | — |

### 4.4 9:16 下标题 >20 字会不会溢出

**不会溢出，降级策略是"先降字号，再折行，最后才截断"**（`cards.js` 的 `data-fit` 二分逼近）：

| 用例 | 标题字数 | 结果 |
|---|---|---|
| `title` sample | 17 字 | 96px，1 行 |
| `_edge-title-24chars.png` | **28 字** | 字号 96 → **79.5px**，折成 2 行，卡高 382px，**无溢出、无截断** |
| `_edge-title-long-en.png` | 34 字 + 中英混排 | 96 → **66.5px**，无溢出 |
| `stress title` | 30 字 + 英文小标 | 无溢出 |

降级顺序（`cards.js → fitOne()`）：
1. 在 `[data-min-size, 名义字号]` 里**二分找最大能放下的字号**（中文按词折行，不会把词切碎）；
2. 仍放不下 → `word-break: break-all` + `-webkit-line-clamp` 截断到 `data-max-lines`，
   同时写 `data-overflow="clamped"`；
3. 自检把 `data-overflow` 读回来，**任何一张卡被截断都会让 `--selftest` 失败**（所以这次是 0 张）。

### 4.5 留白（≥ 卡片高度 18%）

从 `cards.js` 新加的几何探针量（卡片盒 vs 子元素内容盒）：

| 区间 | 模板 |
|---|---|
| ≥40% | `quote-card` 48%、`tagcloud` 45%、`chapter` 43% |
| 30-40% | `compare` 36%、`lower-third` 34%、`stat` 33%、`definition` 32%、`cta` 32% |
| 20-30% | `timeline` 30%、`keypoint` 29%、`proscons` 28%、`steps` 27%、`checklist` 26%、`bullets` 26%、`myth` 25%、`bignum-bg` 25%、`metric` 24%、`number-hero` 23%、`split-media` 21% |
| 18-20% | `quote` 19.4%、`flow` 19.4%、`warning` 19.0%、`stat-pair` 18.1%、`title` 18.1% |
| 豁免（天生满幅 / 裸卡） | `terminal` 0.6%（终端窗口，padding 为 0 是设计）、`ticker` 0%（条带满幅）、`bignum-bg` / `title` / `chapter` / `lower-third`（裸卡，没有底板，"留白"是透明外扩，量不到） |

### 4.6 动效中间态

| 组 | 用例 | 帧数 | 结果 |
|---|---|---|---|
| `data.active` 逐条点亮 | steps / flow-v / bullets / timeline / proscons / flow-h / **checklist** | 4~7 帧 | 帧尺寸一致、**行布局位移 0.00px**、当前行与相邻行亮度差 ≥12 |
| `data.partial` 数字滚动 | stat / metric / **number-hero** / **stat-pair** | 5 帧 | 数字**文本框**中心漂移 0.0px、槽位位移 0.00px、`partial=1` 与不带参数**逐字节一致** |
| 兜底 | `active=99/非数字/None/-3`、`partial=2/脏值/-0.5` | 7 项 | 7/7 通过（越界夹到边界，脏值按最终态） |

> 本轮**修正了一条自检假设**：原来断言"当前行一定比相邻行**更亮**"——这只在深色卡上成立。
> `steps`/`bullets`/`proscons`/`flow` 现在默认走 `paper`（浅色纸面），当前行是"更实的墨 + 强调色水洗"，
> 反而**更暗**。断言改成 `|Δ| ≥ 12` 且**同一组帧内方向不许翻转**（保留了原回归价值）。

### 4.7 老数据兼容（不改 schema 语义 = 老数据必须还能出图）

拿 `git HEAD` 那一版 `cards.py` 里的 **20 套 sample 数据**，原样喂给新代码逐张出图：

| 项 | 结果 |
|---|---|
| `validate()` | 20/20 通过（没有删任何 key，只把 5 个硬编码默认值改成"不填就不渲染"） |
| 出图 | **20/20 成功**，宽度都 == 880，**无溢出** |
| 语义变化（刻意的视觉改动） | `chapter` 老数据（有 `total` 没 `counter`）→ **不显示 `02 / 05`**，但 `label` 显式给了仍然显示；`keypoint`/`warning`/`myth`/`definition` 不传 kicker/label → 不渲染 |
| 产物 | `projects/_selftest/design/compat/`（20 张） |

### 4.8 性能（机器负载 55，多会话共用，仅供参考）

三轮实测（同一台机器，多会话共用，负载在 52~167 之间跳，波动很大）：

| 轮次 | 负载 | p50 | 平均 | 最慢一张 | 浏览器冷启动 | 全量自检总耗时 |
|---|---|---|---|---|---|---|
| 中间轮 | 55 | 0.807s | 0.898s | 4.33s | 2.34s | 4m50s |
| 机器最忙那轮 | **167** | 0.980s | **1.485s** | 7.48s | 37.8s | 6m52s |
| **最终轮** | 52 | 0.920s | 0.899s | 2.88s | 2.05s | **4m24s** |

冷启动不计入单张。26 模板全量自检约 **300 张图**（104 矩阵 + 26 默认 + 26 压力 + 26 边界 + 104 宽度扫描 + 动效帧）。

---

## 5. 已知不足（不粉饰）

1. **`flow` 纵向仍然是 4 个同构 chip 盒子**。行高收紧后卡高从 707 降到 611、留白从 16% 升到 19%，
   但"结构差异"这条没真正解决。要彻底改得换成"编号纵向时间轴"或"一个大数字 + 小列表"，
   那会和 `steps` / `timeline` 撞车——留给下一轮决定。
2. **`terminal` 留白 0.6%**（padding 为 0 的窗口卡）。这是设计选择不是 bug，但它确实违反"留白 ≥18%"
   的字面要求；自检里把它列进豁免名单，这里明说。
3. **`ticker` 的第二行是描边字**（`-webkit-text-stroke` + 透明填充），属于装饰回声，不承担可读性；
   可读信息全在第一行的实底条上。如果要求"每一行都可读"，第二行得改成实色。
4. **`number-hero` 用中文数字时（"三"）在大字号下看起来像三道横条**。这是汉字字形本身，
   配上"分钟"单位能读成"三分钟"，但单独一张卡第一眼会误读。缓解办法：这种场合建议
   直接传 `value: "3", unit: "分钟"`（阿拉伯数字），或者接受它就是一枚极简图形。
5. **`bold` 材质的色块很响**。默认只有 4 张卡走 bold（stat / stat-pair / warning / cta），
   但 `sales` 这类高饱和 accent 会让它们变成整块亮粉。这是"大字报"的代价，
   需要安静的话把 `THEME_PLAN` 里对应项改成 `paper` 即可（一行）。
6. **`paper` 材质上"未到"态的字**（`.is-todo`）是 `opacity .52`，对比度只有 ~2.4:1。
   只在动效中间态出现（≤1 秒），不进入成片静帧，但严格说它不满足 4.5:1。
7. **对比度只覆盖"文字 vs 底板"**。裸卡（`title` / `chapter` / `lower-third` / `bignum-bg`）
   的底板是视频画面，无法预知，只能靠 `text-shadow` 兜底——这是老问题，本轮没解决。
8. **`split-media` 的图片裁切**用 `object-fit: cover` 硬裁，没有智能构图/主体检测。
   人像脸可能被裁掉一半。管线侧如果要做"主体居中"，得在传图前先裁好。
9. **没有做"镜头语言"**。lead 报告里的 #1（镜头同质化）、#8（节奏平均）、#10（色调偏闷）
   属于 `visuals.py` / `render.py` 的范畴，本轮明确没碰。

---

## 6. 复现

```bash
cd <项目根目录>

# 1) 全量自检（26 模板 × 4 材质 + 压力 + 边界 + 宽度扫描 + 动效中间态）
./.venv/bin/python -m koubo.cards --selftest

# 2) 设计审计（对比度全表 / kicker 与 glass 占比 / 改前改后对照图 / 新模板画幅）
./.venv/bin/python projects/_selftest/design/audit.py

# 3) 单张预览
./.venv/bin/python -m koubo.cards --render number-hero --width 880 --style knowledge \
  --data '{"value":"40","unit":"分钟","label":"以前一条片子手剪要这么久"}' --out /tmp/nh.png

# 4) 模板清单 / schema
./.venv/bin/python -m koubo.cards --list
./.venv/bin/python -m koubo.cards --schema ticker
```

产物（`projects/_selftest/design/`）：

| 文件 | 是什么 |
|---|---|
| `cmp-same-theme.png` | **同材质**（`knowledge@glass`）改前 / 改后对照，8 个模板 |
| `cmp-default.png` | **默认外观**（不写 `@theme`）改前 / 改后对照，8 个模板 |
| `new-templates-widths.png` | 6 个新模板 × 9:16(880) / 16:9(1560) |
| `after/_plan-sheet.png` | 26 张卡的默认材质配比表（材质 / 尺寸 / 留白 / 是否带眉标） |
| `after/_contact2.png` | 26 模板 × 4 材质的分节联系表 |
| `after/_anim-steps.png` / `_anim-count.png` | 逐条点亮 / 数字滚动的多帧条带 |
| `before/` `after/` | 两轮全量出图快照（改前 217 张 / 改后 307 张） |
| `compat/` | 20 套**旧 sample 数据**喂新代码的出图（向后兼容证据） |
| `audit.json` `contrast-table.md` | 全部审计数字（机器可读 + markdown 表） |

---

## 7. 给接线的人（lead）注意

1. **默认材质变了**。`style_key` 不写 `@theme` 时，材质由 `cards.py` 的 `THEME_PLAN` 决定
   （glass 38.5% / paper / bold / neon）。`knowledge` / `story` / `sales` / `news` 都会吃到配比；
   `minimal` 因为**显式声明了 `card_theme="paper"`**，整套卡仍然全走 paper（尊重风格自己的选择）。
   想退回旧行为：`KOU BO_CARDS_THEME_PLAN=0`（环境变量名见 `cards.THEME_PLAN_ENV`），
   或者 `style_key="knowledge@glass"` 显式指定。
2. **`chapter` 的 `02 / 05` 默认不显示了**。要计数必须显式传 `counter: true` + `total`。
   老数据（只传 `no`/`total`）不会报错，只是不显示计数——这是刻意的视觉改动，不是 schema 变更。
3. **kicker / label 默认不渲染**。字段还在，`validate()` 也不要求；LLM 那边如果还想让它生成眉标，
   要么在 prompt 里明确"只有 1/3 的卡需要 kicker"，要么让它别生成（推荐后者）。
4. **新模板的 `data` 都很小**：`number-hero{value,label}`、`split-media{text,image?}`、
   `checklist{items}`、`stat-pair{before,after}`、`quote-card{text,source?}`、`ticker{items}`。
   `llm.py` 的 `card_menu()` 会自动把 6 个新模板列进菜单（已确认走的是 `list_templates()`），
   缓存 key 里也带了模板清单，所以旧缓存会自动失效。
5. **`split-media` 的 `image` 传本地路径**（相对仓库根或绝对路径都行），
   `cards.inline_image()` 会读成 base64 data URI；文件不存在就静默走"无图"分支，不会出破图。
   远端 URL 会被原样塞进 `<img src>`，但 headless 截图时取不到——**只传本地文件**。
6. **`render_card` / `render_frames` 的签名没动**，`template_schema()` / `validate()` / `list_templates()` 向后兼容。
