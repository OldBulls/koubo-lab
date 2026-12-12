# 口播工坊 · 模块契约（v1）

> 这是多人并行开发的唯一接口真相。改契约要先改本文件并通知 lead。
> 本仓库 = Python 3 + ffmpeg + headless Chrome 的自媒体口播生产工作台。
> 参考对象：FredTalk（口播 Skill / 动效库 / 审看流程，MIT）、Easel（账号画像+多平台发布工作流，Apache-2.0）、麦田（该填的填好、发布按钮留给用户）。

## 运行环境

| 项 | 值 |
|---|---|
| 仓库根 | `<项目根目录>` |
| Python | `./.venv/bin/python`（已装 edge-tts / fastapi / uvicorn / pillow / websocket-client / requests，**不要 pip install 新东西**，需要就找 lead） |
| ffmpeg | `/opt/homebrew/bin/ffmpeg`（含 libass、xfade、drawtext、sidechaincompress、loudnorm） |
| Chrome | `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`（headless 截图可用，`--default-background-color=00000000` 出透明 PNG） |
| 状态存储 | `koubo/store.py`（项目 meta/事件），业务模块不要自己另造状态文件 |
| 数据模型 | `koubo/models.py`（Word/Line/Shot/Overlay/Cue/Plan），不要改字段语义 |
| 视觉配置 | `koubo/config.py`（STYLES / PLATFORMS / 路径 / CHROME），颜色字号一律从这里取 |

## 目录与归属（**只写自己的文件**）

```
koubo/
  config.py models.py store.py        # lead
  script.py tts.py visuals.py audio.py render.py pipeline.py cli.py   # lead
  subtitles.py                        # agent: subs
  cards.py                            # agent: cards
  server.py                           # agent: webui
  cover.py publish.py                 # agent: publish
  filler.py                           # agent: filler (Chrome CDP 填表)
assets/
  cards/*.html                        # agent: cards
  bgm/ sfx/ fonts/                    # lead
web/index.html app.js style.css       # agent: webui
projects/<id>/                        # 运行时产物
docs/                                 # lead（agent 可写自己的 report 到 docs/reports/<name>.md）
```

## 各模块函数签名

### `koubo/cards.py`（agent: cards）
把一张卡片渲染成透明 PNG，供叠加层使用。

```python
def render_card(template: str, data: dict, *, width: int, style_key: str,
                out_path: str) -> str: ...     # 返回 PNG 路径；高度由内容决定
def list_templates() -> list[str]: ...
def template_schema(template: str) -> dict: ...   # data 需要哪些 key，给前端/校验用
```

- 模板至少 12 个：`title`(开篇大字) `keypoint`(要点卡) `stat`(数字) `quote`(引用) `steps`(步骤) `compare`(左右对比) `terminal`(终端命令) `chapter`(章节号) `bullets`(清单) `lower-third`(下三分之一人名条) `cta`(引导关注) `warning`(警告/避坑)。
- 样式必须跟随 `config.STYLES[style_key].card_theme`（glass/paper/neon/bold）与 `accent/text` 色；中文用 `PingFang SC`，回退 `Hiragino Sans GB`。
- 出图宽度由 `width` 控制，内部用 `--force-device-scale-factor` 或 CSS 缩放保证清晰；输出 PNG 带 alpha（背景透明，不要整块底色），卡片自身可以有半透明底板+模糊+描边。
- 文本溢出必须自己处理（字号自适应/截断），不能出画。
- 验证：`./.venv/bin/python -m koubo.cards --selftest` 把每个模板渲染到 `projects/_selftest/cards/<tpl>.png`，自检非透明像素占比、尺寸，并打印路径。

### `koubo/subtitles.py`（agent: subs）
把 `Plan.lines`（含词级时间）导出成 ASS，并在整片上烧字幕。

```python
def build_ass(plan, *, out_path: str, platform_key: str | None = None) -> str
def burn(video_in: str, ass_path: str, video_out: str, *, crf: int = 20) -> str
```

- PlayRes 必须等于画幅（`plan.width` x `plan.height`）。字幕位置要用 `platform.safe_bottom` 换算 MarginV，竖屏字幕底边约画幅 68%~74%，绝不被抖音/小红书 UI 遮挡。
- 逐词高亮（卡拉OK）：一行字幕整体常显，读到哪个词哪个词变色+轻微放大；换行不许把词组切碎（标点断句、行宽 `style.sub_max_chars`）。
- 关键词 `line.emph` 里的词要高亮（主色/下划线/放大），样式跟随 `config.STYLES[plan.style]`（pop/karaoke/plain/box 四种）。
- 中文断行按"标点优先、词组其次"；单行不超过 `sub_max_chars` 字；一次最多同时显示 2 行。
- 输出必须能被 `ffmpeg -vf ass=...` 正确渲染（PAR 正确、无重影、无字体缺失）。
- 验证：`./.venv/bin/python -m koubo.subtitles --selftest`：造 6 句假 lines → 生成 ASS → 渲染一张 1080x1920 测试底片 → 抽 3 帧 PNG 到 `projects/_selftest/subs/`，并打印每帧的字幕框位置（用 ffmpeg 输出或 pixel 检查均可）。

