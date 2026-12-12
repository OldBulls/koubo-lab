# 口播工坊 · Web 工作台交付报告（agent: webui）

> 范围：`koubo/server.py` + `web/index.html` + `web/app.js` + `web/style.css` + `web/favicon.svg`。
> 只改了这些文件；`config.py / models.py / store.py / pipeline.py / publish.py` 等均未改动。
> 运行入口：`cd <项目根目录> && ./.venv/bin/python -m uvicorn koubo.server:app --port 7788`，浏览器打开 `http://127.0.0.1:7788/`。

## 0. 结论

- 契约里列出的接口全部实现；前端只依赖这些接口，无构建、无 CDN、离线可用（字体走系统字体栈）。
- 三栏深色工作台已完成：写稿 → 选音色试听 → 一键出片 → 实时进度/日志 → 成片/封面/发布清单。
- 失败路径（真实 `PipelineError`、`NotImplementedError` stub）、成功路径（假 pipeline 全链路）、停止、SSE 断线重连、目录穿越、Range、发布包重建/打开均已实测。
- 截图：`docs/reports/webui-home.png`、`docs/reports/webui-failed.png`、`docs/reports/webui-publish.png`（均 1600×1000）。
- 一个契约外的小补充：`PATCH /api/projects/{pid}`（保存编辑器改动），见 §5.1，需要 lead 决定是否纳入契约。

## 1. 交付文件

| 文件 | 行数 | 内容 |
|---|---|---|
| `koubo/server.py` | 1293 | FastAPI 服务：静态页、全部 API、SSE、任务注册表、发布、音色、静态文件 |
| `web/index.html` | 187 | 三栏骨架、空状态、运行卡/日志/产物容器、Toast |
| `web/app.js` | 1440 | 全部交互：选择/自动保存/试听/出片/停止/SSE/产物渲染/复制/发布 |
| `web/style.css` | 1215 | 深色工作台视觉、状态色、动效、响应式、无障碍焦点 |
| `web/favicon.svg` | 16 | 波形图标（无 CDN） |

## 2. 接口实现情况

| 方法 | 路径 | 实现要点 | 实测 |
|---|---|---|---|
| GET | `/` | 返回 `web/index.html`，`Cache-Control: no-store` | 200 `text/html` |
| GET | `/static/*` | 挂载 `web/`；`app.js` / `style.css` 正常 | 200 |
| GET | `/api/health` | `{ok, version, python, ffmpeg, chrome, workspace, stages, stage_labels, edge_tts}` | ✅ |
| GET | `/api/styles` | `config.STYLES` 取视觉字段（key/name/accent/bg/card_theme/sub_style/transition…） | 5 条 |
| GET | `/api/platforms` | 平台规格全字段（画幅/安全区/标题限制/upload_url/notes） | 6 条 |
| GET | `/api/voices` | `edge_tts.list_voices()` 过滤 zh-CN/zh-HK/zh-TW，按「语言 · 性别」分组；失败回落内置 20 条（含 14 条 zh-CN，满足 ≥8） | `source=edge, count=14`；兜底分支也测过（超时触发） |
| GET | `/api/projects` | `store.list_projects()` 包装为 `{projects, count}` | ✅ |
| POST | `/api/projects` | 校验 style/platform/rate，`store.create()`；缺省标题「未命名口播」 | ✅ |
| GET | `/api/projects/{pid}` | `{meta, script, plan, artifacts, job, events_size}`；artifacts 只把 `final_*.mp4` 当成片（避免 base/video_only），封面、音频、发布包齐全 | ✅ |
| PATCH | `/api/projects/{pid}` | **契约外补充**：保存标题/正文/风格/平台/音色/语速；正文写回 `script.txt` | ✅ |
| POST | `/api/projects/{pid}/run` | 校验 `from`（`all`/阶段），线程池跑 `pipeline.run_project(pid, from_stage=…, on_event=cb)`，立即返回 job；同项目并发 409 | ✅ |
| POST | `/api/projects/{pid}/stop` | job 注册表置停止位；回调抛 `_StopSignal(BaseException)` 穿透 pipeline 的 `except Exception`，尽力在下一个事件点中断；无任务时返回 `ok:false` | ✅（假 pipeline 慢任务实测 `stopped`） |
| GET | `/api/projects/{pid}/events` | SSE：`retry: 1500` + `hello` + 默认事件（`id:` 为 events.jsonl 字节 offset）+ `state`（状态变化）+ 10s `: ping` 心跳；支持 `?offset=` 与 `Last-Event-ID` 续传 | ✅ 见 §4.4/§4.5 |
| POST | `/api/projects/{pid}/preview-voice` | `edge_tts.Communicate(text, voice, rate).save()` 到 `projects/<pid>/audio/preview_<alias>_<ms>.mp3`，返回 `{url, voice, text, rate, bytes}`；30s 超时、限 120 字、保留最近 12 条 | ✅ 实测 18 864 B / 3.14s mp3 |
| GET | `/files/{pid}/{path}` | 支持 HEAD / Range（206 + `Content-Range`），MIME 由扩展名推断；pid 白名单 + `resolve()` 前缀校验防目录穿越 | ✅ 见 §4.3 |
| POST | `/api/projects/{pid}/publish/rebuild` | 懒加载 `koubo.publish`；缺模块/缺 plan/缺成片分别返回结构化 `ok:false`；有模块时在线程池调 `build_pack(...)` | ✅ 真实 publish.py 重建成功 |
| POST | `/api/projects/{pid}/publish/open` | 按 `config.PLATFORMS[platform].upload_url` 调 `open <url>`（macOS）/`xdg-open`；未知平台 400 | ✅ 成功分支用 mock Popen 验证（避免真的弹浏览器） |
| GET | `/api/projects/{pid}/publish` | 容忍文件不存在：`{exists,data,files,texts,markdown,platforms,video_paths}`；兼容 publish.json 的「扁平」与「platforms 包装」两种形状 | ✅ 6 平台真实发布包可读 |

