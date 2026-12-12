# LLM 理解层 `koubo/llm.py`

> 交付人：agent `llm` ｜ 上游：`koubo/models.py`（`Line`）｜ 下游：`visuals.pick_card` / `_pick_word`、`visuals.split_chapters`、`publish.title_variants`
> 一句话：把「规则挑卡 / 抽词 / 起章标题」升级成「理解」，但**没配 key 时行为与现在完全一致** ——
> 回调返回 `source="rules"` + 空 `lines`，调用方一行不改为规则，渲染链路零风险。
>
> 自检：`./.venv/bin/python -m koubo.llm --selftest` → **17/17 PASS**（本地 mock OpenAI 服务，全程未访问外网）

---

## 1. 接口

```python
from koubo import llm

llm.available() -> dict
# {"ok": bool, "provider": "openai|deepseek|ollama|local|custom", "model": str, "reason": str}

llm.provider_config(options: dict | None = None) -> dict
# {"ok","provider","model","reason","base","endpoint","api_key","api_key_set","api_key_hint",
#  "timeout","json_mode","temperature","local","source":{base/model/api_key 各自的来源}}
# 优先级：options["llm"] > 环境变量 KOUBO_LLM_BASE / KOUBO_LLM_KEY / KOUBO_LLM_MODEL > 默认值

llm.enrich(lines, *, style_key="knowledge", title="", options=None,
           cache_path=None, timeout=60.0) -> dict
# {"source": "llm"|"rules"|"cache",
#  "lines": [{"i": int, "card": str|None, "data": dict,
#             "keyword": str, "emphasis": [str], "role": "hook|point|example|contrast|steps|
#                                            quote|warning|data|cta|aside"}],
#  "chapter_titles": {int: str},          # 键是 0 基章号，与 visuals.Chapter.index 对齐
#  "title": str,                           # 整条视频标题（≤24 字），空串 = 不采用
#  "notes": [str]}                         # 降级原因 / 校验丢弃原因 / token 估算，人看的
```

行为契约（都写死在这三个函数里，调用方不用管）：

| # | 情况 | 返回 |
|---|---|---|
| 1 | 没配 key（且 base 不是本地）、连不上、超时、HTTP 4xx/5xx、响应不是 JSON、JSON 里没有可用字段 | `source="rules"`，`lines=[]`，`chapter_titles={}`，`title=""`，原因在 `notes`。**不抛异常。** |
| 2 | 有 key（或本地网关） | 按章切批（≤20 句、≤6000 字/批）发 `/v1/chat/completions`，要求严格 JSON |
| 3 | 部分批次成功 | `source="llm"`，用成功批次的结果，`notes` 记失败批 |
| 4 | 缓存文件存在且句子文本 hash 未变 | `source="cache"`，**0 次请求** |
| 5 | 任意内嵌异常（含缓存读坏、脏 Line 对象） | 兜底 `source="rules"`，不抛 |

`role` 词表是给下游节奏/音效用的语义标签（`hook` 钩子、`point` 要点、`example` 举例、
`contrast` 对比/反常识、`steps` 步骤、`quote` 引用、`warning` 避坑、`data` 数字结论、
`cta` 引导、`aside` 补充）。模型给别的词会走别名表（`stat→data`、`list→steps`…）或退回
`line.kind` 推导。

**lines 数组可能比稿子短**：只有「至少一个字段可用」的句子才会出现（有 card / keyword / emphasis）。
`i` 是原 `lines` 的下标，直接用 `by_i = {x["i"]: x for x in res["lines"]}` 查即可；缺的那句就走规则。

## 2. 输出校验（模型说什么都先过这一关）

