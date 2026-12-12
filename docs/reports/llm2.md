# LLM 理解层 v2：顺带产出「配镜检索词」`broll`

> 交付人：agent `llm2` ｜ 改动文件：`koubo/llm.py`（在 v1 上扩展，未重写）+ 本报告 + 自检产物 `projects/_selftest/llm2/`
> 未改 `stock.py` / `visuals.py` / `pipeline.py`（接线交给 lead），未安装任何依赖，未发任何外网请求，未 commit。
>
> 一句话：LLM **在同一个请求里**多返回一个 `broll` 字段（每句 1-3 个 2-6 字的画面检索词），
> 逐项校验、逐项丢弃；没有 key / 模型失败 / 旧模型不给该字段时，规则版 `broll` 兜底，
> **两个分支取 broll 的写法完全一致**。实测「只用 broll 词查素材库」命中 **17/18 = 94%**。
>
> 自检：`./.venv/bin/python -m koubo.llm --selftest` → **24/24 PASS**（原 17 项 + 新增 7 项；全程本地 mock，未访问外网）

---

## 0. 为什么这么做

`stock.match()` 的查询词只有一个来源：台词文本。它的 `_query_terms()` 做的是
「内容词表命中 + 2-gram 重叠」，所以台词里没写出来的画面（"失眠"这句话里的**床**、"枕头"这句话里的**卧室**）
永远搜不到；而台词里顺带出现的虚词/概念词（"素材""这个""性价比"）又会把查询带偏。

让 LLM 直接写出「这句该去素材库搜什么画面」，等于把"词面重叠"换成"语义配镜"。
成本上不额外发请求：`broll` 只是同一次 chat completion 里多要一个字段（§6）。

---

## 1. 新增字段契约（先看这张表就够接线）

```python
res = llm.enrich(lines, style_key=..., title=..., options=..., cache_path=...)

res["lines"][k]["broll"]    # list[str]，0-3 项，每项 2-6 个汉字；与 card/data/keyword/emphasis/role 平级
res["broll"]                # {int line_index: list[str]}，**每一句都有**（长度 = len(lines)）
```

| 层 | 字段 | 类型 / 约束 | 何时有值 |
|---|---|---|---|
| 每句 | `lines[k].broll` | `list[str]`，`0 <= len <= 3`，每项 2-6 个汉字 | `source ∈ {llm, cache}` 且该句至少有 card / keyword / emphasis / broll 之一时才出现在 `lines` 里（老契约不变）；模型给了合法值 → 用模型的（**含模型明确给的 `[]`**）；模型没给该字段 → 规则兜底 |
| 顶层 | `res["broll"]` | `dict[int, list[str]]`，键 0 基句下标，覆盖每一句 | **永远有**（llm / cache / rules 都有）。取值优先级：`lines[k].broll`（模型合法值，含空数组）> 规则 `broll_from_text(台词)`；JSON 落盘后键变字符串 |

三个 source 的行为（关键：`rules` 分支也能拿到 broll，但 `lines` 仍是空的，老调用方零影响）：

| `source` | `lines` | `lines[].broll` | `res["broll"]` |
|---|---|---|---|
| `llm` | 部分句（≥1 字段可用的句子） | 有；模型漏给时规则补，并记 note | 全句覆盖 |
| `cache` | 缓存里的句子 | 有；旧缓存（v2 前）缺字段的按句规则补齐 | 全句覆盖 |
| `rules` | **`[]`（不变）** | — | 全句覆盖（规则） |

`broll` 的来源在每句上有标记，但**不落到输出里**（`_broll_from` / `_broll_missing` 在返回前被清掉），
所以 `res` 的形状仍是：`{source, lines, chapter_titles, title, broll, notes}`（v1 的 5 个键 + `broll`）。

示例（`source="llm"`，自检场景 `scenario_broll_ok.json`）：

```json
{"source": "llm",
 "lines": [{"i": 0, "card": "keypoint", "data": {...}, "keyword": "剪辑不",
            "emphasis": ["剪辑不"], "role": "point", "broll": ["代码", "流程"]}, ...],
 "chapter_titles": {0: "剪辑自动化流程"},
 "title": "剪辑自动化：三小时压到八分钟",
 "broll": {"0": ["代码", "流程"], "1": ["时间特写", "代码"], "2": ["笔记", "写字"],
           "3": ["人像", "说话"], "4": ["屏幕", "时钟"], "5": ["电脑", "键盘", "代码"]},
 "notes": ["批 1/1：6 句，prompt 1905 字 ≈ 1245 tokens，max_tokens=1250", ...]}
```

> 注：`lines` 可能比稿子短（老行为）。所以**取 broll 请用 `res["broll"]`**，不要只遍历 `lines`，
> 否则"这句没出卡但该配画面"的句子会被漏掉。

---

## 2. 校验规则（和现有风格一致：逐项丢弃，不整条失败）

模型说错话是常态。`_valid_broll(raw, text)` 的规则如下，**任何一项不合格只丢那一项**，绝不整条失败：

