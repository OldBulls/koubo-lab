# 批量出片队列（agent: batch）

> 一句话：**攒一晚上稿子，睡前一条命令排队，早上收片。** 失败不拖垮其他条，中断能续跑，
> 到预算就停手，跑完出一份能直接拖去发布的报告。

- 交付：`koubo/batch.py`（新模块，含 `--selftest`）、`scripts/make_batch_fixtures.py`、本报告
- 自检产物：`projects/_selftest/batch/`（自检稿、各阶段证据 `evidence/*.json`、跑批日志 `selftest.log`）
- **没有改** `cli.py`（接线由 lead 做）、`pipeline.py`、`store.py`、`visuals.py`
- 状态：`python -m koubo.batch --selftest` **4 个阶段全绿**（详见 §10）

---

## 0. 怎么用

```bash
# 目录（递归收 *.txt/*.md）整晚排队，90 分钟预算，跑完出报告
./.venv/bin/python -m koubo.batch ~/稿件/今晚 --budget-minutes 90

# 并发 2（ffmpeg 吃多核，上限就是 2），每条失败重试 1 次
./.venv/bin/python -m koubo.batch ~/稿件/今晚 --parallel 2 --retries 1

# 只看排期：哪些是新稿、哪些能续跑、哪些已完成会跳过
./.venv/bin/python -m koubo.batch ~/稿件/今晚 --plan-only

# 端到端自检（自动隔离到 projects/_selftest/batch，不碰真实项目）
./.venv/bin/python -m koubo.batch --selftest
```

CLI 接线（lead 只需调两个函数，接口和实现一一对应）：

```python
from koubo import batch
jobs = batch.plan_jobs(inputs, style=args.style, platform=args.platform,
                       platforms=platforms, rate=args.rate, voice=args.voice,
                       out_dir=args.out)
res = batch.run_queue(jobs, jobs_parallel=args.parallel, retries=args.retries,
                      on_event=cb, resume=not args.no_resume,
                      budget_minutes=args.budget_minutes)
# res: {"started_at","finished_at","elapsed","ok","failed","skipped","items",
#       "report_json","report_md", ...}
```

## 1. 接口

```python
def plan_jobs(inputs: list[str], *, out_dir: str | None = None, style: str = "knowledge",
              platform: str = "douyin", platforms: list[str] | None = None,
              rate: str = "+0%", voice: str | None = None,
              options: dict | None = None, resume: bool = True) -> list[dict]
# 每条：{"path","title","script","sha","project_id"|None,"state":"new|reuse|skip",
#        "chars","style","platform","platforms","rate","voice","options","out_dir",
#        "note","from_stage","existing_status","dedupe_of","index"}

def run_queue(jobs: list[dict], *, jobs_parallel: int = 1, retries: int = 1,
              on_event=None, resume: bool = True,
              budget_minutes: float | None = None) -> dict
```

- `plan_jobs` **只读**：读存量项目、算 sha、判断 skip/reuse，不建项目、不渲染（`--plan-only` 就是它）。
- `resume` 两个入口都有（`plan_jobs` 上的 `resume` 是可选扩展，默认 True，等价于契约）；
  `resume=False` 时 `run_queue` 把 `reuse/skip` 都当新稿重出，但**同一批里的重复稿仍然只跑一次**。
- `platforms`：首个为主平台，其余是额外画幅（和 `koubo make --platforms` 语义一致）。
- `inputs` 支持四种：`.txt/.md` 文件、目录（递归收稿，跳过 `.`/`_` 开头的文件与子目录）、
  「一行一个已存在文件路径」的清单文件、以及直接给一段「一行一条稿」的文本（`--plan-only` 可先看排期）。
  内联稿的 `path` 记作 `inline:N`。

## 2. 队列状态机