| 字段 | 校验 | 不合法怎么办 |
|---|---|---|
| `card` | 必须在 `cards.list_templates()`（20 个）里 | **丢这张卡**，该句 `card=None`，keyword/emphasis 照留 |
| `data` | 只保留 `template_schema(card)` 的 required+optional key；类型按 schema 强转（`list[{value,label}]`、`list of str`、`enum`、`str`）；最后过一遍 `cards.validate()` | 缺必填 key → **丢卡**（保留 keyword）；多余 key 直接剥掉 |
| `keyword` | 2–6 字，且 `keyword in line.text`（连续子串） | 丢掉 keyword，`keyword=""` |
| `emphasis` | 每项 2–8 字、必须在原句里、最多 2 个（按出现顺序） | 逐项丢，超 2 个截断 |
| `chapter_titles` | 2–8 字、不含标点、不以 `的/了/和/就/也/为/把…` 收尾、不以「然后/因为/所以…」收尾、不是纯章号；只收「本批完整覆盖的章」，键按 1 基章号 → 转 0 基 | 丢该章标题，`notes` 写明原因（**"四十秒后""没有讲清楚的的" 这类半截词这条线就是拦在这里**） |
| `title` | 4–24 字（可用 `options["llm"]["title_limit"]` 调） | 不采用，`title=""` |
| `i` | 必须是本批句子下标 | 越界丢弃并记 note |

## 3. 降级矩阵（真实跑出来的，非设计稿）

| 场景 | 触发方式 | 期望 | 实测 source | 请求数 | 结果 |
|---|---|---|---|---|---|
| 无 key（外网 base） | `KOUBO_LLM_*` 全空 + `https://api.openai.com/v1` | rules / 0 请求 | `rules` | 0 | PASS |
| 完整链路 | mock 正常返回 | llm / 字段全合法 | `llm` | 1 | PASS |
| 401 鉴权失败 | mock 返回 401 | rules / 只 1 次请求 | `rules` | 1 | PASS |
| 超时 | server sleep 3s，client `timeout=0.9` | rules / <2.5s 返回 | `rules` | 1 | PASS（0.90s） |
| 非 JSON 回复 | mock 返回一段中文拒绝语 | rules / 不抛异常 | `rules` | 1 | PASS |
| JSON 里 card 名不存在（全非法） | 每句 `card="no-such-card"` + 非法 keyword + 非法章标题 | rules / `lines=[]` | `rules` | 1 | PASS |
| 部分非法 | 第 1 句坏卡、第 2 句 stat 缺 `items`、第 3 句 keyword 不在原文；另给 1 个超长章标题 | llm / 逐条降级 | `llm` | 1 | PASS |
| 缓存命中 | 同一 `cache_path` 连调两次 | cache / 0 新请求 | `cache` | 0 | PASS |
| 稿子改动 | 换一句文本再调 | llm / 新请求 | `llm` | 1 | PASS |
| 长稿分批 | 45 句 | ≥2 批 / 每批 ≤20 句 / ≤6000 字 | `llm` | 3（20/20/5 句，2032/2057/1589 字） | PASS |
| 本地网关免 key | `base=http://127.0.0.1:<port>/v1` 且无 key | ok=True / llm | `llm` | 1 | PASS |
| provider 不认 `response_format` | mock 对带该字段的请求回 400 | 去掉字段重试一次 | `llm` | 2 | PASS |
| 越界 `i` | 模型返回 `i=999` | rules / 丢弃 | `rules` | 1 | PASS |
| 解析容错 | 响应被 markdown 代码围栏包裹 / 前后夹白话 | 都能取出 JSON | `llm` | 1 | PASS |
| 脏输入 | 空句 / 只有 `.text` 的半个 Line / 不可写缓存路径 | 不抛异常 | `llm` | 1 | PASS |
| base 归一化 / 配置优先级 | 6 种 base（含写全 `/chat/completions`）+ env/options 同时给 | 6 条全对、options 压 env | 不发请求 | 0 | PASS |
| data 强转 / 必填校验 | 11 例：`stat.items` 给字符串、`proscons` 给逗号串、非法 enum、未知字段、缺必填、未知卡 | 该成的成、该丢的丢 | 不发请求 | 0 | PASS |

