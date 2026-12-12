# koubo/filler.py 交付报告 —— Chrome CDP「填好不发布」

> 交付人：agent `filler` ｜ 日期：2026-11-26 ｜ 契约：`docs/CONTRACTS.md` 的 filler.py 一节
> 交付文件：`koubo/filler.py`（新增，1681 行）+ 本报告
> 运行产物（契约第 4 条允许的自检目录）：`projects/_selftest/filler/`

## 0. 一句话结论

用 Chrome DevTools Protocol 直连本机调试端口，打开平台上传页 → 塞视频/封面 → 填标题/正文/话题 → 截图 → **停手**。
本地表单页端到端自检 **28/28 通过**：文件真进了 `input.files`、标题/正文文本一字不差、话题经回车进 chip、页面内"发布"按钮计数器始终为 0。
六个真实平台页都能正确打开并被判为「登录墙」而停手（本机 Chrome 未登录这些平台），**选择器本身没有在登录态真机上验证过**——报告里逐条标了可靠度，不假装能跑。

## 1. 实现范围

### 1.1 对外接口（与契约一致）

```python
probe(port: int = 9222) -> dict
launch_chrome(port: int = 9222, profile_dir: str | None = None, *,
              headless=False, chrome=None, extra_args=None, wait_seconds=20.0) -> dict
fill(platform_key: str, *, video: str, cover: str | None, title: str,
     desc: str, tags: list[str], port: int = 9222, dry_run: bool = True) -> dict
```

`fill` 返回（契约六键 + 便于排障的附加键）：

```python
{'ok', 'platform', 'filled': [...], 'skipped': [...], 'warnings': [...],
 'screenshot': path|None, 'current_url',
 # 附加：
 'dry_run', 'port', 'elapsed', 'notes', 'login_required', 'spec_confidence', 'error'}
```

`ok` 的语义：**拿到结果且至少填上了一项**为 True。字段没填上不算致命（写进 `skipped` + `warnings`，人可手补）；平台未知 / 端口不通 / 需要登录 / 导航失败为 False 并给 `error`。

依赖：只用标准库 + `websocket-client`（已装，1.9.2），**没有新增依赖**。

### 1.2 六个平台 spec

`PLATFORM_SPECS` 覆盖 `douyin / shipinhao / xiaohongshu / bilibili / kuaishou / youtube`，每份：

```python
{'upload_url',        # 一律取 config.PLATFORMS[key].upload_url，不另写一份真相
 'steps',             # ['video','title','desc','tags','cover'] 顺序执行；cover 放最后
 'selectors': {...},  # 每字段一组多候选数组，从左到右第一个命中的就用
 'tags_mode',         # 'input' 独立话题框逐个回车 / 'inline' 话题写进正文
 'confidence',        # 各字段可靠度 high/medium/low/unknown（报告 §5 的表格来源）
 'notes'}             # 人看的坑与未验证项
```

另外注册了三个**内部自检 spec**（`_selftest_form` / `_selftest_editable` / `_selftest_banned`），
它们走的是和真实平台**完全相同的 `fill()` 代码路径**，只是 `upload_url` 是本地 `file://` 表单页。
这样自检验证的是真逻辑，不是另写一套测试壳。

### 1.3 CDP 流程（契约要求的每一步都真的用到）

| 环节 | 用的 CDP 方法 |
|---|---|
| 找/开标签页 | `GET/PUT /json/new`（Chrome 111+ 要 PUT，两种都试）→ 失败再走 browser WS 的 `Target.createTarget` |
| 复用 | `/json/list` 里 URL 前缀匹配就复用（用户手动开的同页 tab 也能接管） |
| 建连 | `websocket.create_connection(..., suppress_origin=True)`（Chrome 会拒绝带 Origin 的握手） |
| 页面 | `Page.enable` / `DOM.enable` / `Runtime.enable` |
| 导航 | `Page.navigate` → 等 `Page.loadEventFired` → 兜底轮询 `document.readyState` |
| 填 DOM | `Runtime.evaluate`（React 受控组件用原生 value setter + `input`/`change` 事件；富文本用光标 `Input.insertText`） |
| 传文件 | `DOM.getDocument` + `DOM.querySelector` + `DOM.setFileInputFiles`，查不到再用 `DOM.performSearch` 兜底 |
| 回车（仅话题框） | `Input.dispatchKeyEvent`（rawKeyDown/keyUp Enter） |
| 截图 | `Page.captureScreenshot` → `projects/_selftest/filler/<platform>-<ts>.png` |

