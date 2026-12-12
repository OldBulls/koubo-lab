# 账号画像（profile）交付报告

> 仓库：`<项目根目录>`
> 交付范围：`koubo/profile.py`（新模块）、`profiles/`（`_template/` + 3 个示例画像）、本报告、自检产物 `projects/_selftest/profile/`
> 铁律执行情况：**只写了上面这些文件**；没动 `pipeline.py` / `visuals.py` / `publish.py` / `cover.py` / `llm.py` / `store.py` / `cli.py` / `server.py`；没 `pip install`；没 `git commit`；示例画像是真实可用的中文内容，没有 `"xxx"` 占位。

参考对象 Easel（ZJU-REAL，Apache-2.0）的"账号画像"：一个画像 = `profiles/<名字>/` 一份六维配置，**贯穿**发现→策划→创作→发布→归因，并随表现回写。我们原来只有 `style`（knowledge/story/sales…）—— 那是**视觉风格**，不是账号。这次补上的是"账号"。

---

## 1. 交付物

| 文件 | 说明 |
|---|---|
| `koubo/profile.py`（1371 行） | 画像读写 / 继承 / 校验 / 合进 options / 摘要 / 记忆回写 / CLI / `--selftest` |
| `profiles/_template/profile.json` | 基础模板（**它就是继承链里的 base**，自检的 3 层链从它开始） |
| `profiles/_template/README.md` | 字段说明、枚举值、`extends` 用法、校验命令（JSON 不能写注释，说明放这里） |
| `profiles/科技数码/profile.json` | 示例 1：**继承写法**（`extends: "_template"`），B站主发 16:9 |
| `profiles/家居好物/profile.json` | 示例 2：**完整写法**，小红书主发 3:4 |
| `profiles/知识付费/profile.json` | 示例 3：**完整写法**，视频号主发 9:16 |
| `docs/reports/profile.md` | 本报告 |
| `projects/_selftest/profile/` | 自检产物：`selftest.txt`、`summary.json`、`profiles.json`、`merge_chain.json`、`apply_diff.json`、`no_profile_identical.txt`、`summarize.txt`、`bad/`（5 个坏画像 + `report.json`）、`workspace/`（逐字节证明用的真 project.json） |

对外签名（`docs/CONTRACTS.md` 里没有画像一节，建议 lead 补上）：

```python
def list_profiles(root: str | Path | None = None) -> list[dict]
def load(name_or_path: str | Path, root: str | Path | None = None) -> dict
def validate(p: dict) -> dict                 # {"ok", "problems", "warnings"}
def apply_to_options(pid_or_meta, profile) -> dict
def summarize(profile) -> str
def remember(profile, *, worked=None, failed=None) -> dict
# 额外的小工具（都是可选的）
def check(name_or_path, root=None) -> dict    # load + validate 合并，成环也在这里被拦
def save(profile, path=None) -> str
def card_templates() -> list[str]
```

模块只 import `config` / `store`（`cards` 是校验 `card_bias` 时惰性 import 一次，61ms，不拖慢 CLI）。

---

## 2. 画像 schema

### 2.1 位置与文件

```
profiles/<名字>/profile.json      # 一个目录一份 JSON，目录名建议 = 账号名
```

- 想放别处：`KOUBO_PROFILES=/path/to/profiles` 环境变量，或调 API 时传 `root=`；
- 入参可以是**画像名**（目录名或 `profile.json` 里的 `name`）、**画像目录**、**profile.json 路径**；
- 名字查找顺序：调用方给的 root → 仓库自带 `profiles/`（所以用户自定义目录里的画像也能 `extends` 仓库内置画像）。

### 2.2 六个维度 + 字段表

| 字段 | 类型 | 必填 | 说明 / 枚举 | 谁消费 |
|---|---|---|---|---|
| `name` | str | ✅ | 账号名（≤24 字） | 列表、摘要、`options.profile` |
| `positioning` | str | ✅ | 一句话定位：给谁、解决什么、凭什么看 | LLM prompt |
| `audience.who` | str | ✅ | 写给谁（年龄/职业/处境） | LLM prompt |
| `audience.pain` | str | ✅ | 他卡在哪 | LLM prompt |
| `audience.want` | str | ✅ | 他想从视频里拿走什么 | LLM prompt |
| `voice.persona` | str | ✅ | 以什么身份说话 | LLM prompt |
| `voice.tone` | str | ✅ | 语气（直接/短句/少形容词…） | LLM prompt |
| `voice.banned_words` | list[str] | ✅ **非空** | 绝不说哪些词 | 文案出口过滤（接线后） |
| `platforms.primary` | str | ✅ | `douyin` `shipinhao` `xiaohongshu` `bilibili` `kuaishou` `youtube` | 选平台、渲染画幅 |
| `platforms.extra` | list[str] | — | 附带分发平台（同上枚举） | 同上 |
| `platforms.aspect_pref` | str | — | `9:16` `16:9` `3:4` `1:1` | 渲染画幅 |
| `style.style_key` | str | ✅ | `knowledge` `story` `sales` `news` `minimal`（= `config.STYLES`） | 视觉 |
| `style.card_bias` | list[str] | — | 必须是真实卡片名（26 张，见 `card_templates()`） | **今天就生效**：`llm.card_menu` |
| `style.bgm_mood` | str | — | `calm` `tech` `upbeat` `emotional` | `pick_bgm`（接线后） |
| `style.shot_pace` | float | — | (0.3, 3.0]，1.0 标准、<1 更紧凑 | B-roll 单镜时长（接线后） |
| `guardrails` | list[str] | ✅ | 红线清单 | 文案出口过滤（接线后） |
| `title_formula` | list[str] | ✅ | 标题公式，`{痛点}` `{数字}` 这类占位符 | 标题生成（接线后） |
| `tags` | list[str] | ✅ | 常用垂类标签 | 标签生成（接线后） |
| `memory.worked` / `.failed` / `.updated_at` | list[str] / list[str] / str? | — | 长期记忆，`remember()` 回写 | prompt、人工复盘 |
| `extends` | str | — | 父画像名/路径，继承合并 | `load` |

