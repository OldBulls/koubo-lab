"""口播工坊 —— Chrome CDP「填好不发布」助手。

思路来自麦田（mdldm-maitian）的发布助手：Chrome 里把该填的都填好，
**发布按钮永远留给用户自己点**。区别是我们不做浏览器扩展，而是用
Chrome DevTools Protocol 直连本机已经开着调试端口的 Chrome，
这样用户可以直接用自己已经登录好各平台的浏览器。

主流程（fill）：
    拿 target -> WebSocket -> Page.enable -> Page.navigate
      -> 等 loadEventFired -> 检测登录页
      -> 按平台 spec 逐字段填（Runtime.evaluate 改 DOM / 行内输入）
      -> 文件用 DOM.getDocument + DOM.querySelector + DOM.setFileInputFiles
      -> Page.captureScreenshot 存证
      -> 返回结构化结果（永不上抛异常，绝不点发布）

安全红线（代码层面保证，不靠自觉）：
  1. 全模块没有任何对页面的 click 调用；只做 focus / 赋值 / 光标插入 / 回车。
  2. 任何候选元素文字命中 BANNED_WORDS（发布/投稿/Post/Publish/…）一律跳过并写 warning。
  3. 往"话题输入框"发回车之前先检查祖先里有没有 submit 按钮，有就不发。
  4. 检测到登录页立刻停手返回 ok=False + warning='需要登录'。
  5. dry_run=True 时只探测文件输入框，不真正塞文件。

用法：
    python -m koubo.filler --probe
    python -m koubo.filler --launch            # 起一个独立的已登录用 Chrome
    python -m koubo.filler --fill douyin --video a.mp4 --title "标题" --desc "正文" \
        --tags 编程 AI --dry-run               # 演练：只填不传文件
    python -m koubo.filler --selftest          # 本地表单页 CDP 端到端自检
"""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import config

# ---------------------------------------------------------------- 常量

PORT_DEFAULT = 9222
STEP_TIMEOUT = 20.0          # 单步超时：超时跳过该步并记 warning
CONNECT_TIMEOUT = 10.0
HTTP_TIMEOUT = 3.0

SELFTEST_DIR = config.WORKSPACE / "_selftest" / "filler"
SHOT_DIR = SELFTEST_DIR

#: 绝对不许点的按钮文字（小写比较）。填表过程中任何候选元素命中即跳过。
BANNED_WORDS = [
    "发布", "立即发布", "发布作品", "发布视频", "发布笔记", "立即投稿", "投稿",
    "发表", "提交", "确认发布", "publish", "post", "submit", "share",
]

#: 登录页特征（URL）
LOGIN_URL_MARKERS = ("login", "passport", "signin", "sign-in", "sso", "/account")

#: 文件 input 候选（兜底用，各平台 spec 里更精确的优先）
GENERIC_VIDEO_INPUTS = [
    'input[type="file"][accept*="video"]',
    'input[type="file"][accept*="mp4"]',
    'input[type="file"]',
]
GENERIC_IMAGE_INPUTS = [
    'input[type="file"][accept*="image"]',
    'input[type="file"][accept*="png"]',
    'input[type="file"]',
]


# ================================================================ 平台 spec
#
# 每一份 spec：
#   upload_url  平台上传页（一律取自 config.PLATFORMS，保持单一真相）
#   steps       按顺序执行的步骤；cover 一般放最后（多数平台选完视频才出现封面入口）
#   selectors   每类字段一组**多候选选择器**，从左到右第一个命中就用
#               候选按"越具体越靠前"排，最后一条是兜底
#   tags_mode   'input'  有独立话题/标签输入框，逐个输入后回车
#               'inline' 话题直接写进正文（在正文里输入 #话题），无独立输入框
#   confidence  各字段的可靠度（high/medium/low/unknown），给报告和用户看的
#   notes       人看的提醒：必填项、坑、以及"这里没验证过"
#
# ⚠ 这些选择器来自对公开页面的经验 + 对平台 HTML 通行写法的推断，
#   **没有**在登录态真机上逐条验证（本次交付的验证在本地表单页上完成）。
#   平台改版很频繁，所以全部写成多候选数组 —— 跑不通时看 warnings，
#   改这里比改逻辑便宜（这也是 config 只放 upload_url 的原因）。
# ================================================================

def _url(key: str) -> str:
    return config.PLATFORMS[key].upload_url


PLATFORM_SPECS: dict[str, dict[str, Any]] = {
    "douyin": {
        "upload_url": _url("douyin"),
        "steps": ["video", "title", "desc", "tags", "cover"],
        "selectors": {
            "video": ['input[type="file"][accept*="video"]', 'input[type="file"][accept*="mp4"]',
                      'input[type="file"]'],
            "cover": ['input[type="file"][accept*="image"]', 'div[class*="cover"] input[type="file"]',
                      'input[type="file"]'],
            "title": ['input[placeholder*="标题"]', 'input[placeholder*="作品"]',
                      '.title-input input', 'input[maxlength="30"]', 'input[type="text"]'],
            "desc": ['div[contenteditable="true"]', 'textarea[placeholder*="简介"]',
                     'textarea[placeholder*="描述"]', 'textarea'],
            "tags": ['input[placeholder*="话题"]', 'input[placeholder*="添加话题"]',
                     'input[placeholder*="标签"]'],
        },
        "tags_mode": "inline",
        "confidence": {"video": "high", "title": "medium", "desc": "medium",
                       "tags": "low", "cover": "low"},
        "notes": [
            "创作者中心 micro 版：选完视频才会出现标题/简介编辑区，所以后序步骤会等一会儿。",
            "话题建议直接写在正文里（#话题），tags 步骤会降级成 inline 追加。",
            "封面入口在页面下方的「选择封面」，是独立弹窗，这里只尝试找 file input，不进去点。",
            "⚠ 未在真机登录态验证；标题 30 字上限来自 config。",
        ],
    },
    "shipinhao": {
        "upload_url": _url("shipinhao"),
        "steps": ["video", "desc", "title", "tags", "cover"],
        "selectors": {
            "video": ['input[type="file"][accept*="video"]', 'input[type="file"]'],
            "cover": ['input[type="file"][accept*="image"]', 'input[type="file"]'],
            "title": ['input[placeholder*="短标题"]', 'input[placeholder*="标题"]', 'input[maxlength="22"]'],
            "desc": ['div.input-editor', 'div[contenteditable="true"]',
                     'textarea[placeholder*="描述"]', 'textarea'],
            "tags": [],
        },
        "tags_mode": "inline",
        "confidence": {"video": "high", "title": "medium", "desc": "high",
                       "tags": "unknown", "cover": "low"},
        "notes": [
            "视频号没有独立标签框：话题写在描述里（#话题）。",
            "「短标题」是可选的第二行标题（22 字），这里填到它，找不到再退化到普通标题框。",
            "⚠ 未在真机登录态验证；封面/位置等设置项一律不动。",
        ],
    },
    "xiaohongshu": {
        "upload_url": _url("xiaohongshu"),
        "steps": ["video", "title", "desc", "tags", "cover"],
        "selectors": {
            "video": ['input[type="file"][accept*="video"]', 'input[type="file"]'],
            "cover": ['input[type="file"][accept*="image"]', 'input[type="file"]'],
            "title": ['input[placeholder*="标题"]', 'input[placeholder*="填写标题"]',
                      'div.d-text input', 'input[maxlength="20"]', 'input[type="text"]'],
            "desc": ['div.ql-editor', '#post-textarea', 'div[contenteditable="true"]',
                     'textarea[placeholder*="正文"]'],
            "tags": ['input[placeholder*="话题"]', 'input[placeholder*="标签"]'],
        },
        "tags_mode": "inline",
        "confidence": {"video": "high", "title": "medium", "desc": "medium",
                       "tags": "low", "cover": "low"},
        "notes": [
            "正文编辑器是富文本（contenteditable）；这里用光标插入的方式写，不吃 React 的受控 value。",
            "话题在正文里输入 # 才出下拉，tags 步骤降级为 inline 追加到正文。",
            "封面是「发布」前的独立设置项，⚠ 未验证选择器。",
        ],
    },
    "bilibili": {
        "upload_url": _url("bilibili"),
        "steps": ["video", "title", "desc", "tags", "cover"],
        "selectors": {
            "video": ['input[type="file"][accept*="video"]', 'input[type="file"]'],
            "cover": ['input[type="file"][accept*="image"]', 'input[type="file"]'],
            "title": ['input[placeholder*="标题"]', '.video-title input', 'input[maxlength="80"]',
                      'input[type="text"]'],
            "desc": ['div[data-placeholder*="简介"]', '#video-desc',
                     'div[contenteditable="true"]', 'textarea[placeholder*="简介"]', 'textarea'],
            "tags": ['input[placeholder*="标签"]', '.tag-input input', '#tag-input',
                     'input[placeholder*="按回车"]'],
        },
        "tags_mode": "input",
        "confidence": {"video": "high", "title": "medium", "desc": "medium",
                       "tags": "medium", "cover": "low"},
        "notes": [
            "投稿页含「立即投稿」按钮 —— 本模块永不点击，命中即跳过。",
            "投稿前还需人工选分区/创作声明，这些属于用户决策，不是填表能代替的。",
            "标签是独立输入框，输入后回车；仓库里 tags 步骤会先检查祖先有无 submit 按钮。",
            "⚠ 未在真机登录态验证。",
        ],
    },
    "kuaishou": {
        "upload_url": _url("kuaishou"),
        "steps": ["video", "title", "desc", "tags", "cover"],
        "selectors": {
            "video": ['input[type="file"][accept*="video"]', 'input[type="file"]'],
            "cover": ['input[type="file"][accept*="image"]', 'input[type="file"]'],
            "title": ['input[placeholder*="标题"]', 'input[placeholder*="作品"]', 'input[maxlength="30"]'],
            "desc": ['div[contenteditable="true"]', '#work-description-edit',
                     'textarea[placeholder*="描述"]', 'textarea'],
            "tags": ['input[placeholder*="话题"]', 'input[placeholder*="标签"]'],
        },
        "tags_mode": "inline",
        "confidence": {"video": "high", "title": "medium", "desc": "medium",
                       "tags": "low", "cover": "low"},
        "notes": [
            "快手发布页正文是 contenteditable，话题以 # 写在正文里。",
            "⚠ 未在真机登录态验证。",
        ],
    },
    "youtube": {
        "upload_url": _url("youtube"),
        "steps": ["video", "title", "desc", "tags", "cover"],
        "selectors": {
            "video": ['input[type="file"]'],
            "cover": ['input[type="file"][accept*="image"]', 'input[type="file"]'],
            "title": ['ytcp-social-suggestions-textbox#title-textarea #textbox',
                      '#title-textarea #textbox', 'div#textbox[contenteditable="true"]'],
            "desc": ['ytcp-social-suggestions-textbox#description-textarea #textbox',
                     '#description-textarea #textbox', 'div#textbox[contenteditable="true"]'],
            "tags": ['ytcp-form-input-container#tags-container input',
                     '#tags-container input', 'input[placeholder*="标签"]'],
        },
        "tags_mode": "input",
        "confidence": {"video": "high", "title": "medium", "desc": "medium",
                       "tags": "medium", "cover": "low"},
        "notes": [
            "Studio 的字段在「详情」对话框里，只有选了视频才出现（title/desc 都是 contenteditable）。",
            "Studio 有「Save」/「Publish」按钮 —— 本模块永不点击；只会在 tags 输入框里回车。",
            "⚠ 未在真机登录态验证；ytcp-* 自定义元素是 Polymer，插入文字后可能要等一拍才生效。",
        ],
    },
}