### 2.1 SSE 协议细节

```
retry: 1500

event: hello
data: {"pid":…,"status":…,"stage":…,"pct":…,"error":…,"offset":0,"stages":[…],"stage_labels":{…}}

id: 534
data: {"at":…,"stage":"tts","pct":20.0,"msg":"…","level":"info"}

event: state
data: {"status":"done","stage":"publish","pct":100.0,"error":null,"job":{…},"events_size":…}

: ping
```

- 事件源头仍是 `store.emit` → `events.jsonl`；服务端按字节 offset 增量读取，所以刷新/多标签页/服务重启都不会丢历史或重复补发。
- 前端首次连接带 `?offset=0` 全量回放；浏览器自动重连时会带 `Last-Event-ID`，服务端取 `max(query offset, Last-Event-ID)`。
- `offset > events_size` 时自动归零（事件文件被重建的情况）。
- 内存里只维护「有新事件」的 asyncio.Event 唤醒，不存业务数据，避免双份状态。

### 2.2 任务注册表与停止

- `ThreadPoolExecutor(max_workers=2)`，`JOBS[pid] = Job(from_stage, started, stop_event, status, error, finished)`，加锁读写。
- `run` 先写 `status=running`、发「开始渲染」事件，再提交线程；返回 `{ok, pid, job}`。
- `stop` 置 `stop_event`；`on_event` 回调开头检查，置位时抛 `_StopSignal`（继承 `BaseException`，pipeline 的 `_emit` 只 catch `Exception`，所以能穿透）；pipeline 若长时间不回调事件，则只能在下一个事件点生效——契约允许的「尽力而为」。
- 结束时统一写终态：`done` / `failed` / `stopped`，`error` 字段带可读原因；启动时把上次残留的 `running` 清理为 `failed`（错误「服务重启，上一次任务已中断」），避免前端永远转圈。

### 2.3 多入口互斥（CLI / Web 共用 projects 目录）

**问题**：旧实现启动时看到 `meta.status=running` 就标成「服务重启，上一次任务已中断」。但 CLI（`koubo.cli make`）和 Web 用同一份 `projects/`，每个入口都可能看到对方正在跑的任务，误杀风险很大。

**现在的规则**（server 端**只读**，锁由 pipeline 入口写）：

1. 启动后**延迟 8 秒**才扫描（`RECOVERY_DELAY_SECONDS=8`），避免「刚启动时别人正在起任务」的窗口；
2. 扫到 `status=running` 时，先看 `projects/<id>/.lock`：
   - 锁存在且 pid 存活（`os.kill(pid, 0)`）→ **绝对不碰**；
   - 锁存在但 pid 已死 → 才标 `failed`，错误「任务锁进程 N 已不存在，标记为中断」；
   - 锁存在但无法解析 pid → 保守跳过；