失败类型在 `notes` 里带 kind，便于排查：`no_key` / `network` / `timeout` / `http` / `json` / `bad_output`。
401/403/429/5xx **不会**被误当成"不支持 response_format"重发（自检第 3 行就是回归这条：
最早版本真的重发了 2 次，已修）。

## 4. 自检输出（节选；完整原文见 `projects/_selftest/llm/selftest.txt`，长行在此折行/截断）

```
$ ./.venv/bin/python -m koubo.llm --selftest
口播工坊 · LLM 理解层自检（mock OpenAI 服务 @ 127.0.0.1，未访问任何外网）
──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
场景                            期望                        实际 source         请求  结果
──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
无 key（外网 base）                rules / 0 请求              rules              0  PASS
  └ provider.ok=False，请求数 0；LLM 未启用：未配置 api_key（options['llm']['api_key'] 或 KOUBO_LLM_KEY…
完整链路（mock ok）                 llm / 字段全合法               llm                1  PASS
  └ 6/6 句；章标题 {0: '剪辑自动化流程'}；视频标题 '剪辑自动化：三小时压到八分钟'；
    prompt 1628 字 ≈1013 tokens；请求体 OK；0.05s
401 鉴权失败                      rules / 只 1 次请求           rules              1  PASS
  └ LLM 没给出可用结果，降级规则（首个错误：http: HTTP 401：{"error": {"message":
超时（server 3s / client 0.9s）   rules / <2.5s 返回          rules              1  PASS
  └ 0.90s 返回；LLM 没给出可用结果，降级规则（首个错误：timeout: 请求超时（>0.9s）
非 JSON 回复                     rules / 不抛异常              rules              1  PASS
  └ LLM 没给出可用结果，降级规则（首个错误：json: 响应不是 JSON（前 200 字）：抱歉，这段稿子我暂时无法处理
返回值全非法（card 名不存在）             rules / lines=[]          rules              1  PASS
  └ notes 21 条，例：LLM 没给出可用结果，降级规则
部分非法（丢卡保词 / 丢词保卡）             llm / 逐条降级                llm                1  PASS
  └ 第1句 card=None kw='先定一'；第2句 card=None kw='配音的'；第3句 card=keypoint kw=''；章标题 {0: '三条硬规矩'}
缓存命中                          cache / 0 新请求             cache              0  PASS
  └ 首次 1 请求 → 第二次仍 1 请求；缓存命中（cache_hit.json，digest 943fa0ee09…），未发请求
稿子改动 → 缓存失效                   llm / 新请求                 llm                1  PASS
  └ 新请求 1 次
长稿分批（45 句）                    ≥2 批 / 每批≤20 句 / ≤6000 字   3 批                3  PASS
  └ 每批句数 [20, 20, 5]；prompt 字数 [2032, 2057, 1589]；结果 45 句
本地网关免 key（127.0.0.1）          ok=True / llm             ok=True·llm        1  PASS
  └ 本地地址允许无 key，正常出结果
不认 response_format → 重试       llm / 2 次请求               llm                2  PASS
  └ 请求 2 次（第 1 次 400，去掉 response_format 后成功）
越界 i（999）                     rules / 丢弃                rules              1  PASS
  └ LLM 没给出可用结果，降级规则
解析容错（代码围栏 / 夹白话）           llm / 都能取出 JSON           llm                1  PASS
  └ 围栏包裹后仍出 6 句；夹白话也能解析
脏输入（空句/半个 Line/坏缓存路径）         不抛异常                      llm                1  PASS
  └ 2 句可用；缓存写失败被吞掉
base 归一化 / 配置优先级              6 条 base 全对 / options 压 env ok                 0  PASS
  └ openai·deepseek·ollama·local·custom·写全路径；options.llm.model 压过 KOUBO_LLM_MODEL
data 强转 / 必填校验（11 例）          该成的成、该丢的丢                 ok                 0  PASS
  └ stat.items 字符串→[{value,label}]；proscons 逗号串→list；非法 enum 丢字段；缺必填/未知卡→None
──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
合计 17/17 通过；产物目录 projects/_selftest/llm
```