| # | 规则 | 不合法时 | note 文案（`notes` 里能看到） | 自检证据 |
|---|---|---|---|---|
| 1 | `broll` 必须是数组（`list` / `tuple`） | 整项丢弃 → `[]` | `broll 不是数组（str），整项丢弃` | 脏数据第 1 句（`"失眠、枕头"`） |
| 2 | 每项必须是字符串 | 丢该项 | `broll 第 n 项不是字符串（int）` | `_valid_broll` 直调（§2 末尾） |
| 3 | 每项只允许汉字（不能有标点/字母/数字/空格，内部空格会被去掉） | 丢该项 | `broll '枕头，我劝你先别买' 含非中文/标点，是句子不是检索词` | 脏数据第 6 句 |
| 4 | 每项 2-6 个汉字 | 丢该项 | `只有 1 个字，搜不出画面` / `超过 6 个字（11）` | 脏数据第 2/3/4 句 |
| 5 | 不能是停用词 / 太泛词 / 抽象情绪词（`_BROLL_BAN`，69 词：这个·东西·视频·素材·内容·画面·台词·成片·工作台·焦虑·迷茫·效率·性价比…） | 丢该项 | `broll '这个' 太泛，检索无意义` | 脏数据第 5 句（`这个/东西/焦虑`） |
| 6 | 不能与台词**完全相同**（比较前去标点，`_norm_cn`） | 丢该项 | `与台词完全相同（等于抄一遍）` | 直调 `["先别买"]` vs 台词 `先别买。` → `[]` |
| 7 | 最多 3 项 | 留前 3 个 | `broll 给了 5 项（上限 3），只留前 3 个` | 脏数据第 2 句 |
| 8 | 重复项 | 去重（不记 note） | — | 直调 `["枕头","枕头"]` → `["枕头"]` |
| 9 | 全都不合法 | `broll: []` | `broll 全部不合格，置空（这句不配实拍素材）` | 脏数据第 1/3/4/5/6 句 |
| 10 | 字段**缺失**（旧模型 / 旧 prompt / 旧缓存） | **不等于失败**：该句用规则 broll | `N 句返回里没有 broll 字段（旧模型/旧 prompt），已用规则 broll 兜底` | 自检第 19/20 项 |
| 11 | 模型给了 `[]`（明确表示"这句没画面"） | 保留 `[]`，不额外记 note | — | 自检第 18 项第 2 句之外的空数组 |

边界行为（`_valid_broll` 直调，本机实测）：

```
None            -> []      ['broll 不是数组（NoneType），整项丢弃']
{} / 3 / True   -> []      ['broll 不是数组（dict/int/bool），整项丢弃']
[]              -> []      []                      # 模型明确说"没画面"：安静接受
['枕头','枕头']  -> ['枕头']  []                      # 去重
['枕头','床上','早起','手机'] -> ['枕头','床上','早起']  ['给了 4 项（上限 3），只留前 3 个']
[' 枕 头 ']      -> ['枕头']  []                      # 内部空格去掉后合法
['abc']         -> []      ["含非中文/标点，是句子不是检索词"]
['枕头!']        -> []      ["含非中文/标点，是句子不是检索词"]
['先别买']        -> []      ["与台词完全相同（等于抄一遍）"]     # 台词 = 先别买。
```

「与台词完全相同」只有这一条硬关系；**刻意不要求**「broll 必须在台词里出现」——
规则兜底会把"失眠"扩成`睡觉/床上`（台词里没有"床"），这类跨词映射正是 broll 的价值，
要求子串命中会把它们全杀掉（见 §9 已知不足 5）。

---

## 3. prompt 升级（`PROMPT_VERSION` 3 → 4，缓存自动失效）

`SYS_PROMPT` 从 **813 字 / 16 行**变成 **1090 字 / 17 行**（+277 字，见 §6 成本）。
三处改动：

1. 首段职责：`…抽哪个关键词作为重点、**这句话该去素材库里搜什么画面**，并给每一章起一个短标题…`
2. JSON 结构模板里每句多一个字段（同时给两个示例词，锚定"短词不是句子"）：
   ```json
   {"i": 0, "card": "keypoint", "data": {"text": "..."}, "keyword": "关键词",
    "emphasis": ["高亮词"], "role": "point", "broll": ["失眠", "枕头"]}
   ```
3. 新增硬性规则 9（原文）：

   > 9. broll：这句去**素材库**里搜画面用的检索词，1-3 个，每个 2-6 个汉字。只写具体、看得见、实拍素材真能拍到的**人物 / 物体 / 场景 / 动作**（例：「失眠」「枕头特写」「深夜卧室」「扫码支付」「健身房里练深蹲」→ 缩写为「健身房」「深蹲」）。不要抽象情绪词或概念（「焦虑」「迷茫」「性价比」「效率」），不要整句、不要标点、不要只写一个字、不要写品牌名。与这句台词完全相同的词不要写。这句本来就不适合配实拍画面（纯观点、纯数字、章节过渡）就给 []。