3. 没有锁时，只有 `meta.updated` 距今 **> 180 秒**（`STALE_RUNNING_SECONDS=180`）才标 `failed`；刚启动几秒、甚至几分钟内还在跑的 CLI 任务不会被误伤；
4. `.lock` 解析同时兼容 JSON（`{"pid":…, "at":…, "owner":…}`）与 `pid=… / started=… / owner=…` 文本，字段名做了别名；server 从不创建/修改/删除它。

**接口层互斥**：

- `GET /api/projects/{pid}` 增加 `external:{running, reason, pid, owner, updated_age, lock}`；
- `POST /run`：外部任务存活时返回 `409`，「该项目正在被另一个入口渲染（PID … · owner），等它结束或到对应窗口停止」；
- `POST /stop`：不能停外部进程，返回 `{ok:false, external:{…}, error:"任务由另一个入口运行，请在对应窗口停止"}`。

**前端**：

- 发现 `external.running` 时运行卡变只读态：琥珀色状态点、文案「其他入口渲染中」、状态行显示 `PID · owner`、「一键出片」禁用并提示「其他入口渲染中」、「停止」隐藏、起点选择禁用；
- 运行卡下方出现琥珀提示框：**「该项目正在被命令行进程渲染（PID 1234 · cli），这里只读展示进度，等它结束会自动恢复出片按钮。」**（`fresh-running-meta` 场景则提示「N 秒前还有进度更新，可能在另一个入口渲染」）；
- 每 5 秒轮询一次详情，外部任务结束/锁消失后自动恢复按钮；首次发现时 Toast 提示一次。

**实测（临时工作区，4 种场景同时造）**：

| 场景 | 恢复前 | 8 秒后 | external |
|---|---|---|---|
| A 无锁，`updated` 5 秒前 | running | **running（不动）** | `running=true, reason=fresh-running-meta, updated_age=16` |
| B 锁 pid 存活（模拟 CLI），`updated` 15 分钟前 | running + .lock | **running（不动）** | `running=true, reason=lock, pid=26399, owner=cli:koubo.cli` |
| C 锁 pid 已死 | running + .lock | **failed** | error「任务锁进程 26400 已不存在，标记为中断」 |
| D 无锁，`updated` 300 秒前 | running | **failed** | error「项目已 308 秒没有进度更新，标记为中断」 |

```
POST /api/projects/B-external-lock/run   -> 409 该项目正在被另一个入口渲染（PID 26399 · cli:koubo.cli）
POST /api/projects/B-external-lock/stop  -> {ok:false, error:"任务由另一个入口运行（PID 26399 · cli:koubo.cli），请在对应窗口停止"}
前端（CDP）：statusText="其他入口渲染中" statusJob="PID 26399 · cli:koubo.cli"
            runDisabled=true stopHidden=true noticeVisible=true
            noticeText="该项目正在被命令行进程渲染（PID 26399 · cli:koubo.cli）。这里只读展示进度，等它结束会自动恢复出片按钮。"
            conn="实时" ui_exceptions=[]
```

真实 CLI 锁（验收时恰好有一个 `koubo.cli make` 在跑）内容：

```json
{"pid": 25902, "at": "17:49:23", "cmd": "bilibili --watermark 口播工坊 · 故事示例"}
```

解析结果：`pid=25902`、`owner="bilibili --watermark 口播工坊 · 故事示例"`（`cmd`/`command` 也作为 owner 别名）。

该 CLI 任务期间没有动过它的 meta；它结束后锁自动消失。随后带新代码重启 7788 并等满 10 秒恢复窗口：6 个真实项目状态全部保持 `done/created`，`projects/*/events.jsonl` 中没有新增任何「标记为中断」事件。

### 2.4 失败路径

- pipeline 抛 `PipelineError`（例如空文案）：`status=failed`，`error="PipelineError: 文案是空的，先在项目里贴一段口播稿"`，SSE 同时给出 error 事件，前端渲染红色错误框。
- pipeline 仍是 stub 时（`NotImplementedError`）：返回友好文案「流水线尚未接通：koubo.pipeline.run_project 仍为 stub（NotImplementedError）。失败路径已按契约记录。」，同样 `status=failed`。
- 两种失败都会保留已写入的日志和产物，不阻塞再次出片；「一键出片」按钮恢复可用。

## 3. 前端实现