### `koubo/cover.py` + `koubo/publish.py`（agent: publish）
```python
# cover.py
def make_covers(*, title: str, subtitle: str, style_key: str, out_dir: str,
                image: str | None = None, brand: str = "") -> list[str]
# 返回 ['.../cover_3x4.png', '.../cover_9x16.png', '.../cover_16x9.png']

# publish.py
def build_pack(*, pid: str, plan, style_key: str, video_paths: dict[str, str],
               out_dir: str) -> dict
# video_paths: {'douyin': path, 'xiaohongshu': path, ...}
# 产出:
#   publish/publish.json   每平台 {title, desc, tags[], cover, video, upload_url, checklist[], notes}
#   publish/发布清单.md    人看的：每个平台点哪个链接、贴什么文案、封面用哪张
#   publish/<platform>.txt 标题/正文/标签分块，方便一键复制
def title_variants(title: str, script: str, n: int = 5) -> list[str]
def tags_for(script: str, platform_key: str, n: int) -> list[str]
def desc_for(platform_key: str, plan, title: str) -> str
```
- 全部离线、规则化生成（不用外部模型）；中文标题要有钩子感（数字/疑问/对比/利益点），不许超过 `platform.title_limit`。
- 封面：1080x1440 / 1080x1920 / 1920x1080 三版，主标题 8 字内自动断行，带风格配色、可选人物图 `image`、品牌角标。用 headless Chrome 出图（写 HTML 再截图，字体质量优先）。
- 验证：`./.venv/bin/python -m koubo.publish --selftest` 用假 plan 生成三张封面 + 一份 publish.json，打印并自检尺寸。

### `koubo/filler.py`（agent: filler）
"填好不发布"：用用户自己已登录的 Chrome（CDP）打开平台上传页、塞视频/封面/标题/正文/标签，**绝不点发布**。

```python
def probe(port: int = 9222) -> dict            # 检查调试端口可用、返回版本信息
def fill(platform_key: str, *, video: str, cover: str | None, title: str,
         desc: str, tags: list[str], port: int = 9222, dry_run: bool = True) -> dict
# 返回 {'ok': bool, 'filled': [...], 'skipped': [...], 'warnings': [...], 'screenshot': path|None}
def launch_chrome(port: int = 9222, profile_dir: str | None = None) -> dict
```
- 只依赖标准库 + `websocket-client`；通过 `http://127.0.0.1:<port>/json` 拿 target，用 `Page.navigate`/`Runtime.evaluate`/`DOM.setFileInputFiles` 操作。
- 每个平台一套 selector 表（`PLATFORM_SPECS`），失败就降级：返回 warnings + 截图，不抛异常。
- **安全红线**：不点"发布/立即发布/投稿"按钮；不处理验证码；不上传用户没指定的文件；dry_run=True 时只做页面探测和填写字段检查。
- 验证：起一个本地 `file://` 测试表单页（自己写），用 CDP 填一遍并截图，证明 selector 逻辑跑通（不需要真平台）。

### `koubo/server.py` + `web/`（agent: webui）
本地工作台。FastAPI + 无构建的单页前端（vanilla JS），`uvicorn koubo.server:app --port 7788`。

接口（**前端只依赖这些**）：
```
GET  /                          SPA
GET  /api/health                {ok, ffmpeg, chrome, python, version}
GET  /api/styles                风格预设列表（config.STYLES，去掉内部字段）
GET  /api/platforms             平台列表（含 upload_url / 限制）
GET  /api/voices                edge-tts 中文音色列表（带性别/风格标签，失败时给内置兜底）
GET  /api/projects              项目列表（store.list_projects）
POST /api/projects              {title, script, voice, style, platform, rate} → meta
GET  /api/projects/{pid}        meta + plan(若有) + 产物 URL
POST /api/projects/{pid}/run    {from?: 'all'|stage} → 起后台任务，立即返回
POST /api/projects/{pid}/stop   取消当前任务（尽力而为）
GET  /api/projects/{pid}/events SSE：{stage,pct,msg,level} 流（读 store.read_events 增量）
POST /api/projects/{pid}/preview-voice  {text, voice, rate} → {url}（临时 mp3，走静态目录）
GET  /files/{pid}/{path}        产物静态文件（防目录穿越）
POST /api/projects/{pid}/publish/rebuild  → 重建发布包
POST /api/projects/{pid}/publish/open     {platform} → 打开浏览器上传页，返回 url
GET  /api/projects/{pid}/publish          → publish.json
```
- 服务层不直接调 ffmpeg：调 `koubo.pipeline.run_project(pid, from_stage=..., on_event=cb)`（lead 提供），用线程池跑，状态写 `store`。
- 前端要求：中文、深色工作台质感、一屏内完成"写稿 → 选音色试听 → 一键出片 → 看进度 → 预览 → 发布"；有进度条/日志流/产物卡片（视频播放器、封面图、发布清单）。
- 前端必须处理：空状态、渲染失败（显示 error）、SSE 断线重连、按钮 loading/禁用。
- 验证：起服务，用 `curl` 打一遍每个接口 + 用 headless Chrome 截一张首页图到 `docs/reports/webui-home.png`。

## 事件协议（pipeline → server → SSE）

```python
on_event({"stage": "tts", "pct": 35.0, "msg": "合成第 3/9 句", "level": "info"})
```
stage ∈ `script tts subtitles visuals audio render cover publish`；level ∈ `info warn error`。

## 铁律

1. 只动自己名下的文件；需要 lead 的模块改动就发消息说明，不要直接改。
2. 不自造依赖、不改 `models.py`/`config.py` 字段语义、不联网下素材（需要 BGM/字体找 lead）。
3. 交付 = 代码 + 自检脚本 + 真实跑过的证据（命令输出/截图路径）。没跑过别说完成。
4. 产出物写到 `projects/_selftest/...`，不要污染 `projects/<真实项目 id>`。
5. 性能：单片渲染目标 ≤ 3 分钟视频在 12 核 M 系机器上 3 分钟内完成（1080x1920, 30fps）。