未知顶层字段**直接报错**（拼错 `positoining` 这种静默失效是最贵的 bug）。

### 2.3 一份完整画像（示例：科技数码，继承写法）

```json
{
  "extends": "_template",
  "name": "科技数码",
  "positioning": "面向普通人的科技工具评测：反营销话术，先给结论，再说清代价和适用人群",
  "audience": {
    "who": "25-35 岁上班族，自己掏钱买设备，一台要用两三年",
    "pain": "被参数和营销词绕晕，买回来才发现用不上那些功能",
    "want": "一句话结论 + 明确「什么人别买」 + 到手就能照着做的设置步骤"
  },
  "voice": {
    "persona": "玩过很多设备、愿意承认自己踩过坑的理工朋友",
    "banned_words": ["遥遥领先", "性能怪兽", "闭眼入", "堆料", "天花板"],
    "tone": "直接、短句、先结论后理由；参数只讲影响体验的那几个，其余一句带过"
  },
  "platforms": {"primary": "bilibili", "extra": ["-shipinhao", "douyin", "xiaohongshu"], "aspect_pref": "16:9"},
  "style": {"style_key": "knowledge", "card_bias": ["number-hero", "stat-pair", "compare", "terminal"],
            "bgm_mood": "tech", "shot_pace": 0.85},
  "guardrails": ["参数必须来自官方页面或自己实测，测试条件要写明", "不推荐自己没长期用过的产品",
                 "不说「性能提升 X 倍」这类没有基线的数字", "缺点必须至少讲一条，不能只夸"],
  "title_formula": ["{价格段}{品类}，我只推荐这一台", "{数字}个{品类}参数，其实只有{数字}个重要",
                    "买了{数字}个月{品类}，我后悔的是这{数字}点"],
  "tags": ["数码", "评测", "效率工具", "避坑"],
  "memory": {"worked": ["开头 3 秒直接给结论的评测，完播率明显高于先念参数的版本"],
             "failed": ["一上来念参数的开头，3 秒流失明显"], "updated_at": "2026-11-20T21:10:00"}
}
```

`extra` 里的 `"-shipinhao"` 是**删除父画像的项**（见下一节）。子画像只写差异，其余从 `_template` 继承。

---

## 3. 继承规则

### 3.1 深合并

`"extends": "父画像"` → 先递归加载父画像，再合并：

| 值类型 | 规则 |
|---|---|
| dict | 递归合并（子覆盖同名标量，父独有的保留） |
| list | **默认追加去重**（父在前、子在后；dict 项按内容比、其它按等值比） |
| 其它（str/number/bool/null） | 子覆盖父 |

**列表删除语法**：列表项写 `"-值"` 表示"从父级列表里删掉这个值"（只删精确相等的项，不是前缀匹配）。

```json
{"extends": "科技数码", "platforms": {"extra": ["-douyin", "kuaishou"]}}
```

为什么必须有这条：`banned_words` / `guardrails` / `platforms.extra` 这些列表如果只能追加，子画像就**永远改不掉父画像的项**（比如"我的账号"不想继承 `_template` 的 `shipinhao`），继承会变成单向锁死。

### 3.2 防呆

| 情况 | 行为 |
|---|---|
| 继承成环（`a → b → a`） | `load()` 抛 `ProfileError`，消息带完整链路：`画像继承成环：a → b → a（extends 不能指向自己或自己的子孙画像）` |
| 层数 > 8（`MAX_EXTENDS`） | 抛错并给出链路（画像不是类继承，8 层够用了） |
| 父画像找不到 | 抛错，列出找过的目录 + 当前可用画像 |
| `extends` 不是字符串 | `validate` 报 `extends：必须是画像名字符串` |
| JSON 坏了 / 顶层不是对象 | 抛错，带文件 + 行列号 |

### 3.3 三层实测（`_template` → 科技数码 → 我的账号）

自检里真的写了第三层 `我的账号`（`projects/_selftest/profile/tmp/profiles/我的账号/profile.json`）：

```json
{"extends": "科技数码", "name": "我的账号",
 "positioning": "我自己的数码号：只评测我自己买过的设备，先讲缺点",
 "audience": {"who": "预算 3000-6000、想换手机但怕买错的上班族"},
 "voice": {"persona": "自己掏钱买、说缺点的那种人", "banned_words": ["-闭环", "充值", "首发必买"]},
 "platforms": {"extra": ["-douyin", "kuaishou"]},
 "style": {"card_bias": ["-terminal", "proscons"], "shot_pace": 0.95},
 "guardrails": ["只评测自己买过的设备"],
 "title_formula": ["{预算}块换{品类}，我为什么不推荐{对象}"],
 "tags": ["数码", "换机"],
 "memory": {"worked": ["先讲缺点再讲优点，评论里骂声少"], "failed": []}}
```

合并结果（`merge_chain.json` 的 `merged` 段，`validate` 通过、0 warning）：