### 3.1 布局（一屏）

- 左 248px：品牌、新建按钮、项目列表（状态点 + 平台 + 时间 + 当前高亮）、环境状态（ffmpeg/Chrome/edge-tts）。
- 中间自适应：标题（大字号无边框输入）、风格/平台/音色/语速元信息行 + 试听、正文编辑区、底部字数/预计时长/句数 + 快捷键提示。
- 右 468px：运行卡（状态、起点选择、进度条、8 阶段轨道、出片/停止）、实时日志、产物（「成片 / 封面 / 发布」标签页，发布页再按平台切换）。
- 1024px 以下降级为单列；1600×1000 为验收尺寸。

### 3.2 视觉

- 近黑分层（`#08090b` / `#0b0d10` / `#0f1115`）+ 1px 发丝线；强调色跟随所选风格（深色风格如「极简白」的主色亮度不足时自动回退工作台蓝，保证可读）。
- 字体：`"PingFang SC", -apple-system, "Hiragino Sans GB", …`；数字/时间/进度用等宽 + `tabular-nums`。
- 状态色：成功 `#3DD68C`、警告 `#F5A524`、失败 `#FF5C6C`；运行中带呼吸点，重连中黄色脉冲。
- 动效 150–250ms（`cubic-bezier(.22,.61,.36,1)`），`prefers-reduced-motion` 下关闭；圆角 4–14px，无糖果风；图标全部 CSS/SVG 绘制，不用 emoji 堆图标。

### 3.3 行为

- 空状态：没有项目时中间显示引导卡和「新建第一条口播」，右侧显示占位说明；有项目但没有产物时产物区显示虚线占位 + 「开始出片」。
- 自动保存：输入防抖 550ms → `PATCH`；右上角「保存中… / 已保存 HH:MM:SS / 保存失败」；页面隐藏时强制 flush。
- 试听：把正文前 60 字（空则示例句）按当前音色/语速合成，按钮转圈，成功后内嵌 `<audio controls autoplay>`，显示音色、大小、文本；失败 Toast 给原因。
- 出片：按钮立即禁用并显示「渲染中…」，显示可点的「停止」；`Cmd/Ctrl + Enter` 快捷出片；可选从某个阶段重跑。
- 进度：全局百分比 + 当前阶段 + 8 阶段轨道（已完成/进行中/出错）；日志逐条追加、自动滚底、按 level 着色、最多 400 条、可清屏。
- 产物：成片 `<video controls>`（海报优先 9:16 封面）+ 文件名/大小/平台 + 多成片切换 + 三版封面缩略条；封面标签页支持点开大图；发布标签页显示平台切换、标题/正文/标签/检查清单/文件引用，`复制文案`、`复制全部`、`打开发布页`、`重建发布包`、`查看发布清单.md`。
- SSE：页面切换项目时先 flush 保存再关旧连接；新项目从 offset 0 回放历史；断线时右上角显示「重连中」，EventSource 自动重连后靠 `Last-Event-ID` 补齐；收到 `state` 终态后自动刷新产物与项目列表。
- 错误：运行失败显示错误框（红色左边框）+ 日志保留；请求错误统一 Toast；后端不可达时左侧显示「服务未连接」。
- 无障碍：按钮 `type=button`、`aria-label`、`aria-live`、`:focus-visible` 焦点环、进度条 `role=progressbar`。

## 4. 验证记录

环境：macOS，Python 3.15.0，fastapi 0.165 / uvicorn 0.54 / starlette 1.10 / edge-tts 7.3.1，ffmpeg 9.1，Chrome 158。

### 4.1 启动

```
./.venv/bin/python -m uvicorn koubo.server:app --host 127.0.0.1 --port 7788 --log-level warning
```

### 4.2 GET / 基础接口

```
GET /api/health -> {'ok': True, 'version': '1.0.0', 'python': '3.15.0',
  'ffmpeg': '/opt/homebrew/bin/ffmpeg', 'chrome': '/Applications/…/Google Chrome',
  'stages': ['script','tts','subs','visuals','audio','render','cover','publish']}
GET /api/styles -> styles: 5 ['knowledge','story','sales','news','minimal']
GET /api/platforms -> platforms: 6 ['douyin','shipinhao','xiaohongshu','bilibili','kuaishou','youtube']
GET /api/voices -> source: edge count: 14
  groups: ['普通话 · 女声','普通话 · 男声','方言 · 女声','粤语 · 女声','粤语 · 男声','台湾国语 · 女声','台湾国语 · 男声']
GET / -> 200 text/html 7946B
GET /static/app.js -> 200 text/javascript 50948B
GET /static/style.css -> 200 text/css 32398B
GET /api/projects/nope-404 -> 404 {"ok":false,"error":"项目不存在：nope-404"}（不会创建目录）
```