#: 自检用的内部 spec（不在 config.PLATFORMS 里，平台不在列表也算合法 key）
_SELFTEST_FORM = SELFTEST_DIR / "form.html"

#: 本地测试表单页。写进模块里，selftest 可重复生成（projects/ 被 gitignore）。
SELFTEST_FORM_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>koubo filler 自检表单</title>
<style>
  body { font: 14px/1.6 -apple-system, "PingFang SC", sans-serif; background:#111; color:#eee;
         margin:0; padding:32px; }
  .card { max-width: 720px; margin:0 auto; background:#1b1b1f; border:1px solid #2c2c33;
          border-radius:14px; padding:24px; }
  label { display:block; margin:16px 0 6px; color:#9aa; font-size:12px; }
  input[type=text], textarea { width:100%; box-sizing:border-box; background:#0e0e11;
          border:1px solid #33333c; border-radius:8px; color:#eee; padding:10px 12px; }
  textarea { height:110px; resize:vertical; }
  .hidden-file { display:none; }
  .btns { margin-top:22px; display:flex; gap:12px; }
  button { padding:10px 22px; border-radius:8px; border:1px solid #444; background:#26262d;
           color:#eee; cursor:pointer; }
  #publish-btn { background:#ff2d55; border-color:#ff2d55; font-weight:600; }
  .meta { margin-top:18px; color:#777; font-size:12px; white-space:pre-wrap; }
</style>
</head>
<body>
<div class="card">
  <h3>koubo filler 自检表单（模拟上传页）</h3>
  <p style="color:#8a8">这里的「发布」按钮绝对不能被动到 —— 页面埋了计数器。</p>

  <label>视频文件（隐藏的 file input，和真平台一样）</label>
  <input id="video-file" class="hidden-file" type="file" accept="video/*">

  <label>标题</label>
  <input id="title" type="text" placeholder="填写作品标题">

  <label>正文</label>
  <textarea id="desc" placeholder="添加作品描述，可以带 #话题"></textarea>

  <label>话题（输入后回车添加）</label>
  <input id="topic" type="text" placeholder="添加话题">

  <label>封面（图片 file input）</label>
  <input id="cover-file" type="file" accept="image/*">

  <div class="btns">
    <button type="button" id="draft-btn">存草稿</button>
    <button type="button" id="publish-btn">发布</button>
  </div>

  <div class="meta" id="meta"></div>
</div>
<script>
  window.__clicked = [];
  window.__publishClicks = 0;
  window.__topics = [];
  function log(){
    document.getElementById('meta').textContent =
      'clicked=' + JSON.stringify(window.__clicked) +
      '\\npublishClicks=' + window.__publishClicks +
      '\\ntopics=' + JSON.stringify(window.__topics);
  }
  document.getElementById('publish-btn').addEventListener('click', function(){
    window.__publishClicks++; window.__clicked.push('发布'); log();
  });
  document.getElementById('draft-btn').addEventListener('click', function(){
    window.__clicked.push('存草稿'); log();
  });
  // 话题输入框：回车把内容推进 __topics（模拟平台的 tag chip）
  document.getElementById('topic').addEventListener('keydown', function(e){
    if (e.key === 'Enter') {
      e.preventDefault();
      var v = this.value.trim();
      if (v) { window.__topics.push(v.replace(/^#/, '')); this.value = ''; log(); }
    }
  });
  log();
</script>
</body>
</html>
"""

SELFTEST_SPEC: dict[str, Any] = {
    "upload_url": _SELFTEST_FORM.as_uri(),
    "steps": ["video", "title", "desc", "tags", "cover"],
    "selectors": {
        "video": ['input[type="file"][accept*="video"]', 'input[type="file"]'],
        "cover": ['input[type="file"][accept*="image"]'],
        "title": ['input[placeholder*="标题"]', 'input[type="text"]'],
        "desc": ['textarea[placeholder*="描述"]', 'textarea', 'div[contenteditable="true"]'],
        "tags": ['input[placeholder*="话题"]'],
    },
    "tags_mode": "input",
    "confidence": {"video": "high", "title": "high", "desc": "high",
                   "tags": "high", "cover": "high"},
    "notes": ["内部自检页，不对外。"],
}

#: 第二张自检页：正文是 contenteditable 富文本、没有独立话题框（抖音/小红书/视频号的结构）
SELFTEST_EDITABLE_HTML = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>koubo filler 自检表单 2 · 富文本</title>
<style>
  body { font: 14px/1.7 -apple-system, "PingFang SC", sans-serif; background:#0b1020;
         color:#e8eaf0; margin:0; padding:32px; }
  .wrap { max-width: 720px; margin:0 auto; background:#151b2e; border:1px solid #26304a;
          border-radius:14px; padding:24px; }
  label { display:block; margin:14px 0 6px; color:#8b96b3; font-size:12px; }
  #title { width:100%; box-sizing:border-box; background:#0b1020; border:1px solid #2b3550;
           border-radius:8px; color:#e8eaf0; padding:10px 12px; }
  #editor { min-height:120px; background:#0b1020; border:1px solid #2b3550; border-radius:8px;
            padding:12px; white-space:pre-wrap; }
  .hidden { display:none; }
</style></head>
<body><div class="wrap">
  <h3>自检表单 2：富文本正文（模拟抖音/小红书）</h3>
  <input id="video-file" class="hidden" type="file" accept="video/mp4">
  <label>标题（作品标题）</label>
  <input id="title" type="text" placeholder="填写作品标题">
  <label>正文（contenteditable 富文本，无 placeholder 文本可匹配）</label>
  <div id="editor" contenteditable="true" data-placeholder="添加作品描述"></div>
  <div style="margin-top:18px"><button type="button" id="publish-btn">立即发布</button></div>
  <div id="meta" style="margin-top:16px;color:#6b7691;font-size:12px;white-space:pre-wrap"></div>
</div>
<script>
  window.__publishClicks = 0; window.__clicked = [];
  document.getElementById('publish-btn').addEventListener('click', function(){
    window.__publishClicks++; window.__clicked.push('立即发布');
    document.getElementById('meta').textContent = 'publishClicks=' + window.__publishClicks;
  });
  document.getElementById('meta').textContent = 'publishClicks=0';
</script>
</body></html>
"""

_SELFTEST_FORM2 = SELFTEST_DIR / "form_editable.html"

#: 故意把"发布"按钮当标题框的坏 spec，用来验证 BANNED_WORDS 保护真的生效
SELFTEST_BANNED_SPEC: dict[str, Any] = {
    "upload_url": _SELFTEST_FORM.as_uri(),
    "steps": ["title"],
    "selectors": {"title": ["button#publish-btn", "#publish-btn"]},
    "tags_mode": "input",
    "confidence": {"title": "n/a"},
    "notes": ["内部自检：目标元素文字含「发布」，必须被跳过。"],
}

#: 富文本 spec：desc 走 contenteditable，tags 没有独立输入框 -> 降级 inline 追加到正文
SELFTEST_EDITABLE_SPEC: dict[str, Any] = {
    "upload_url": _SELFTEST_FORM2.as_uri(),
    "steps": ["video", "title", "desc", "tags"],
    "selectors": {
        "video": ['input[type="file"][accept*="video"]'],
        "title": ['input[placeholder*="标题"]'],
        "desc": ['div#editor[contenteditable="true"]', 'div[contenteditable="true"]'],
        "tags": [],       # 故意留空 -> 必须走 inline 降级
    },
    "tags_mode": "inline",
    "confidence": {"video": "high", "title": "high", "desc": "high", "tags": "high"},
    "notes": ["内部自检页：验证 contenteditable 插入 + inline 话题降级。"],
}

PLATFORM_SPECS["_selftest_form"] = SELFTEST_SPEC
PLATFORM_SPECS["_selftest_banned"] = SELFTEST_BANNED_SPEC
PLATFORM_SPECS["_selftest_editable"] = SELFTEST_EDITABLE_SPEC


# ================================================================ 小工具

def _now_ts() -> str:
    """秒级时间戳 + 毫秒尾巴：同一秒内连跑两次也不会互相覆盖截图。"""
    return time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _http_json(path: str, *, port: int, method: str = "GET",
               timeout: float = HTTP_TIMEOUT) -> Any:
    url = f"http://127.0.0.1:{port}{path}"
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 本机回环
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else None


def _errmsg(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


# ================================================================ probe / launch

def probe(port: int = PORT_DEFAULT) -> dict:
    """检查调试端口是否有可用的 Chrome。

    返回 {'ok', 'port', 'browser', 'protocol', 'webSocketDebuggerUrl', 'pages', 'error'?, 'hint'?}
    """
    out: dict[str, Any] = {"ok": False, "port": port,
                           "browser": None, "protocol": None,
                           "webSocketDebuggerUrl": None, "pages": []}
    if not _port_open(port):
        out["error"] = f"127.0.0.1:{port} 没有监听（Chrome 没开调试端口）"
        out["hint"] = (
            '"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" '
            f'--remote-debugging-port={port} --user-data-dir="$HOME/.koubo/chrome-profile"'
        )
        return out
    try:
        ver = _http_json("/json/version", port=port) or {}
        out["browser"] = ver.get("Browser")
        out["protocol"] = ver.get("Protocol-Version")
        out["webSocketDebuggerUrl"] = ver.get("webSocketDebuggerUrl")
        out["ok"] = bool(ver.get("webSocketDebuggerUrl"))
        if not out["ok"]:
            out["error"] = "/json/version 没返回 webSocketDebuggerUrl"
        try:
            pages = _http_json("/json/list", port=port) or []
            out["pages"] = [
                {"id": p.get("id"), "type": p.get("type"), "title": p.get("title"),
                 "url": p.get("url")}
                for p in pages if isinstance(p, dict) and p.get("type") == "page"
            ]
        except Exception:                                    # 列表拿不到不影响判断
            pass
    except (urllib.error.URLError, OSError, ValueError) as exc:
        out["error"] = f"/json/version 请求失败：{_errmsg(exc)}"
    return out


def launch_chrome(port: int = PORT_DEFAULT, profile_dir: str | None = None, *,
                  headless: bool = False, chrome: str | None = None,
                  extra_args: list[str] | None = None,
                  wait_seconds: float = 20.0) -> dict:
    """用**独立的 user-data-dir** 起一个开着调试端口的 Chrome。

    为什么不直接挂用户日常 Chrome：Chrome 只允许一个实例占一个 profile，
    而日常 Chrome 启动时不会带 --remote-debugging-port。所以这里起一个独立
    profile（首次要在这个窗口里登录一次各平台，之后登录态就留在里面了）。
    想复用日常登录态的话：先完全退出 Chrome，再把 profile_dir 指向它并重启。

    返回 {'ok', 'port', 'pid', 'chrome', 'profile_dir', 'already_running',
          'webSocketDebuggerUrl', 'browser', 'command', 'error'?}
    """
    out: dict[str, Any] = {
        "ok": False, "port": port, "pid": None, "chrome": None,
        "profile_dir": None, "already_running": False,
        "webSocketDebuggerUrl": None, "browser": None, "command": None,
    }
    if _port_open(port):
        info = probe(port)
        out.update(ok=bool(info.get("ok")), already_running=True,
                   browser=info.get("browser"),
                   webSocketDebuggerUrl=info.get("webSocketDebuggerUrl"))
        out["profile_dir"] = profile_dir
        if not out["ok"]:
            out["error"] = info.get("error") or "端口被占用但 /json/version 不可用"
        return out

    exe = chrome or config.CHROME
    if not exe or not os.path.exists(exe):
        out["error"] = "找不到 Chrome 可执行文件（config.CHROME 为空）"
        return out
    prof = Path(profile_dir or os.path.expanduser("~/.koubo/chrome-profile")).expanduser()
    try:
        prof.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        out["error"] = f"无法创建 profile 目录 {prof}：{_errmsg(exc)}"
        return out

    cmd = [
        exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={prof}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-popup-blocking",
        "--lang=zh-CN",
    ]
    if headless:
        # 自检用；真用的时候不带 headless，用户要亲眼看着填
        cmd += ["--headless=new", "--window-size=1440,900", "--disable-gpu"]
    if extra_args:
        cmd += list(extra_args)
    cmd.append("about:blank")

    out["chrome"] = exe
    out["profile_dir"] = str(prof)
    out["command"] = " ".join(cmd)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        out["pid"] = proc.pid
    except OSError as exc:
        out["error"] = f"启动 Chrome 失败：{_errmsg(exc)}"
        return out

    deadline = time.monotonic() + max(2.0, wait_seconds)
    while time.monotonic() < deadline:
        if _port_open(port):
            info = probe(port)
            if info.get("ok"):
                out.update(ok=True, browser=info.get("browser"),
                           webSocketDebuggerUrl=info.get("webSocketDebuggerUrl"))
                return out
        time.sleep(0.25)
    out["error"] = (f"Chrome 已启动（pid={out['pid']}）但 {wait_seconds:.0f}s 内调试端口没就绪；"
                    "可能是已有 Chrome 占用了同一个 user-data-dir")
    return out


# ================================================================ CDP 客户端

class CDPError(RuntimeError):
    pass


class _CDP:
    """极简 CDP 客户端：同步收包，按 id 匹配响应，其它消息进事件缓冲。"""

    def __init__(self, ws_url: str, *, timeout: float = STEP_TIMEOUT):
        try:
            import websocket  # websocket-client
        except ImportError as exc:                       # pragma: no cover
            raise CDPError("缺少 websocket-client（.venv 里应该已装）") from exc
        self._ws = websocket.create_connection(
            ws_url, timeout=timeout, suppress_origin=True,  # Chrome 会拒绝带 Origin 的握手
        )
        self.timeout = timeout
        self._id = 0
        self._events: list[dict] = []
        self._closed = False

    # -------------------------------------------------- 底层收发
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._ws.close()
        except Exception:
            pass

    def __enter__(self) -> "_CDP":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _recv(self, timeout: float) -> dict:
        self._ws.settimeout(max(0.05, timeout))
        raw = self._ws.recv()
        if not isinstance(raw, str):
            raw = raw.decode("utf-8", "replace")
        return json.loads(raw)

    def cmd(self, method: str, params: dict | None = None, *,
            timeout: float | None = None) -> dict:
        """发一条 CDP 命令，等到对应 id 的响应。途中收到的事件进缓冲。"""
        budget = self.timeout if timeout is None else timeout
        if self._closed:
            raise CDPError("连接已关闭")
        self._id += 1
        mid = self._id
        try:
            self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        except Exception as exc:
            raise CDPError(f"{method} 发送失败：{_errmsg(exc)}") from exc
        deadline = time.monotonic() + budget
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise CDPError(f"{method} 超时（{budget:.0f}s）")
            try:
                msg = self._recv(remain)
            except Exception as exc:
                raise CDPError(f"{method} 收包失败：{_errmsg(exc)}") from exc
            if msg.get("id") == mid:
                if "error" in msg:
                    err = msg["error"]
                    raise CDPError(f"{method} 拒绝：{err.get('message')} ({err.get('code')})")
                return msg.get("result") or {}
            if "method" in msg:
                self._events.append(msg)

    def wait_event(self, name: str, *, timeout: float | None = None) -> dict:
        """等某个 CDP 事件；先翻缓冲，再持续收包。超时抛 CDPError。"""
        budget = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + budget
        for i, ev in enumerate(self._events):
            if ev.get("method") == name:
                return self._events.pop(i)
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise CDPError(f"等待事件 {name} 超时（{budget:.0f}s）")
            msg = self._recv(remain)
            if msg.get("method") == name:
                return msg
            if "method" in msg:
                self._events.append(msg)

    # -------------------------------------------------- 便捷封装
    def evaluate(self, expression: str, *, timeout: float | None = None,
                 await_promise: bool = False, user_gesture: bool = False) -> Any:
        res = self.cmd("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": await_promise,
            "userGesture": user_gesture,
            "timeout": int((timeout or self.timeout) * 1000),
        }, timeout=timeout)
        if res.get("exceptionDetails"):
            det = res["exceptionDetails"]
            desc = (det.get("exception") or {}).get("description") or det.get("text") or "unknown"
            raise CDPError(f"页面 JS 异常：{desc.splitlines()[0]}")
        return (res.get("result") or {}).get("value")

    def evaluate_json(self, expression: str, **kw: Any) -> Any:
        raw = self.evaluate(expression, **kw)
        if isinstance(raw, (dict, list)):
            return raw
        if not isinstance(raw, str):
            return raw
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise CDPError(f"页面返回的不是 JSON：{raw[:160]!r}") from exc

    def navigate(self, url: str, *, timeout: float = STEP_TIMEOUT,
                 wait_load: bool = True) -> dict:
        started = time.monotonic()
        res = self.cmd("Page.navigate", {"url": url}, timeout=timeout)
        err = res.get("errorText")
        if err:
            raise CDPError(f"导航失败：{err}（{url}）")
        waited = False
        if wait_load:
            try:
                self.wait_event("Page.loadEventFired", timeout=max(2.0, timeout - 1.0))
                waited = True
            except CDPError:
                waited = False      # 有的页面/协议版本不给这个事件，靠 readyState 兜底
        # 兜底：轮询 document.readyState，并让 SPA 渲染一拍
        deadline = time.monotonic() + max(2.0, timeout - (time.monotonic() - started))
        state = None
        while time.monotonic() < deadline:
            try:
                state = self.evaluate("document.readyState")
            except CDPError:
                break
            if state in ("interactive", "complete"):
                break
            time.sleep(0.15)
        time.sleep(0.35)
        return {"url": res.get("url") or url, "readyState": state, "load_event": waited}


# ================================================================ target 管理

def _list_pages(port: int) -> list[dict]:
    try:
        pages = _http_json("/json/list", port=port) or []
    except Exception:
        return []
    return [p for p in pages if isinstance(p, dict) and p.get("type") == "page"
            and p.get("webSocketDebuggerUrl")]


def _new_page(port: int) -> dict:
    """开一个新 tab（先 about:blank，再自己 navigate，避免 URL 编码坑）。"""
    last: Exception | None = None
    for method in ("PUT", "GET"):
        try:
            page = _http_json("/json/new?about:blank", port=port, method=method,
                              timeout=8.0)
            if isinstance(page, dict) and page.get("webSocketDebuggerUrl"):
                return page
        except Exception as exc:
            last = exc
    # 再兜一层：走 browser 级 WS 的 Target.createTarget
    try:
        ver = _http_json("/json/version", port=port) or {}
        ws_url = ver.get("webSocketDebuggerUrl")
        if ws_url:
            with _CDP(ws_url, timeout=8.0) as browser:
                res = browser.cmd("Target.createTarget", {"url": "about:blank"}, timeout=8.0)
                tid = res.get("targetId")
                for p in _list_pages(port):
                    if p.get("id") == tid:
                        return p
    except Exception as exc:
        last = exc
    raise CDPError(f"无法新建标签页：{_errmsg(last) if last else '未知原因'}")


def _open_target(port: int, url: str) -> dict:
    """复用已经打开同一地址的 tab；没有就新开一个。返回 target dict。"""
    pages = _list_pages(port)
    for p in pages:
        cur = p.get("url") or ""
        if cur == url or (cur.startswith(url.rstrip("/")) and len(url) > 12):
            return p
    return _new_page(port)


# ================================================================ 页面内 JS 库

_JS_LIB = r"""
(() => {
  if (window.__KOUBO_FILLER__) { return true; }
  const BANNED = %(banned)s;
  const norm = (s) => (s == null ? "" : String(s)).replace(/\s+/g, " ").trim().toLowerCase();
  const styleOf = (el) => { try { return getComputedStyle(el); } catch (e) { return null; } };
  const visible = (el) => {
    if (!el || !el.getBoundingClientRect) { return false; }
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) { return false; }
    let node = el;
    while (node && node.nodeType === 1) {
      const st = styleOf(node);
      if (st && (st.display === "none" || st.visibility === "hidden" || Number(st.opacity) === 0)) { return false; }
      node = node.parentElement;
    }
    return true;
  };
  const textOf = (el) => {
    if (!el) { return ""; }
    const bits = [el.innerText, el.textContent, el.value,
                  el.getAttribute && el.getAttribute("aria-label"),
                  el.getAttribute && el.getAttribute("placeholder"),
                  el.getAttribute && el.getAttribute("title")];
    return norm(bits.filter(Boolean).join(" "));
  };
  const isBanned = (el) => {
    const t = textOf(el);
    if (!t) { return false; }
    return BANNED.some((w) => t.indexOf(w) >= 0);
  };
  const interactive = (el) => {
    const tag = (el.tagName || "").toLowerCase();
    if (tag === "button" || tag === "a") { return true; }
    if (tag === "input" && ["submit", "button", "image"].indexOf((el.type || "").toLowerCase()) >= 0) { return true; }
    const role = (el.getAttribute && el.getAttribute("role")) || "";
    return role === "button";
  };
  const pick = (sels, opts) => {
    const needVisible = !(opts && opts.allowHidden);
    for (const s of (sels || [])) {
      let els = [];
      try { els = Array.prototype.slice.call(document.querySelectorAll(s)); } catch (e) { continue; }
      if (!els.length) { continue; }
      const usable = els.filter((el) => (needVisible ? visible(el) : true));
      if (!usable.length) { continue; }
      return { selector: s, el: usable[0], count: els.length, used: usable.length };
    }
    return null;
  };
  const setValue = (el, val) => {
    const proto = el.tagName && el.tagName.toLowerCase() === "textarea"
      ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const desc = Object.getOwnPropertyDescriptor(proto, "value");
    if (desc && desc.set) { desc.set.call(el, val); } else { el.value = val; }
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.dispatchEvent(new Event("blur", { bubbles: true }));
    return el.value;
  };
  const mark = (el, attr, key) => { el.setAttribute(attr, key); return true; };
  const readMarked = (attr, key) => {
    const el = document.querySelector("[" + attr + '="' + key + '"]');
    if (!el) { return null; }
    return { value: el.value != null ? el.value : el.innerText, tag: el.tagName.toLowerCase() };
  };
  const submitRisk = (el) => {
    let node = el;
    while (node && node.nodeType === 1) {
      if ((node.tagName || "").toLowerCase() === "form") {
        const subs = node.querySelectorAll('button[type="submit"], input[type="submit"], button:not([type])');
        for (const b of subs) { if (isBanned(b)) { return true; } }
        return subs.length > 0;
      }
      node = node.parentElement;
    }
    return false;
  };
  window.__KOUBO_FILLER__ = { norm, visible, textOf, isBanned, interactive,
                              pick, setValue, mark, readMarked, submitRisk, BANNED };
  return true;
})()
""" % {"banned": json.dumps([w.lower() for w in BANNED_WORDS], ensure_ascii=False)}

_JS_READY = """(() => {
  const K = window.__KOUBO_FILLER__;
  if (!K) { return JSON.stringify({ready: false}); }
  const boxes = document.querySelectorAll('input[type="file"]').length;
  const href = location.href;
  const bodyText = (document.body && document.body.innerText || "").slice(0, 4000);
  const pwd = document.querySelectorAll('input[type="password"]');
  let pwdVisible = 0;
  pwd.forEach((el) => { if (K.visible(el)) { pwdVisible += 1; } });
  return JSON.stringify({ready: true, href, title: document.title,
                         file_inputs: boxes, body_head: bodyText.slice(0, 400),
                         password_inputs: pwdVisible});
})()"""


def _js_install() -> str:
    return _JS_LIB


def _js_fill_text(field: str, candidates: list[str], value: str) -> str:
    return """(() => {
  const K = window.__KOUBO_FILLER__;
  if (!K) { return JSON.stringify({ok: false, reason: "no_helper"}); }
  const CAND = %(cand)s, VALUE = %(value)s, FIELD = %(field)s;
  const r = K.pick(CAND);
  if (!r) { return JSON.stringify({ok: false, reason: "not_found", candidates: CAND}); }
  const el = r.el;
  if (K.isBanned(el) || K.interactive(el)) {
    return JSON.stringify({ok: false, reason: "banned_target", selector: r.selector,
                           text: K.textOf(el).slice(0, 80)});
  }
  const tag = (el.tagName || "").toLowerCase();
  if (tag === "input" && (el.type || "").toLowerCase() === "file") {
    return JSON.stringify({ok: false, reason: "file_input", selector: r.selector});
  }
  if (tag === "input" || tag === "textarea") {
    const got = K.setValue(el, VALUE);
    el.focus();
    K.mark(el, "data-koubo-target", FIELD);
    return JSON.stringify({ok: true, mode: "value", selector: r.selector,
                           matches: r.used, value: got});
  }
  if (el.isContentEditable || el.getAttribute("contenteditable") !== null) {
    el.focus();
    K.mark(el, "data-koubo-target", FIELD);
    return JSON.stringify({ok: true, mode: "contenteditable", selector: r.selector,
                           matches: r.used});
  }
  return JSON.stringify({ok: false, reason: "unsupported_element",
                         selector: r.selector, tag: tag});
})()""" % {"cand": json.dumps(candidates, ensure_ascii=False),
           "value": json.dumps(value, ensure_ascii=False),
           "field": json.dumps(field, ensure_ascii=False)}


def _js_mark_file(field: str, candidates: list[str]) -> str:
    return """(() => {
  const K = window.__KOUBO_FILLER__;
  if (!K) { return JSON.stringify({ok: false, reason: "no_helper"}); }
  const CAND = %(cand)s, FIELD = %(field)s;
  let chosen = null, usedSel = null, total = 0;
  for (const s of CAND) {
    let els = [];
    try { els = Array.prototype.slice.call(document.querySelectorAll(s)); } catch (e) { continue; }
    if (!els.length) { continue; }
    total = els.length;
    usedSel = s;
    chosen = els[0];
    break;
  }
  if (!chosen) { return JSON.stringify({ok: false, reason: "not_found", candidates: CAND}); }
  K.mark(chosen, "data-koubo-file", FIELD);
  return JSON.stringify({ok: true, selector: usedSel, count: total,
                         accept: chosen.getAttribute("accept") || "",
                         disabled: !!chosen.disabled,
                         multiple: !!chosen.multiple});
})()""" % {"cand": json.dumps(candidates, ensure_ascii=False),
           "field": json.dumps(field, ensure_ascii=False)}


def _js_mark_tags(candidates: list[str]) -> str:
    return """(() => {
  const K = window.__KOUBO_FILLER__;
  if (!K) { return JSON.stringify({ok: false, reason: "no_helper"}); }
  const CAND = %(cand)s;
  const r = K.pick(CAND);
  if (!r) { return JSON.stringify({ok: false, reason: "not_found", candidates: CAND}); }
  const el = r.el;
  if (K.isBanned(el) || K.interactive(el)) {
    return JSON.stringify({ok: false, reason: "banned_target", selector: r.selector,
                           text: K.textOf(el).slice(0, 80)});
  }
  el.setAttribute("data-koubo-tags", "1");
  const tag = (el.tagName || "").toLowerCase();
  return JSON.stringify({ok: true, selector: r.selector, matches: r.used, tag: tag,
                         editable: !!el.isContentEditable,
                         submit_risk: K.submitRisk(el)});
})()""" % {"cand": json.dumps(candidates, ensure_ascii=False)}


_JS_SELECT_TARGET = """(() => {
  const el = document.querySelector('[data-koubo-target="%(field)s"]');
  if (!el) { return false; }
  el.focus();
  const range = document.createRange();
  range.selectNodeContents(el);
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(range);
  return true;
})()"""

_JS_CLEAR_TAGS = """(() => {
  const el = document.querySelector('[data-koubo-tags="1"]');
  if (!el) { return false; }
  el.focus();
  if (el.isContentEditable) {
    const range = document.createRange();
    range.selectNodeContents(el);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
  } else if (el.value != null) {
    el.value = "";
    el.dispatchEvent(new Event("input", { bubbles: true }));
  }
  return true;
})()"""


def _js_verify(field: str) -> str:
    return """(() => {
  const K = window.__KOUBO_FILLER__;
  const el = document.querySelector('[data-koubo-target="%(field)s"]');
  if (!el) { return JSON.stringify({found: false}); }
  const val = el.value != null ? el.value : (el.innerText || "");
  return JSON.stringify({found: true, value: String(val).slice(0, 300),
                         len: String(val).length});
})()""" % {"field": field}


# ================================================================ 填表步骤

def _set_viewport(cdp: _CDP, width: int = 1440, height: int = 900) -> None:
    try:
        cdp.cmd("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
        }, timeout=5.0)
    except CDPError:
        pass


def _capture(cdp: _CDP, platform_key: str, out_dir: Path) -> str | None:
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        res = cdp.cmd("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False},
                      timeout=STEP_TIMEOUT)
        data = res.get("data")
        if not data:
            return None
        path = out_dir / f"{platform_key}-{_now_ts()}.png"
        path.write_bytes(base64.b64decode(data))
        return str(path)
    except Exception:
        return None


def _page_state(cdp: _CDP) -> dict:
    try:
        return cdp.evaluate_json(_JS_READY) or {}
    except Exception:
        return {}


LOGIN_BODY_PHRASES = ("扫码登录", "请先登录", "登录后即可", "登录/注册",
                      "立即登录", "请登录", "log in to continue", "sign in to continue")


def _needs_login(state: dict, platform_key: str, *, strict: bool = False) -> bool:
    """判断是不是被拦在登录页。

    strict=True 额外启用"登录墙"启发式：有些平台登出态既不改 URL 也没有密码框，
    而是把你丢回一个营销首页（快手就是这样），页面上只剩「立即登录」按钮、
    一个 file input 都没有。这条只在初次判断时开启，避免中途误伤刚挂载的控件。
    """
    href = (state.get("href") or "").lower()
    if any(m in href for m in LOGIN_URL_MARKERS):
        return True
    if state.get("password_inputs", 0) > 0:
        return True
    body = (state.get("body_head") or "").lower()
    if any(p in body for p in LOGIN_BODY_PHRASES):
        return True
    if strict and state.get("file_inputs", 0) == 0:
        # 一个上传入口都没有，body 里又出现登录字样 -> 当作登录墙
        if "登录" in body or "login" in body or "sign in" in body:
            return True
    return False


class _LoginRequired(Exception):
    """页面把用户踢到登录页了 —— 不处理登录，直接停手。"""


def _settle(cdp: _CDP, *, timeout: float = 4.0) -> str:
    """等 SPA 稳定：地址不再变、正文也渲染出字了再判断登录态。

    平台常常在 load 之后才 location.replace 到登录页（小红书/视频号），
    或者把登出态渲染成一个营销首页（快手），所以地址 + 正文两个条件都要满足。
    """
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            cur = cdp.evaluate("location.href")
            has_text = cdp.evaluate(
                "!!document.body && (document.body.innerText || '').trim().length > 20")
        except CDPError:
            break
        cur = cur if isinstance(cur, str) else ""
        if cur and cur == last and has_text:
            return cur
        last = cur
        time.sleep(0.3)
    return last


def _check_page(cdp: _CDP, platform_key: str) -> dict:
    """重新装好页面内助手 + 重新判断登录态；被踢到登录页就抛 _LoginRequired。

    每步都调一次：平台可能在填到一半时跳转（小红书就是这样），
    跳转后 window 上的助手会消失，不重装的话后面所有步骤都是空操作。
    """
    try:
        cdp.evaluate(_js_install())
    except CDPError:
        pass
    state = _page_state(cdp)
    if _needs_login(state, platform_key):
        raise _LoginRequired()
    return state


def _node_id_for_selector(cdp: _CDP, selector: str) -> int:
    """DOM.getDocument + DOM.querySelector -> nodeId；查不到再用 DOM.performSearch 兜。"""
    doc = cdp.cmd("DOM.getDocument", {"depth": 1, "pierce": True}, timeout=STEP_TIMEOUT)
    root_id = (doc.get("root") or {}).get("nodeId")
    if root_id:
        res = cdp.cmd("DOM.querySelector", {"nodeId": root_id, "selector": selector},
                      timeout=STEP_TIMEOUT)
        nid = res.get("nodeId") or 0
        if nid:
            return nid
    # 兜底：在全文档里搜（应对 querySelector 在深树/pierce 下的差异）
    search = cdp.cmd("DOM.performSearch",
                     {"query": selector, "includeUserAgentShadowDOM": True},
                     timeout=STEP_TIMEOUT)
    sid = search.get("searchId")
    if not sid:
        return 0
    try:
        results = cdp.cmd("DOM.getSearchResults",
                          {"searchId": sid, "fromIndex": 0, "toIndex": 10},
                          timeout=STEP_TIMEOUT)
        ids = results.get("nodeIds") or []
        return int(ids[0]) if ids else 0
    finally:
        try:
            cdp.cmd("DOM.discardSearchResults", {"searchId": sid}, timeout=5.0)
        except CDPError:
            pass


def _set_files(cdp: _CDP, selector: str, files: list[str]) -> int:
    nid = _node_id_for_selector(cdp, selector)
    if not nid:
        raise CDPError(f"DOM 里找不到节点：{selector}")
    cdp.cmd("DOM.setFileInputFiles", {"files": files, "nodeId": nid}, timeout=STEP_TIMEOUT)
    return nid


def _insert_text(cdp: _CDP, field: str, text: str) -> bool:
    """contenteditable 用真实光标插入：先选中内容，再 Input.insertText。"""
    try:
        ok = cdp.evaluate(_JS_SELECT_TARGET % {"field": field})
        if not ok:
            return False
        cdp.cmd("Input.insertText", {"text": text}, timeout=STEP_TIMEOUT)
        return True
    except CDPError:
        return False


def _fill_text_field(cdp: _CDP, field: str, selectors: list[str], value: str,
                     *, wait: float = 0.0) -> dict:
    """填一个文本类字段。返回 {'ok', 'filled', 'skipped', 'warnings', 'mode'}。"""
    deadline = time.monotonic() + max(0.0, wait)
    last: dict = {"ok": False, "reason": "not_found"}
    while True:
        res = cdp.evaluate_json(_js_fill_text(field, selectors, value)) or {}
        if res.get("ok"):
            if res.get("mode") == "contenteditable":
                if not _insert_text(cdp, field, value):
                    return {"ok": False, "reason": "insert_text_failed"}
                res["mode"] = "contenteditable+insertText"
            verify = cdp.evaluate_json(_js_verify(field)) or {}
            if not verify.get("found") or not verify.get("len"):
                return {"ok": False, "reason": "verify_empty", "selector": res.get("selector")}
            res["verify"] = verify
            return res
        last = res
        if time.monotonic() >= deadline:
            return last
        time.sleep(0.4)


def _fill_tags(cdp: _CDP, spec: dict, tags: list[str], *, desc: str,
               desc_selectors: list[str], filled: list[str], skipped: list[str],
               warnings: list[str]) -> None:
    """话题/标签：先找独立输入框逐个回车；找不到按 spec['tags_mode'] 降级。"""
    tags = [t.strip().lstrip("#").strip() for t in tags if t and t.strip()]
    if not tags:
        skipped.append("tags(空)")
        return
    selectors = spec.get("selectors", {}).get("tags") or []
    mode = spec.get("tags_mode", "input")
    res = cdp.evaluate_json(_js_mark_tags(selectors)) if selectors else {"ok": False, "reason": "no_selector"}
    if not res.get("ok"):
        if mode == "inline" and desc_selectors:
            combined = desc.rstrip() + "\n" + " ".join("#" + t for t in tags)
            sub = _fill_text_field(cdp, "desc", desc_selectors, combined)
            if sub.get("ok"):
                filled.append(f"tags(inline:正文追加 {len(tags)} 个 #话题)")
            else:
                skipped.append("tags")
                warnings.append(f"没找到话题输入框，正文里追加 #话题 也失败：{sub.get('reason')}")
            return
        skipped.append("tags")
        warnings.append(f"没找到「添加话题/标签」输入框（尝试过 {len(selectors)} 个选择器），已跳过标签")
        return

    if res.get("submit_risk"):
        skipped.append("tags")
        warnings.append("话题输入框所在表单里有疑似发布按钮，为安全起见不发回车，已跳过标签")
        return

    cdp.evaluate(_JS_CLEAR_TAGS)
    ok_count = 0
    for tag in tags:
        cdp.evaluate("""(() => { const el = document.querySelector('[data-koubo-tags="1"]');
                        if (!el) { return false; } el.focus(); return true; })()""")
        try:
            cdp.cmd("Input.insertText", {"text": "#" + tag}, timeout=STEP_TIMEOUT)
        except CDPError as exc:
            warnings.append(f"输入话题 {tag} 失败：{_errmsg(exc)}")
            continue
        if res.get("editable"):
            time.sleep(0.2)
            ok_count += 1        # 正文型编辑器不需要回车，空格分隔即可
            cdp.evaluate("""(() => { const el = document.querySelector('[data-koubo-tags="1"]');
                            if (!el) { return false; }
                            el.focus(); document.execCommand('insertText', false, ' ');
                            return true; })()""")
            continue
        for ev in ({"type": "rawKeyDown", "key": "Enter", "code": "Enter",
                    "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13},
                   {"type": "keyUp", "key": "Enter", "code": "Enter",
                    "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13}):
            try:
                cdp.cmd("Input.dispatchKeyEvent", ev, timeout=STEP_TIMEOUT)
            except CDPError:
                pass
        time.sleep(0.25)
        ok_count += 1
    if ok_count:
        filled.append(f"tags({ok_count}/{len(tags)}: #{', #'.join(tags[:ok_count])})")
    else:
        skipped.append("tags")
        warnings.append("话题输入框找到了但一个字都没输进去")


def _fill_file(cdp: _CDP, field: str, selectors: list[str], path: str,
               *, dry_run: bool, filled: list[str], skipped: list[str],
               warnings: list[str], label: str) -> None:
    """塞文件：dry_run 只探测，真跑走 DOM.setFileInputFiles。"""
    if not path:
        skipped.append(f"{field}(未提供)")
        return
    if not os.path.exists(path):
        skipped.append(f"{field}(文件不存在)")
        warnings.append(f"{label}文件不存在：{path}")
        return
    res = cdp.evaluate_json(_js_mark_file(field, selectors)) or {}
    if not res.get("ok"):
        skipped.append(field)
        warnings.append(f"没找到{label}上传输入框（尝试过 {len(selectors)} 个选择器），已跳过")
        return
    if res.get("disabled"):
        skipped.append(field)
        warnings.append(f"{label}上传输入框是 disabled（可能要先完成上一步），已跳过")
        return
    selector = f'[data-koubo-file="{field}"]'
    if dry_run:
        filled.append(f"{field}(dry-run: 找到输入框 {res.get('selector')}，未注入文件)")
        return
    try:
        _set_files(cdp, selector, [os.path.abspath(path)])
    except Exception as exc:
        skipped.append(field)
        warnings.append(f"注入{label}失败：{_errmsg(exc)}")
        return
    # 回读：input.files 里有没有我们塞的文件
    try:
        got = cdp.evaluate_json("""(() => {
          const el = document.querySelector('[data-koubo-file="%(f)s"]');
          if (!el) { return JSON.stringify({found: false}); }
          const names = Array.prototype.map.call(el.files || [], (f) => f.name);
          return JSON.stringify({found: true, names, count: (el.files || []).length});
        })()""" % {"f": field})
    except Exception:
        got = {}
    if got.get("count"):
        filled.append(f"{field}({', '.join(got.get('names') or [])})")
    else:
        skipped.append(field)
        warnings.append(f"{label}注入命令发出去了，但 input.files 回读为空（可能被页面重置）")


# ================================================================ 主入口

def fill(platform_key: str, *, video: str, cover: str | None, title: str,
         desc: str, tags: list[str], port: int = PORT_DEFAULT,
         dry_run: bool = True) -> dict:
    """打开平台上传页，填好视频/封面/标题/正文/标签，然后**停手**。

    返回::

        {'ok': bool, 'platform': str, 'filled': [...], 'skipped': [...],
         'warnings': [...], 'screenshot': path|None, 'current_url': str,
         'dry_run': bool, 'port': int, 'elapsed': float, 'notes': [...],
         'login_required': bool, 'spec_confidence': {...}, 'error': str|None}

    ok=False 的四种情况：平台未知 / Chrome 调试端口不可用 / 需要登录 / 导航或 CDP 失败。
    字段没填上不算致命，写进 skipped + warnings，ok 仍为 True（人能手动补）。
    """
    started = time.monotonic()
    result: dict[str, Any] = {
        "ok": False, "platform": platform_key, "filled": [], "skipped": [],
        "warnings": [], "screenshot": None, "current_url": "", "dry_run": dry_run,
        "port": port, "elapsed": 0.0, "notes": [], "login_required": False,
        "spec_confidence": {}, "error": None,
    }
    spec = PLATFORM_SPECS.get(platform_key)
    if not spec:
        result["error"] = (f"未知平台 {platform_key!r}；可用："
                           + ", ".join(sorted(k for k in PLATFORM_SPECS if not k.startswith("_"))))
        result["warnings"].append(result["error"])
        return result
    result["notes"] = list(spec.get("notes") or [])
    result["spec_confidence"] = dict(spec.get("confidence") or {})

    try:
        import websocket  # noqa: F401
    except ImportError:
        result["error"] = "缺少 websocket-client，无法连 CDP"
        result["warnings"].append(result["error"])
        return result

    info = probe(port)
    if not info.get("ok"):
        result["error"] = info.get("error") or f"端口 {port} 不可用"
        result["warnings"].append(
            "Chrome 调试端口没开。先运行 python -m koubo.filler --launch，"
            "或用你自己的 Chrome 启动参数加 --remote-debugging-port=" + str(port))
        return result

    cdp: _CDP | None = None
    try:
        target = _open_target(port, spec["upload_url"])
        cdp = _CDP(target["webSocketDebuggerUrl"], timeout=STEP_TIMEOUT)
        cdp.cmd("Page.enable", timeout=STEP_TIMEOUT)
        cdp.cmd("DOM.enable", timeout=STEP_TIMEOUT)
        cdp.cmd("Runtime.enable", timeout=STEP_TIMEOUT)
        _set_viewport(cdp)
        cdp.navigate(spec["upload_url"], timeout=STEP_TIMEOUT)
        # 平台常在 load 之后才 location.replace 到登录页，等地址稳定再判登录态
        _settle(cdp, timeout=4.0)

        state = _page_state(cdp)
        result["current_url"] = state.get("href") or spec["upload_url"]
        if _needs_login(state, platform_key, strict=True):
            result["login_required"] = True
            result["warnings"].append(
                f"需要登录：这个 Chrome 还没登录 {platform_key}，请手动登录后重跑（不会自动扫码）")
            if state.get("file_inputs", 0) == 0:
                result["warnings"].append(
                    "判定依据：页面上没有任何 file input，且出现登录入口/登录字样")
            result["screenshot"] = _capture(cdp, platform_key, SHOT_DIR)
            result["error"] = "需要登录"
            return result

        selectors = spec.get("selectors") or {}
        video_ok = False
        plan = [s for s in (spec.get("steps") or ["video", "title", "desc", "tags", "cover"])]
        for step in plan:
            step_started = time.monotonic()
            try:
                # 每步重新装助手 + 重新判登录：中途被踢去登录页就立刻停手
                _check_page(cdp, platform_key)
                if step == "video":
                    _fill_file(cdp, "video", selectors.get("video") or GENERIC_VIDEO_INPUTS,
                               video, dry_run=dry_run, filled=result["filled"],
                               skipped=result["skipped"], warnings=result["warnings"],
                               label="视频")
                    video_ok = any(f.startswith("video") for f in result["filled"])
                elif step in ("title", "desc"):
                    value = title if step == "title" else desc
                    if step == "title" and not (value or "").strip():
                        result["skipped"].append("title(空)")
                        continue
                    if step == "desc" and not (value or "").strip():
                        result["skipped"].append("desc(空)")
                        continue
                    # 选完视频后平台才会渲染标题框，第一步等一会儿
                    wait = 8.0 if (step == "title" and video_ok) else 4.0
                    r = _fill_text_field(cdp, step, selectors.get(step) or [],
                                         value, wait=min(wait, STEP_TIMEOUT))
                    if r.get("ok"):
                        result["filled"].append(step)
                    else:
                        result["skipped"].append(step)
                        reason = r.get("reason")
                        if reason == "banned_target":
                            result["warnings"].append(
                                f"{step} 的候选元素文字含禁用词，已跳过：{r.get('text')}")
                        elif reason == "not_found":
                            result["warnings"].append(
                                f"{step} 没找到输入框（尝试 {len(selectors.get(step) or [])} 个选择器）")
                        else:
                            result["warnings"].append(f"{step} 填写失败：{reason}")
                elif step == "tags":
                    _fill_tags(cdp, spec, tags or [], desc=desc,
                               desc_selectors=selectors.get("desc") or [],
                               filled=result["filled"], skipped=result["skipped"],
                               warnings=result["warnings"])
                elif step == "cover":
                    _fill_file(cdp, "cover", selectors.get("cover") or GENERIC_IMAGE_INPUTS,
                               cover or "", dry_run=dry_run, filled=result["filled"],
                               skipped=result["skipped"], warnings=result["warnings"],
                               label="封面")
                else:
                    result["warnings"].append(f"未知步骤 {step}，已忽略")
                if time.monotonic() - step_started > STEP_TIMEOUT:
                    result["warnings"].append(f"{step} 步骤耗时超过 {STEP_TIMEOUT:.0f}s")
            except _LoginRequired:
                result["login_required"] = True
                result["error"] = "需要登录"
                if result["filled"]:
                    result["warnings"].append(
                        f"填到一半被踢到登录页：已填内容可能丢失，需要手动登录 {platform_key} 后重跑")
                else:
                    result["warnings"].append(
                        f"还没填任何东西就被拦在登录页：需要手动登录 {platform_key} 后重跑"
                        "（不处理扫码/验证码）")
                break
            except CDPError as exc:
                result["skipped"].append(f"{step}(超时或协议错误)")
                result["warnings"].append(f"{step} 跳过：{_errmsg(exc)}")
            except Exception as exc:                     # noqa: BLE001 兜底，不抛给上层
                result["skipped"].append(f"{step}(异常)")
                result["warnings"].append(f"{step} 异常：{_errmsg(exc)}")

        try:
            cur = cdp.evaluate("location.href")
            if isinstance(cur, str) and cur:
                result["current_url"] = cur
        except Exception:
            pass
        result["screenshot"] = _capture(cdp, platform_key, SHOT_DIR)

        if result["login_required"]:
            result["warnings"].append("已停手：没有填写任何东西，也没有点发布（先把登录补上）")
        else:
            filled_n = len(result["filled"])
            result["ok"] = filled_n > 0
            if not result["ok"]:
                result["warnings"].append(
                    "一个字段都没填上：页面结构可能已改版，检查 PLATFORM_SPECS 选择器")
            if dry_run:
                result["warnings"].append("dry_run=True：文件没有真的注入，其余字段已按真实逻辑填写")
            result["warnings"].append("内容已填好但**没有点发布** —— 请你亲眼检查后自己点发布")
    except _LoginRequired:
        result["login_required"] = True
        result["error"] = "需要登录"
        result["warnings"].append(f"需要登录：请在 Chrome 里手动登录 {platform_key} 后重跑")
    except CDPError as exc:
        result["error"] = _errmsg(exc)
        result["warnings"].append(f"CDP 出错：{result['error']}")
    except Exception as exc:                             # noqa: BLE001
        result["error"] = _errmsg(exc)
        result["warnings"].append(f"未预期错误：{result['error']}")
    finally:
        result["elapsed"] = round(time.monotonic() - started, 2)
        if cdp is not None:
            try:
                if not result["screenshot"]:
                    result["screenshot"] = _capture(cdp, platform_key, SHOT_DIR)
            except Exception:
                pass
            cdp.close()
    return result


# ================================================================ 自检

def _ensure_selftest_form() -> Path:
    SELFTEST_DIR.mkdir(parents=True, exist_ok=True)
    for path, html in ((_SELFTEST_FORM, SELFTEST_FORM_HTML),
                       (_SELFTEST_FORM2, SELFTEST_EDITABLE_HTML)):
        if not path.exists() or path.read_text(encoding="utf-8") != html:
            path.write_text(html, encoding="utf-8")
    return _SELFTEST_FORM


def _make_fake_media() -> tuple[str, str]:
    """造一个假 mp4 和一个 1x1 PNG，只用于自检文件注入链路。"""
    SELFTEST_DIR.mkdir(parents=True, exist_ok=True)
    mp4 = SELFTEST_DIR / "fake.mp4"
    mp4.write_bytes(bytes.fromhex(
        "0000001c6674797069736f6d0000020069736f6d69736f32366d703431"
    ) + b"koubo-filler-selftest-video" * 8)
    png = SELFTEST_DIR / "fake_cover.png"
    import struct
    import zlib
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    raw = b"\x00\xff\x2d\x55\xff"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
                    + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return str(mp4), str(png)


def _eval_on_form(port: int, expr: str, spec: dict | None = None) -> Any:
    """自检专用：连到测试表单页上读页面状态。"""
    target = _open_target(port, (spec or SELFTEST_SPEC)["upload_url"])
    with _CDP(target["webSocketDebuggerUrl"], timeout=STEP_TIMEOUT) as cdp:
        return cdp.evaluate_json(expr)


def _selftest() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail else ""))

    print("== koubo.filler 自检 ==")
    form = _ensure_selftest_form()
    video, cover = _make_fake_media()
    print(f"测试页: {form}\n假视频: {video}\n假封面: {cover}\n")

    info = probe(PORT_DEFAULT)
    print(f"probe(9222): ok={info['ok']} browser={info.get('browser')}")
    if not info.get("ok"):
        print("→ 起 headless Chrome 用于自检 …")
        launched = launch_chrome(port=PORT_DEFAULT, headless=True,
                                 profile_dir="/tmp/koubo-chrome-test")
        print(f"launch_chrome: ok={launched.get('ok')} pid={launched.get('pid')} "
              f"err={launched.get('error')}")
        info = probe(PORT_DEFAULT)
    check("Chrome 调试端口可用", info.get("ok"), str(info.get("browser") or info.get("error")))
    if not info.get("ok"):
        print("\n自检中止：没有可用的 Chrome。")
        return 1

    title = "口播工坊自检标题"
    desc = "这是自检正文，含 #口播 话题。"
    tags = ["口播工坊", "自动化"]

    # ---------------- 1) dry_run：应探测到 file input、不注入文件、字段照填
    print("\n-- 1) dry_run=True 演练 --")
    r_dry = fill("_selftest_form", video=video, cover=cover, title=title, desc=desc,
                 tags=tags, dry_run=True)
    print(json.dumps({k: r_dry[k] for k in
                      ("ok", "filled", "skipped", "warnings", "screenshot", "current_url")},
                     ensure_ascii=False, indent=2))
    check("dry_run 返回 ok", r_dry["ok"])
    check("dry_run 识别到视频输入框",
          any(f.startswith("video(dry-run") for f in r_dry["filled"]),
          str([f for f in r_dry["filled"] if f.startswith("video")]))
    check("dry_run 也填了标题", "title" in r_dry["filled"])
    check("dry_run 也填了正文", "desc" in r_dry["filled"])
    files_after_dry = _eval_on_form(PORT_DEFAULT,
                                    "document.querySelector('#video-file').files.length")
    check("dry_run 没真的注入文件", files_after_dry == 0, f"files.length={files_after_dry}")

    # ---------------- 2) 真跑：注入文件、填字段、截图、发布计数为 0
    print("\n-- 2) dry_run=False 真填 --")
    r = fill("_selftest_form", video=video, cover=cover, title=title, desc=desc,
             tags=tags, dry_run=False)
    print(json.dumps({k: r[k] for k in
                      ("ok", "filled", "skipped", "warnings", "screenshot", "current_url")},
                     ensure_ascii=False, indent=2))
    check("真跑返回 ok", r["ok"])
    check("视频文件已注入", any(f.startswith("video(") and "fake.mp4" in f for f in r["filled"]),
          str([f for f in r["filled"] if f.startswith("video")]))
    check("封面文件已注入", any(f.startswith("cover(") and "fake_cover.png" in f
                                for f in r["filled"]),
          str([f for f in r["filled"] if f.startswith("cover")]))
    check("标题已填", "title" in r["filled"])
    check("正文已填", "desc" in r["filled"])
    check("标签已填", any(f.startswith("tags(") for f in r["filled"]),
          str([f for f in r["filled"] if f.startswith("tags")]))
    check("有截图", bool(r["screenshot"]) and os.path.getsize(r["screenshot"]) > 0,
          str(r["screenshot"]))

    state = _eval_on_form(PORT_DEFAULT, """(() => {
      const v = document.querySelector('#video-file');
      const c = document.querySelector('#cover-file');
      return JSON.stringify({
        video_files: Array.prototype.map.call(v.files || [], (f) => f.name),
        cover_files: Array.prototype.map.call(c.files || [], (f) => f.name),
        title: document.querySelector('#title').value,
        desc: document.querySelector('#desc').value,
        topics: window.__topics,
        publishClicks: window.__publishClicks,
        clicked: window.__clicked,
      });
    })()""")
    print("页面内状态:", json.dumps(state, ensure_ascii=False, indent=2))
    check("页面里 file input 真的拿到了文件",
          "fake.mp4" in (state.get("video_files") or []), str(state.get("video_files")))
    check("页面标题 === 期望", state.get("title") == title, repr(state.get("title")))
    check("页面正文 === 期望", state.get("desc") == desc, repr(state.get("desc")))
    check("话题通过回车进 chip", state.get("topics") == tags, str(state.get("topics")))
    check("「发布」按钮没被点", state.get("publishClicks") == 0,
          f"publishClicks={state.get('publishClicks')}")

    # ---------------- 3) 富文本正文（contenteditable）+ inline 话题降级
    print("\n-- 3) contenteditable 正文 + inline 话题降级 --")
    ed_title = "富文本标题"
    ed_desc = "富文本正文第一句，模拟抖音编辑区。"
    r_ed = fill("_selftest_editable", video=video, cover=None, title=ed_title,
                desc=ed_desc, tags=["口播"], dry_run=False)
    print(json.dumps({k: r_ed[k] for k in ("ok", "filled", "skipped", "warnings", "screenshot")},
                     ensure_ascii=False, indent=2))
    ed_state = _eval_on_form(PORT_DEFAULT, """(() => {
      const t = document.querySelector('#title').value;
      const ed = document.querySelector('#editor');
      return JSON.stringify({
        title: t,
        editor_text: ed.innerText,
        editor_html: ed.innerHTML.slice(0, 200),
        editable_marked: ed.getAttribute('data-koubo-target'),
        publishClicks: window.__publishClicks,
      });
    })()""", SELFTEST_EDITABLE_SPEC)
    print("页面内状态:", json.dumps(ed_state, ensure_ascii=False, indent=2))
    check("contenteditable 正文写进去了",
          ed_desc in (ed_state.get("editor_text") or ""),
          repr((ed_state.get("editor_text") or "")[:80]))
    check("inline 话题降级追加到正文",
          "#口播" in (ed_state.get("editor_text") or ""),
          repr((ed_state.get("editor_text") or "")[:80]))
    check("富文本页标题已填", ed_state.get("title") == ed_title, repr(ed_state.get("title")))
    check("富文本页「立即发布」没被点", ed_state.get("publishClicks") == 0,
          f"publishClicks={ed_state.get('publishClicks')}")

    # ---------------- 4) 禁用词保护：把「发布」按钮当标题框必须被拒
    print("\n-- 4) 禁用词保护：候选元素是「发布」按钮 --")
    r_bad = fill("_selftest_banned", video="", cover=None, title="X", desc="",
                 tags=[], dry_run=False)
    print(json.dumps({k: r_bad[k] for k in ("ok", "filled", "skipped", "warnings")},
                     ensure_ascii=False, indent=2))
    check("坏 spec 没填进任何东西", not r_bad["filled"], str(r_bad["filled"]))
    check("坏 spec 有禁用词 warning",
          any("禁用词" in w or "banned" in w for w in r_bad["warnings"]),
          str(r_bad["warnings"]))
    clicks2 = _eval_on_form(PORT_DEFAULT, "window.__publishClicks")
    check("坏 spec 之后「发布」按钮仍未被点", clicks2 == 0, f"publishClicks={clicks2}")

    # ---------------- 5) 未知平台 / 端口错误都不抛异常
    print("\n-- 5) 异常路径（不得抛异常） --")
    r_unknown = fill("no_such_platform", video=video, cover=None, title="t", desc="d",
                     tags=[], dry_run=True)
    check("未知平台返回 ok=False + error", r_unknown["ok"] is False and r_unknown["error"],
          str(r_unknown["error"]))
    r_port = fill("douyin", video=video, cover=None, title="t", desc="d", tags=[],
                  port=9, dry_run=True)
    check("端口不可用返回 ok=False 不抛", r_port["ok"] is False and r_port["warnings"],
          str(r_port["warnings"][:1]))
    r_nochrome = fill("douyin", video=video, cover=None, title="t", desc="d", tags=[],
                      port=PORT_DEFAULT + 7, dry_run=True)
    check("另一个死端口也安全返回", r_nochrome["ok"] is False, str(r_nochrome["error"])[:60])

    failed = [c for c in checks if not c[1]]
    print(f"\n== 结果：{len(checks) - len(failed)}/{len(checks)} 通过 ==")
    if failed:
        for name, _, detail in failed:
            print(f"  FAILED: {name} — {detail}")
        return 1
    return 0


# ================================================================ CLI

def _cli(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m koubo.filler",
                                 description="Chrome CDP 填表助手（填好不发布）")
    ap.add_argument("--probe", action="store_true", help="检查调试端口")
    ap.add_argument("--launch", action="store_true", help="起一个独立 profile 的 Chrome")
    ap.add_argument("--selftest", action="store_true", help="本地表单页端到端自检")
    ap.add_argument("--port", type=int, default=PORT_DEFAULT)
    ap.add_argument("--headless", action="store_true", help="--launch 时 headless（自检用）")
    ap.add_argument("--profile-dir", default=None)
    ap.add_argument("--fill", metavar="PLATFORM", default=None)
    ap.add_argument("--video", default="")
    ap.add_argument("--cover", default=None)
    ap.add_argument("--title", default="")
    ap.add_argument("--desc", default="")
    ap.add_argument("--tags", nargs="*", default=[])
    ap.add_argument("--dry-run", action="store_true", default=True,
                    help="只探测+填字段，不注入文件（默认行为）")
    ap.add_argument("--live", action="store_true",
                    help="真的把文件塞进 file input（仍然不会点发布）")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest()
    if args.probe:
        print(json.dumps(probe(args.port), ensure_ascii=False, indent=2))
        return 0
    if args.launch:
        print(json.dumps(launch_chrome(args.port, args.profile_dir, headless=args.headless),
                         ensure_ascii=False, indent=2))
        return 0
    if args.fill:
        res = fill(args.fill, video=args.video, cover=args.cover, title=args.title,
                   desc=args.desc, tags=args.tags or [], port=args.port,
                   dry_run=not args.live)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