```
                 ┌────────── plan_jobs（只读） ──────────┐
  输入稿 ──► sha256(归一化正文)
                 │
                 ├─ 没匹配到项目 ─────────────► new    ─┐
                 ├─ 匹配到 status=done 且成片在 ─► skip  ─┤
                 ├─ 匹配到但没跑完（running/failed/created）─► reuse ─┤
                 └─ 同批里 sha 重复 ──────────► skip(dedupe_of) ─┤
                                                                  ▼
                                              run_queue（最多 2 条并发）
                 ┌──────────── 每条 ────────────┐
                 │ 建项目 / 复用项目              │
                 │ from_stage 推断 → run_project  │──► done
                 │         └─ 异常 → 清锁重试      │──► failed（记录 error + traceback 前 20 行）
                 │ 预算到点 / 中断 ────────────────│──► not_started
                 └───────────────────────────────┘
```

| 状态 | 阶段 | 含义 | 会渲染吗 | 报告里 |
|---|---|---|---|---|
| `new` | plan | 没跑过，或稿子改过（sha 变了） | 是（新建项目） | 按 run 结果标 |
| `reuse` | plan | 项目在但没跑完，或成片丢了 | 是（**复用项目 id**，从断点） | 按 run 结果标 |
| `skip` | plan | sha 一致 + `status=done` + 成片还在；或同批重复；或被别的进程占着 | **否**（0 次渲染） | `⏭ 跳过` |
| `done` | run | 跑完且成片文件存在 | — | `✅ 完成` |
| `failed` | run | 重试用尽仍失败 | — | `❌ 失败` + 原因 + traceback |
| `skipped` | run | plan 判 skip 的条目在本轮结算 | — | `⏭ 跳过` |
| `not_started` | run | 预算到点 / 队列被中断，没轮到启动 | — | `⏸ 未启动` |

`ok/failed/skipped` 是三个独立计数，`not_started` 单独统计（不混进 `skipped`，免得"早上看报告以为跑过"）。

## 3. 续跑判据

**唯一真相是稿件内容的 sha256**（归一化只抹平台差异：CRLF、全角空格、行尾空白），
不看文件名、不看修改时间：

1. 每条存量项目都用 `script.txt` **现算**一次 sha —— 手动改过 `script.txt` 也能对上；
2. 入队/复用时会往 `project.json` 里写一条 `batch` 标记（`{sha, path, batch_id, title, out_dir}`，
   走 `store.write_meta`，不自造状态文件），同一 sha 再入队时优先命中同一路径的项目；
3. 命中后三选一：
   - `status=="done"` **且** `outputs.video` 指向的文件真实存在 → `skip`（不建项目、不渲染）；
   - 否则 → `reuse`，`run_project(from_stage=<断点>)` 接着跑；
4. 断点判定阶梯（`_infer_from_stage`）：
   - 没有 `plan.json` → `all`（脚本阶段都没过）；
   - `status=="done"` 但成片文件没了 → `all`（单独重跑 publish 救不回来，明确重跑整条）；
   - `meta.stage ∈ STAGES` → 从该阶段重跑（该阶段是幂等的，重跑它最安全）；
   - `meta.stage=="error"`（流水线失败时会把 stage 写成 error）→ 回看 `events.jsonl`
     最后一个业务阶段；
   - 都没有 → `all`。

实测：断点注射 `status=running, stage=visuals` 后重跑，事件的第一个阶段就是 `visuals`，
`tts`/`script` 一次都没再跑（§10.3）。

## 4. 失败隔离与重试

- `_run_one` **永不抛异常**：所有异常转成 item 的 `error`（`str(e)`，不空就只用消息，可读）+ `traceback`（前 20 行）。
  worker 层还有一层兜底，"worker 异常"也会变成一条 failed，不会让 `fut.result()` 炸掉整个队列。
- 单条失败后**继续下一条**（串行时也一样），队列最后照常出报告：失败条目有原因、有尝试次数、有项目目录。
- 重试 `retries` 次（默认 1，即最多跑 2 次）：
  - 重试前 `_clear_stale_lock`：只清**死进程**的 `.lock` 或本进程自己的锁；
    活进程持有的锁一根手指都不动（宁可这条记失败，也不抢别人的项目）；
  - 等 0.8s 让上一位 ffmpeg 子进程收尸；
  - **从断点重试**，不是从头重跑：`_infer_from_stage` 重新算断点，省掉已经跑完的 TTS/visuals。