版本与缓存：

| 项 | 旧 | 新 | 作用 |
|---|---|---|---|
| `PROMPT_VERSION` | `"3"` | `"4"` | 进 digest，旧缓存自然不命中（第一次跑会重新请求一次） |
| `CACHE_VERSION` | `2` | `3` | 缓存 payload 形状变了（`lines[].broll` + 顶层 `broll` 表） |
| `max_tokens` 预算 | `min(3200, 140×句数+260)` | `min(3600, 165×句数+260)` | 给每句多留 ~25 tokens（实测只用 ~8，见 §6） |

`_digest()` 还把 `cards.list_templates()` 算进去（v1 的设计），所以卡片模板增删同样会让缓存失效。

---

## 4. 规则兜底（没有 key / LLM 失败 / 旧模型）

`broll_from_text(text)` —— **和模型输出同一套校验函数**，所以两个分支的数据是同构的：

1. **第一段：台词里直接出现的内容词**。取 `stock.CONTENT_LEXICON` 里出现在台词中的词
   （长的优先，被更长命中词包含的短词丢掉，最多 3 个）。这段命中率最高，因为素材库的 tag
   很大一部分就来自同一张词表。
2. **第二段：同义词/具体化表**。`_BROLL_RULES`：32 组 `(台词触发词) → (画面检索词)`，
   把"语义对但字面不对"的词补上。节选：

   | 台词触发词 | 检索词 |
   |---|---|
   | 记忆棉 / 零压 / 床垫 | 记忆棉、枕头 |
   | 枕套 | 枕套、枕头 |
   | 枕头 / 枕 | 枕头、床上 |
   | 颈椎 / 脖子 / 侧睡 / 落枕 | 脖子、枕头 |
   | 失眠 / 睡不着 / 睡过头 / 半夜 / 熬夜 / 早上 / 睡 | 睡觉、床上 |
   | 闹钟 | 闹钟、早起 |
   | 剪辑 / 剪映 / 剪字幕 / 渲染 / 出片 | 电脑、键盘 |
   | 字幕 / 逐词 / 高亮 | 屏幕、文字 |
   | 口播 / 出镜 | 人像、镜头 |
   | 配音 / 录音 / TTS | 人像、说话 |
   | 代码 / 命令 / 脚本 / 模板 | 代码、键盘 |
   | 价格 / 便宜 / 打折 / 原价 / 块钱 | 价格、钞票 |
   | 库存 / 囤 / 拍完 | 库存、仓库 |
   | 小孩 / 宝宝 / 宠物 / 猫 / 狗 | 小孩、宠物 |
   | 机洗 / 拆洗 / 洗 | 洗衣机 |

   注意表里**只有 2-6 字的词**（"床"这种单字虽然最准，但过不了校验，所以映射成"床上"——
   `stock` 的查询会把"床上"拆出内容词"床"命中素材 tag，一样有效）。
3. 两段都过 `_broll_item_ok`（2-6 汉字 / 非停用词 / 不与台词相同），**抽不出就返回 `[]`，绝不硬编**。

真实样例（`broll_from_text` 本机输出）：

```
"因为它真的会让你睡过头。"          -> ['睡觉', '床上']
"这个枕头，我劝你先别买。"          -> ['枕头', '床上']
"第一，它是零压记忆棉，脖子不悬空，侧睡不压手。" -> ['记忆棉', '脖子', '枕头']
"第三，它能拆洗，机洗不变形，家里有小孩宠物也不怕。" -> ['宠物', '小孩', '洗衣机']   # 词对，素材库没有
"这件事情很重要。"                  -> []                      # 抽象句：不硬编
```

规则 broll 的落点：

* `source="rules"`（无 key / 401 / 超时 / 非 JSON / 全非法）→ `res["broll"]` 全句覆盖，`lines` 仍为 `[]`；
* `source="llm"` 但模型某批漏了 `broll` 字段，或没覆盖到那句 → 该句用规则值补上（§2 规则 10）；
* `source="cache"` 但缓存是 v2 之前的 `lines`（没有 broll 字段）→ 逐句规则补齐，**仍然算缓存命中、0 请求**。

---

## 5. 和素材库对得上：只用 broll 词查 `stock.match()`（实测）

验证方法（自检第 22 项，`projects/_selftest/llm2/stock_broll_match.json`）：

```python
index = stock.scan(["assets/stock/test"])                 # 27 个素材（16 个目录，含 3 个坏文件）
terms = llm.broll_from_text(line.text)                    # 规则模式，不用 key
m = stock.match(" ".join(terms), index)                   # 只喂 broll，不喂台词
```