| 字段 | 合并结果 | 证据 |
|---|---|---|
| `_chain` | `["_template", "科技数码", "我的账号"]` | 3 层，父→子 |
| `positioning` | 我的账号的"只评测我自己买过的设备，先讲缺点" | 子覆盖 |
| `audience` | who 用我的账号、pain/want 继承科技数码 | dict 递归合并 |
| `voice.persona` | 我的账号的 | 子覆盖 |
| `voice.banned_words` | **11 个**：赋能、干货满满、yyds、绝绝子、遥遥领先、性能怪兽、闭眼入、堆料、天花板、充值、首发必买 | 父级全继承，`-闭环` 删掉了 `_template` 的"闭环" |
| `platforms.extra` | `["xiaohongshu", "kuaishou"]` | `-shipinhao`（科技数码删）→ `-douyin`（我的账号删）→ 追加 kuaishou |
| `style.card_bias` | `["keypoint","checklist","steps","number-hero","stat-pair","compare","proscons"]` | 三次追加去重 + 删掉 terminal |
| `style.shot_pace` | 0.95 | 子覆盖 |
| `guardrails` | **9 条** | 4（模板）+4（科技数码）+1（我的账号） |
| `tags` | `["干货分享","效率工具","数码","评测","避坑","换机"]` | 追加去重 |
| `memory.worked` | 3 条（科技数码 2 + 我的账号 1） | 记忆随继承往下带 |

`profiles/科技数码` 自己就是 2 层（`_template → 科技数码`），自检的 3 层链是在它上面再加一层用户账号 —— 和真实用法一致：内置画像当 base，用户画像只写差异。

---

## 4. 校验规则

### 4.1 返回结构

```python
{"ok": bool, "problems": ["字段：具体原因", ...], "warnings": ["..."]}
```

`problems` 非空 = 不可用；`warnings` 只是建议（例如 `shot_pace` 和主平台原生画幅不一致、`title_formula` 里没有 `{占位符}`、标签超过平台上限、记忆超过 20 条）。

### 4.2 规则表

| 字段 | 规则 | 报错示例（原文） |
|---|---|---|
| 顶层 | 只允许 11 个键 + `_` 开头元数据 | `positoining：未知字段（允许的顶层字段：name、positioning、…；疑似拼错）` |
| `name` | 非空 str；>24 字给 warning | `name：必填，非空字符串（例："科技数码"）` |
| `positioning` | 非空 str；<8 字 warning | `positioning：必填，非空字符串（一句话说清这个号是干什么的、凭什么看）` |
| `audience` | dict + `who`/`pain`/`want` 都非空 | `audience.pain：必填，非空字符串 —— 他现在卡在哪` |
| `voice` | dict + `persona`/`tone` 非空 | `voice.persona：必填，非空字符串 —— 以什么身份说话（例：踩过坑的理工朋友）` |
| `voice.banned_words` | **非空** str 列表；>40 个 warning | `voice.banned_words：不能为空 —— 画像要明确「绝不说哪些词」，空列表等于没立规矩` |
| `platforms` | 必须是 dict | `platforms：必填，且必须是对象 {primary, extra, aspect_pref}` |
| `platforms.primary` | ∈ `config.PLATFORMS` | `platforms.primary：「weibo」不是已知平台（可选：douyin / shipinhao / xiaohongshu / bilibili / kuaishou / youtube）` |
| `platforms.extra[]` | 每项 ∈ `config.PLATFORMS`，重复 primary 给 warning | `platforms.extra[0]：「weibo」不是已知平台（可选：…）` |
| `platforms.aspect_pref` | ∈ `ASPECTS` | `platforms.aspect_pref：「1:1:1」不是支持的画幅（可选：9:16 / 16:9 / 3:4 / 1:1）` |
| `style` | 必须是 dict | `style：必填，且必须是对象 {style_key, card_bias, bgm_mood, shot_pace}` |
| `style.style_key` | ∈ `config.STYLES` | `style.style_key：「cinematic」不是有效风格（可选：knowledge / story / sales / news / minimal）` |
| `style.card_bias[]` | 每项 ∈ 真实卡片（26 张） | `style.card_bias[0]：「no-such-card」不是真实卡片（可选：title / keypoint / stat / …）` |
| `style.bgm_mood` | ∈ `BGM_MOODS` | `style.bgm_mood：「jazz」不是有效情绪（可选：calm / tech / upbeat / emotional）` |
| `style.shot_pace` | 数字且 ∈ (0.3, 3.0] | `style.shot_pace：5.0 超出合理范围 (0.3, 3.0]（再大就成 PPT 了）` |
| `guardrails` | 非空 str 列表 | `guardrails：必填，非空字符串列表（例：["不做绝对化承诺", "不写价格诱导"]）` |
| `title_formula` | 非空 str 列表；无占位符给 warning | `title_formula：必填，非空字符串列表（例：["{痛点}？{结论}"]）` |
| `tags` | 非空 str 列表；>12 个 / 单项 >12 字 warning | `tags：必填，非空字符串列表（例：["数码", "效率工具"]）` |
| `memory` | dict；`worked`/`failed` 是 str 列表；`updated_at` 是 str 或 null | `memory.worked：必须是字符串列表` |
| `extends` | 非空 str（成环由 `load` 拦） | `extends：必须是画像名字符串（例："科技数码"）` |

### 4.3 五个坏画像的实测报错（`projects/_selftest/profile/bad/report.json`）

| # | 坏在哪 | 拦截结果（problems 原文首条） |
|---|---|---|
| 1 | 删掉 `positioning` | `positioning：必填，非空字符串（一句话说清这个号是干什么的、凭什么看）` |
| 2 | 平台/风格/情绪/卡片四个枚举全错 | 4 条 problem：`platforms.primary：「weibo」不是已知平台…`、`style.style_key：「cinematic」不是有效风格…`、`style.card_bias[0]：「no-such-card」不是真实卡片…`、`style.bgm_mood：「jazz」不是有效情绪…` |
| 3 | `a extends ../b`、`b extends ../a` | `画像继承成环：a → b → a（extends 不能指向自己或自己的子孙画像）` |
| 4 | `voice.banned_words: []` | `voice.banned_words：不能为空 —— …空列表等于没立规矩` |
| 5 | 删掉整个 `platforms` | `platforms：必填，且必须是对象 {primary, extra, aspect_pref}` |

3 个示例画像 + `_template` 全部 `validate` 通过（自检第 1、2 段）。

---

## 5. `apply_to_options`：画像怎么进项目