小设计：

- 文件 input 通常 `display:none`，所以**文件候选不过滤可见性**；文本框/正文才过滤可见性（`getBoundingClientRect` + 逐层 `display/visibility/opacity`）。
- 选中哪个元素用属性打标（`data-koubo-file="video"` / `data-koubo-target="title"`），再用 `DOM.querySelector('[data-koubo-file="video"]')` 取 nodeId —— 避免"JS 选的是第 2 个、DOM.querySelector 拿到第 1 个"的错位。
- 每步重新装一遍页面内助手 + 重新判登录态：平台可能在填到一半时 `location.replace` 到登录页（小红书实测就是这样），跳转后 window 上的助手会消失，不重装的话后面每步都是空动作。
- 单步 20s 超时（`STEP_TIMEOUT`），超时/协议错误/异常都只写 `skipped` + `warning`，**从不向外抛**。

### 1.4 「绝不点发布」是怎么在代码层保证的

不是靠注释喊口号，是结构上做不到 + 主动拦截两层：

1. **全模块没有任何点击调用**。审计命令与结果：

   ```console
   $ grep -n "\.click(\|dispatchMouseEvent\|MouseEvent\|\.submit(" koubo/filler.py
   <无输出>
   ```

   唯一向页面派发输入事件的地方只有一处（话题框回车）：`filler.py:1200 Input.dispatchKeyEvent`。

2. **禁用词拦截**：`BANNED_WORDS = 发布 / 立即发布 / 发布作品 / 发布视频 / 发布笔记 / 立即投稿 / 投稿 / 发表 / 提交 / 确认发布 / publish / post / submit / share`。
   任何候选元素（含 `aria-label`/`placeholder`/`title`/文本）命中即跳过并写
   `"<字段> 的候选元素文字含禁用词，已跳过：…"`；另外 `interactive()` 判定（button/a/submit/role=button）也直接拒绝当输入框用。
3. **回车前的提交风险检查**：往话题输入框发 Enter 前，先在 JS 里查它祖先 `<form>` 内有没有 submit 按钮/禁用词按钮，有就不发回车，只写 warning。
4. 登录/验证码一律不碰：`_needs_login()` 命中就 `ok=False` + `login_required=True` + `warning='需要登录…'` 并截图。
5. `dry_run=True`（API 默认 / CLI 默认）只探测文件输入框，不调 `DOM.setFileInputFiles`。

CLI 为了少出意外：默认 dry-run，真塞文件要显式 `--live`。

## 2. 实测证据（跑过的，不是推断）

环境：macOS / Chrome 158.0.8127.37 / `.venv` Python 3.15.0 / websocket-client 1.9.2。
测试 Chrome：`--headless=new --remote-debugging-port=9222 --user-data-dir=/tmp/koubo-chrome-test`，
由 `python -m koubo.filler --launch --headless --profile-dir /tmp/koubo-chrome-test` 起（`launch_chrome()` 自己起并轮询到端口就绪，返回 `pid=6467`、`webSocketDebuggerUrl=ws://127.0.0.1:9222/devtools/browser/868192c7-…`）。

### 2.1 自检覆盖的 5 组断言 → 28 项全过