- 空稿这种确定性失败：2 次尝试共 0.8s，报告里是
  `文案是空的，先在项目里贴一段口播稿` + traceback 末行 `koubo.pipeline.PipelineError: ...`。

## 5. 并发与锁

- `jobs_parallel` 默认 1，**硬上限 2**：>2 时打印 warn 并夹到 2（`ffmpeg` 吃多核，再多只会互相拖）。
- 每条项目有各自的 `projects/<id>/.lock`（`pipeline.acquire_lock`），项目不同 → 锁不同，线程之间互不干扰；
  跑完/失败都在 `finally` 里 `release_lock`，实测跑完残留 `.lock` 数量为 0。
- 同一个 project 绝不会被两条 job 抢：同 sha 的重复稿在 plan 阶段就 `skip(dedupe_of=...)`。
- plan 阶段发现某项目已被**别的进程**持有活锁 → 直接 `skip`，并写明"正被进程 N 渲染，本批不碰"，
  既不抢锁也不把它算成失败。
- 调度器是"主线程发牌 + 有界在跑数"：每启动一条前先检查预算，`len(futs) >= parallel` 就等一条回来，
  所以不会出现"一次性把 20 个线程全启起来"。

开发期手动实测（不是自检阶段，自检的 4 个阶段都用串行跑以免互相干扰计时）：
`--parallel 3` 会打印夹到 2 的 warn，两条 23 字稿同时跑 **31.0s** 全部完成；
单条串行是 27.6s，也就是两条串行要 55s。**并发 2 的加速约 1.8 倍**（ffmpeg 抢核，
不是 2 倍），但对于 2-3 分钟的长片，2 并发在 12 核机器上仍然明显划算。

## 6. 预算

- `budget_minutes` 只在**启动新任务之前**检查一次：到点就 `stopped_by_budget=True`，剩下的条目记
  `not_started`（原因"预算到点，未启动"），**正在跑的不打断**（不会 kill ffmpeg、不会留下半截成片）。
- 报告 md 头部和 `report.json` 都带 `stopped_by_budget`；`--budget-minutes 0.05`（3 秒）实测：
  1 条启动并**完整跑完**（47.6s，没被打断），后面 2 条记 `not_started`（§10.4）。

## 7. 报告格式

默认 `<workspace>/_batch/<时间戳>/`，真实用法就是 **`projects/_batch/261127-104512/report.json` + `report.md`**
（`--out` 可换根目录；同秒跑两批自动加 `-2` 后缀，不覆盖上一批）。

`report.json`（`schema: koubo.batch/1`）：

```json
{
  "batch_id": "261127-104512", "started_at": "...", "finished_at": "...", "elapsed": 437.6,
  "ok": 5, "failed": 1, "skipped": 0, "not_started": 0, "total": 6,
  "stopped_by_budget": false, "budget_minutes": null,
  "jobs_parallel": 1, "retries": 1, "resume": true, "interrupted": false,
  "workspace": ".../projects", "out_dir": ".../projects/_batch/261127-104512",
  "report_json": ".../report.json", "report_md": ".../report.md",
  "items": [
    {"index": 1, "job_index": 0, "path": ".../01-short.txt", "file": "01-short.txt",
     "title": "...", "sha": "...", "chars": 93, "project_id": "261127-xxx-abf5",
     "state": "new", "status": "done", "elapsed": 71.2, "duration": 20.5,
     "video": "/abs/.../out/final_douyin.mp4", "video_rel": "out/final_douyin.mp4",
     "error": null, "project_error": null, "traceback": null,
     "attempts": 1, "from_stage": "all", "note": ""}
  ]
}
```

`report.md`：头部汇总（条数/成功/失败/跳过/未启动、总耗时、并发/重试/续跑、预算是否触发停止）→
**全部稿件表**（稿子 / 标题 / 字数 / 时长 / 状态 / 耗时 / **成片绝对路径**）→
**成片清单**（一行一条绝对路径，早上直接拖去发布）→ 失败详情（原因、尝试次数、断点、项目目录、
`<details>` 里的 traceback 前 20 行）→ 跳过表（复用哪个项目、为什么跳）→ 未启动表（为什么没跑）。

## 8. 进度事件（给 CLI 用）