### 5.1 接口与返回

```python
apply_to_options(pid_or_meta, profile) -> dict
#   第一个参数：项目 id（str，走 store.read_meta，有改动自动写回 project.json）
#              或 meta dict（就地改 meta["options"]，不落盘）
#   第二个参数：load() 出来的画像 dict / 画像名字符串 / None
```

返回：

```python
{"ok": True, "applied": True,              # applied = 真的有键被写入/更新
 "profile": "科技数码", "chain": ["_template", "科技数码"],
 "path": ".../profiles/科技数码/profile.json",
 "options": {...}, "meta": {...},          # 与 meta["options"] 同一对象
 "diffs": [{"key": "options.title_formula", "status": "applied",
            "before": None, "after": [...],
            "why": "title_formula → 影响标题生成（publish.build_pack / title_variants 接线）"}],
 "problems": [], "wrote": True}
```

`status` 三态：`applied`（写入了）/ `kept`（项目里已有不同值，**不覆盖**）/ 相同值不产生条目。

### 5.2 options 映射表

| options 键 | 来自画像 | 今天生效吗 | 说明 |
|---|---|---|---|
| `profile` | `name` | 身份键 | 重跑时据此重新加载画像 |
| `profile_prompt` | `summarize()` | ⏳ 待接线 | 一段 775 字摘要，给 `llm.enrich` 的 prompt |
| `profile_chain` | `_chain` | 可解释 | 这张画像合并了哪些父画像 |
| `llm.templates` | `style.card_bias` | ✅ **零改动生效** | `llm.card_menu()` 现在就读 `options.llm.templates`，LLM 选卡范围从 26 张收窄到画像偏爱的 7 张（清单 723 字 → 213 字，prompt 也省了） |
| `bgm_mood` | `style.bgm_mood` | ⏳ 需 pipeline 一行 | 现在 `pick_bgm` 只读 `style.bgm_mood` |
| `shot_pace` | `style.shot_pace` | ⏳ 需 visuals 一行 | 乘到 B-roll 单镜时长 |
| `title_formula` | `title_formula` | ⏳ 需 publish 接线 | 标题候选 |
| `tags` | `tags` | ⏳ 需 publish 接线 | 标签补充 |
| `banned_words` | `voice.banned_words` | ⏳ 需 publish 接线 | 文案出口过滤 |
| `guardrails` | `guardrails` | ⏳ 需 publish 接线 | 红线过滤 |
| `profile_platforms` | `platforms` | ⏳ 需 cli/server 读 | 主发/附带平台 + 画幅偏好 |

空值不写（`None`/`""`/`[]`/`{}` 跳过），不会把画像的空白字段塞进项目。

### 5.3 实测 diff（同一个项目：无画像 vs 有画像）

项目 options 原来是 `{brand, watermark, seed, talking_video, llm:{provider, model, verbose}}`。应用「科技数码」后 11 条改动（`apply_diff.json`）：

```
options.profile            '科技数码'                          ← 画像身份
options.profile_prompt     '【账号画像】科技数码 / 定位：…'（775 字）  ← 注入 LLM prompt
options.profile_chain      ['_template', '科技数码']             ← 继承链
options.llm.templates      ['keypoint','checklist','steps','number-hero','stat-pair','compare','terminal']
                                                                ← card_bias → 约束 LLM 选卡（今天就生效）
options.bgm_mood           'tech'                              ← pick_bgm 挑曲（接线后优先用画像）
options.shot_pace          0.85                                ← 乘到 B-roll 单镜时长（接线）
options.title_formula      ['{痛点}？{结论}', …6 条]              ← 影响标题生成（接线）
options.tags               ['干货分享','效率工具','数码','评测','避坑']  ← 影响标签（接线）
options.banned_words       ['赋能','闭环', …10 个]                ← 所有文案出口过滤（接线）
options.guardrails         […8 条]                              ← 红线清单（接线）
options.profile_platforms  {'primary':'bilibili','extra':[…],'aspect_pref':'16:9'}  ← 选平台（接线）
```

改动前的键（`brand` / `watermark` / `seed` / `talking_video` / `llm.provider` / `llm.model` / `llm.verbose`）**一个都没变**，`llm` 里只是多了 `templates`。

### 5.4 不覆盖 & 幂等

- 除 `profile` / `profile_prompt` / `profile_chain` 三个"画像自己的键"，其它键**只在缺失时写入**；
- 项目里已有显式值 → `status="kept"`，理由写明。实测：

```
KEPT: options.llm.templates | before: ['quote']            | 项目里已有 llm.templates（用户显式设置），画像不覆盖
KEPT: options.tags          | before: ['我原来的标签']       | 项目里已有显式值，画像不覆盖（想用画像就删掉这个键）
```

- 同一画像重复 `apply` 幂等：第二次 `applied=False`、diff 0 条、project.json 字节不变；
- 校验不通过的画像**拒绝应用**，meta 一个字节不动（返回 `ok=False` + problems）。
- 写回失败不抛异常（接线处不能因为写 meta 失败中断渲染），返回 `write_error`。

### 5.5 不破坏现状：无画像逐字节一致

`apply_to_options(meta, None)` 直接 return，**连 `options` 键都不新建**。自检里两个证明：

| 证明 | before | after | 结论 |
|---|---|---|---|
| 内存 meta（sort_keys 后 275 bytes） | `sha256 c0979987cbe24a18f1cf20873deb1eed…` | 同左 | identical ✅ |
| 真 `project.json` 文件（335 bytes，走 `store.read_meta` 真实路径） | `sha256 d0e78eb14df44cb90ea39a806dcd2b7c…` | 同左 | identical ✅（options 也 identical） |
| meta 没有 `options` 键 | — | 仍然没有 `options` 键 | ✅ 不新建 |