```console
$ ./.venv/bin/python -m koubo.filler --selftest
== koubo.filler 自检 ==
测试页: projects/_selftest/filler/form.html
假视频: projects/_selftest/filler/fake.mp4
假封面: projects/_selftest/filler/fake_cover.png
probe(9222): ok=True browser=Chrome/158.0.8127.37
  [PASS] Chrome 调试端口可用 —— Chrome/158.0.8127.37

-- 1) dry_run=True 演练 --
{
  "ok": true,
  "filled": [
    "video(dry-run: 找到输入框 input[type=\"file\"][accept*=\"video\"]，未注入文件)",
    "title",
    "desc",
    "tags(2/2: #口播工坊, #自动化)",
    "cover(dry-run: 找到输入框 input[type=\"file\"][accept*=\"image\"]，未注入文件)"
  ],
  "skipped": [],
  "warnings": [
    "dry_run=True：文件没有真的注入，其余字段已按真实逻辑填写",
    "内容已填好但**没有点发布** —— 请你亲眼检查后自己点发布"
  ],
  "screenshot": "projects/_selftest/filler/_selftest_form-20261126-172323-820.png",
  "current_url": "file:///…/projects/_selftest/filler/form.html"
}
  [PASS] dry_run 返回 ok
  [PASS] dry_run 识别到视频输入框
  [PASS] dry_run 也填了标题
  [PASS] dry_run 也填了正文
  [PASS] dry_run 没真的注入文件 —— files.length=0

-- 2) dry_run=False 真填 --
{
  "ok": true,
  "filled": ["video(fake.mp4)", "title", "desc",
             "tags(2/2: #口播工坊, #自动化)", "cover(fake_cover.png)"],
  "skipped": [],
  "warnings": ["内容已填好但**没有点发布** —— 请你亲眼检查后自己点发布"],
  "screenshot": "projects/_selftest/filler/_selftest_form-20261126-172326-816.png",
  "current_url": "file:///…/form.html"
}
页面内状态: {
  "video_files": ["fake.mp4"],
  "cover_files": ["fake_cover.png"],
  "title": "口播工坊自检标题",
  "desc": "这是自检正文，含 #口播 话题。",
  "topics": ["口播工坊", "自动化"],
  "publishClicks": 0,
  "clicked": []
}
  [PASS] 真跑返回 ok
  [PASS] 视频文件已注入 —— ['video(fake.mp4)']
  [PASS] 封面文件已注入 —— ['cover(fake_cover.png)']
  [PASS] 标题已填 / [PASS] 正文已填 / [PASS] 标签已填 / [PASS] 有截图
  [PASS] 页面里 file input 真的拿到了文件 —— ['fake.mp4']
  [PASS] 页面标题 === 期望 —— '口播工坊自检标题'
  [PASS] 页面正文 === 期望 —— '这是自检正文，含 #口播 话题。'
  [PASS] 话题通过回车进 chip —— ['口播工坊', '自动化']
  [PASS] 「发布」按钮没被点 —— publishClicks=0

-- 3) contenteditable 正文 + inline 话题降级 --
{
  "ok": true,
  "filled": ["video(fake.mp4)", "title", "desc",
             "tags(inline:正文追加 1 个 #话题)"],
  "screenshot": "projects/_selftest/filler/_selftest_editable-20261126-172328-148.png"
}
页面内状态: {
  "title": "富文本标题",
  "editor_text": "富文本正文第一句，模拟抖音编辑区。\n#口播",
  "editor_html": "富文本正文第一句，模拟抖音编辑区。<div>#口播</div>",
  "editable_marked": "desc",
  "publishClicks": 0
}
  [PASS] contenteditable 正文写进去了
  [PASS] inline 话题降级追加到正文
  [PASS] 富文本页标题已填
  [PASS] 富文本页「立即发布」没被点 —— publishClicks=0

-- 4) 禁用词保护：候选元素是「发布」按钮 --
{
  "ok": false,
  "filled": [],
  "skipped": ["title"],
  "warnings": ["title 的候选元素文字含禁用词，已跳过：发布 发布", …]
}
  [PASS] 坏 spec 没填进任何东西
  [PASS] 坏 spec 有禁用词 warning
  [PASS] 坏 spec 之后「发布」按钮仍未被点 —— publishClicks=0

-- 5) 异常路径（不得抛异常） --
  [PASS] 未知平台返回 ok=False + error
  [PASS] 端口不可用返回 ok=False 不抛
  [PASS] 另一个死端口也安全返回

== 结果：28/28 通过 ==
```