`on_event(ev)`，**全部由主线程顺序调用**（不存在多线程交错），每条：

```python
{"state": "start|done|fail|skip", "index": 2, "job_index": 2, "no": 3, "total": 6,
 "title": "报价单发出去三天没回音", "pct": 33.3, ...}
```

- `index` 从 **0 开始**（= `jobs` 下标，`cli.py` 里 `index + 1` 正好是 `[3/6]`），`job_index` 是同义字段，`no` 是 1 起的现成序号；
- `pct` = 整体完成百分比（done/fail/skip 结算后更新），给进度条用，不会倒退；
- `done/fail` 额外带 `elapsed`、`video`、`error`、`project_id`；`start` 带 `from_stage`（续跑时有值）；
- 回调抛异常会被吞掉（回调坏了不级联队列）。

## 9. 自检怎么复现

```bash
./.venv/bin/python scripts/make_batch_fixtures.py        # 6 条稿：3 短 / 2 中 / 1 空稿
./.venv/bin/python -m koubo.batch --selftest             # 4 个阶段全跑
./.venv/bin/python -m koubo.batch --selftest --phases full   # 只跑全量
```

- `--selftest` 会**自动隔离工作区**：父进程把 `KOUBO_WORKSPACE` 设成 `projects/_selftest/batch` 再重入子进程，
  所以 6 条稿的项目、报告、证据全落在 `projects/_selftest/batch/` 下，**不会污染 `koubo list` 里的真实项目**；
  只有「全量」这一阶段的报告按真实用法写到 `projects/_batch/<时间戳>/`（报告里 `workspace` 字段会写明是自检工作区）。
- 清空重来：只删 `projects/_selftest/batch/` 下除 `scripts/`、`budget_scripts/` 之外的项目目录即可（本模块不替你删；
  预算阶段用 `resume=False` 保证每次都是新稿，所以每跑一次自检会多留 1 个「预算测试第一条」项目）。
- 证据：`projects/_selftest/batch/evidence/{00-summary,01-full,02-resume,03-breakpoint,04-budget}.json`，
  跑批日志 `projects/_selftest/batch/selftest.log`。

## 10. 实跑数据

### 10.1 全量跑（6 条稿，串行 `--parallel 1`）

总耗时 **8m28.1s**，成功 **5** / 失败 **1** / 跳过 0 / 未启动 0。

| # | 稿子 | 字数 | 状态 | 耗时 | 成片时长 | 成片（绝对路径） |
|--:|---|--:|---|---:|---:|---|
| 1 | 01-short-字幕时间轴.txt | 93 | ✅ 完成 | 1m42.4s | 0:18 | `<项目根目录>/projects/_selftest/batch/261127-字幕做不快-dc81/out/final_douyin.mp4` |
| 2 | 02-short-三个坑.md | 87 | ✅ 完成 | 1m3.8s | 0:18 | `<项目根目录>/projects/_selftest/batch/261127-三个让人白干的坑-49ce/out/final_douyin.mp4` |
| 3 | 03-short-报价单.txt | 88 | ✅ 完成 | 52.8s | 0:17 | `<项目根目录>/projects/_selftest/batch/261127-报价单发出去三天没回音-4e24/out/final_douyin.mp4` |
| 4 | 04-medium-八步流水线.txt | 208 | ✅ 完成 | 2m44.0s | 0:42 | `<项目根目录>/projects/_selftest/batch/261127-我把一条口播视频拆成八步-fa12/out/final_douyin.mp4` |
| 5 | 05-medium-账号复盘.md | 224 | ✅ 完成 | 2m4.2s | 0:42 | `<项目根目录>/projects/_selftest/batch/261127-四个月-从两千粉到六万粉的复盘-ed74/out/final_douyin.mp4` |
| 6 | 06-broken-空白稿.txt | 0 | ❌ 失败 | 0.8s | — | — |

单条耗时分布：最短 **52.8s** · 中位 **1m42.4s** · 最长 **2m44.0s** · 均值 **1m41.4s**（n=5）。

失败原因（第 6 条，0 字节空稿）：