音色兜底分支（网络超时期间实测）：

```
GET /api/voices -> source: fallback count: 20 error: TimeoutError
（14 条 zh-CN 常用 + 方言 2 条 + 粤语/台湾 6 条）
```

### 4.3 静态产物 / 防穿越

```
Range: bytes=0-2047  /files/<pid>/out/final_douyin.mp4
  -> HTTP 206, content-range: bytes 0-2047/7388148, content-length: 2048, accept-ranges: bytes
HEAD  -> 200 video/mp4, content-length 7388148, accept-ranges: bytes
封面  -> 200 image/png 1377428B
/files/<pid>/../../../../etc/passwd            -> 403 禁止访问项目目录之外的文件
/files/<pid>/%2e%2e/%2e%2e/etc/passwd          -> 403 禁止访问项目目录之外的文件
/files/<pid>/out/nope.mp4                      -> 404 文件不存在
/files/..%2F..%2Fetc/passwd                    -> 404 项目 id 不合法
```

### 4.4 SSE 增量与补历史（curl）

```
GET /api/projects/<pid>/events?offset=0
retry: 1500

event: hello
data: {"pid":…,"status":"done","stage":"publish","pct":100.0,"offset":0,…}

id: 4499
data: {"at":…,"stage":"script","pct":8,"msg":"文案解析完成：9 句，约 37.5 秒","level":"info"}

GET /api/projects/<pid>/events  (Header: Last-Event-ID: 4300)
event: hello … "offset":4300
id: 4499 …
```

### 4.5 SSE 断线重连（headless Chrome，真实杀服务）

脚本：启动本地服务 → 页面连接 → 3 条历史事件 → `SIGKILL` 服务 → 浏览器显示「重连中」→ 服务回归 → 自动重连并补发离线期间追加的 2 条事件：

```json
{
  "initial_connected": true,
  "rows_before_restart": 3,
  "saw_reconnect_state": true,
  "offline_states": ["重连中"],
  "reconnected": true,
  "rows_after_reconnect": 5,
  "caught_up_events": true,
  "last_log_messages": ["历史事件 3", "离线期间事件 A", "离线期间事件 B"],
  "exceptions": []
}
```

### 4.6 成功路径（假 pipeline，独立 /tmp 工作区）

以 monkeypatch 替换 `pipeline.run_project`，逐阶段 emit 并落盘假产物（复制真实的成片/封面 + 生成 plan.json、publish.json、发布清单.md），通过**真实 HTTP** 验证：

```
POST /api/projects            -> ok True
POST /api/projects/{pid}/run  -> run ok True | job status running
SSE（边跑边抓）                -> 13 条 data 事件 + state(running)，逐阶段 20% → 100%
GET  /api/projects/{pid}      -> status done pct 100.0 stage publish
                                 videos ['final_douyin.mp4'] covers 3
                                 publish exists True files [bilibili.txt,douyin.txt,publish.json,xiaohongshu.txt,发布清单.md]
GET  /publish                 -> exists True platforms ['douyin','xiaohongshu','bilibili']
                                 texts 3 条, markdown True
POST /stop（慢速任务）        -> status stopped error 已停止（stop_requested True）
```

`NotImplementedError` 分支（假 pipeline 直接抛）：

```
POST run  -> ok True job running
GET detail -> status: failed
  error: 流水线尚未接通：koubo.pipeline.run_project 仍为 stub（NotImplementedError）。失败路径已按契约记录。（pipeline 由 lead 实现中）
POST stop -> stopped False | error: 当前没有正在运行的任务
```

真实 pipeline 的失败路径（空文案，项目已清理）：

```
status=failed stage=script pct=0.0
error=PipelineError: 文案是空的，先在项目里贴一段口播稿
job.status=failed；SSE 同时有 error 事件
```

### 4.7 UI 交互（CDP 操作真实页面）