细节：`None` 分支连 `meta["options"] or {}` 这种"顺手补个空 dict"都没做（返回里给的是副本），所以键序、空值、缩进全都不动。**没选画像的项目，输出与现在逐字节一致。**

---

## 6. `summarize` / `remember`

### 6.1 `summarize(profile) -> str`

一段人能读的中文摘要（科技数码 775 字），给 LLM prompt 或人工核对：

```
【账号画像】科技数码
定位：面向普通人的科技工具评测：反营销话术，先给结论，再说清代价和适用人群
受众：写给 25-35 岁上班族，自己掏钱买设备，一台要用两三年；卡点 被参数和营销词绕晕，买回来才发现用不上那些功能；想要 一句话结论 + 明确「什么人别买」 + 到手就能照着做的设置步骤
声音：人设 玩过很多设备、愿意承认自己踩过坑的理工朋友；语气 直接、短句、先结论后理由；参数只讲影响体验的那几个，其余一句带过
忌讳词（一个都不许出现）：赋能、闭环、干货满满、yyds、绝绝子、遥遥领先、性能怪兽、闭眼入、堆料、天花板
平台：B站为主；另发 小红书、抖音；画幅偏好 16:9
视觉：知识科普（knowledge）视觉；偏爱卡片 keypoint/checklist/steps/number-hero/stat-pair/compare/terminal；BGM tech；镜头节奏 ×0.85
红线：
  - 不做绝对化承诺（不写最/第一/永久/百分百）
  …
标题公式：{痛点}？{结论} ｜ {数字}个{对象}，先看这条 ｜ …
常用标签：干货分享、效率工具、数码、评测、避坑
记忆：有效 2 条：… ｜ 翻车 2 条：… ｜ 更新于 2026-11-20T21:10:00
```

缺字段会跳过对应行，不抛异常（`validate` 已经负责报错）。

### 6.2 `remember(profile, *, worked=None, failed=None) -> dict`

- 追加 + 去重，`worked` / `failed` 各自**截断到最近 20 条**（防无限长）；
- 写 `memory.updated_at`（ISO 本地时间）；
- 带 `_path`（`load()` 出来的）时**顺手写回文件**：只替换文件里的 `memory` 字段，其它字段保持原样（不会把继承来的配置拍平）；
- 没有 `_path` 的手工 dict 只改内存。

自检实测：追加去重 ✅、写回文件且 `positioning` 原样 ✅、重新加载后记忆还在且 `validate` 通过 ✅、塞 31 条后剩 20 条 ✅。

---

## 7. 示例画像说明

| 画像 | 写法 | 定位 | 平台 / 画幅 | 视觉 / 节奏 | 为什么这样配 |
|---|---|---|---|---|---|
| `_template`（基础模板） | base | 面向普通人的实用内容：先给结论再给步骤 | 抖音 9:16，另发小红书、视频号 | knowledge / calm / ×1.0 | 它就是**继承链的 base**：通用的语气（直接、短句、不用黑话）、通用红线（不做绝对化承诺、不写价格诱导、竞品只讲事实）、5 个通用忌讳词。用户 `cp -r profiles/_template profiles/我的账号` 就能开工 |
| `科技数码` | **继承** `_template` | 反营销话术的科技评测，先说"什么人别买" | **B站 16:9**，另发抖音/小红书（`-shipinhao`） | knowledge / 卡片偏数字+对比 / tech / ×0.85（评测要快） | 测评选 B 站（长视频/横屏/弹幕纠错），标题公式围绕"价格段+品类+结论"；红线全是评测号真正会踩的（参数出处、测试条件、至少讲一条缺点）；示例了删除语法和 5 个行业黑话（遥遥领先/性能怪兽/闭眼入/堆料/天花板） |
| `家居好物` | 完整写法 | 不恰饭的筛选：先讲什么人别买，再讲怎么挑 | **小红书 3:4**，另发抖音、视频号 | minimal（极简白，纸感）/ 清单+优缺点+对比卡 / calm / ×1.15（家居要慢、要看得清） | 小红书 3:4 是点击率大头；minimal 风格和家居图更搭；红线覆盖真实风险（承重/燃气/电路改造、隐性广告、租房能不能复原） |
| `知识付费` | 完整写法 | 把付费课最值钱的一节免费讲透，不卖焦虑 | **视频号 9:16**，另发抖音、B站 | story（情绪故事）/ 要点+步骤+引用卡 / emotional / ×1.25（留白让人听） | 视频号偏熟龄、能讲完整一段道理；语气"克制、每个结论跟一个例子"；红线专门压住知识付费的重灾区（收益承诺、制造焦虑、贬低同行、限时催单） |

三份画像的 `banned_words`、`guardrails`、`title_formula`、`memory` 都是**行业里真实会踩的坑**，可以直接拿去跑，不是占位。

---

## 8. 自检：28/28 全绿

```bash
./.venv/bin/python -m koubo.profile --selftest
```

```
=== 结论 ===
  28/28 项通过
  产物目录：projects/_selftest/profile
```

| 段 | 检查 | 结果 |
|---|---|---|
| 1 | profiles 目录齐全（`_template` + 3 示例） | ✅ 4 个 |
| 1 | 全部画像可加载且校验通过 | ✅ 坏画像 0 个 |
| 2 | 3 个示例画像 `validate` | ✅ 3/3 |
| 3 | 5 个坏画像全部被拦、报具体原因 | ✅ 5/5 |
| 4 | 继承链 3 层 `_template → 科技数码 → 我的账号` | ✅ |
| 4 | 合并结果校验通过 / `-项` 删除生效 / `banned_words` 子覆盖+去重 | ✅ |
| 5 | 无画像：meta 逐字节相同（内存） | ✅ sha256 一致 |
| 5 | 无画像：meta 没有 options 时不新建键 | ✅ |
| 5 | 无画像：真 `project.json` 逐字节相同 | ✅ 335 bytes sha256 一致 |
| 5 | 有画像：已有键全部保留（brand/watermark/seed/talking_video） | ✅ |
| 5 | 有画像：`llm` 其它键保留 + `templates` 写入 | ✅ provider/model 没动 |
| 5 | 有画像：`profile` / `profile_prompt` 写入 | ✅ prompt 775 字 |
| 5 | diff 可解释（11 条，每条带 `why`） | ✅ |
| 5 | 重复 apply 幂等 | ✅ 第二次 0 条 |
| 6 | remember 追加+去重 / 写回文件 / 重载 / 截断 20 条 | ✅ 4/4 |
| 7 | `summarize` 长度合理 | ✅ 775 字 |
| 8 | **性能：load + validate × 1000** | ✅ **306 ms**（同机重复 3 次 306–439 ms，都远低于 1s） |