- 原因：`文案是空的，先在项目里贴一段口播稿`
- 尝试次数：2（重试 1 次，共 0.8s，不影响前后条目）
- 项目目录：`<项目根目录>/projects/_selftest/batch/261127-06-broken-空白稿-12c7`

这一阶段的报告按**真实路径**落在 `<项目根目录>/projects/_batch/261127-110552/report.json`（同目录 `report.md`）；项目在自检隔离工作区 `projects/_selftest/batch/`。

检查项（全部通过）：

- ✓ 6 条稿全部入队
- ✓ 最终 5 条有片（本次新渲染 + 续跑跳过）
- ✓ 1 条失败
- ✓ 报告 json 生成
- ✓ 报告 md 生成
- ✓ 失败原因可读（空稿）
- ✓ 失败条带 traceback
- ✓ 5 条都有成片文件
- ✓ 成片路径是绝对路径

### 10.2 续跑：立刻再跑一次（应该全部 skip，0 次重新渲染）

本轮总耗时 **0.8s**，成功 0 / 跳过 **5** / 失败 1（空稿仍按设计重试 1 次后放弃）。

排期（5 条 skip + 1 条 reuse，`reuse` 就是那条永远失败的稿）：

| 稿子 | state | 复用项目 | 断点 | 说明 |
|---|---|---|---|---|
| 01-short-字幕时间轴.txt | `skip` | `261127-字幕做不快-dc81` | — | 已出过片且稿件没变（sha 一致） |
| 02-short-三个坑.md | `skip` | `261127-三个让人白干的坑-49ce` | — | 已出过片且稿件没变（sha 一致） |
| 03-short-报价单.txt | `skip` | `261127-报价单发出去三天没回音-4e24` | — | 已出过片且稿件没变（sha 一致） |
| 04-medium-八步流水线.txt | `skip` | `261127-我把一条口播视频拆成八步-fa12` | — | 已出过片且稿件没变（sha 一致） |
| 05-medium-账号复盘.md | `skip` | `261127-四个月-从两千粉到六万粉的复盘-ed74` | — | 已出过片且稿件没变（sha 一致） |
| 06-broken-空白稿.txt | `reuse` | `261127-06-broken-空白稿-12c7` | all | 接着上次跑（status=failed） |

**0 次重新渲染**：5 条成片的 `st_mtime_ns` 跑前跑后逐一比对，`rerendered = []`（空列表 = 一个文件都没被重写）。

```text
  01-short-字幕时间轴.txt                 state=skip  from_stage=-
  02-short-三个坑.md                    state=skip  from_stage=-
  03-short-报价单.txt                   state=skip  from_stage=-
  04-medium-八步流水线.txt                state=skip  from_stage=-
  05-medium-账号复盘.md                  state=skip  from_stage=-
  06-broken-空白稿.txt                  state=reuse from_stage=all
  rerendered=[]  elapsed=0.8s
```

检查项（全部通过）：

- ✓ 5 条直接 skip
- ✓ 本轮 0 条成功重跑
- ✓ 本轮 5 条 skipped
- ✓ 成片文件一个都没被重写（mtime 不变）
- ✓ 空稿仍失败（重试后放弃，不拖队列）

### 10.3 断点续跑：`status=running, stage=visuals` 从 visuals 接着跑

把 `261127-字幕做不快-dc81` 的 `project.json` 改成 `{"status": "running", "stage": "visuals"}`（改前 `{"status": "done", "stage": "publish"}`），相当于「昨晚渲染到画面编排就被关机」：

- 排期结果：`state=reuse`，`from_stage=visuals`
- 实际事件阶段序列：`visuals → visuals → visuals → visuals → audio → render → render → render → render → render`（第一个业务阶段 = **visuals**，没有 `script`/`tts`）
- 从 visuals 跑到成片：**30.1s**（同一条全量跑要 1m42.4s，断点续跑省掉 script/tts/visuals 之前的部分）
- 成片 mtime：`1795748846335639713` → `1795749284075751616`（确实重新渲染了）
- 报告里该条 `from_stage = visuals`，状态 `done`

检查项（全部通过）：