```
{
  "publish_tab": "clicked",
  "toast_after_copy": "已复制发布文案",
  "created": {"title": "未命名口播", "projects": 2},
  "saved": {"title": "UI 交互自检项目", "saveState": "已保存 17:37:46", "chars": "36"},
  "preview": {"voice": "zh-CN-XiaoxiaoNeural",
              "src": "/files/…/audio/preview_Xiaoxiao_1795685866793.mp3",
              "name": "晓晓 · 47.4 KB · 这是一段用来验证试听按钮和自动保存的文案。今天我们把口播全流程交给代码。"},
  "final": {"conn": "实时", "status": "待出片", "health": "ffmpeg 就绪 / Chrome 就绪 / edge-tts 就绪 · Python 3.15.0"},
  "exceptions": [],
  "console_errors": []
}
```

### 4.8 发布接口

- 真实 `koubo/publish.py` 已由 publish agent 交付；对本仓库真实项目调用 `POST /publish/rebuild` 返回 `{"ok": true, "result": {…"platforms": {"douyin": …}}}`，随后 `GET /publish` 读到 `publish.json / 发布清单.md / douyin.txt`。
- 模块不存在时：`{"ok": false, "error": "发布模块 koubo/publish.py 尚未就绪（ImportError…）", "hint": …}`。
- `publish/open` 未知平台：`400 {"ok":false,"error":"未知平台：tiktok（可选：douyin, …）"}`；成功分支用 mock `subprocess.Popen` 验证到 `['open', 'https://creator.douyin.com/…']`，没有真的弹出浏览器窗口。

### 4.9 优雅退出（SSE 长连接）

给 uvicorn 的退出信号包一层：先唤醒/结束 SSE 流，再调用原处理器。开着一个 SSE 连接 `kill -TERM`：

```
SSE bytes before kill: 1785
exited gracefully in 0.24s
port 7792 free
```

（如果直接用 uvicorn CLI 且不设 `--timeout-graceful-shutdown`，这个钩子会把退出从「挂住」变成秒退；`python -m koubo.server` 里已默认 `timeout_graceful_shutdown=5`。）

### 4.10 截图

用 CDP 等页面「数据 + 字体 + 封面海报」就绪后再截，避免 headless Chrome 的 `--virtual-time-budget` 被 SSE 长连接卡住（`--screenshot` 直截会在 500ms 时抓到半成品）。诊断字段全部为 `exceptions: [] / console: []`。

| 文件 | 内容 | 视口 |
|---|---|---|
| `docs/reports/webui-home.png` | 真实完成态项目：三栏、文稿、元信息、试听按钮、完成状态、100% 进度、日志、成片播放器（海报）、三维封面缩略条、产物标签页 | 1600×1000 |
| `docs/reports/webui-failed.png` | 失败态：红点「失败」、错误框（PipelineError）、error 日志、产物空状态 CTA | 1600×1000 |
| `docs/reports/webui-publish.png` | 发布标签页：平台切换、标题/正文/标签/检查清单、复制文案、打开发布页、重建、发布清单.md | 1600×1000 |
| `docs/reports/webui-external.png` | 多入口只读态：琥珀色「其他入口渲染中」、PID/owner、出片按钮禁用、停止隐藏、提示框「等它结束会自动恢复」 | 1600×1000 |

CDP 抓取时页面关键状态（首页截图）：`health` 三项就绪、`conn=实时`、`status=已完成`、`blocks=1 / pane=true`、`covers=3 / coverLoaded=3`、`videoPoster=true`、`voiceOptions=14`、`styleOptions=5`、`panelEmpty=false`。

外部任务只读态截图对应的 DOM 状态：`statusText="其他入口渲染中"`、`statusJob="PID 27446 · cli:koubo.cli"`、`runDisabled=true`、`stopHidden=true`、`noticeVisible=true`、`conn="实时"`、`exceptions=[]`。

## 6. 回复 lead 的两个确认

1. **`from_stage` 认 `subs` / `visuals`**：`pipeline.STAGES` 就是 `script tts subs visuals audio render cover publish`，`POST /run` 直接用它做白名单校验；前端「起点」下拉用 `/api/health` 返回的 `stages` + `stage_labels` 动态生成，所以 8 个阶段全部可选。实测：

   ```
   POST /api/projects/E/run {"from":"subs"}     -> 200, job.from_stage="subs"
   POST /api/projects/E/run {"from":"visuals"}  -> 200, job.from_stage="visuals"
   POST /api/projects/E/run {"from":"bogus"}    -> 400 from 必须是 all 或 script, tts, subs, visuals, audio, render, cover, publish
   ```