| 指标 | 值 |
|---|---|
| 素材库条目 | 27（图片 17 / 视频 10，`aspect` 含 9:16 / 16:9 / 4:3 / 1:1） |
| 查询句数 | 18（`examples/01-koubo.txt` 9 句 + `examples/03-sales.txt` 9 句） |
| 命中（`score ≥ 1.0`，不传 aspect） | **17/18 = 94%**（01: 9/9，03: 8/9） |
| 命中（`aspect="9:16"`，模拟竖屏成片） | **17/18 = 94%**（只换了 2 句的素材：横屏键盘 → 竖屏手机屏） |
| 耗时 | 0.58s（建索引 0.54s 已含在内） |
| 未命中 | `03-sales.txt#6`（宠物/小孩/洗衣机：素材库里根本没有宠物/小孩/洗衣机） |

### 5.1 逐句结果（规则模式，人工判"能不能搜到画面"）

`✔` = broll 能直接搜到合理画面；`△` = 有一个词偏抽象、素材命中靠另外的词。
素材列是"只用 broll 词做 query 时 `stock.match()` 返回的最优素材 + 命中的 tag"。

**examples/01-koubo.txt（9 句，电脑/剪辑工作流，抽象度偏高）**

| # | 台词 | 规则 broll | 判定 | stock 命中（score / 命中 tag） |
|---|---|---|---|---|
| 1 | 别再用剪映一条条抠字幕了。 | 电脑/键盘/屏幕 | ✔ | `work/keyboard_键盘代码.jpg` 2.383 / 电脑·键盘 |
| 2 | 一个三分钟的口播，剪字幕要四十分钟， | 人像/镜头/电脑 | ✔ | `people/portrait_friend_人像朋友.jpg` 3.531 / 人像·镜头 |
| 3 | 做封面再来二十分钟。 | 手机/屏幕/时钟 | △ `时钟` 偏抽象 | `phone/phone_screen_手机屏幕.jpg` 2.322 / 屏幕·手机 |
| 4 | 我把这套流程全写成代码：配音、字幕、卡点、封面， | 代码/流程/人像 | △ `流程` 偏抽象 | `people/portrait_friend_人像朋友.jpg` 2.443 / 人像 |
| 5 | 一条命令出九个平台的成片。 | 代码/键盘/手机 | ✔ | `work/keyboard_键盘代码.jpg` 2.44 / 代码·键盘 |
| 6 | 第一，字幕逐词高亮，不用手调。 | 屏幕/文字 | ✔ | `phone/phone_screen_手机屏幕.jpg` 2.117 / 屏幕·文字 |
| 7 | 第二，画面自动配素材，没有素材就用代码生成背景。 | 代码/键盘 | ✔ | `work/keyboard_键盘代码.jpg` 2.429 / 代码·键盘 |
| 8 | 第三，封面和三版标题一起生成，你只管点发布。 | 手机/屏幕 | ✔ | `phone/phone_screen_手机屏幕.jpg` 2.319 / 屏幕·手机 |
| 9 | 想要这套工作台，评论区扣「口播」。 | 工作/人像/镜头 | ✔ | `people/portrait_friend_人像朋友.jpg` 3.529 / 人像·镜头 |

**examples/03-sales.txt（9 句，枕头带货，具体度正常）**

| # | 台词 | 规则 broll | 判定 | stock 命中（score / 命中 tag） |
|---|---|---|---|---|
| 1 | 这个枕头，我劝你先别买。 | 枕头/床上 | ✔ | `sleep/bed_room_卧室睡觉.jpg` 2.668 / 床·枕头 |
| 2 | 因为它真的会让你睡过头。 | 睡觉/床上 | ✔ | `sleep/bed_room_卧室睡觉.jpg` 2.548 / 床·睡觉 |
| 3 | 第一，它是零压记忆棉，脖子不悬空，侧睡不压手。 | 记忆棉/脖子/枕头 | ✔ | `sleep/bed_room_卧室睡觉.jpg` 2.659 / 枕头·记忆棉 |
| 4 | 第二，枕套是凉的，夏天不闷汗，我连续用了二十一天， | 枕套/枕头/床上 | ✔ | `sleep/bed_room_卧室睡觉.jpg` 3.905 / 床·枕头·枕套 |
| 5 | 早上起来头不胀。 | 早上/睡觉/床上 | ✔ | `sleep/bed_room_卧室睡觉.jpg` 2.539 / 床·睡觉 |
| 6 | 第三，它能拆洗，机洗不变形，家里有小孩宠物也不怕。 | 宠物/小孩/洗衣机 | ✔（词对） | **未命中**：素材库没有宠物/小孩/洗衣机 |
| 7 | 重点是价格，日常二百九十九，今天只要一百四十九。 | 价格/钞票 | ✔ | `money/cash_钞票现金.jpg` 2.654 / 价格·钞票 |
| 8 | 三百个库存，拍完恢复原价。 | 原价/库存/价格 | ✔ | `stock/warehouse_仓库库存.jpg` 2.66 / 原价·库存 |
| 9 | 链接在左下角，闭眼入。 | 链接/手机 | ✔ | `phone/phone_screen_手机屏幕.jpg` 1.234 / 手机 |