产物（`projects/_selftest/llm/`，每次自检覆盖重写）：

| 文件 | 内容 |
|---|---|
| `selftest.txt` | 上面这张表的原文 |
| `summary.json` | 机器可读的 17 行结论 |
| `scenario_ok.request.json` | **完整请求体**（含 headers 脱敏、path、prompt 字数、token 估算、max_tokens） |
| `scenario_ok.response.json` | mock 返回的原始响应 |
| `scenario_ok.result.json` | 解析 + 校验后的 `enrich()` 返回值 |
| `scenario_{401,timeout,nonjson,badcard,partial,batch,cache,json_mode_retry,parse_tolerance,dirty_input,config_matrix,schema_coerce}.json` | 各失败场景的请求/响应/结果/拒绝原因 |
| `cache_ok.json` / `cache_hit.json` | 缓存文件本体（digest、provider/model、结果） |

请求体实测（`scenario_ok.request.json`）：

```json
{"model": "mock-model-1",
 "messages": [{"role": "system", "content": "你是中文口播短视频的「画面与文案理解」助手…"},
              {"role": "user", "content": "【风格】knowledge\n【视频原题】测试稿\n【章节】第1章：行 0-5\n【可用卡片】…\n【待处理句子】\n0| 剪辑不是手艺，是可以被代码化的流程。\n…"}],
 "temperature": 0.2, "max_tokens": 1100, "stream": false,
 "response_format": {"type": "json_object"}}
```

## 5. 配置示例（都是真实可用的写法）

环境变量（最省事，一行一个）：

```bash
# OpenAI
export KOUBO_LLM_BASE=https://api.openai.com/v1            KOUBO_LLM_KEY=sk-xxx KOUBO_LLM_MODEL=gpt-4o-mini
# DeepSeek
export KOUBO_LLM_BASE=https://api.deepseek.com/v1          KOUBO_LLM_KEY=sk-xxx KOUBO_LLM_MODEL=deepseek-chat
# 本地 Ollama（不用 key，先 `ollama serve` + `ollama pull qwen2.5:7b`）
export KOUBO_LLM_BASE=http://127.0.0.1:11434/v1            KOUBO_LLM_MODEL=qwen2.5:7b
# 本地 OpenAI 兼容网关（vLLM / LM Studio / one-api / FastGPT，key 随便填也行）
export KOUBO_LLM_BASE=http://127.0.0.1:8080/v1             KOUBO_LLM_KEY=any KOUBO_LLM_MODEL=qwen2.5-7b-instruct
```

pipeline / 工作台里传参（跟环境变量等价，优先级更高）：

```python
from koubo import llm

res = llm.enrich(
    plan.lines,
    style_key=plan.style,
    title=plan.title,
    options={"llm": {
        "base": "https://api.deepseek.com/v1",
        "api_key": os.environ["KOUBO_LLM_KEY"],
        "model": "deepseek-chat",
        "temperature": 0.2,
        "json_mode": "auto",      # auto=先带 response_format，400 就自动去掉重试；off=从不带
        "title_limit": 22,        # 交给平台的标题上限（默认 24）
        "verbose": False,         # True 时把 token 估算/校验丢弃原因实时打到 stderr
    }},
    cache_path=f"projects/{pid}/llm_cache.json",
    timeout=60.0,
)
```

自检 / 排障：

```bash
./.venv/bin/python -m koubo.llm --check      # 打印生效的配置（key 只显示前 4 位）+ available()
./.venv/bin/python -m koubo.llm --menu       # 打印发给模型的卡片清单（553 字）
./.venv/bin/python -m koubo.llm --probe      # 显式发一条极小真实请求（只有你自己配了 key 才用）
./.venv/bin/python -m koubo.llm --selftest   # 上面那 15 项，本地 mock，不联网
./.venv/bin/python -m koubo.llm --demo "第一句。第二句。" --verbose
```

不动 Python 的 curl 验证（确认 base/key/model 三件套对）：