产物清单：

```
projects/_selftest/profile/
├── selftest.txt               # 完整终端记录（人读）
├── summary.json               # 机读汇总：28 项 checks + profiles + bad + merge + perf
├── profiles.json              # list_profiles() 快照（4 份画像 + _ok/_problems/_chain）
├── merge_chain.json           # 3 层继承：每层原始文件 + merged + layer_sources + validate
├── apply_diff.json            # options before/after + 11 条 diff + 4 项断言
├── no_profile_identical.txt   # 无画像逐字节证明（内存 + 真文件 sha256）
├── summarize.txt              # 科技数码 + 合并后「我的账号」的摘要
├── bad/                       # 5 个坏画像（含成环的 a/b）+ report.json
├── tmp/memory/                # remember 落盘测试用画像
├── tmp/profiles/我的账号/       # 3 层继承的第三层
└── workspace/selftest-profile/project.json   # 逐字节证明用的真项目文件
```

---

## 9. 接线清单：需要 lead 改哪几处

> 原则：**画像只通过 `meta["options"]` 传递**，`apply_to_options` 是唯一入口。所以接线都是"读 options 里的键"，不新增全局状态。

> 行号是交付时快照（仓库里有其他 agent 在并行改 `visuals.py` 等文件，行号可能漂移）；**以函数名和给的代码片段为准**，行号只用于快速定位。

### 9.0 今天就已经生效（零改动）

`style.card_bias` → `options["llm"]["templates"]` → `llm.card_menu()`。

`koubo/llm.py:1155` 已经是 `llm_opt = options.get("llm")`、`:1212` 是 `card_menu(llm_opt.get("templates") ...)`，`pipeline.py:407` 已经把 `opts` 传给 `enrich`。**只要项目 options 里有 `llm.templates`，LLM 选卡范围立刻收窄**（实测：26 张/723 字 → 7 张/213 字）。

### 9.1 `koubo/pipeline.py:846 run_project` —— 入口：把画像合进 meta（**必须先做**）

`run_project` 里 **`relay()` 定义之后、`try:` 之前**插入（此时 `meta` 已读出来、`relay` 可用；插在 `relay` 前面会 NameError）：

```python
    # ---- 账号画像：选过才生效；没选一个字节都不动
    prof_name = (meta.get("options") or {}).get("profile")
    if prof_name:
        from . import profile as profile_mod
        try:
            got = profile_mod.apply_to_options(meta, prof_name)
            if got.get("applied"):
                store.write_meta(pid, options=meta["options"])
                relay({"stage": "profile", "pct": 0.5, "level": "info",
                       "msg": f"账号画像「{got['profile']}」已应用：" +
                              "；".join(d["key"].replace("options.", "") + " → " +
                                       d["why"].split("→")[-1].strip()
                                       for d in got["diffs"] if d["status"] == "applied")})
            elif got.get("problems"):
                relay({"stage": "profile", "pct": 0.5, "level": "warn",
                       "msg": "画像没通过校验，按无画像继续：" + "；".join(got["problems"])})
        except Exception as exc:  # noqa: BLE001
            relay({"stage": "profile", "pct": 0.5, "level": "warn",
                   "msg": f"画像应用失败，按无画像继续：{type(exc).__name__}: {exc}"})
```

为什么放在这里：`stage_script`（:112）之后所有 stage 都从 `meta["options"]` 读配置（`stage_tts` :139、`stage_visuals` :393、`stage_audio` :686、`stage_publish` :821），一次写对，全线生效；`koubo run <pid>` 重跑也会**重新加载画像**（画像改了、memory 长了都能跟着变），这就是"贯穿 + 回写"。

### 9.2 `koubo/llm.py:133 _digest` + `:532 _build_user_prompt` + `:557 _plan_batches` —— 把画像喂进 LLM

```python
# 1) _digest：缓存 key 必须算上画像摘要，否则改画像后还命中旧缓存
def _digest(lines: list, style_key: str, title: str, profile_prompt: str = "") -> str:
    ...
    return _sha256(f"v{PROMPT_VERSION}\x00{style_key}\x00{title}\x00{menu}\x00"
                   f"{profile_prompt}\x00{body}")

# 2) _build_user_prompt：加一段【账号画像】（放【风格】后面）
def _build_user_prompt(lines, batches, *, style_key, title, menu, chapter_total,
                       profile_prompt: str = ""):
    parts = [f"【风格】{style_key}"]
    if profile_prompt:
        parts.append("【账号画像】（标题、卡片、语气、选词都要服从它）\n" + profile_prompt)
    ...

# 3) _plan_batches：prompt 预算要扣掉画像长度，否则可能整批超过 MAX_PROMPT_CHARS 被跳过
def _plan_batches(lines, ranges, *, verbose, extra_chars: int = 0):
    budget = MAX_PROMPT_CHARS - 1800 - extra_chars
```

调用处（`_enrich` 里）：