统计：**47 个检索词里 45 个能直接搜到对应画面（95.7%）**；句子级 16/18 全部词都合适，2 句各有 1 个偏抽象词
（`时钟`、`流程`）。03（带货稿）9/9 全中——**越具体、越实物化的稿子，broll 收益越大**。

### 5.2 5 个"tag 对得上"的例子（可直接核对）

| broll（模型/规则给的检索词） | 命中素材 | 命中 tag | 为什么算对 |
|---|---|---|---|
| 枕套 / 枕头 / 床上 | `sleep/bed_room_卧室睡觉.jpg` | 床、枕头、枕套 | 台词在讲枕套，素材 tag 直接命中 3 个同义词，score 3.905（全场最高） |
| 价格 / 钞票 | `money/cash_钞票现金.jpg` | 价格、钞票 | "日常二百九十九"是价格句，配钞票/现金特写合理 |
| 原价 / 库存 / 价格 | `stock/warehouse_仓库库存.jpg` | 原价、库存 | "三百个库存，拍完恢复原价" → 仓库货架，语义完全对上 |
| 人像 / 镜头 / 电脑 | `people/portrait_friend_人像朋友.jpg` | 人像、镜头 | "口播/镜头" → 出镜人像，比台词文本命中更准（台词里没有"人像"） |
| 屏幕 / 文字 | `phone/phone_screen_手机屏幕.jpg` | 屏幕、文字 | "字幕逐词高亮" → 手机屏幕上的文字，方向正确 |

反例（也贴出来，别只看好的一面）：
`代码 / 流程 / 人像` → `人像朋友`（只有"人像"被用上，"流程"在素材库里只有白板流程图一条弱 tag，输给了人像）；
`宠物 / 小孩 / 洗衣机` → **无命中**（词没错，是素材缺口）。

---

## 6. 成本增量（broll 不额外发请求）

| 项 | 实测值 |
|---|---|
| 请求数 | **不变**：仍然是「1 次 / 批」，broll 在同一份 JSON 里返回（自检第 17 项实测 1 次请求） |
| 用户 prompt（句子部分） | **零增量**：`_build_user_prompt` 一行没改（自检第 23 项） |
| system prompt | 813 → 1090 字（**+277 字，+34%**）；`estimate_tokens` 513 → 745（**+232 tokens / 请求**，上限估计） |
| 输出（实测单句 JSON） | `{"i","card","data","keyword","emphasis","role"}` = 162 字 / 63 tokens → 加 broll 后 185 字 / 71 tokens，**+8 tokens / 句** |
| 输出预算（`max_tokens`） | 140 → **165 tokens / 句**（+25，留余量；上限 3200 → 3600） |
| 一条 22 句稿（round-1 口径：2 批、prompt ≈2200 tokens、输出 ≈2090 tokens） | gpt-4o-mini ¥0.0114 → **¥0.0127（+¥0.0013 / 条，+11%）**；deepseek-chat ¥0.0211 → **¥0.0235（+¥0.0023 / 条，+11%）** |
| 缓存命中 | +0（老行为）；稿子改一句 → 全量重算（老行为） |
| 失败成本 | 不变：最坏 1 次请求（broll 不触发任何重试） |

价格口径：gpt-4o-mini $0.15 / $0.60 每 1M tokens（输入/输出）、$1≈¥7.2；deepseek-chat ¥2 / ¥8 每 1M。
**仅为量级估算**（2026-11 公开价，随官方调整；token 数按"汉字 1 字 ≈ 1 token"的上限估）。
结论：**broll 的边际成本 ≈ 每条片子多花 1-2 厘钱（+11%）**，比单独再发一次抽词请求（≈ +100% 请求数）便宜一个量级。

---

## 7. 自检：24/24 PASS（原 17 项 + 新增 7 项）