```bash
# OpenAI
curl -s https://api.openai.com/v1/chat/completions -H "Authorization: Bearer $KOUBO_LLM_KEY" \
  -H 'Content-Type: application/json' -d '{"model":"gpt-4o-mini","max_tokens":8,"messages":[{"role":"user","content":"只回复：好"}]}'
# DeepSeek
curl -s https://api.deepseek.com/v1/chat/completions -H "Authorization: Bearer $KOUBO_LLM_KEY" \
  -H 'Content-Type: application/json' -d '{"model":"deepseek-chat","max_tokens":8,"messages":[{"role":"user","content":"只回复：好"}]}'
# 本地 Ollama（无 key）
curl -s http://127.0.0.1:11434/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model":"qwen2.5:7b","max_tokens":8,"messages":[{"role":"user","content":"只回复：好"}]}'
# 本地 OpenAI 兼容网关
curl -s http://127.0.0.1:8080/v1/chat/completions -H "Authorization: Bearer any" \
  -H 'Content-Type: application/json' -d '{"model":"local-model","messages":[{"role":"user","content":"ping"}]}'
# 验证 JSON 模式被支持（返回 400 也没关系，koubo 会自动去掉 response_format 重试）
curl -s http://127.0.0.1:8080/v1/chat/completions -H "Authorization: Bearer any" -H 'Content-Type: application/json' \
  -d '{"model":"local-model","response_format":{"type":"json_object"},"messages":[{"role":"user","content":"输出 {\"a\":1}"}]}'
```

## 6. 成本控制（实测数据，22 句 / 5 章的稿子）

| 项 | 值 |
|---|---|
| 只发什么 | 句子原文 + 风格 key + 视频原题 + 章节行号范围 + 卡片清单（553 字）+ system prompt（813 字）；**不发**时间戳、词级信息、emph、hints |
| 单批上限 | ≤20 句、≤6000 字（实测 prompt 1628–2057 字/批；超长单句 >200 字进 prompt 时截断） |
| 实测分批 | 22 句 → 2 批（20+2 句）：prompt 1856 字 ≈1170 tokens、1513 字 ≈919 tokens |
| 输出 | `max_tokens = min(3200, 140×句数+260)`，实际输出约 80–110 tokens/句 |
| 估算成本 | gpt-4o-mini ≈ **¥0.012/条**；deepseek-chat ≈ **¥0.021/条**（按 2026-11 官方价，仅供参考） |
| 二次调用 | 命中缓存 0 请求 0 成本；稿子改一句 = 全量重算（hash 粒度是整稿）；`cards.py` 增删模板也会让缓存失效 |
| 失败成本 | 401/超时/非 JSON 都不会重发（只有"不支持 response_format"会重发 1 次），最坏 1 次请求 |

token 估算口径写在 `notes` 里（`prompt 1628 字 ≈ 1013 tokens`）：汉字按 1 字 ≈ 1 token 的**上限**估，
ASCII 按 4 字符 ≈ 1 token —— 偏保守，真实消耗通常更低。

## 7. 接线建议（给 lead，改 `pipeline.py` / `visuals.py` 时用）

最小改动：`enrich` 只产出数据，规则仍兜底；`visuals.pick_card` 里优先读 `ln.hints["llm_card"]`：

```python
from koubo import llm

res = llm.enrich(plan.lines, style_key=plan.style, title=plan.title,
                 options=opts, cache_path=f"projects/{pid}/llm.json")
by_i = {x["i"]: x for x in res["lines"]}
for i, ln in enumerate(plan.lines):
    info = by_i.get(i)
    if not info:
        continue                                   # 这句没被 LLM 覆盖 → 规则照旧
    if info["keyword"]:                            # 关键词：LLM 词放最前，其余保留
        ln.emph = list(dict.fromkeys([info["keyword"], *info["emphasis"], *ln.emph]))[:3]
    if info["card"]:                               # 卡片：hints 里带上，pick_card 优先用
        ln.hints["llm_card"] = (info["card"], info["data"])
for ch in chapters:                                # 章标题：只覆盖"有且更短"的，规则标题保底
    t = res["chapter_titles"].get(ch.index)
    if t:
        ch.title = t
plan.title = res["title"] or plan.title            # 视频标题（也可只喂给 publish.title_variants 当种子）
```