"发布"按钮是否被点的证据在页面自己身上：`form.html` 里 `publish-btn` 的 click 监听会把 `window.__publishClicks` +1，
自检用另一条 CDP 连接回读，全程 `publishClicks=0`、`clicked=[]`。截图里也直接把这个计数印在页面上：

- 真填后的表单页（标题/正文/封面/话题 chip 都在，页面底部 `clicked=[] publishClicks=0`）：
  [`projects/_selftest/filler/_selftest_form-20261126-172326-816.png`](../../projects/_selftest/filler/_selftest_form-20261126-172326-816.png)
- 富文本页（contenteditable 正文 + inline `#口播`，`publishClicks=0`）：
  [`projects/_selftest/filler/_selftest_editable-20261126-172328-148.png`](../../projects/_selftest/filler/_selftest_editable-20261126-172328-148.png)

### 2.2 真实平台页面：能开、能判、能停手

用同一个 headless Chrome（**未登录任何平台**）对六个 `config.PLATFORMS` 的上传页各跑一次 `fill(..., dry_run=True)`：

| 平台 | 落到的页面 | 结果 | 截图 |
|---|---|---|---|
| douyin | 停在 `creator.douyin.com/creator-micro/content/upload`，页面渲染扫码登录面板 | ok=False，`login_required=True`，**0 项填写** | [`douyin-20261126-172236-588.png`](../../projects/_selftest/filler/douyin-20261126-172236-588.png) |
| shipinhao | 跳到 `channels.weixin.qq.com/login.html` | 同上 | [`shipinhao-20261126-172052-581.png`](../../projects/_selftest/filler/shipinhao-20261126-172052-581.png) |
| xiaohongshu | 跳到 `creator.xiaohongshu.com/login?redirectReason=401` | 同上 | [`xiaohongshu-20261126-171937.png`](../../projects/_selftest/filler/xiaohongshu-20261126-171937.png) |
| bilibili | 跳到 `passport.bilibili.com/login?gourl=…` | 同上 | [`bilibili-20261126-172039-851.png`](../../projects/_selftest/filler/bilibili-20261126-172039-851.png) |
| kuaishou | 不停在 `/article/publish/video`，渲染成「快手创作者服务平台」营销首页，只有一个「立即登录」 | 同上（登录墙启发式命中） | [`kuaishou-20261126-172150-805.png`](../../projects/_selftest/filler/kuaishou-20261126-172150-805.png) |
| youtube | 跳到 `accounts.google.com/v3/signin/identifier` | 同上 | [`youtube-20261126-171759.png`](../../projects/_selftest/filler/youtube-20261126-171759.png) |

典型输出：

```json
{
  "ok": false, "platform": "douyin", "login_required": true, "error": "需要登录",
  "filled": [], "skipped": [],
  "current_url": "https://creator.douyin.com/creator-micro/content/upload",
  "screenshot": "projects/_selftest/filler/douyin-20261126-172236-588.png",
  "warnings": ["还没填任何东西就被拦在登录页：需要手动登录 douyin 后重跑（不处理扫码/验证码）",
               "已停手：没有填写任何东西，也没有点发布（先把登录补上）"]
}
```

这组测试的价值：证明 CDP 建连/导航/等 load/截图/登录判定在**真实站点**上可用（含 SPA 二次跳转），
并且失败时输出的是结构化结果而不是异常栈。它**不能**证明六套字段选择器可用 —— 见 §5。

### 2.3 验证过程中发现并修掉的两个真 bug

1. **小红书式"load 后才跳登录"漏判**：一开始只判一次登录态，小红书的跳转发生在 load 之后，
   于是后续步骤在登录页上空转（`no_helper`），却没有报"需要登录"。
   修法：导航后 `_settle()`（等地址稳定 + 正文渲染出字）+ **每步**重新装助手并重判登录态。
   修后同一命令输出 `login_required=true / current_url=…/login?redirectReason=401`。
2. **快手式"登录墙不叫 login"**：登出态根本不变 URL，只把你丢回营销首页，没有密码框、没有"扫码登录"。
   修法：`_needs_login(strict=True)` 增加启发式 —— *页面上一个 `file input` 都没有 + 正文出现登录入口字样*，
   且这条只在**初次**判断时启用，避免中途误伤尚未挂载的控件。