```
$ ./.venv/bin/python -m koubo.llm --selftest
口播工坊 · LLM 理解层自检（mock OpenAI 服务 @ 127.0.0.1，未访问任何外网）
──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
场景                            期望                        实际 source         请求  结果
──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
无 key（外网 base）                rules / 0 请求              rules              0  PASS
  └ provider.ok=False，请求数 0；LLM 未启用：未配置 api_key（options['llm']['api_key'] 或 KOUBO_LLM_KEY…
完整链路（mock ok）                 llm / 字段全合法               llm                1  PASS
  └ 6/6 句；章标题 {0: '剪辑自动化流程'}；视频标题 '剪辑自动化：三小时压到八分钟'；prompt 1905 字 ≈1245 tokens；请求体 OK；0.05s
401 鉴权失败                      rules / 只 1 次请求           rules              1  PASS
  └ LLM 没给出可用结果，降级规则（首个错误：http: HTTP 401：{"error": {"message":
超时（server 3s / client 0.9s）   rules / <2.5s 返回          rules              1  PASS
  └ 0.90s 返回；LLM 没给出可用结果，降级规则（首个错误：timeout: 请求超时（>0.9s）
非 JSON 回复                     rules / 不抛异常              rules              1  PASS
  └ LLM 没给出可用结果，降级规则（首个错误：json: 响应不是 JSON（前 200 字）：抱歉，这段稿子我暂时无法处理
返回值全非法（card 名不存在）             rules / lines=[]          rules              1  PASS
  └ notes 39 条，例：LLM 没给出可用结果，降级规则
部分非法（丢卡保词 / 丢词保卡）             llm / 逐条降级                llm                1  PASS
  └ 第1句 card=None kw='先定一'；第2句 card=None kw='配音的'；第3句 card=keypoint kw=''；章标题 {0: '三条硬规矩'}
缓存命中                          cache / 0 新请求             cache              0  PASS
  └ 首次 1 请求 → 第二次仍 1 请求；缓存命中（cache_hit.json，digest 305b8add84…），未发请求
稿子改动 → 缓存失效                   llm / 新请求                 llm                1  PASS
  └ 新请求 1 次
长稿分批（45 句）                    ≥2 批 / ≤20 句 / ≤6000 字   3 批                3  PASS
  └ 每批句数 [20, 20, 5]；prompt 字数 [2309, 2334, 1866]；结果 45 句
本地网关免 key（127.0.0.1）          ok=True / llm             ok=True·llm        1  PASS
  └ 本地地址允许无 key，正常出结果
不认 response_format → 重试       llm / 2 次请求               llm                2  PASS
  └ 请求 2 次（第 1 次 400，去掉 response_format 后成功）
越界 i（999）                     rules / 丢弃                rules              1  PASS
  └ LLM 没给出可用结果，降级规则
解析容错（代码围栏 / 夹白话）              llm / 都能取出 JSON           llm                1  PASS
  └ 围栏包裹后仍出 6 句；夹白话也能解析
脏输入（空句/半个 Line/坏缓存路径）         不抛异常                      llm                1  PASS
  └ 2 句可用；缓存写失败被吞掉
base 归一化 / 配置优先级              6 条 base 全对 / options 压 envok                 0  PASS
  └ openai·deepseek·ollama·local·custom·写全路径；options.llm.model 压过 KOUBO_LLM_MODEL
data 强转 / 必填校验（11 例）          该成的成、该丢的丢                 ok                 0  PASS
  └ stat.items 字符串→[{value,label}]；proscons 逗号串→list；非法 enum 丢字段；缺必填/未知卡→None
broll 正常命中（同一请求）              llm / 每句 1-3 个合法词         llm                1  PASS
  └ 0:代码/流程；1:时间特写/代码；2:笔记/写字；3:人像/说话
broll 脏数据逐项丢弃（7 例）            llm / 该留的留该丢的丢            llm                1  PASS
  └ 得到 {0: [], 1: ['枕头', '床上', '早起'], 2: [], 3: [], 4: [], 5: [], 6: ['枕套', '枕头特写']}；丢弃原因 note 18 条
无 broll 字段（旧模型）               llm / 规则 broll 兜底         llm                1  PASS
  └ 6/6 句规则兜底；例 0:['代码', '流程', '电脑']
旧缓存无 broll（补齐）                cache / 0 请求 / 规则补齐       cache              0  PASS
  └ 6 句全补齐；请求 0 次
规则兜底 broll（无 key）             rules / 全句覆盖 / 0 请求       rules              0  PASS
  └ 6/6 句有词；全部过校验=True；lines=[] 老契约不变
broll 驱动配镜（stock.match）       命中率 ≥ 80% / tag 对得上       94%                0  PASS
  └ 素材库 27 条；01-koubo.txt 9/9、03-sales.txt 8/9 → 合计 17/18 = 94%；未命中 03-sales.txt#6
broll 成本增量                    1 次请求 / 增量固定              +277 字             0  PASS
  └ system prompt 813 → 1090 字（≈ +232 tokens/请求）；输出预算 +25 tokens/句；总 prompt 1905 字 ≤ 6000
──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
合计 24/24 通过；产物目录 projects/_selftest/llm2
```

新增 7 项各自验的是什么：

| 项 | 验什么 | 断言（代码里写的） |
|---|---|---|
| 17 broll 正常命中 | 正常链路 + 每句合法 + 与顶层表一致 + prompt 里讲清了 broll | `source="llm"`、每句 `1<=len<=3`、每项过 `_broll_item_ok`、`lines[].broll == res["broll"][i]`、system prompt 含"broll"/"素材库"、**1 次请求** |
| 18 broll 脏数据（7 例） | 字符串 / 5 项 / 单字 / 超长 / 停用词 / 抄台词 / 混着来 | 逐句期望值（`_BROLL_DIRTY_EXPECT`）+ ≥8 条丢弃 note + 不崩 + 其它字段仍可用 |
| 19 无 broll 字段 | 旧模型 / 旧 prompt 不给该字段 | **仍 `source="llm"`**，每句 `broll == broll_from_text(台词)`，note 含"没有 broll 字段" |
| 20 旧缓存无 broll | v2 之前写的缓存文件 | **仍 `source="cache"`、0 请求**，`res["broll"]` 与缓存里的 `lines[].broll` 都补齐 |
| 21 规则兜底 | 无 key 时 `enrich()` 也给 broll | `source="rules"`、`res["broll"]` 覆盖全句、每项合格、**`lines=[]` 老契约不变**、0 请求 |
| 22 broll 驱动配镜 | broll 真能驱动 `stock.match()` | 27 条素材、18 句查询、命中率 ≥ 80%、全部规则词过校验 |
| 23 成本增量 | 不额外发请求 / 增量固定 | 整个 enrich 只 1 次请求、`+277` 字 ≤ 400、输出预算 +25 > 0、总 prompt ≤ 6000 |