```python
    profile_prompt = str(options.get("profile_prompt") or "")
    digest = _digest(lines, style_key, title, profile_prompt=profile_prompt)
    batches = _plan_batches(lines, ranges, verbose=verbose, extra_chars=len(profile_prompt))
    user = _build_user_prompt(..., profile_prompt=profile_prompt)
```

同时在 `SYS_PROMPT` 加一条硬规则（例："10. 如果给了【账号画像】，标题/卡片/选词必须服从它的定位、忌讳词和红线；忌讳词一个都不许出现在输出里。"）。**改了 SYS_PROMPT 记得把 `PROMPT_VERSION`（:76）从 `"4"` 改成 `"5"`**，让旧缓存失效（仓库既有约定）。

预算数字：`MAX_PROMPT_CHARS = 6000`（:79），现在 `-1800` 是给 system+卡片清单的余量；画像 775 字，扣掉后单批句子预算 4200 → 3425 字，`MAX_BATCH_LINES = 20` 仍然放得下。

### 9.3 `koubo/pipeline.py:687 stage_audio` —— BGM 情绪

```python
    bgm_path = config.pick_bgm(opts.get("bgm_mood") or style.bgm_mood,
                               opts.get("bgm_dirs"), opts.get("bgm"))
```

### 9.4 `koubo/visuals.py:352 build_shots` —— 镜头节奏

```python
    pace = float(options.get("shot_pace") or 1.0)      # 放在函数开头，和 rng 一起
    ...
        else:                                          # :350-352 附近
            lo, hi = (style.shot_seconds[0] * 0.95 * pace,
                      style.shot_seconds[1] * 0.9 * pace)
```

钩子/CTA 的 `2.2-3.0`、`2.6-3.4` 建议也乘 `pace`（评测号 ×0.85 会更快，知识号 ×1.25 更慢），但别让 `lo < 1.2`（单镜太短会晕）。

### 9.5 `koubo/publish.py:860 build_pack` —— 标题 / 标签 / 红线（改动最多的一处）

`stage_publish`（`pipeline.py:834`）已经有 `opts`，直接把合并后的 options 传进去：

```python
# pipeline.py:834
pack = pub.build_pack(pid=pid, plan=plan, style_key=plan.style,
                      video_paths=videos, out_dir=str(d / "publish"),
                      profile_opts=meta.get("options") or {})
```

```python
# publish.py:860
def build_pack(*, pid, plan, style_key, video_paths=None, out_dir=None,
               project_root=None, profile_opts: dict | None = None) -> dict:
    po = profile_opts or {}
    banned = [w for w in (po.get("banned_words") or []) if w]
    formulas = [f for f in (po.get("title_formula") or []) if f]
    extra_tags = [t for t in (po.get("tags") or []) if t]
```

三件事：

1. **标签**：`tags_for`（:292）加 `extra: list[str] | None = None`，画像标签**先于**平台池追加（只加通过 `_tag_ok` 的），保证"数码/评测/避坑"这种垂类词优先；
2. **标题**：在 `cands = _title_candidates(title0, script, limit=90)` 前面插入画像公式候选：
   ```python
   cands = render_formulas(formulas, plan, title0) + _title_candidates(title0, script, limit=90)
   ```
   `render_formulas` 的硬规则（**别造词**，和 publish v2 的原则一致）：占位符只能从稿件里真实出现的名词/数字填，填不满就整条丢弃；填满后再过 `_count(text) <= platform.title_limit` 才进候选池。
3. **出口过滤**：生成完 `title` / `alt_titles` / `desc` / `tags` 后统一过一遍：
   ```python
   def lint_copy(text: str, banned: list[str], guardrails: list[str]) -> tuple[str, list[str]]:
       """命中 banned_words 直接丢弃该候选；命中 guardrails 的关键模式（最/第一/永久/限时/全网最低）
       同样丢弃。返回 (文本, 命中说明)，命中的写进 publish.json 的 notes/warnings 供人工看。"""
   ```
   先过滤候选池，再选标题；如果全被滤光，退回"最接近但只含 1 个忌讳词"的候选并在 `warnings` 里标注，**绝不产出空标题**。

`desc_for`（:651）可选：把 `guardrails` 里"不写价格诱导/倒计时"变成 `tone.cta` 的约束（现在各平台 cta 是写死的文案，先不动也行）。

`cover.py` **不用改**：封面用的是 `plan.title`，画像影响标题的路径是"prompt → LLM 起标题 → plan.title"，封面自然跟着变。

### 9.6 `koubo/cli.py:25 cmd_make`（options 在 :37-47） —— 命令行选画像

```python
    options={
        "profile": args.profile or "",        # 新增
        ...
    }
# build_parser 里加：
    m.add_argument("--profile", default="",
                   help="账号画像名（profiles/<名字>/；用 python -m koubo.profile --list 看全集）")
```

`batch`（:288 起）同理：`batch.plan_jobs(..., options={"profile": args.profile})` —— `plan_jobs` 已经支持 `options` 参数（:375、:431），不用改 batch 内部。

### 9.7 `koubo/server.py:1051 ProjectCreate` + `:1062 create_project` —— Web UI 选画像

```python
class ProjectCreate(BaseModel):
    ...
    profile: str = ""          # 新增：画像名

# create_project 里
    options = dict(body.options or {})
    if body.profile:
        options["profile"] = body.profile
    meta = store.create(..., options=options)

# 新增一个列表接口给前端下拉框
@app.get("/api/profiles")
def list_profiles_api() -> dict:
    from . import profile as profile_mod
    rows = profile_mod.list_profiles()
    return {"ok": True, "profiles": [
        {"dir": r.get("_dir"), "name": r.get("name"), "ok": r["_ok"],
         "chain": r.get("_chain"), "primary": (r.get("platforms") or {}).get("primary"),
         "summary": profile_mod.summarize(r)} for r in rows]}
```