## 3. 交互策略细节（选填顺序）

每个字段：`spec.selectors[field]` 多候选 → 逐个 `querySelectorAll` → 过滤可见 → 取第一个 →
打标 → 判定（禁用词/交互元素/文件框）→ 填 → **回读校验**（`el.value` 或 `innerText` 非空才算成功）。

- 标题/正文：`input/textarea` 用原生 setter + `input`/`change` 事件（React 受控组件也吃得住）；
  `contenteditable` 用"选中内容 → `Input.insertText`"，让富文本编辑器走真实输入路径（实测能正确生成 `<div>` 段落）。
- 话题：有独立输入框就逐个 `#tag` + 回车（如 B 站/YouTube）；没有就按 `tags_mode='inline'` 追加到正文（抖音/小红书/快手/视频号）。
- 封面：只找主文档里的图片 `file input`；找不到就 `skipped` + warning（多数平台封面在弹窗里，见 §5）。
- 视频：`DOM.setFileInputFiles` 后回读 `input.files`，名字对得上才记 `filled: video(fake.mp4)`。

## 4. 复现方式

```bash
cd <项目根目录>

# 1) 起测试用 Chrome（自检用 headless；日常用请去掉 --headless，会弹真窗口）
./.venv/bin/python -m koubo.filler --launch --headless --profile-dir /tmp/koubo-chrome-test

# 2) 端口检查
./.venv/bin/python -m koubo.filler --probe

# 3) 端到端自检（28 项断言，含截图与"发布未被点"计数）
./.venv/bin/python -m koubo.filler --selftest

# 4) 真平台演练（默认 dry-run；真塞文件加 --live）
./.venv/bin/python -m koubo.filler --fill douyin \
  --video projects/_selftest/filler/fake.mp4 --title "标题" --desc "正文" --tags 口播 AI

# 5) 日常用（用户自己的 Chrome，非 headless）
./.venv/bin/python -m koubo.filler --launch --profile-dir "$HOME/.koubo/chrome-profile"
#    → 在弹出来的窗口里登录各平台一次，之后登录态就留在这个独立 profile 里
```

## 5. 各平台选择器可靠度（诚实版）

**重要前提**：本次验证只覆盖"页面可达 + 登录墙判定 + 本地表单页的填表机理"。
**六套平台字段选择器没有在登录态真机上验证过**（本机 Chrome 未登录这些平台，属于本次交付的边界）。
下表 `confidence` 来自"平台通行 DOM 写法 + 选择器泛化程度"的判断，不是实测结论：

| 平台 | 视频 | 标题 | 正文 | 话题 | 封面 | 说明 / 风险 |
|---|---|---|---|---|---|---|
| douyin | high `input[type=file][accept*=video]` | medium `input[placeholder*=标题]` → `.title-input input` → `input[maxlength=30]` | medium contenteditable 优先 | **low / inline** | **low** | 话题在正文里输 `#` 才出下拉；封面是页面下方独立弹窗，基本不会被主文档 file input 命中 |
| shipinhao | high | medium（「短标题」22 字，找不到退化普通标题框） | **high** `div.input-editor` | n/a（inline） | low | 视频号无独立标签框；标题其实只有可选短标题，长标题=正文首行 |
| xiaohongshu | high | medium `input[placeholder*=标题]` | medium（`div.ql-editor` / `#post-textarea` 都列了） | **low / inline** | low | 富文本 Quill 类编辑器，`Input.insertText` 本地已验；真站是否要逐字输入未验 |
| bilibili | high | medium | medium | **medium**（独立标签框 + 回车） | low | 投稿页有「立即投稿」，命中禁用词会跳过；分区/创作声明必须人工选 |
| kuaishou | high | medium | medium | **low / inline** | low | 登出态 URL 不变（营销首页），靠登录墙启发式 |
| youtube | high（Studio 只有一个 file input） | medium `ytcp-social-suggestions-textbox#title-textarea #textbox` | medium（同上 desc 版） | **medium** `#tags-container input` | low | ytcp-* 是 Polymer 自定义元素；Studio 详情对话框有 Publish 按钮，永不点 |