自检还会在表格后打印**附录：两个示例稿的逐句 broll**（就是 §5.1 那两张表的数据源），
并把完整输出写进 `projects/_selftest/llm2/selftest.txt`（v1 时这个文件是手工 tee 的，现在自检自己写）。

产物（`projects/_selftest/llm2/`，每次自检覆盖重写，共 30 个文件）：

| 文件 | 内容 |
|---|---|
| `selftest.txt` | 上面那张 24 行表 + 两张附录表（人看的原文） |
| `summary.json` | 机器可读：24 行结论 + `PROMPT_VERSION` / `sys_prompt_chars` / `broll` 上限 / stock 命中率 |
| `scenario_broll_ok.json` | 正常链路的 broll：逐句词 + 顶层表 + system prompt 是否含 broll 规格 |
| `scenario_broll_dirty.json` | 7 种脏数据的输入 / 期望 / 实际 / **每一条丢弃原因 note** |
| `scenario_broll_missing_field.json` | 旧模型（无 broll 字段）的响应原文 + 规则兜底结果 |
| `scenario_broll_old_cache.json` | 旧缓存 payload + 补齐后的结果 + 0 请求 |
| `scenario_broll_rules.json` | 无 key 时的全句 broll 表（`lines=[]` 对照） |
| `scenario_broll_cost.json` | 请求数 / 字数 / token 增量的实测数字 |
| `stock_broll_match.json` | 18 句 × (broll、query、命中素材、score、命中 tag、9:16 结果) |
| `examples_broll.json` | 两个示例稿的逐句 broll（纯规则） |
| `scenario_ok.request.json` / `.response.json` / `.result.json` | 完整请求体（含 headers 脱敏）/ mock 响应 / 校验后的 `enrich()` 返回值 |
| `scenario_{401,timeout,nonjson,badcard,partial,batch,cache,json_mode_retry,parse_tolerance,dirty_input,config_matrix,schema_coerce}.json` | v1 的 12 个失败/降级场景（回归用，全部仍 PASS） |
| `cache_ok.json` / `cache_hit.json` / `cache_broll_ok.json` / `cache_old_nobroll.json` | 缓存本体（含 `prompt_version`、`broll` 表、旧缓存对照） |

---

## 8. 接线建议（给 lead，我没动 pipeline.py）

`pipeline.py` 现在（455-490 行附近）已经接了 `hints["llm_broll"]`，但读法有**两个坑**：

```python
# 现状：broll 只在 llm/cache 分支、且只从 lines 里读
if src in ("llm", "cache"):
    ...
    brl = item.get("broll")          # ← rules 分支永远不会走到这里
```

坑 1：`source="rules"`（**没有 key 的机器 = 大多数用户**）时，规则 broll 写在 `res["broll"]` 里，
      按现状不会被读走，等于白算。
坑 2：`lines` 只包含"至少一个字段可用"的句子，没出卡也没关键词的句子会被漏掉，但 `res["broll"]` 是全句覆盖的。

最小补丁（3 行，放在 `for i, ln in enumerate(plan.lines):` 之前取一次表）：

```python
brl_map = {int(k): v for k, v in (got.get("broll") or {}).items()}   # rules 分支也有；JSON 缓存里键是 str
for i, ln in enumerate(plan.lines):
    item = by_index.get(i) if src in ("llm", "cache") else None
    brl = (item or {}).get("broll") or brl_map.get(i) or []
    if brl:
        clean = [str(x).strip() for x in brl if str(x).strip()][:3]
        if clean:
            ln.hints["llm_broll"] = clean
    # …后面 keyword / card / emphasis 逻辑不变
```

两个分支就一致了：有 key 走模型词（缺字段的句子规则补），没 key 走规则词，**对 `visuals` 侧零差异**。

另外两点配合（现有代码已经做对了，别改回去）：

1. `pipeline.py:394` 的 `brl = [w for w in hints["llm_broll"] if w not in ln.text]` —— 规则 broll
   故意包含"台词里没有"的语义词（失眠→`睡觉/床上`），这个过滤刚好把已在台词里的词去掉，
   再 `brl * 2` 加权，方向是对的。