2. **SSE 重连不会重复渲染日志**：服务端游标是 `events.jsonl` 的**字节 offset**，不是事件条数；浏览器重连带 `Last-Event-ID`，服务端取 `max(?offset, Last-Event-ID)` 后从该字节继续读，所以重连只会拿到新事件。实测（真实杀进程再重启）：重连前 3 条、离线期间追加 2 条，重连后日志正好 5 条，最后三条为「历史事件 3 / 离线期间事件 A / 离线期间事件 B」，没有重复。
   前端每次 `onmessage` 用 `event.lastEventId` 更新 `state.offsets[pid]`，手动切项目时才从 0 回放（因为 DOM 日志已清空，属于有意重放，不会叠在旧日志上）。

## 5. 未完成 / 风险 / 待确认

1. **契约外补充 `PATCH /api/projects/{pid}`**：没有它编辑器无法保存改动，`POST /api/projects` 每次都会新建项目。已实现为最小增量接口（只更新提供的字段，正文写回 `script.txt`）。如果 lead 坚持接口清单零新增，我可以改成「创建草稿项目 + 保存即新建版本」或等 lead 加契约。
2. **pipeline 的 stage 枚举**：真实 pipeline 在报错时会自己往 events.jsonl 写一条 `stage="error"`（不在契约枚举 `script…publish` 内）。server 已容错（映射到当前阶段），前端也能显示，但严格说应改 pipeline。建议 lead 统一。
3. **停止是尽力而为**：只在 pipeline 下一次 `on_event` 回调时中断；如果某阶段长时间不回调（例如 ffmpeg 单条命令），要等它结束。真实 pipeline 的停止未做大视频实测。
4. **publish/rebuild 是同步等待**：在线程池里跑 `build_pack`，前端只显示 Toast，没有进度事件；发布包生成如果需要 Chrome 出封面会花几秒。若要长任务化，可改成走 job 注册表。
5. **音色/试听依赖网络**：`/api/voices` 失败会自动回落内置 20 条；`/api/preview-voice` 失败会返回 502/504 结构化错误（前端 Toast），不会静默。
6. **`publish/open` 会真的拉起默认浏览器**：这是契约要求；自动化测试用 mock Popen 验证分支，避免弹窗。
7. **uvicorn 多 worker / --reload**：关闭信号钩子只在主线程、uvicorn 已安装信号处理器时生效；`--workers N` 场景未测试。单进程 7788 实测 0.24s 退出。
8. **事件 offset 假设单文件追加**：若外部重写/截断 `events.jsonl`，offset 会失效；服务端检测到 `offset > size` 会归零重放（不会丢内容，但会重复补历史）。
9. **旧版启动清理误杀过一次，已修复**：修复前我重启 7788 时，另一个 agent 的 `261126-这个枕头我劝你先别买-0806` 正在 `running`，被标成 `failed`（该 agent 后来重跑，已是 `done`）。现在的启动恢复只处理「锁 pid 已死」或「180 秒无进度」，并有 8 秒延迟；CLI 正在跑且有活锁时不会再被误杀（§2.3 的 B 场景）。**但通过 Web `/run` 起的任务在 server 进程内**，重启 server 仍会中断它（它是自己进程的一部分），这是预期行为；建议重启前先看运行卡或确认没有本地任务。
10. **锁由 pipeline 写、server 只读**：需要 lead 在 `pipeline.run_project` 入口写入/清理 `projects/<id>/.lock`；如果某个入口不写锁且任务跑超过 180 秒无 `updated` 刷新，仍可能被启动恢复视为僵死。建议 pipeline 每次 emit 都刷新 meta（现在 `store.emit` 会刷新），并在入口写锁。
11. **截图后的项目状态还会变**：截图时间点与最终仓库状态可能略有差异（真实项目由其他 agent 持续重跑，`projects/` 内容会变化）。截图证据以文件为准。
12. **移动端/Safari 未测**：1024px 以下有单列降级样式，但只在 Chrome 桌面验证。
13. **测试产物已清理**：失败路径项目、UI 交互测试项目、假 pipeline / 锁测试的 `/tmp` 工作区、临时 7790/7792/7793/7794 端口服务均已删除；`projects/` 只保留 lead/其他 agent 的真实项目与 `_selftest`。