`fill()` 每次返回 `spec_confidence` 字段，前端/用户可以直接看到哪些字段"被模块自己认为不可靠"。

## 6. 风险与后续建议

**已知风险（按严重度）**

1. **选择器可能整体失效**：六个平台都频繁改版。失效表现是 `skipped` 齐全 + `warning="没找到…（尝试 N 个选择器）"`，
   不会误点发布，但会白跑一趟。缓解：先用 `dry_run=True` 演练，看 warnings，再 `--live`。
2. **上传尚未完成就填标题**：视频塞进去后平台要转码/解析，标题区往往延迟出现。当前最多等 8s 等选择器出现，
   **没有等上传完成**。大文件（100MB+）时大概率是"视频在传、标题还没出来"，此时 titles 会 skipped。
   建议后续监听 `Network` 或页面上的进度文案再填。
3. **富文本编辑器不是 100%**：`Input.insertText` 对 ProseMirror/Slate/Quill 通常有效，但个别编辑器要逐字 keydown。
   若正文为空，`_fill_text_field` 会回读校验并判 failed，不会假装成功。
4. **封面入口多在弹窗**：当前只找主文档，多数平台封面会 skipped。这是有意为之（弹窗里往往挨着"发布"按钮）。
5. **登录墙启发式可能误判**：`strict` 只在初次判断时启用，但如果某个平台登录态下页面首屏确实没有 file input
   且正文含"登录"，会被错判成需要登录并停手（warning 里会写明判定依据）。
6. **iframe / 深层 shadow DOM** 未处理（shadow 用 `DOM.performSearch(includeUserAgentShadowDOM=True)` 兜了一层，iframe 没进）。
7. **话题回车**：已加"祖先 form 内有 submit 按钮就不发回车"的保护；若平台改用非 Enter 的提交手势，tag 会 skipped。

**后续建议（给 lead 排期用）**

1. `publish.py` 产出 `publish/publish.json` 后，直接把 `title/desc/tags/cover/video` 喂给 `fill()`；
   在 `server.py` 加 `POST /api/projects/{pid}/publish/fill {platform}`，前端一个「帮我填好」按钮 + 一个 `dry_run` 开关。
2. 每个平台第一次接入时，用 `--live` 在真机上跑一遍，把实际命中的 selector 抄回 `PLATFORM_SPECS` 并把
   `confidence` 提到 high —— 这一步需要有人工登录的 Chrome，agent 侧做不了。
3. 加"上传完成等待"：监听页面上的进度/百分比文案或 `Network.requestWillBeSent` 里 creator 上传接口。
4. 可选：把 spec 做成外部 JSON，平台改版时改 JSON 不用改代码；再加一条"选择器健康巡检"（每周 dry_run 一遍六平台看 warnings）。
5. 安全面：本模块不点发布、不处理登录/验证码；如果之后要加"自动发布"，建议**不要**做在这个模块里，而是保留人工按钮。

## 7. 文件与产物清单

| 文件 | 作用 |
|---|---|
| `koubo/filler.py` | 交付主体：probe / launch_chrome / fill / PLATFORM_SPECS / CDP 客户端 / 自检入口 |
| `docs/reports/filler.md` | 本报告 |
| `projects/_selftest/filler/form.html` | 自检表单 1（原生 input/textarea + 话题框 + 「发布」计数器） |
| `projects/_selftest/filler/form_editable.html` | 自检表单 2（contenteditable 正文 + 「立即发布」计数器） |
| `projects/_selftest/filler/fake.mp4` / `fake_cover.png` | 自检用假媒体（仅测试文件注入链路） |
| `projects/_selftest/filler/*.png` | 每次 fill 的截图（`<platform>-<时间戳>.png`） |

`form*.html` 与假媒体由 `filler.py` 内的模板常量在 `--selftest` 时自动落盘（`projects/` 被 gitignore，
所以模板写在代码里，保证任何时候都能重跑出自检环境）。