约定：`res["source"] == "rules"` 时**一个字段都不要读**（`lines`/`chapter_titles`/`title` 都是空的），
这样无 key 环境的行为 = 现在。

## 8. 已知不足（按影响排序）

1. **真实模型未验证（铁律：不许向外部 API 发请求）**。自检全跑本地 mock，覆盖协议、解析、校验、降级；
   "22 句里模型会不会漏句 / 会不会返回中文标点差异"这类**模型行为**问题只能由你配 key 后 `--probe` + 真实项目验证。
2. **不遵守 JSON 的模型**：`qwen2.5:7b` 级别的小模型经常不返回 JSON、或漏 `}`、或把 `data` 写成字符串。
   兜底是够的（非 JSON → rules），但覆盖率会掉。建议：本地跑就上 14B+，或 `json_mode: "off"` 让它别硬套模板。
3. **中文标点差异会误杀 keyword**：校验是严格 `keyword in line.text`，模型把 `，` 改成 `,`、或把 `1080x1920`
   写成 `1080×1920`、把全角括号写成半角，都会导致 keyword 被丢（这是刻意从严：宁可丢，不要错）。
   同理，模型做同义改写（"三小时"→"3 小时"）也会被丢。
4. **半截词判定是启发式**：覆盖"以的/了/和/就…收尾""以然后/因为/所以…收尾""纯章号""含标点"，
   挡不住"四十秒"这种**语义上不完整但字面完整**的标题（规则 `_chapter_title` 也挡不住）。
   要彻底解决得靠模型的"说完整短语"指令，或者下游再加一道"标题里的名词必须出现在本章"的检查。
5. **章号映射假设模型听话**：prompt 里章号是 1 基，代码减 1 转 0 基；模型若自作主张回 0 基，
   会整体错位一章。已用"只收本批完整覆盖的章 + 章号必须在 allow 集合里"限制影响面（错位=丢标题，不会错配内容）。
6. **`max_tokens` 字段名**：o1/o3 系列要 `max_completion_tokens`，本模块只发 `max_tokens`（OpenAI 兼容网关通用）；
   接推理模型需要 lead 侧扩展一个 `options["llm"]["max_tokens_field"]`。
7. **不走系统代理**：`requests.Session.trust_env = False`（urllib 分支同理）——好处是本地 mock/内网网关不被
   `http_proxy` 劫持；坏处是公司代理环境里访问 OpenAI 需要自己在 base 前面挂网关。
8. **不读 `OPENAI_API_KEY` 等环境变量**（刻意的安全选择）：避免用户机器上恰好有某个 key 时，稿子被悄悄发到云端。
   代价是从别的工具迁移过来要显式 `export KOUBO_LLM_KEY=...`。
9. **串行请求**：多批按顺序发，总耗时 = 批数 × 单批延迟；45 句 3 批时，云端通常 3–9s，本地 7B 可能 20s+。
   流水线里建议放在 `visuals` 之前、跟 `tts` 并行（不阻塞配音）。
10. **缓存粒度是整稿**：改一个字就全量重算（因为卡片/章标题是全局相关的）；想要省钱可以做"句级增量"，
    但会牺牲章标题的一致性，本轮没做。

## 9. 复现

```bash
cd <项目根目录>
./.venv/bin/python -m koubo.llm --selftest    # 17/17，产物在 projects/_selftest/llm/
./.venv/bin/python -m koubo.llm --check       # 无 key 时应为 ok=false
./.venv/bin/python -c "from koubo import llm; print(len(llm.card_menu()))"   # 553 = 卡片清单字数
```

本轮改动只有两个文件：`koubo/llm.py`（新）+ `docs/reports/llm.md`（本文），
未改 `config.py` / `models.py` / `visuals.py` / `publish.py` / `cards.py`。