2. `pipeline.py:455` 每轮 `ln.hints = script_mod._hints(ln.text)` 重置 hints，所以 broll 不会串到下一次运行。

调试命令（都不联网、不花钱）：

```bash
./.venv/bin/python -m koubo.llm --broll "这个枕头，我劝你先别买。"
# → {"broll": ["枕头","床上"], "stock": {"rel": "sleep/bed_room_卧室睡觉.jpg", "score": 2.668, ...}}
./.venv/bin/python -c "from koubo import llm; print(llm.broll_from_text('半夜翻来覆去睡不着'))"
# → ['睡觉', '床上']
```

---

## 9. 已知不足（按影响排序，别当没有）

1. **抽象句配不到画面时，规则不会硬编，但会给"概念词"**。`broll_from_text` 对纯观点句返回 `[]`
   （"这件事情很重要" → `[]`）；对半抽象句会给到 `流程` / `工作` / `时钟` 这种"能搜但命中率低"的词
   （01#3 `时钟`、01#4 `流程`，47 个词里 2 个，占 4%）。**没有"素材缺口"这个信号**——下游看到 `[]` 才知道该走卡片/代码背景。
2. **规则 broll 与 `stock.CONTENT_LEXICON` 强耦合**：`stock` 的词表一改，规则 broll 就变，
   自检第 22 项的命中率会跟着动（LLM 分支不受影响）。这是刻意的（共用同一张词表命中率最高），
   但意味着两个模块要一起回归。
3. **broll 只升级"查询词"，不升级"素材库"**：03#6 的词（宠物/小孩/洗衣机）完全正确，素材库没有 → 照样 0 命中。
   命中率的天花板是素材库覆盖度，不是 broll 质量。
4. **真实模型未验证（铁律：不发外网请求）**。自检只覆盖协议 / 校验 / 降级 / 规则质量；
   "模型会不会稳定给 1-3 个 2-6 字的画面词""会不会把整句塞进 broll""会不会给品牌名"这些**模型行为**
   只能等你配 key 后跑一个真实项目（`--probe` + 一个 22 句稿）看 `notes` 里的丢弃原因统计。
5. **没有语义相关性校验**：不要求 broll 词与台词有字面/同义关系（否则会误杀 失眠→`睡觉/床上` 这类映射），
   所以模型给出"台词讲字幕、broll 给森林"这种**跑题词拦不住**——只能靠 prompt 约束 + 下游素材命中失败兜底。
6. **抽象词只靠一张 69 词的班表**（`_BROLL_BAN`）：`焦虑/迷茫/效率/性价比/套路`这类拦得住，
   `降本增效`、`底层逻辑`、`认知升级` 这种四字概念词过不了长度限制还好，但 `内耗`、`杠杆` 这种 2 字新词拦不住。
7. **"抄台词"只拦整串相同**：台词 12 个字、broll 取其中连续 6 个字（`与台词完全相同` 只比整串）是允许的——
   它本身算可用检索词，所以没拦；真要严，加"broll 不能是台词的真子串"即可，但会误杀 `枕头`（台词里就有）。
8. **不做同音/繁简/错别字纠正**：`枕頭`（繁体）会被判"含非中文"吗？不会——它在 `\u4e00-\u9fff` 范围内，
   会通过长度校验，但素材库 tag 是简体 → 搜不到。这类问题留给下游（或以后加繁简归一化）。
9. **缓存/prompt 版本双升**：`PROMPT_VERSION 3→4`、`CACHE_VERSION 2→3`，旧项目的缓存第一次会失效重算一次
   （多花一次请求的钱，属于预期；想省就把旧 `plan_llm.json` 留着也没用，digest 变了必然不命中）。
10. **串行请求没变**：多批仍按顺序发（broll 不额外加请求，但也不并行）。放在 `visuals` 之前 + 与 `tts` 并行
    的策略仍然是 lead 侧的活。

---

## 10. 复现

```bash
cd <项目根目录>

# 24/24（含 7 项 broll）；产物在 projects/_selftest/llm2/，表格 + 附录都写进 selftest.txt
./.venv/bin/python -m koubo.llm --selftest

# 只跑规则 broll 抽词（不联网），顺带用 stock 验证这句能不能配到画面
./.venv/bin/python -m koubo.llm --broll "第一，它是零压记忆棉，脖子不悬空，侧睡不压手。"

# 直接看两个示例稿的逐句规则 broll（和报告 §5.1 一致）
./.venv/bin/python -c "
import json
for x in json.load(open('projects/_selftest/llm2/examples_broll.json')):
    print(x['i']+1, x['broll'], x['text'])"
```

本轮改动范围：`koubo/llm.py`（扩展，未重写）+ `docs/reports/llm2.md`（本文）+ `projects/_selftest/llm2/`（自检产物）。
`stock.py` / `visuals.py` / `pipeline.py` / `models.py` / `config.py` 一行未动，未安装依赖，未 commit。