- ✓ 计划判为 reuse
- ✓ 计划断点 = visuals
- ✓ 实际第一条事件 = visuals
- ✓ 没有重跑 tts
- ✓ 没有重跑 script
- ✓ 成片重新生成（mtime 变了）
- ✓ 跑完状态回到 done
- ✓ 报告条目记录 from_stage

### 10.4 预算：`budget_minutes=0.05`（3 秒）只启动 1 条就停

3 条全新稿（和自检稿内容不同），预算 3 秒：

| # | 稿子 | 状态 | 耗时 | 说明 |
|--:|---|---|---:|---|
| 1 | 01-budget-1.txt | ✅ 完成 | 47.6s |  |
| 2 | 02-budget-2.txt | ⏸ | — | 预算到点，未启动 |
| 3 | 03-budget-3.txt | ⏸ | — | 预算到点，未启动 |

结果：成功 **1** / 未启动 **2** / `stopped_by_budget = True`，总耗时 47.6s（第一条没被打断，跑完才停）。

检查项（全部通过）：

- ✓ 报告标了 stopped_by_budget
- ✓ report.json 里也有 stopped_by_budget
- ✓ 只启动了 1 条（1<=启动数<=2）
- ✓ 后面的条目标成未启动
- ✓ 启动的那条是完整跑完的

### 10.5 证据文件

```text
projects/_selftest/batch/evidence/00-summary.json
projects/_selftest/batch/evidence/01-full.json
projects/_selftest/batch/evidence/02-resume.json
projects/_selftest/batch/evidence/03-breakpoint.json
projects/_selftest/batch/evidence/04-budget.json
projects/_selftest/batch/selftest.log          # 本次自检完整日志
<项目根目录>/projects/_batch/261127-110552/report.md
```

自检总结果：**全部通过 ✓**（2026-11-27T11:15:39+08:00）

## 11. 已知不足 / 下一步

1. **改一个字 → 整条重跑**：sha 是按整篇算的，没有"只改了一句"的增量续跑（真做需要按句 diff + 局部重跑 TTS/镜头）。
   这是刻意的取舍：宁可多重跑 1 分钟，也不要早上收到一条和稿子对不上的旧片。
2. **并发 2 时 ffmpeg 抢核**：实测两条短片 `--parallel 2` 是 31.0s（单条 27.6s），加速比 ~1.8 而不是 2；
   长片收益更明显但也会更快撞内存/风扇，所以硬上限就定 2。
3. **重试是固定次数，没有退避**：`retries=1` 对网络抖动型 TTS 失败可能两次都挂；要做的话按 error 类型
   （网络类）给 2-3 次 + 递增等待，其余类型 1 次。
4. **失败条目每批都会自动重试**：现在没有"这条我放弃了"的标记，一条确定性失败的稿会每晚都占用 1-2 秒
   （成本很低，但报告里会一直红着）。要加的话是在 `project.json` 里记 `batch.give_up_sha`。
5. **断点是阶段粒度**：`from_stage=render` 会重渲整条底片（镜头级断点需要 `render.py` 支持，不在本轮范围）。
6. **预算不做时间估算**：只判断"是否已经到点"，不做"这条还要 3 分钟、预算只剩 2 分钟"的预判；
   所以最后 1-2 条可能在预算到点后才收尾（报告里 `elapsed` 会略超预算，这是"不打断"的代价）。
7. **项目索引 `store.list_projects(limit=500)`**：超过 500 条历史项目时，更早的项目可能索引不到 →
   表现为"明明跑过但又重跑"。真要长期用，得给 store 加按 sha 建索引的能力（不在本轮范围）。
8. **进程被 `kill -9` 时不会有报告**：队列状态在内存里；但项目的 `project.json`/`events.jsonl` 都还在，
   下次同一批稿子进去会按断点续跑（这正是续跑判据的价值）。
9. **输入的清单判定是启发式**：整份文件每行都是"存在的路径"→ 当清单；否则当稿子正文。
   多段长稿请存成文件，别用一行一条的方式传。
10. **CLI 未接线**：`cli.py` 按分工由 lead 接（`batch` 子命令直接调 `plan_jobs`/`run_queue`），
    本模块只保证 `python -m koubo.batch ...` 自身可用。