前端：新建项目弹窗加一个"账号画像"下拉（默认"不选"），选中时 read-only 展示 `summary`。**注意**：`_detail` 如果返回 options，画像摘要会把 payload 撑大 775 字，建议在 `_detail` 里把 `profile_prompt` 换成 `profile`（名字）+ 单独按需拉摘要。

### 9.8 `koubo/store.py:110 create` —— 可选，不需要改

`create(..., options={...})` 已经能带任意 option，加 `--profile` 只需 caller 把 `options["profile"]` 塞进去。**建议不加 `profile=` 参数**，避免 store 知道画像概念（保持 store 只存状态）。

### 9.9 文档

- `docs/CONTRACTS.md` 加一节 `### koubo/profile.py（agent: profile）`，贴第 1 节的签名 + "options 键约定"表（`profile` / `profile_prompt` / `profile_chain` / `llm.templates` / `bgm_mood` / `shot_pace` / `title_formula` / `tags` / `banned_words` / `guardrails` / `profile_platforms`）—— 现在两个模块（llm / publish）都要读这些键，必须写进契约；
- `docs/ARCHITECTURE.md` 如果列了模块清单，补一行"画像贯穿"。

### 9.10 建议接线顺序（每步都可独立验证）

1. **9.1**（pipeline 入口）→ 跑 `./.venv/bin/python -m koubo.profile --apply <pid> --profile 科技数码` 看 diff，再 `koubo run <pid> --from visuals` 确认 `options.llm.templates` 生效（`plan_llm.json` 的 notes 会体现）；
2. **9.2**（LLM prompt + digest + 预算）→ 同一份稿，有/无画像各跑一次，对比 `plan_llm.json` 的 `title` 与 `lines[].card`；
3. **9.5**（publish）→ 对比 `publish/publish.json` 的 title/alt_titles/tags 与 `warnings`；
4. **9.3 / 9.4**（BGM、节奏）→ 换画像渲两条，`ffprobe` 看时长差异；
5. **9.6 / 9.7**（CLI、Web UI）；
6. **9.9**（契约文档）。

---

## 10. 已知不足（诚实清单）

1. **今天只有 `card_bias` 会真的改变输出**，其余键都进了 `options` 等接线（本报告第 9 节给了逐处改法）。"贯穿"目前是**结构上铺好了**，不是**行为上全生效**。
2. **画像管不到"稿子怎么写"**：`stage_script` 的结构（钩子/正文/CTA、句数）由 `script.py` 和 LLM 决定，画像只能通过 prompt 影响语气/标题/选卡；要让画像真正决定选题和结构，需要 `discover`/`plan` 阶段（还没有这个模块）。
3. **`banned_words` 是事后过滤**，不是生成时禁用：LLM 仍可能先写出"赋能"，过滤后句子可能变短或不通。更好的做法是把忌讳词写进 SYS_PROMPT（9.2 已包含），过滤只当最后一道保险。
4. **`title_formula` 填不填得满，取决于接线方**：我建议"填不满就丢"，但这条规则要在 publish 里实现；硬填会造词，违反 publish v2 的"不造词"原则。
5. **`apply_to_options` 只补缺不覆盖**：改了画像的 `tags`/`title_formula` 后，老项目的 `options` 里已有旧值 → 不会更新（diff 里显示 `kept`）。目前没有 `--force`；临时办法是删掉那个 options 键再 apply。做 `force` 需要想清楚"哪些键允许强制覆盖"，我倾向只对 `profile*` 三个管理键做强覆盖（已经是这样）。
6. **`remember` 对 `extends` 子画像会把父级 memory 拍平**进子文件（合并去重后结果不变，但子文件里会出现父画像的条目）。要彻底干净，得设计"memory 只存增量"的格式，收益不大，先这样。
7. **没有归因数据源**：`memory` 目前靠人/agent 写（`remember()` 或手改 JSON）。项目里没有平台播放/完播数据，所以"随表现回写"是**半自动**的——接平台数据（或从 `events.jsonl` 攒）是下一步。
8. **没有 JSON Schema 文件**、没有 UI 编辑画像（只有 `--show/--validate/--list/--apply` + `remember()`）。校验规则是手写 Python，`validate` 的 `problems` 是字符串（不是结构化 code），做前端表单时可能需要 `{"field","msg"}` 结构。
9. **`list_profiles` 只扫一级目录**（一个目录一画像），不递归；不支持 YAML/TOML（只用 JSON，因为不用引依赖）。
10. **平台画幅与 `aspect_pref` 不一致只给 warning**（多平台分发时确实可能各渲一版），不是错误。
11. **性能数字是单机单次**：1000 次 load+validate 306–439 ms（每次约 0.3–0.4 ms，含 2 个文件 IO + JSON 解析 + 校验）；如果画像目录里塞几百份，按 name 查找会线性扫描，届时需要加索引/缓存。

---

## 11. 命令速查

```bash
# 自检（28 项，产物落 projects/_selftest/profile/）
./.venv/bin/python -m koubo.profile --selftest

# 看有哪些画像（含继承链、平台、风格、是否通过校验）
./.venv/bin/python -m koubo.profile --list

# 看一份画像的摘要 + 校验问题
./.venv/bin/python -m koubo.profile --show 科技数码

# 只校验
./.venv/bin/python -m koubo.profile --validate 知识付费

# 把画像合进一个已有项目（会写回 project.json，并打印 diff）
./.venv/bin/python -m koubo.profile --apply <项目id> --profile 家居好物
```

Python 里：

```python
from koubo import profile

p = profile.load("科技数码")                  # 继承链合并
profile.validate(p)                           # {"ok": ..., "problems": [...]}
profile.apply_to_options(meta, p)             # 合进 meta["options"]，返回 diff
profile.remember(p, worked=["先讲缺点的开头评论更干净"], failed=["只讲参数的商单"])
profile.summarize(p)                          # 给 LLM 的一段摘要
```
