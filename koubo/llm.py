"""口播工坊 —— LLM 理解层：把「规则挑卡 / 抽词 / 起标题」升级成「理解」。

为什么要有这一层
----------------
``visuals.pick_card`` 是规则：数字→stat、并列→bullets、对比→compare……
规则做到头之后有两类硬伤：
  * 章标题会抽到半截词（"四十秒后"），因为没有"这句话在讲什么"的概念；
  * 关键词会抽到没有信息量的碎片（"这个"、"然后"、"就是"）。
LLM 一次看整章上下文，能给出"这句该配哪张卡、哪两个字才是重点、这一章叫什么"。

设计红线（比功能重要）
----------------------
1. **离线可用、无 key 零影响**：没配 key / 连不上 / 超时 / 返回垃圾 → 立刻返回
   ``source="rules"`` 且 ``lines=[]``，调用方照旧走规则，渲染绝不会被拖垮。
   本模块的所有异常都在 ``enrich()`` 内部被吃掉并写进 ``notes``。
2. **输出一律校验**：卡片名必须在 ``cards.list_templates()`` 里、data 必须过
   ``cards.template_schema()`` 的必填 key、keyword 必须是原句里的连续子串，
   不合格就丢那一条（记 note），绝不把脏数据塞给渲染层。
3. **不发多余的字符**：只发「句子 + 风格 + 可用卡片清单」，单次请求 ≤ 6000 字，
   每批 ≤ 20 句，并打印 token 估算（汉字按 1 token/字上限估）。
4. **不偷偷联网**：只认 ``KOUBO_LLM_*`` / ``options["llm"]`` 显式配置；**不读**
   ``OPENAI_API_KEY`` 之类的环境变量（避免把用户稿子误发给云端）。唯一的例外是
   ``127.0.0.1`` / ``localhost`` 这类本地网关，它们本来就不需要 key。

接口
----
>>> from koubo import llm
>>> llm.available()
{'ok': False, 'provider': 'openai', 'model': 'gpt-4o-mini', 'reason': '未配置 api_key…'}
>>> res = llm.enrich(plan.lines, style_key="knowledge", title=plan.title,
...                  cache_path="projects/demo/llm_cache.json")
>>> res["source"], len(res["lines"]), res["chapter_titles"]
('llm', 12, {1: '把字幕变成资产', 2: '三条硬规矩'})
>>> res["lines"][0]["broll"], res["broll"][0]
(['失眠', '床'], ['失眠', '床'])

本轮新增：B-roll 检索词（v2）
----------------------------
每句多返回一个 ``broll``：1-3 个 2-6 字的中文检索词，专门喂给 ``stock.match()``
在素材库里找画面（"失眠""枕头特写"这种，而不是整句或情绪词）。
  * 和卡片/关键词/角色**同一次请求**里顺带要，不额外发请求（成本见 docs/reports/llm2.md）；
  * 逐项校验：非数组整项丢、单字/超长/标点/停用词/与台词完全相同都丢，全丢 → ``[]`` + note；
  * 返回里**没有** broll 字段（旧模型 / 旧缓存）不算失败，按句用规则 broll 兜底，整体仍 ``source="llm"``；
  * 规则兜底 ``broll_from_text()`` 用「素材库内容词 + 同义词表」抽词，没有 key 时
    ``enrich()`` 也会给全句覆盖的 ``res["broll"]``（``source="rules"`` 时 ``lines`` 仍为空，
    老调用方不受影响）。

自检（真实起本地 mock OpenAI 服务，覆盖 5 类失败 + 缓存 + 校验降级 + broll + 素材库命中率）
--------------------------------------------------------------------------------------
``./.venv/bin/python -m koubo.llm --selftest``
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import cards, config

__all__ = [
    "available", "enrich", "provider_config", "selftest", "broll_from_text",
    "PROMPT_VERSION", "CACHE_VERSION", "LLMError", "BROLL_MAX",
]

PROMPT_VERSION = "4"          # prompt 变了就换，缓存自动失效（4 = 加 broll）
CACHE_VERSION = 3             # 缓存形状变了就换（3 = lines 里多了 broll + 顶层 broll 表）
MAX_BATCH_LINES = 20          # 单批最多 20 句（成本 & 上下文长度都友好）
MAX_PROMPT_CHARS = 6000       # 单次请求 payload 硬上限（字）
OUT_TOKENS_PER_LINE = 165     # 输出预算/句（老字段 ~140 + broll ~25）
MAX_OUT_TOKENS = 3600
DEFAULT_BASE = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
SELFTEST_DIR = config.WORKSPACE / "_selftest" / "llm2"
BROLL_MAX = 3                 # 每句最多 3 个检索词
BROLL_MIN_LEN = 2             # 每个 2-6 字（单字搜不出画面）
BROLL_MAX_LEN = 6

# 角色词表：给下游（节奏 / 音效 / 卡片密度）一个语义标签，比 line.kind 细一档
ROLES = ("hook", "point", "example", "contrast", "steps", "quote",
         "warning", "data", "cta", "aside")
_ROLE_ALIAS = {
    "body": "point", "keypoint": "point", "main": "point", "argument": "point",
    "list": "steps", "howto": "steps", "process": "steps",
    "stat": "data", "number": "data", "metric": "data",
    "end": "cta", "outro": "cta", "call": "cta",
    "intro": "hook", "opening": "hook",
    "myth": "contrast", "compare": "contrast", "vs": "contrast",
    "custom": "aside",
}

# 本地网关（无 key 也允许）——只放行明确的本地地址
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}

# 「半截词」判定：以这些字/词收尾的标题一定被切断了
_CUT_TAIL_CHARS = set("的了和与就也还而但把被让从对为地得吗呢吧啊嘛呗哦呀")
_CUT_TAIL_WORDS = ("然后", "因为", "所以", "如果", "但是", "而且", "并且", "其实",
                   "不是", "可以", "这个", "那个", "我们", "你们", "他们")

_SCHEMA_CACHE: dict[str, dict] = {}


# ================================================================ 小工具

def _log(notes: list[str], msg: str, *, verbose: bool = False) -> None:
    """记一条 note；verbose 时同时打到 stderr（stdout 留给流水线进度）。"""
    notes.append(msg)
    if verbose:
        print(f"[llm] {msg}", file=sys.stderr, flush=True)


def estimate_tokens(text: str) -> int:
    """粗估 token：汉字 1 字 ≈ 1 token（上限估计），ASCII 4 字符 ≈ 1 token。"""
    cjk = len(re.findall(r"[\u2e80-\u9fff\u3000-\u303f\uff00-\uffef]", text or ""))
    other = max(0, len(text or "") - cjk)
    return int(cjk + (other + 3) // 4)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _digest(lines: list, style_key: str, title: str) -> str:
    """整稿 hash：句子文本 + 风格 + 原始标题 + prompt 版本 + 当前卡片清单。

    把卡片清单也算进去：cards.py 新增/改名模板后，旧缓存里的 card 名可能已经不存在，
    必须自然失效（cards agent 正在并行加模板，这条是防这个）。
    """
    body = "\n".join(getattr(ln, "text", "") or "" for ln in lines)
    try:
        menu = ",".join(cards.list_templates())
    except Exception:
        menu = ""
    return _sha256(f"v{PROMPT_VERSION}\x00{style_key}\x00{title}\x00{menu}\x00{body}")


def _mask(key: str) -> str:
    if not key:
        return ""
    return key[:4] + "…" + key[-2:] if len(key) > 8 else "…"


def _plain(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "、".join(_plain(v) for v in value if _plain(v))
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


# ================================================================ 配置

def _provider_of(base: str) -> str:
    """从 base URL 认 provider（只用于展示与默认项，不参与逻辑）。"""
    host = (urlparse(base).hostname or "").lower()
    port = urlparse(base).port
    if "openai.azure" in host:
        return "azure-openai"
    if "openai" in host:
        return "openai"
    if "deepseek" in host:
        return "deepseek"
    if "moonshot" in host:
        return "moonshot"
    if "dashscope" in host or "aliyun" in host:
        return "dashscope"
    if "siliconflow" in host:
        return "siliconflow"
    if "ollama" in host or port == 11434:
        return "ollama"
    if host in _LOCAL_HOSTS:
        return "local"
    if "localhost" in host or host.startswith("127.") or host.startswith("192.168."):
        return "local"
    return "custom"


def _endpoint(base: str) -> str:
    """把 base 补成 OpenAI 兼容的 /v1/chat/completions 地址。

    * ``https://api.openai.com/v1``            → ``.../v1/chat/completions``
    * ``https://api.deepseek.com``             → ``.../v1/chat/completions``
    * ``http://127.0.0.1:11434``（Ollama）     → ``.../v1/chat/completions``
    * ``.../chat/completions``（已写全）        → 原样
    """
    b = (base or "").strip().rstrip("/")
    if not b:
        return ""
    if b.endswith("/chat/completions"):
        return b
    if re.search(r"/v\d+$", b):
        return b + "/chat/completions"
    if re.search(r"/v\d+/", b):
        return b.rstrip("/") + "/chat/completions"
    return b + "/v1/chat/completions"


def provider_config(options: dict | None = None) -> dict:
    """解析 LLM 配置：``options["llm"]`` 优先，其次环境变量，最后默认值。

    返回（不含异常）：{ok, provider, model, reason, base, endpoint, api_key,
                      api_key_set, api_key_hint, timeout, json_mode, temperature,
                      source: {base/model/api_key 各自的来源}}
    """
    llm_opt = {}
    if isinstance(options, dict):
        raw = options.get("llm")
        if isinstance(raw, dict):
            llm_opt = raw

    src: dict[str, str] = {}
    base = _plain(llm_opt.get("base") or llm_opt.get("base_url") or "")
    if base:
        src["base"] = "options.llm.base"
    else:
        base = _plain(os.environ.get("KOUBO_LLM_BASE") or "")
        src["base"] = "env KOUBO_LLM_BASE" if base else "default"
    if not base:
        base = DEFAULT_BASE

    model = _plain(llm_opt.get("model") or "")
    if model:
        src["model"] = "options.llm.model"
    else:
        model = _plain(os.environ.get("KOUBO_LLM_MODEL") or "")
        src["model"] = "env KOUBO_LLM_MODEL" if model else "default"
    if not model:
        model = DEFAULT_MODEL

    api_key = _plain(llm_opt.get("api_key") or llm_opt.get("key") or "")
    if api_key:
        src["api_key"] = "options.llm.api_key"
    else:
        api_key = _plain(os.environ.get("KOUBO_LLM_KEY") or "")
        src["api_key"] = "env KOUBO_LLM_KEY" if api_key else "missing"

    local = (urlparse(base).hostname or "") in _LOCAL_HOSTS
    provider = _provider_of(base)

    if not base:
        ok, reason = False, "base 为空"
    elif not model:
        ok, reason = False, "model 为空"
    elif not api_key and not local:
        ok, reason = False, (
            "未配置 api_key（options['llm']['api_key'] 或 KOUBO_LLM_KEY）；"
            "本地网关 127.0.0.1/localhost 可省略 key"
        )
    elif not api_key and local:
        ok, reason = True, "本地网关，未配 key（正常）"
    else:
        ok, reason = True, f"已配置 {provider} / {model}"

    json_mode = _plain(llm_opt.get("json_mode") or os.environ.get("KOUBO_LLM_JSON_MODE") or "auto")
    if json_mode not in ("auto", "on", "off"):
        json_mode = "auto"

    try:
        temperature = float(llm_opt.get("temperature", 0.2))
    except (TypeError, ValueError):
        temperature = 0.2

    return {
        "ok": ok,
        "provider": provider,
        "model": model,
        "reason": reason,
        "base": base,
        "endpoint": _endpoint(base),
        "api_key": api_key,
        "api_key_set": bool(api_key),
        "api_key_hint": _mask(api_key),
        "timeout": float(llm_opt.get("timeout") or 60.0),
        "json_mode": json_mode,
        "temperature": temperature,
        "local": local,
        "source": src,
    }


def available() -> dict:
    """LLM 通道是否可用（给 CLI / 工作台状态灯用，永不抛异常）。"""
    try:
        cfg = provider_config()
        return {"ok": bool(cfg["ok"]), "provider": cfg["provider"],
                "model": cfg["model"], "reason": cfg["reason"]}
    except Exception as exc:      # pragma: no cover - 防御
        return {"ok": False, "provider": "unknown", "model": "",
                "reason": f"配置解析失败：{exc}"}


# ================================================================ 错误

class LLMError(Exception):
    """带 kind 的失败：no_key / timeout / network / http / json / empty / bad_output。"""

    def __init__(self, kind: str, msg: str):
        super().__init__(msg)
        self.kind = kind
        self.msg = msg

    def __str__(self) -> str:      # pragma: no cover
        return f"{self.kind}: {self.msg}"


# ================================================================ HTTP

def _post_json(endpoint: str, payload: dict, headers: dict, timeout: float) -> dict:
    """POST 一个 JSON，返回解析后的 dict。失败一律抛 LLMError（绝不裸抛网络异常）。"""
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        import requests
    except Exception:               # pragma: no cover - requests 没装时走 urllib
        requests = None

    if requests is not None:
        session = requests.Session()
        session.trust_env = False   # 不吃系统 http_proxy，本地 mock / 内网网关不会被劫持
        try:
            resp = session.post(endpoint, data=raw, headers=headers,
                                timeout=(min(10.0, timeout), timeout))
            status, text = resp.status_code, resp.text
        except requests.exceptions.Timeout as exc:
            raise LLMError("timeout", f"请求超时（>{timeout:.1f}s）：{exc}") from exc
        except requests.exceptions.RequestException as exc:
            raise LLMError("network", f"连不上 {endpoint}：{exc}") from exc
        finally:
            session.close()
    else:                            # pragma: no cover
        req = urllib.request.Request(endpoint, data=raw, headers=headers, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as resp:
                status, text = resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            status, text = exc.code, exc.read().decode("utf-8", "replace")
        except (socket.timeout, TimeoutError) as exc:
            raise LLMError("timeout", f"请求超时（>{timeout:.1f}s）：{exc}") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise LLMError("timeout", f"请求超时（>{timeout:.1f}s）") from exc
            raise LLMError("network", f"连不上 {endpoint}：{exc.reason}") from exc
        except OSError as exc:
            raise LLMError("network", f"连不上 {endpoint}：{exc}") from exc

    if status >= 400:
        body = (text or "").strip().replace("\n", " ")
        raise LLMError("http", f"HTTP {status}：{body[:300]}")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMError("json", f"响应不是 JSON（前 200 字）：{(text or '')[:200]}") from exc


def _content_of(resp: dict) -> str:
    """从各家 OpenAI 兼容响应里抠出文本内容。"""
    if not isinstance(resp, dict):
        raise LLMError("bad_output", f"响应不是对象：{str(resp)[:120]}")
    choices = resp.get("choices")
    if isinstance(choices, list) and choices:
        ch = choices[0] or {}
        msg = ch.get("message") if isinstance(ch, dict) else None
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, list):      # 有些网关返回 [{type:text,text:...}]
                content = "".join(
                    (p.get("text") or "") for p in content if isinstance(p, dict)
                )
            if isinstance(content, dict):
                content = json.dumps(content, ensure_ascii=False)
            if isinstance(content, str) and content.strip():
                return content
            tool_calls = msg.get("tool_calls")
            if tool_calls:                     # 兜底：模型走了 tool_call 就给 arguments
                try:
                    return str(tool_calls[0]["function"]["arguments"])
                except Exception:
                    pass
        if isinstance(ch, dict) and isinstance(ch.get("text"), str):   # /v1/completions 风格
            return ch["text"]
    if isinstance(resp.get("response"), str):      # Ollama 原生 /api/chat
        return resp["response"]
    if isinstance(resp.get("message"), dict) and isinstance(resp["message"].get("content"), str):
        return resp["message"]["content"]
    raise LLMError("bad_output", f"响应里找不到 choices[0].message.content：{json.dumps(resp, ensure_ascii=False)[:200]}")


_FENCE_RE = re.compile(r"^\s*```(?:json|JSON)?\s*\n(.*?)\n?\s*```\s*$", re.S)


def _parse_json_object(text: str) -> dict:
    """从模型输出里抠 JSON 对象：去代码围栏 → 直接 loads → 花括号配平截取。"""
    if not isinstance(text, str) or not text.strip():
        raise LLMError("json", "模型返回空内容")
    body = text.strip()
    m = _FENCE_RE.match(body)
    if m:
        body = m.group(1).strip()
    for candidate in (body, body[body.find("{"):] if "{" in body else body):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    # 花括号配平（跳过字符串里的括号与转义）
    start = body.find("{")
    if start < 0:
        raise LLMError("json", f"返回里没有 JSON 对象（前 200 字）：{text[:200]}")
    depth, in_str, esc = 0, False, False
    for i in range(start, len(body)):
        ch = body[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(body[start:i + 1])
                except json.JSONDecodeError as exc:
                    raise LLMError("json", f"JSON 解析失败：{exc}｜片段：{body[start:start + 200]}")
                if isinstance(obj, dict):
                    return obj
                break
    raise LLMError("json", f"没能从返回里取出 JSON 对象（前 200 字）：{text[:200]}")


def _json_mode_unsupported(err: LLMError) -> bool:
    """只有「参数类 4xx 且明确指向 response_format」才值得去掉该字段重试一次。

    401/403/429/5xx 一定不重试：鉴权失败、限流、服务端错误重发都只是浪费配额。
    """
    if err.kind != "http":
        return False
    m = re.match(r"HTTP (\d{3})", err.msg or "")
    status = int(m.group(1)) if m else 0
    if status not in (400, 404, 422):
        return False
    low = (err.msg or "").lower()
    if "response_format" in low or "json_object" in low or "json mode" in low:
        return True
    return any(k in low for k in ("unsupported parameter", "unknown field",
                                  "unrecognized field", "not supported"))




# ================================================================ 卡片清单 / prompt

def _schema(tpl: str) -> dict:
    hit = _SCHEMA_CACHE.get(tpl)
    if hit is None:
        hit = cards.template_schema(tpl)
        _SCHEMA_CACHE[tpl] = hit
    return hit


def _field_brief(field: dict) -> str:
    t = _plain(field.get("type"))
    if t.startswith("list"):
        ex = field.get("example")
        if (isinstance(ex, list) and ex and isinstance(ex[0], dict)) or "{" in t:
            keys = list(ex[0].keys()) if (isinstance(ex, list) and ex and isinstance(ex[0], dict)) else ["value", "label"]
            return f"{field['key']}[{{{','.join(keys)}}}]"
        return f"{field['key']}[]"
    return str(field["key"])


def card_menu(templates: list[str] | None = None) -> str:
    """给模型看的卡片清单（一行一张，只列必填字段，控制成本）。"""
    rows = []
    for tpl in cards.list_templates():
        if templates and tpl not in templates:
            continue
        sch = _schema(tpl)
        req = "、".join(_field_brief(f) for f in sch["required"])
        rows.append(f"{tpl}（{sch.get('cn', '')}；必填 {req}）")
    return "；".join(rows)


SYS_PROMPT = """你是中文口播短视频的「画面与文案理解」助手。看完一段口播稿后，你要逐句决定这句话配哪张卡片、抽哪个关键词作为重点、这句话该去素材库里搜什么画面，并给每一章起一个短标题、给整条视频起一个标题。

只输出一个 JSON 对象。不要 markdown 代码块，不要解释，不要注释。

JSON 结构（字段名必须完全一致）：
{"title": "整条视频标题", "chapter_titles": {"1": "第一章标题", "2": "第二章标题"}, "lines": [{"i": 0, "card": "keypoint", "data": {"text": "..."}, "keyword": "关键词", "emphasis": ["高亮词"], "role": "point", "broll": ["失眠", "枕头"]}]}

硬性规则：
1. lines 必须覆盖给出的每一句，i 就用句号前的编号；一句一条，不要合并、不要漏。
2. card 只能从「可用卡片」里选，data 必须给全该卡的必填字段；这句不值得出卡就填 null。
3. keyword：从这句原文里**原样连续截取**的 2-6 个字，信息量最高的那个；没把握就给 ""。
4. emphasis：最多 2 个，每个都必须是原句里的连续片段（不要改字、不要加标点）。
5. chapter_titles：键用章号（1 开始，与「章节」里给的编号一致），每章 2-8 个字，必须是完整短语，不许是半截词（不能以「的/了/和/就/也/为/把」这类字收尾）。
6. role 只能取：hook / point / example / contrast / steps / quote / warning / data / cta / aside。
7. title：整条视频的标题，不超过 24 个字，要有钩子感（数字、疑问、对比、利益点），不许是半截句。
8. 卡片里的文案尽量用原句里的片段，不要编造数字或事实。
9. broll：这句去**素材库**里搜画面用的检索词，1-3 个，每个 2-6 个汉字。只写具体、看得见、实拍素材真能拍到的**人物 / 物体 / 场景 / 动作**（例：「失眠」「枕头特写」「深夜卧室」「扫码支付」「健身房里练深蹲」→ 缩写为「健身房」「深蹲」）。不要抽象情绪词或概念（「焦虑」「迷茫」「性价比」「效率」），不要整句、不要标点、不要只写一个字、不要写品牌名。与这句台词完全相同的词不要写。这句本来就不适合配实拍画面（纯观点、纯数字、章节过渡）就给 []。"""


PROMPT_LINE_MAX = 200      # 单句进 prompt 最多 200 字（防御：免得一条句把预算吃光）


def _prompt_line(i: int, text: str) -> str:
    body = text if len(text) <= PROMPT_LINE_MAX else text[:PROMPT_LINE_MAX] + "…"
    return f"{i}| {body}"


def _build_user_prompt(lines: list, batches: list[dict], *, style_key: str,
                       title: str, menu: str, chapter_total: int) -> str:
    """拼用户消息：风格 + 原题 + 卡片清单 + 章节范围 + 待处理句子。"""
    idx: set[int] = set()
    ch_rows: list[str] = []
    for item in batches:
        for i in range(item["a"], item["b"] + 1):
            idx.add(i)
        if item.get("chapter") is not None:
            ch_rows.append(f"第{item['chapter'] + 1}章：行 {item['a']}-{item['b']}")
    parts = [
        f"【风格】{style_key}",
        f"【视频原题】{title or '（未提供）'}",
        f"【全稿共 {chapter_total} 章，本批只处理下面列出的章】",
        "【章节】" + ("；".join(ch_rows) if ch_rows else "（本批不要求起章标题）"),
        "【可用卡片】" + menu,
        "【待处理句子】（格式：编号| 原句）",
    ]
    for i in sorted(idx):
        parts.append(_prompt_line(i, lines[i].text))
    return "\n".join(parts)


def _plan_batches(lines: list, ranges: list[tuple[int, int, int]], *, verbose: bool) -> list[list[dict]]:
    """把章节切批：整章进同一批（章标题才准），单批 ≤20 句且 ≤ 字数上限。"""
    budget = MAX_PROMPT_CHARS - 1800      # 预留 system + 卡片清单 + 头部
    batches: list[list[dict]] = []
    cur: list[dict] = []
    used = 0

    def cost(a: int, b: int) -> int:
        return sum(len(lines[i].text) + len(str(i)) + 5 for i in range(a, b + 1))

    for ci, a, b in ranges:
        size = b - a + 1
        c = cost(a, b) + 24
        if size > MAX_BATCH_LINES:                 # 极端长章：切开，本批不请求章标题
            step = MAX_BATCH_LINES
            for s in range(a, b + 1, step):
                e = min(b, s + step - 1)
                if cur and (used + cost(s, e) > budget):
                    batches.append(cur)
                    cur, used = [], 0
                cur.append({"chapter": None, "a": s, "b": e})
                used += cost(s, e)
                if len(cur) >= 4:
                    batches.append(cur)
                    cur, used = [], 0
            continue
        if cur and (sum(it["b"] - it["a"] + 1 for it in cur) + size > MAX_BATCH_LINES
                    or used + c > budget):
            batches.append(cur)
            cur, used = [], 0
        cur.append({"chapter": ci, "a": a, "b": b})
        used += c
    if cur:
        batches.append(cur)
    if not batches:
        batches = [[{"chapter": None, "a": 0, "b": len(lines) - 1}]]
    return batches


# ================================================================ 校验

def _as_str(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return "、".join(_plain(v) for v in value if _plain(v))
    return _plain(value)


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    if isinstance(value, str):
        parts = [p.strip(" 、,，;；。") for p in re.split(r"[、,，;；\n]+", value)]
        return [p for p in parts if p]
    return [value]


def _list_kind(field: dict) -> str:
    ex = field.get("example")
    if isinstance(ex, list) and ex and isinstance(ex[0], dict):
        return "dict"
    if "{" in _plain(field.get("type")):
        return "dict"
    return "str"


def _item_keys(field: dict) -> list[str]:
    ex = field.get("example")
    if isinstance(ex, list) and ex and isinstance(ex[0], dict):
        return list(ex[0].keys())
    return ["value", "label"]


def sanitize_card(card: Any, data: Any) -> tuple[str | None, dict, list[str]]:
    """把模型给的 (card, data) 洗成渲染层能吃的 (card|None, data, problems)。"""
    problems: list[str] = []
    name = _plain(card).strip().strip("`\"'")
    if not name or name.lower() in ("null", "none", "无"):
        return None, {}, []
    if name not in cards.list_templates():
        low = name.lower().replace(" ", "").replace("-", "_")
        if low in cards.list_templates():
            name = low
        else:
            return None, {}, [f"卡片名 {card!r} 不在 list_templates() 里"]
    sch = _schema(name)
    allowed = {f["key"] for f in sch["required"]} | {f["key"] for f in sch["optional"]}
    raw = data if isinstance(data, dict) else {}
    if not raw and data not in (None, "", {}):
        problems.append(f"data 不是对象（{type(data).__name__}）")

    clean: dict[str, Any] = {}
    dropped: list[str] = []
    for field in sch["required"] + sch["optional"]:
        key = field["key"]
        if key not in raw:
            continue
        val = raw[key]
        if val is None or val == "" or val == [] or val == {}:
            continue
        kind = _plain(field.get("type"))
        if kind.startswith("list"):
            items = _as_list(val)
            if _list_kind(field) == "dict":
                sub = _item_keys(field)
                out_items = []
                for it in items:
                    if isinstance(it, dict):
                        kept = {k: _as_str(v) for k, v in it.items() if k in sub and _as_str(v)}
                        if kept:
                            out_items.append(kept)
                    else:
                        s = _as_str(it)
                        if s:
                            out_items.append({sub[0]: s, **({sub[1]: ""} if len(sub) > 1 else {})})
                items = out_items
            else:
                items = [s for s in (_as_str(x) for x in items) if s]
            if items:
                clean[key] = items
        elif kind == "enum":
            val_s = _as_str(val)
            values = field.get("values") or []
            if val_s in values:
                clean[key] = val_s
            elif field.get("default") is not None:
                clean[key] = field["default"]
        else:
            s = _as_str(val)
            if s:
                clean[key] = s
    for key in raw:
        if key not in allowed:
            dropped.append(str(key))
    if dropped:
        problems.append(f"丢弃未知字段 {','.join(dropped[:4])}")

    missing = [f["key"] for f in sch["required"] if not clean.get(f["key"])]
    if missing:
        return None, {}, [f"缺必填字段 {','.join(missing)}"]
    validate_problems = cards.validate(name, clean)
    hard = [p for p in validate_problems if not p.startswith("未知 key")]
    if hard:
        return None, {}, [f"cards.validate 不通过：{'；'.join(hard)}"]
    return name, clean, problems


def _valid_keyword(raw: Any, text: str) -> str:
    kw = _plain(raw).strip().strip("`\"'“”‘’")
    kw = re.sub(r"\s+", "", kw)
    kw = kw.strip("，,。！？!?；;：:、（）()《》【】[]")
    if not kw or len(kw) < 2 or len(kw) > 6:
        return ""
    return kw if kw in text else ""


def _valid_emphasis(raw: Any, text: str) -> list[str]:
    out: list[str] = []
    for item in _as_list(raw)[:6]:
        w = _plain(item).strip().strip("`\"'“”‘’")
        w = w.strip("，,。！？!?；;：:、（）()《》【】[]")
        if not w or len(w) < 2 or len(w) > 8:
            continue
        if w not in text or w in out:
            continue
        out.append(w)
    out.sort(key=lambda w: text.find(w))
    return out[:2]


def _valid_role(raw: Any, fallback: str) -> str:
    role = _plain(raw).strip().lower()
    role = _ROLE_ALIAS.get(role, role)
    return role if role in ROLES else (fallback if fallback in ROLES else "point")


def _valid_chapter_title(raw: Any) -> tuple[str, str]:
    """返回 (标题, 弃用原因)；标题合法时原因是空串。"""
    t = _plain(raw).strip().strip("`\"'“”‘’")
    t = re.sub(r"^第[一二三四五六七八九十\d]{1,3}[章节段]\s*[：:、.\-]?\s*", "", t)
    t = t.strip("，,。！？!?；;：:、（）()《》【】[]…—- ")
    t = re.sub(r"\s+", "", t)
    if not t:
        return "", "空标题"
    if re.fullmatch(r"[\d一二三四五六七八九十]+", t):
        return "", f"只有章号「{t}」"
    if len(t) < 2:
        return "", f"太短「{t}」"
    if len(t) > 8:
        return "", f"超过 8 字「{t}」"
    if re.search(r"[，。！？!?；;：:、\n]", t):
        return "", f"含标点「{t}」"
    if t[-1] in _CUT_TAIL_CHARS:
        return "", f"以「{t[-1]}」收尾，像半截词「{t}」"
    if any(t.endswith(w) for w in _CUT_TAIL_WORDS):
        return "", f"以虚词收尾，像半截词「{t}」"
    return t, ""


def _valid_title(raw: Any, *, limit: int = 24) -> tuple[str, str]:
    t = _plain(raw).strip().strip("`\"'“”‘’")
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return "", "空标题"
    if len(t) > limit:
        return "", f"超过 {limit} 字（{len(t)}）"
    if len(t) < 4:
        return "", f"太短（{len(t)} 字）"
    return t, ""


# ================================================================ B-roll 检索词
#
# 目标：``stock.match(query)`` 只吃「台词文本」，词面重叠是它唯一的信息来源。
# 让 LLM 顺带把「这句去素材库搜什么画面」写出来（broll），配镜就从"词面碰运气"
# 变成"按语义找 B-roll"。同一个请求里多要一个字段，不额外发请求。

# 太泛的词：搜出来全是万金油素材（或压根不是画面），一律拒
_BROLL_BAN = {
    "这个", "那个", "这些", "那些", "这样", "那样", "这种", "那种", "什么", "怎么",
    "我们", "你们", "他们", "就是", "然后", "因为", "所以", "但是", "其实", "如果",
    "可以", "不是", "没有", "一点", "一下", "真的", "非常", "特别", "而且", "或者",
    "只是", "不过", "觉得", "知道", "时候", "自己", "大家", "一样", "东西", "事情",
    "问题", "视频", "素材", "内容", "画面", "台词", "文案", "成片", "工作台",
    # 抽象情绪/概念词：搜素材只会搜出一堆氛围空镜，不如给 [] 让下游出卡片
    "焦虑", "迷茫", "效率", "成长", "认知", "价值", "思维", "逻辑", "意义", "情绪",
    "心态", "方法", "思路", "干货", "本质", "规律", "趋势", "赛道", "内卷", "氛围",
}

# 文案词 → 素材库里的画面词（同义词 / 上位词 / 具体化）。
# 顺序有意义：越具体的分类放越前面，前面的命中优先占满 3 个名额。
# 键是台词触发词（子串匹配），值是检索词（每个 2-6 字，必须能被 stock 的 tag 命中）。
_BROLL_RULES: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
    # —— 睡眠 / 床品（带货稿的高频主体，最具体，放最前）
    (("记忆棉", "零压", "床垫"), ("记忆棉", "枕头")),
    (("枕套",), ("枕套", "枕头")),
    (("枕头", "枕"), ("枕头", "床上")),
    (("颈椎", "脖子", "侧睡", "落枕"), ("脖子", "枕头")),
    (("被子", "盖被"), ("被子", "床上")),
    (("卧室", "关灯", "房间里"), ("卧室", "床上")),
    (("失眠", "睡不着", "睡过头", "睡眠", "半夜", "深夜", "熬夜", "早醒", "醒来",
      "起床", "早起", "早上", "睡"), ("睡觉", "床上")),
    (("闹钟",), ("闹钟", "早起")),
    # —— 剪辑 / 口播工作流
    (("口播", "出镜", "镜头前"), ("人像", "镜头")),
    (("配音", "录音", "干声", "TTS"), ("人像", "说话")),
    (("剪辑", "剪映", "剪字幕", "卡点", "渲染", "出片"), ("电脑", "键盘")),
    (("代码", "命令", "脚本", "自动化", "模板"), ("代码", "键盘")),
    (("字幕", "逐词", "高亮"), ("屏幕", "文字")),
    (("写稿", "写字", "笔记", "稿子", "文案"), ("笔记", "写字")),
    (("封面", "标题", "三版"), ("手机", "屏幕")),
    (("平台", "发布", "上传"), ("手机",)),
    (("工作台", "评论区", "留言", "链接"), ("手机",)),
    (("时间", "分钟", "小时", "秒"), ("时钟", "时间")),
    # —— 带货 / 价格 / 库存
    (("价格", "价钱", "便宜", "贵", "打折", "性价比", "原价", "块钱", "块"), ("价格", "钞票")),
    (("库存", "囤", "拍完", "抢", "秒杀"), ("库存", "仓库")),
    (("快递", "发货", "包裹", "包装"), ("快递", "包装")),
    (("小孩", "宝宝", "孩子", "宠物", "猫", "狗"), ("小孩", "宠物")),
    (("机洗", "拆洗", "洗", "汗"), ("洗衣机",)),
    # —— 通用生活场景
    (("咖啡", "提神"), ("咖啡", "咖啡杯")),
    (("健身", "运动", "跑步", "锻炼", "哑铃"), ("健身", "运动")),
    (("书", "阅读", "学习"), ("阅读", "书架")),
    (("电脑", "手机", "屏幕", "键盘"), ("电脑", "屏幕")),
    (("会议", "办公室", "同事", "上班"), ("办公室", "会议")),
    (("城市", "通勤", "地铁"), ("城市", "通勤")),
    (("日落", "海边", "森林", "公园", "户外", "太阳"), ("自然", "户外")),
    (("做饭", "吃饭", "厨房", "美食"), ("做饭", "厨房")),
    (("支付", "扫码", "付款", "工资", "钱"), ("钞票", "支付")),
]


def _norm_cn(text: str) -> str:
    """只留汉字：用于「与台词完全相同」的比较（标点/空格不算差别）。"""
    return re.sub(r"[^\u4e00-\u9fff]+", "", text or "")


def _broll_item_ok(word: str, text_norm: str) -> tuple[bool, str]:
    """单个检索词是否合格。返回 (合格?, 不合格原因)。"""
    if not word:
        return False, "为空"
    if not re.fullmatch(r"[\u4e00-\u9fff]+", word):
        return False, "含非中文/标点，是句子不是检索词"
    if len(word) < BROLL_MIN_LEN:
        return False, "只有 1 个字，搜不出画面"
    if len(word) > BROLL_MAX_LEN:
        return False, f"超过 {BROLL_MAX_LEN} 个字（{len(word)}）"
    if word in _BROLL_BAN:
        return False, "太泛，检索无意义"
    if text_norm and word == text_norm:
        return False, "与台词完全相同（等于抄一遍）"
    return True, ""


def _valid_broll(raw: Any, text: str) -> tuple[list[str], list[str]]:
    """校验模型给的 broll：**逐项丢弃**，返回 (留用项, 丢弃原因)。

    合格条件：数组、每项是 2-6 个汉字、不是停用词/太泛词、不与台词完全相同；
    超过 :data:`BROLL_MAX` 项只留前几个。整项不是数组 → 全部丢弃。
    """
    text_norm = _norm_cn(text)
    if isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return [], [f"broll 不是数组（{type(raw).__name__}），整项丢弃"]
    kept: list[str] = []
    reasons: list[str] = []
    for n, x in enumerate(items, 1):
        if not isinstance(x, str):
            reasons.append(f"broll 第 {n} 项不是字符串（{type(x).__name__}）")
            continue
        word = re.sub(r"\s+", "", x).strip("`\"'“”‘’")
        ok, why = _broll_item_ok(word, text_norm)
        if not ok:
            reasons.append(f"broll {word!r} {why}")
            continue
        if word in kept:
            continue
        kept.append(word)
    if len(items) > BROLL_MAX:
        reasons.append(f"broll 给了 {len(items)} 项（上限 {BROLL_MAX}），只留前 {BROLL_MAX} 个")
    if not kept and items and not reasons:
        reasons.append("broll 全是重复项，已清空")
    return kept[:BROLL_MAX], reasons


def _lexicon_broll_hits(text: str, *, limit: int) -> list[str]:
    """台词里直接出现的素材库内容词（长的优先，被更长命中词包含的短词丢掉）。"""
    try:
        from . import stock
        lexicon = list(getattr(stock, "CONTENT_LEXICON", []) or [])
    except Exception:                   # pragma: no cover - stock 不可用时的极简兜底
        lexicon = ["睡觉", "枕头", "床", "电脑", "手机", "咖啡", "代码", "屏幕"]
    words = [w for w in lexicon if isinstance(w, str) and BROLL_MIN_LEN <= len(w) <= BROLL_MAX_LEN]
    words.sort(key=lambda w: (-len(w), w))
    out: list[str] = []
    for w in words:
        if w not in text:
            continue
        if any(w != o and w in o for o in out):
            continue
        out.append(w)
        if len(out) >= limit:
            break
    return out


def broll_from_text(text: str, *, limit: int = BROLL_MAX) -> list[str]:
    """规则兜底：从台词抽「素材库里搜得到」的画面词（无 key / LLM 失败时用）。

    做法：先取台词里直接出现的 ``stock.CONTENT_LEXICON`` 内容词（保留原词，
    命中率最高），再用 :data:`_BROLL_RULES` 的同义词表把「失眠 → 睡觉/床」
    这类语义关系补上；最后每个词都过和模型输出同一套校验（2-6 汉字、
    非停用词、不与台词完全相同），所以**规则结果和 LLM 结果同构**。

    >>> broll_from_text("因为它真的会让你睡过头。")
    ['睡觉', '床']
    >>> broll_from_text("这个枕头，我劝你先别买。")
    ['枕头', '床']
    """
    raw = "" if text is None else str(text)
    raw = raw.strip()
    if not raw:
        return []
    text_norm = _norm_cn(raw)
    out: list[str] = []
    for w in _lexicon_broll_hits(raw, limit=limit):
        ok, _ = _broll_item_ok(w, text_norm)
        if ok and w not in out:
            out.append(w)
    for triggers, terms in _BROLL_RULES:
        if len(out) >= limit:
            break
        if not any(t in raw for t in triggers):
            continue
        for w in terms:
            if w in out:
                continue
            ok, _ = _broll_item_ok(w, text_norm)
            if ok:
                out.append(w)
            if len(out) >= limit:
                break
    return out[:limit]


def _broll_map(lines: list, per_line: dict[int, dict]) -> dict[int, list[str]]:
    """全句覆盖的 broll 表：有 LLM 结果的句子用结果（含模型明确给的空数组），其余用规则。"""
    out: dict[int, list[str]] = {}
    for i, ln in enumerate(lines):
        out[i] = broll_from_text(getattr(ln, "text", "") or "")
    for i, entry in per_line.items():
        if 0 <= i < len(lines) and "broll" in entry:
            out[i] = list(entry.get("broll") or [])
    return out


# ================================================================ 缓存

def _cache_file(cache_path: str | Path) -> Path:
    p = Path(cache_path)
    if p.is_dir() or str(cache_path).endswith(os.sep):
        return p / "llm_cache.json"
    return p


def _cache_read(cache_path: str | Path | None, digest: str) -> dict | None:
    if not cache_path:
        return None
    path = _cache_file(cache_path)
    try:
        if not path.exists():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("version") != CACHE_VERSION:
        return None
    if payload.get("digest") != digest:
        return None
    return payload


def _cache_write(cache_path: str | Path | None, digest: str, *, cfg: dict, result: dict) -> None:
    if not cache_path:
        return
    path = _cache_file(cache_path)
    payload = {
        "version": CACHE_VERSION,
        "digest": digest,
        "prompt_version": PROMPT_VERSION,
        "created": datetime.now().isoformat(timespec="seconds"),
        "provider": cfg.get("provider", ""),
        "model": cfg.get("model", ""),
        "lines": result.get("lines", []),
        "chapter_titles": {str(k): v for k, v in (result.get("chapter_titles") or {}).items()},
        "title": result.get("title", ""),
        "broll": {str(k): v for k, v in (result.get("broll") or {}).items()},
        "notes": list(result.get("notes") or [])[-20:],
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


# ================================================================ 主流程

def _empty(source: str = "rules", notes: list[str] | None = None, *,
           broll: dict[int, list[str]] | None = None) -> dict:
    """空结果（降级用）。``lines`` 恒为空（老契约不变），``broll`` 仍给全句覆盖。"""
    return {"source": source, "lines": [], "chapter_titles": {},
            "title": "", "broll": dict(broll or {}), "notes": list(notes or [])}


def _chapter_ranges(lines: list) -> list[tuple[int, int, int]]:
    """章节 → (chapter_index, 首句 i, 末句 i)，索引与 visuals.split_chapters 一致（0 基）。"""
    try:
        from . import visuals
        chapters = visuals.split_chapters(lines)
    except Exception:
        return [(0, 0, len(lines) - 1)]
    idx_of = {id(ln): i for i, ln in enumerate(lines)}
    out: list[tuple[int, int, int]] = []
    for ch in chapters:
        ids = [idx_of[id(ln)] for ln in ch.lines if id(ln) in idx_of]
        if ids:
            out.append((int(getattr(ch, "index", len(out))), min(ids), max(ids)))
    return out or [(0, 0, len(lines) - 1)]


def _chat(cfg: dict, messages: list[dict], *, timeout: float, max_tokens: int,
          notes: list[str], verbose: bool) -> dict:
    """发一次 chat completion；provider 不认 response_format 时自动重试一次。"""
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    payload: dict[str, Any] = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": float(cfg.get("temperature", 0.2)),
        "max_tokens": int(max_tokens),
        "stream": False,
    }
    use_json = cfg.get("json_mode") in ("auto", "on")
    if use_json:
        payload["response_format"] = {"type": "json_object"}
    try:
        return _post_json(cfg["endpoint"], payload, headers, timeout)
    except LLMError as exc:
        if not (use_json and _json_mode_unsupported(exc)):
            raise
        _log(notes, f"provider 不认 response_format（{exc.msg[:80]}），去掉后重试", verbose=verbose)
    payload.pop("response_format", None)
    return _post_json(cfg["endpoint"], payload, headers, timeout)


def _merge_line(target: dict[int, dict], item: dict, line: Any, notes: list[str],
                *, verbose: bool) -> None:
    """校验单句结果并写进 target[i]（重复 i 以先到的为准）。"""
    idx = item.get("i", item.get("index"))
    try:
        i = int(idx)
    except (TypeError, ValueError):
        _log(notes, f"丢弃：i={idx!r} 不是编号", verbose=verbose)
        return
    if not (0 <= i < 10 ** 6) or i in target:
        return
    text = getattr(line, "text", "") or ""
    kind = getattr(line, "kind", "body") or "body"
    fallback = {"hook": "hook", "cta": "cta"}.get(kind, "point")
    entry: dict[str, Any] = {"i": i, "card": None, "data": {}, "keyword": "",
                             "emphasis": [], "role": _valid_role(item.get("role"), fallback)}

    card, data, problems = sanitize_card(item.get("card"), item.get("data"))
    for p in problems:
        _log(notes, f"第 {i + 1} 句：{p}（卡片已丢弃）", verbose=verbose)
    if card:
        entry["card"], entry["data"] = card, data

    kw_raw = item.get("keyword")
    kw = _valid_keyword(kw_raw, text)
    if kw:
        entry["keyword"] = kw
    elif _plain(kw_raw):
        _log(notes, f"第 {i + 1} 句：keyword {_plain(kw_raw)!r} 不是原文里 2-6 字的连续片段，已丢弃",
             verbose=verbose)

    emph = _valid_emphasis(item.get("emphasis"), text)
    entry["emphasis"] = emph
    raw_emph = _as_list(item.get("emphasis"))
    if raw_emph and not emph:
        _log(notes, f"第 {i + 1} 句：emphasis 不在原文里，已丢弃", verbose=verbose)
    elif len(raw_emph) > 2:
        _log(notes, f"第 {i + 1} 句：emphasis 超过 2 个，只留前 2 个", verbose=verbose)

    # broll：模型给了就逐项校验（全非法 → []，尊重模型的"这句没画面"）；
    # 没给（旧模型 / 旧 prompt / 旧缓存）不算失败，按句用规则兜底。
    if "broll" in item:
        broll, why = _valid_broll(item.get("broll"), text)
        entry["broll"] = broll
        entry["_broll_from"] = "llm"
        for w in why:
            _log(notes, f"第 {i + 1} 句：{w}", verbose=verbose)
        if not broll:
            _log(notes, f"第 {i + 1} 句：broll 全部不合格，置空（这句不配实拍素材）", verbose=verbose)
    else:
        entry["broll"] = broll_from_text(text)
        entry["_broll_from"] = "rule"
        entry["_broll_missing"] = True

    if entry["card"] or entry["keyword"] or entry["emphasis"] or entry["broll"]:
        target[i] = entry


def enrich(lines: list, *, style_key: str = "knowledge", title: str = "",
           options: dict | None = None, cache_path: str | None = None,
           timeout: float = 60.0) -> dict:
    """给整条稿子做一次「理解」：卡片 / 关键词 / 强调 / 角色 / 章标题 / 视频标题 / B-roll 检索词。

    契约：**永不抛异常**。任何失败都返回 ``source="rules"`` + ``lines=[]``，
    调用方照旧走 ``visuals.pick_card``。返回值：
        {"source": "llm"|"rules"|"cache",
         "lines": [{"i", "card", "data", "keyword", "emphasis", "role", "broll"}],
         "chapter_titles": {chapter_index: "标题"},   # 键 0 基，与 visuals 的 Chapter.index 对齐
         "title": str,
         "broll": {line_index: ["检索词", ...]},      # 全句覆盖（llm 部分 + 规则兜底），见下
         "notes": [str]}

    ``lines`` 仍是「至少一个字段可用」的句子（老调用方按 ``by_i`` 查即可）；
    ``broll`` 表则**每一句都有**：LLM 给了合法 broll 就用 LLM 的（含模型明确给的空数组），
    没给（旧模型 / 旧缓存）或这句根本没被 LLM 覆盖 → 用 ``broll_from_text`` 规则兜底。
    因此 ``source="rules"`` 时 ``lines=[]``（老契约不变）但 ``broll`` 依然可用 ——
    接线后 LLM 分支和规则分支取 broll 的写法完全一致。
    """
    try:
        return _enrich(lines, style_key=style_key, title=title, options=options or {},
                       cache_path=cache_path, timeout=timeout)
    except Exception as exc:                       # 最后一道保险：绝不拖垮渲染
        broll: dict[int, list[str]] = {}
        try:
            broll = {i: broll_from_text(getattr(ln, "text", "") or "")
                     for i, ln in enumerate(list(lines or []))}
        except Exception:
            pass
        return _empty("rules", [f"未预期的内部错误，已降级规则：{type(exc).__name__}: {exc}"],
                      broll=broll)


def _enrich(lines: list, *, style_key: str, title: str, options: dict,
            cache_path: str | None, timeout: float) -> dict:
    t0 = time.time()
    notes: list[str] = []
    llm_opt = options.get("llm") if isinstance(options.get("llm"), dict) else {}
    verbose = bool(llm_opt.get("verbose") or options.get("verbose")
                   or os.environ.get("KOUBO_LLM_DEBUG"))
    lines = list(lines or [])
    if not lines:
        return _empty("rules", ["没有句子，无需理解"])

    cfg = provider_config(options)
    digest = _digest(lines, style_key, title)

    # ---- 1) 缓存：命中就直接返回，一个字节都不发
    cached = _cache_read(cache_path, digest)
    if cached:
        chapter_titles = {}
        for k, v in (cached.get("chapter_titles") or {}).items():
            try:
                chapter_titles[int(k)] = v
            except (TypeError, ValueError):
                continue
        cached_lines = [x for x in (cached.get("lines") or []) if isinstance(x, dict)]
        # 旧缓存（本模块 v2 之前的 payload）没有 broll：按句用规则补，仍然算命中
        n_filled = 0
        for entry in cached_lines:
            if "broll" not in entry:
                try:
                    idx = int(entry.get("i"))
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(lines):
                    entry["broll"] = broll_from_text(getattr(lines[idx], "text", "") or "")
                    n_filled += 1
        broll = _broll_map(lines, {int(x.get("i")): x for x in cached_lines
                                   if isinstance(x.get("i"), int)})
        raw_map = cached.get("broll")
        if isinstance(raw_map, dict):
            for k, v in raw_map.items():
                try:
                    idx = int(k)
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(lines) and isinstance(v, list):
                    broll[idx] = [str(s) for s in v if isinstance(s, str) and s]
        _log(notes, f"缓存命中（{_cache_file(cache_path).name}，digest {digest[:10]}…），未发请求",
             verbose=verbose)
        if n_filled:
            _log(notes, f"缓存里 {n_filled} 句没有 broll（旧缓存），已用规则 broll 补齐",
                 verbose=verbose)
        return {"source": "cache", "lines": cached_lines,
                "chapter_titles": chapter_titles,
                "title": _plain(cached.get("title")), "broll": broll, "notes": notes}

    # ---- 2) 没有可用通道 → 规则（lines 仍为空，但 broll 全句覆盖）
    if not cfg["ok"]:
        _log(notes, f"LLM 未启用：{cfg['reason']}", verbose=verbose)
        return _empty("rules", notes, broll=_broll_map(lines, {}))

    ranges = _chapter_ranges(lines)
    menu = card_menu(llm_opt.get("templates") if isinstance(llm_opt.get("templates"), list) else None)
    batches = _plan_batches(lines, ranges, verbose=verbose)
    chapter_total = len(ranges)

    if any(len(l.text) > PROMPT_LINE_MAX for l in lines):
        _log(notes, f"有句子超过 {PROMPT_LINE_MAX} 字，进 prompt 时已截断（校验仍用全文）",
             verbose=verbose)

    per_line: dict[int, dict] = {}
    chapter_titles: dict[int, str] = {}
    video_title = ""
    ok_batches = 0
    first_error: str | None = None
    max_tokens_cap = int(llm_opt.get("max_tokens") or 0)

    for bi, batch in enumerate(batches):
        span = [i for it in batch for i in range(it["a"], it["b"] + 1)]
        user = _build_user_prompt(lines, batch, style_key=style_key, title=title,
                                  menu=menu, chapter_total=chapter_total)
        messages = [{"role": "system", "content": SYS_PROMPT},
                    {"role": "user", "content": user}]
        chars = len(SYS_PROMPT) + len(user)
        mt = max_tokens_cap or min(MAX_OUT_TOKENS, OUT_TOKENS_PER_LINE * len(span) + 260)
        _log(notes, f"批 {bi + 1}/{len(batches)}：{len(span)} 句，prompt {chars} 字 "
                    f"≈ {estimate_tokens(messages[0]['content']) + estimate_tokens(user)} tokens，"
                    f"max_tokens={mt}", verbose=verbose)
        if chars > MAX_PROMPT_CHARS:
            _log(notes, f"批 {bi + 1} prompt {chars} 字超过上限 {MAX_PROMPT_CHARS}，已跳过（不应发生）",
                 verbose=verbose)
            continue
        try:
            resp = _chat(cfg, messages, timeout=timeout, max_tokens=mt,
                         notes=notes, verbose=verbose)
            obj = _parse_json_object(_content_of(resp))
        except LLMError as exc:
            first_error = first_error or f"{exc.kind}: {exc.msg}"
            _log(notes, f"批 {bi + 1} 失败（{exc.kind}）：{exc.msg[:160]}", verbose=verbose)
            continue

        # ---- 句子
        raw_lines = obj.get("lines")
        if isinstance(raw_lines, dict):
            raw_lines = [raw_lines]
        if not isinstance(raw_lines, list):
            _log(notes, "返回里没有 lines 数组", verbose=verbose)
            raw_lines = []
        by_i = {i: lines[i] for i in span}
        for item in raw_lines:
            if not isinstance(item, dict):
                continue
            try:
                i = int(item.get("i", item.get("index")))
            except (TypeError, ValueError):
                continue
            if i not in by_i:
                _log(notes, f"丢弃 out-of-range 的 i={i}", verbose=verbose)
                continue
            _merge_line(per_line, item, by_i[i], notes, verbose=verbose)

        # ---- 章节标题（只收本批完整覆盖的章）
        raw_ch = obj.get("chapter_titles")
        if isinstance(raw_ch, list):        # 有的模型返回数组
            raw_ch = {str(k + 1): v for k, v in enumerate(raw_ch)}
        if isinstance(raw_ch, dict):
            allow = {it["chapter"] for it in batch if it.get("chapter") is not None}
            for key, val in raw_ch.items():
                num = re.search(r"\d+", _plain(key))
                if not num:
                    continue
                idx = int(num.group(0)) - 1     # 模型看到的是 1 基章号
                if idx not in allow or idx in chapter_titles:
                    continue
                t, why = _valid_chapter_title(val)
                if t:
                    chapter_titles[idx] = t
                elif _plain(val):
                    _log(notes, f"第 {idx + 1} 章标题 {_plain(val)!r} 不采用：{why}", verbose=verbose)
        # ---- 视频标题
        if not video_title:
            t, why = _valid_title(obj.get("title"), limit=int(llm_opt.get("title_limit") or 24))
            if t:
                video_title = t
            elif _plain(obj.get("title")):
                _log(notes, f"视频标题 {_plain(obj.get('title'))!r} 不采用：{why}", verbose=verbose)
        ok_batches += 1

    if not per_line and not chapter_titles and not video_title:
        detail = f"（首个错误：{first_error}）" if first_error else ""
        _log(notes, f"LLM 没给出可用结果，降级规则{detail}", verbose=verbose)
        return _empty("rules", notes, broll=_broll_map(lines, {}))

    if ok_batches < len(batches):
        _log(notes, f"{len(batches) - ok_batches}/{len(batches)} 批失败，其余结果照用", verbose=verbose)

    # broll 全句覆盖：LLM 合法项优先，缺口用规则补（旧模型 / 没覆盖到的句子）
    broll = _broll_map(lines, per_line)
    n_missing = sum(1 for e in per_line.values() if e.pop("_broll_missing", False))
    for e in per_line.values():
        e.pop("_broll_from", None)
    if n_missing:
        _log(notes, f"{n_missing} 句返回里没有 broll 字段（旧模型/旧 prompt），已用规则 broll 兜底",
             verbose=verbose)
    empty_broll = sum(1 for v in broll.values() if not v)
    if empty_broll:
        _log(notes, f"{empty_broll}/{len(lines)} 句没有可用 broll（抽象句不硬编画面）", verbose=verbose)

    out = {
        "source": "llm",
        "lines": [per_line[i] for i in sorted(per_line)],
        "chapter_titles": dict(sorted(chapter_titles.items())),
        "title": video_title,
        "broll": dict(sorted(broll.items())),
        "notes": notes,
    }
    elapsed = time.time() - t0
    _log(notes, f"完成：{len(per_line)}/{len(lines)} 句、{len(chapter_titles)} 章标题，"
                f"耗时 {elapsed:.2f}s，来源 {cfg['provider']}/{cfg['model']}", verbose=verbose)
    _cache_write(cache_path, digest, cfg=cfg, result=out)
    return out


# ================================================================ 自检（本地 mock，不碰外网）

_MOCK_FIXTURE = [
    "剪辑不是手艺，是可以被代码化的流程。",
    "我用一套模板，把一条片子的制作时间从三小时压到八分钟。",
    "第一，写稿。先定一句话结论，再展开三条理由。",
    "第二，配音。用 TTS 直接出干声，语速控制在每秒四到五个字。",
    "第三，字幕。词级时间戳对齐，读到哪个词哪个词亮。",
    "最后一步，出片。一条命令渲染 1080x1920 的竖屏成片。",
]

_MOCK_TITLE = "剪辑自动化：三小时压到八分钟"


def _mock_lines(texts: list[str]):
    from .models import Line
    out, t = [], 0.0
    for i, s in enumerate(texts):
        dur = max(1.2, len(s) / 4.6 + 0.4)
        kind = "hook" if i == 0 else ("cta" if i == len(texts) - 1 and "关注" in s else "body")
        out.append(Line(text=s, start=round(t, 2), end=round(t + dur, 2), kind=kind))
        t += dur + 0.18
    return out


def _mock_keyword(text: str) -> str:
    """从原句里抠一个 2-4 字的连续片段（模拟模型输出，保证一定合法）。"""
    for m in re.finditer(r"[\u4e00-\u9fa5]{4}", text):
        return m.group(0)[:3]
    for m in re.finditer(r"[\u4e00-\u9fa5]{3}", text):
        return m.group(0)
    return ""


def _card_for(i: int, text: str, kw: str) -> tuple[str | None, dict]:
    """轮换几种卡，覆盖 str / list[str] / list[{...}] / enum 各种 schema。"""
    pool = ["keypoint", "metric", "stat", "bullets", "quote", "title"]
    card = pool[i % len(pool)]
    if card == "keypoint":
        return card, {"kicker": "要点", "text": text, "accent_word": kw}
    if card == "metric":
        return card, {"value": "8", "unit": "分钟", "label": "一条片子的制作时间", "kicker": "实测"}
    if card == "stat":
        return card, {"items": [{"value": "3", "label": "小时"}, {"value": "8", "label": "分钟"}]}
    if card == "bullets":
        return card, {"kicker": "三步走", "items": [kw, "字幕对齐", "一句命令出片"]}
    if card == "quote":
        return card, {"text": text, "who": "口播工坊"}
    return card, {"title": text, "kicker": "口播 · 干货"}


class _MockState:
    """mock 服务的共享状态：场景、请求记录、原始响应。"""

    def __init__(self) -> None:
        self.scenario = "ok"
        self.requests: list[dict] = []
        self.last_raw = ""
        self.payload_override: dict | None = None
        self.sleep = 0.0
        self.reject_json_mode = False
        self.wrap_fence = False


def _make_handler(state: _MockState):
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):        # 静音
            pass

        def _send(self, status: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                body = {"_unparsed": raw[:200].decode("utf-8", "replace")}
            state.requests.append({
                "path": self.path,
                "headers": {k: ("Bearer ***" if k.lower() == "authorization" else v)
                            for k, v in self.headers.items()},
                "body": body,
                "raw_bytes": len(raw),
            })
            sc = state.scenario

            if state.reject_json_mode and "response_format" in raw.decode("utf-8", "replace"):
                payload = {"error": {"message": "response_format is not supported by this model",
                                     "type": "invalid_request_error"}}
                state.last_raw = json.dumps(payload)
                self._send(400, state.last_raw.encode(), "application/json")
                return
            if sc == "401":
                payload = {"error": {"message": "Invalid API key", "type": "invalid_request_error"}}
                state.last_raw = json.dumps(payload)
                self._send(401, state.last_raw.encode(), "application/json")
                return
            if sc == "slow":
                time.sleep(state.sleep or 3.0)
                payload = {"choices": [{"message": {"content": json.dumps(
                    state.payload_override or {"lines": []}, ensure_ascii=False)}}]}
                state.last_raw = json.dumps(payload, ensure_ascii=False)
                self._send(200, state.last_raw.encode())
                return
            if sc == "nonjson":
                state.last_raw = "抱歉，这段稿子我暂时无法处理。请稍后再试。"
                self._send(200, state.last_raw.encode(), "text/plain; charset=utf-8")
                return

            # ok / badcard / partial：内容由场景决定，句子来自请求体
            user = ""
            for m in body.get("messages", []) or []:
                if isinstance(m, dict) and m.get("role") == "user":
                    user = m.get("content") or ""
            if state.payload_override is not None:
                content_obj = state.payload_override
            else:
                content_obj = _auto_payload(user, sc)
            content = json.dumps(content_obj, ensure_ascii=False)
            if state.wrap_fence:          # 模拟"模型贴心地加了 ```json 围栏"
                content = "```json\n" + content + "\n```"
            payload = {"id": "chatcmpl-mock", "object": "chat.completion", "model": body.get("model", ""),
                       "choices": [{"index": 0, "finish_reason": "stop",
                                    "message": {"role": "assistant", "content": content}}],
                       "usage": {"prompt_tokens": estimate_tokens(user),
                                 "completion_tokens": estimate_tokens(content)}}
            state.last_raw = json.dumps(payload, ensure_ascii=False)
            self._send(200, state.last_raw.encode())

        def do_GET(self):
            self._send(200, b'{"ok":true}', "application/json")

    return Handler


def _mock_broll(text: str, n: int = 0) -> list[str]:
    """模拟模型给的 broll：用规则抽词再换两种"模型风格"（缩写/加形容词）。"""
    terms = broll_from_text(text)
    if not terms:
        return []
    if n % 3 == 1:
        terms = [t + "特写" for t in terms[:1]] + terms[1:]
    return [t for t in terms if len(t) <= BROLL_MAX_LEN][:2]


def _auto_payload(user: str, scenario: str) -> dict:
    """从 prompt 里的 "编号| 原句" 行重建一份"模型输出"，供各场景复用。"""
    pairs = [(int(a), b) for a, b in re.findall(r"^(\d+)\| (.+)$", user, re.M)]
    chapters = [int(n) for n in re.findall(r"第(\d+)章：行", user)]
    titles = ["剪辑自动化流程", "把字幕变成资产", "三条硬规矩", "一条命令出片"]
    body = []
    for n, (i, text) in enumerate(pairs):
        kw = _mock_keyword(text)
        if scenario == "badcard":
            body.append({"i": i, "card": "no-such-card", "data": {"x": 1},
                         "keyword": "不存在的词", "emphasis": ["也不存在"], "role": "point",
                         "broll": ["这个", "东西"]})
            continue
        if scenario == "partial":
            if n == 0:
                body.append({"i": i, "card": "no-such-card", "data": {},
                             "keyword": kw, "emphasis": [kw], "role": "hook",
                             "broll": _mock_broll(text, n)})
            elif n == 1:
                body.append({"i": i, "card": "stat", "data": {}, "keyword": kw,
                             "emphasis": [kw], "role": "data", "broll": _mock_broll(text, n)})
            elif n == 2:
                body.append({"i": i, "card": "keypoint", "data": {"text": text},
                             "keyword": "这个词不存在", "emphasis": ["这句话里也没有"], "role": "steps",
                             "broll": ["这个", "东西", "视频"]})
            else:
                card, data = _card_for(n, text, kw)
                body.append({"i": i, "card": card, "data": data,
                             "keyword": kw, "emphasis": [kw], "role": "point",
                             "broll": _mock_broll(text, n)})
            continue
        card, data = _card_for(n, text, kw)
        body.append({"i": i, "card": card, "data": data, "keyword": kw,
                     "emphasis": [kw], "role": "point", "broll": _mock_broll(text, n)})
    ch = {str(k): titles[(k - 1) % len(titles)] for k in chapters}
    if scenario == "partial":
        # 第 1 章给合格标题，第 2 章给超长标题（必须被丢掉）
        ch = {str(k): ("三条硬规矩" if k % 2 else "这一个章标题明显太长了超过八字")
              for k in chapters}
    if scenario == "badcard":
        ch = {str(k): "以的" for k in chapters}
        return {"title": "", "chapter_titles": ch, "lines": body}
    return {"title": _MOCK_TITLE, "chapter_titles": ch, "lines": body}


class _MockServer:
    """127.0.0.1 随机端口上的假 OpenAI 兼容服务（只给自检用）。"""

    def __init__(self) -> None:
        from http.server import ThreadingHTTPServer
        self.state = _MockState()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def start(self) -> None:
        import threading
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass

    def reset(self, scenario: str, *, payload: dict | None = None, sleep: float = 0.0) -> None:
        self.state.scenario = scenario
        self.state.requests = []
        self.state.last_raw = ""
        self.state.payload_override = payload
        self.state.sleep = sleep
        self.state.reject_json_mode = False
        self.state.wrap_fence = False

    @property
    def count(self) -> int:
        return len(self.state.requests)


def _dump(dir_: Path, name: str, obj: Any) -> str:
    path = dir_ / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


_PARTIAL_FIXTURE = [
    "第一条，先定一句话结论，别急着写细节。",
    "第二条，配音的时候把语速放慢百分之十。",
    "第三条，字幕必须做到词级对齐才好看。",
    "第四条，卡片只留一张，多了观众会分心。",
    "我试过三套模板，最后还是回到最简单的那套。",
    "因为观众只记得住一句结论，记不住五个要点。",
    "所以每一章只讲一件事，讲到透为止。",
    "最后提醒一句，封面比标题更重要。",
]

# v3 prompt（本轮加 broll 之前）system prompt 的字数 / token 估算，用来算成本增量。
# 来源：git show HEAD:koubo/llm.py 里 SYS_PROMPT 实测 813 字、estimate_tokens 513。
_PROMPT_CHARS_V3 = 813
_PROMPT_TOKENS_V3 = 513

# broll 脏数据自检：每句给一种坏法，期望「逐项丢弃」后的结果
_BROLL_DIRTY_FIXTURE = [
    "半夜翻来覆去睡不着，只能数羊。",          # broll 是字符串不是数组 → []
    "第二天起床，枕头上一股汗味。",              # 5 项 + 1 个单字 → 只留 3 个
    "我换了三个枕头才找到合适的。",              # 单字「枕」→ []
    "记忆棉的支撑力确实比普通海绵好。",          # 超长 → []
    "枕套要选凉的，才不闷汗。",                  # 全是停用词/太泛 → []
    "枕头，我劝你先别买。",                      # 抄台词 + 标点 → []
    "枕套凉一点，睡着舒服。",                    # 混着来 → 留 2 个
]
_BROLL_DIRTY_EXPECT: dict[int, list[str]] = {
    0: [],
    1: ["枕头", "床上", "早起"],
    2: [],
    3: [],
    4: [],
    5: [],
    6: ["枕套", "枕头特写"],
}

_BROLL_STOCK_MIN_RATE = 0.80     # 22 号自检的命中率下限（只用 broll 词查 stock）
_BROLL_STOCK_MIN_ITEMS = 20      # 素材库至少这么多条才算有效验证


def _broll_stock_report(out: Path) -> dict:
    """验证 3：只用 broll 词当 query 调 ``stock.match()``，统计能不能真配到画面。

    素材库用仓库自带的 ``assets/stock/test/``（27 个素材、16 个目录），
    两个示例稿各有 8-9 句，规则模式（无 key）就能跑，不需要任何外网。
    """
    report: dict = {"ok": False, "hit_rate": 0.0, "summary": "", "examples": [],
                    "threshold": _BROLL_STOCK_MIN_RATE}
    try:
        from . import script as script_mod
        from . import stock
    except Exception as exc:                     # pragma: no cover
        report.update({"ok": True, "summary": f"stock/script 不可用，跳过：{exc}"})
        return report
    stock_dir = Path(config.ROOT) / "assets" / "stock" / "test"
    ex_dir = Path(config.ROOT) / "examples"
    files = [ex_dir / "01-koubo.txt", ex_dir / "03-sales.txt"]
    if not stock_dir.is_dir() or not all(f.is_file() for f in files):
        report.update({"ok": True, "summary": "assets/stock/test 或 examples 缺失，跳过这项"})
        return report
    t0 = time.time()
    index = stock.scan([str(stock_dir)])
    total = hits = 0
    for f in files:
        try:
            parsed = script_mod.parse(f.read_text(encoding="utf-8"))
        except Exception as exc:                 # pragma: no cover
            report["examples"].append({"file": f.name, "error": str(exc), "lines": []})
            continue
        rows = []
        for i, ln in enumerate(parsed.lines):
            terms = broll_from_text(ln.text)
            if not terms:
                rows.append({"i": i, "text": ln.text, "broll": [], "hit": False,
                             "match": None, "note": "抽象句，规则不给检索词"})
                continue
            query = " ".join(terms)
            m = stock.match(query, index)
            m916 = stock.match(query, index, aspect="9:16")
            total += 1
            if m:
                hits += 1
            rows.append({
                "i": i, "text": ln.text, "broll": terms, "query": query,
                "hit": bool(m),
                "match": None if not m else {
                    "rel": m["rel"], "score": m["score"],
                    "tags": [t for t in m["tags"] if t in query or t in terms][:6]
                            or m["tags"][:6],
                    "reason": m["reason"]},
                "match_9_16": None if not m916 else {
                    "rel": m916["rel"], "score": m916["score"]},
            })
        report["examples"].append({"file": f.name, "title": parsed.title,
                                   "lines": rows, "hits": sum(1 for r in rows if r["hit"]),
                                   "with_broll": sum(1 for r in rows if r["broll"])})
    report["hit_rate"] = round(hits / total, 3) if total else 0.0
    report["hits"] = hits
    report["queries"] = total
    report["items"] = len(index.get("items") or [])
    report["elapsed_s"] = round(time.time() - t0, 2)
    missed = [f"{e['file']}#{r['i'] + 1}" for e in report["examples"]
              for r in e["lines"] if r["broll"] and not r["hit"]]
    report["missed"] = missed
    report["ok"] = (report["items"] >= _BROLL_STOCK_MIN_ITEMS and total > 0
                    and report["hit_rate"] >= _BROLL_STOCK_MIN_RATE)
    parts = [f"{e['file']} {e['hits']}/{e['with_broll']}" for e in report["examples"]]
    report["summary"] = (f"素材库 {report['items']} 条；" + "、".join(parts)
                         + f" → 合计 {hits}/{total} = {report['hit_rate']:.0%}"
                         + (f"；未命中 {','.join(missed)}" if missed else "；全部命中"))
    return report


def _detail(notes: list[str]) -> str:
    """表格 detail 列：优先展示最后一条（通常就是失败原因）。"""
    return notes[-1] if notes else ""


def selftest(*, out_dir: str | Path | None = None) -> int:
    """一条命令跑完 mock 链路 + 5 类失败 + 缓存 + 校验降级，打印表格。"""
    out = Path(out_dir or SELFTEST_DIR)
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.json"):
        try:
            f.unlink()
        except OSError:
            pass

    saved_env = {k: os.environ.pop(k) for k in
                 ("KOUBO_LLM_BASE", "KOUBO_LLM_KEY", "KOUBO_LLM_MODEL", "KOUBO_LLM_JSON_MODE")
                 if k in os.environ}
    server = _MockServer()
    server.start()
    rows: list[dict] = []
    stock_info: dict = {"hit_rate": None, "items": None, "summary": ""}
    lines = _mock_lines(_MOCK_FIXTURE)
    texts = [ln.text for ln in lines]
    n_chapters = len(_chapter_ranges(lines))
    ok_cache = out / "cache_ok.json"
    hit_cache = out / "cache_hit.json"
    for f in (ok_cache, hit_cache):
        if f.exists():
            f.unlink()

    def opts(**kw) -> dict:
        # 带一个假 key：顺便验证 Authorization 头格式（mock 不校验）
        base = {"base": server.base, "model": "mock-model-1", "api_key": "sk-mock-000000"}
        base.update(kw)
        return {"llm": base}

    def row(name: str, expect: str, got: str, ok: bool, detail: str = "", reqs: int = 0) -> None:
        rows.append({"scenario": name, "expect": expect, "got": got,
                     "requests": reqs, "ok": bool(ok), "detail": detail})

    try:
        # ---------- 0. 无 key（外网 base）：必须不发请求、直接 rules
        server.reset("ok")
        res = enrich(lines, style_key="knowledge", title="测试稿",
                     options={"llm": {"base": "https://api.openai.com/v1",
                                      "model": "gpt-4o-mini"}}, timeout=5.0)
        cfg_nokey = provider_config({"llm": {"base": "https://api.openai.com/v1",
                                             "model": "gpt-4o-mini"}})
        _dump(out, "scenario_no_key.json", {
            "available": available() | {"_note": "环境已清空 KOUBO_LLM_*"},
            "provider_config": {k: v for k, v in cfg_nokey.items() if k != "api_key"},
            "result": res})
        ok = (not cfg_nokey["ok"] and res["source"] == "rules" and res["lines"] == []
              and res["chapter_titles"] == {} and server.count == 0)
        row("无 key（外网 base）", "rules / 0 请求", res["source"], ok,
            f"provider.ok={cfg_nokey['ok']}，请求数 {server.count}；{_detail(res['notes'])[:52]}",
            server.count)

        # ---------- 1. 完整链路：请求体格式 + 解析 + 校验
        server.reset("ok")
        t0 = time.time()
        res = enrich(lines, style_key="knowledge", title="测试稿", options=opts(),
                     cache_path=str(ok_cache), timeout=10.0)
        elapsed = time.time() - t0
        req = server.state.requests[0] if server.state.requests else {}
        body = req.get("body") or {}
        msgs = body.get("messages") or []
        sys_txt = msgs[0].get("content", "") if len(msgs) > 0 else ""
        user_txt = msgs[1].get("content", "") if len(msgs) > 1 else ""
        prompt_chars = len(sys_txt) + len(user_txt)
        fmt_ok = bool(
            body.get("model") == "mock-model-1"
            and isinstance(msgs, list) and len(msgs) == 2
            and msgs[0].get("role") == "system" and msgs[1].get("role") == "user"
            and body.get("stream") is False
            and isinstance(body.get("temperature"), float)
            and body.get("response_format", {}).get("type") == "json_object"
            and req.get("path") == "/v1/chat/completions"
            and req.get("headers", {}).get("Authorization") == "Bearer ***"
        )
        cards_ok = kw_ok = emph_ok = True
        for it in res["lines"]:
            if it["card"] and (it["card"] not in cards.list_templates()
                               or cards.validate(it["card"], it["data"])):
                cards_ok = False
            if it["keyword"] and not (2 <= len(it["keyword"]) <= 6
                                      and it["keyword"] in texts[it["i"]]):
                kw_ok = False
            if len(it["emphasis"]) > 2 or any(e not in texts[it["i"]] for e in it["emphasis"]):
                emph_ok = False
        ch_ok = bool(res["chapter_titles"]) and all(
            isinstance(k, int) and 0 <= k < n_chapters and 2 <= len(v) <= 8
            for k, v in res["chapter_titles"].items())
        title_ok = bool(res["title"]) and len(res["title"]) <= 24
        cost_ok = prompt_chars <= MAX_PROMPT_CHARS
        n_ok = len(res["lines"]) == len(lines) and all(it["card"] for it in res["lines"])
        good = (res["source"] == "llm" and n_ok and cards_ok and kw_ok and emph_ok
                and ch_ok and title_ok and fmt_ok and cost_ok)
        _dump(out, "scenario_ok.request.json", {
            "path": req.get("path"), "headers": req.get("headers"), "body": body,
            "prompt_chars": prompt_chars,
            "prompt_tokens_est": estimate_tokens(sys_txt) + estimate_tokens(user_txt),
            "max_tokens": body.get("max_tokens")})
        _dump(out, "scenario_ok.response.json", json.loads(server.state.last_raw or "{}"))
        _dump(out, "scenario_ok.result.json", res)
        row("完整链路（mock ok）", "llm / 字段全合法", res["source"], good,
            f"{len(res['lines'])}/{len(lines)} 句；章标题 {res['chapter_titles']}；"
            f"视频标题 {res['title']!r}；prompt {prompt_chars} 字 ≈"
            f"{estimate_tokens(sys_txt) + estimate_tokens(user_txt)} tokens；"
            f"请求体 {'OK' if fmt_ok else 'BAD'}；{elapsed:.2f}s", server.count)

        # ---------- 2. 401
        server.reset("401")
        res = enrich(lines, style_key="knowledge", title="测试稿", options=opts(), timeout=5.0)
        _dump(out, "scenario_401.json", {"result": res, "response_raw": server.state.last_raw})
        ok = res["source"] == "rules" and res["lines"] == [] and server.count == 1
        row("401 鉴权失败", "rules / 只 1 次请求", res["source"], ok,
            f"{_detail(res['notes'])[:58]}", server.count)

        # ---------- 3. 超时
        server.reset("slow", sleep=3.0)
        t0 = time.time()
        res = enrich(lines, style_key="knowledge", title="测试稿", options=opts(), timeout=0.9)
        elapsed = time.time() - t0
        _dump(out, "scenario_timeout.json", {"result": res, "client_timeout": 0.9,
                                             "server_sleep": 3.0, "elapsed": round(elapsed, 2)})
        ok = res["source"] == "rules" and res["lines"] == [] and elapsed < 2.5
        row("超时（server 3s / client 0.9s）", "rules / <2.5s 返回", res["source"], ok,
            f"{elapsed:.2f}s 返回；{_detail(res['notes'])[:52]}", server.count)

        # ---------- 4. 非 JSON 回复
        server.reset("nonjson")
        res = enrich(lines, style_key="knowledge", title="测试稿", options=opts(), timeout=5.0)
        _dump(out, "scenario_nonjson.json", {"result": res, "response_raw": server.state.last_raw})
        ok = res["source"] == "rules" and res["lines"] == []
        row("非 JSON 回复", "rules / 不抛异常", res["source"], ok,
            _detail(res["notes"])[:72], server.count)

        # ---------- 5. JSON 里 card 名不存在 / 全部字段非法 → rules
        server.reset("badcard")
        res = enrich(lines, style_key="knowledge", title="测试稿", options=opts(), timeout=5.0)
        _dump(out, "scenario_badcard.json", {
            "result": res, "response_raw": json.loads(server.state.last_raw or "{}")})
        ok = (res["source"] == "rules" and res["lines"] == []
              and res["chapter_titles"] == {} and res["title"] == "")
        row("返回值全非法（card 名不存在）", "rules / lines=[]", res["source"], ok,
            f"notes {len(res['notes'])} 条，例：{_detail(res['notes'])[:56]}", server.count)

        # ---------- 6. 部分非法 → 局部降级（丢 card 保 keyword）
        plines = _mock_lines(_PARTIAL_FIXTURE)
        server.reset("partial")
        res = enrich(plines, style_key="knowledge", title="测试稿", options=opts(), timeout=5.0)
        by_i = {it["i"]: it for it in res["lines"]}
        ok = (res["source"] == "llm"
              and by_i.get(0, {}).get("card") is None and bool(by_i.get(0, {}).get("keyword"))
              and by_i.get(1, {}).get("card") is None and bool(by_i.get(1, {}).get("keyword"))
              and by_i.get(2, {}).get("card") == "keypoint"
              and not by_i.get(2, {}).get("keyword")
              and len(res["chapter_titles"]) >= 1
              and len(res["chapter_titles"]) < len(_chapter_ranges(plines)))
        _dump(out, "scenario_partial.json", {
            "fixture": _PARTIAL_FIXTURE, "result": res,
            "response_raw": json.loads(server.state.last_raw or "{}")})
        row("部分非法（丢卡保词 / 丢词保卡）", "llm / 逐条降级", res["source"], ok,
            f"第1句 card=None kw={by_i.get(0, {}).get('keyword')!r}；"
            f"第2句 card=None kw={by_i.get(1, {}).get('keyword')!r}；"
            f"第3句 card={by_i.get(2, {}).get('card')} kw={by_i.get(2, {}).get('keyword')!r}；"
            f"章标题 {res['chapter_titles']}", server.count)

        # ---------- 7. 缓存命中：第二次不发请求
        if hit_cache.exists():
            hit_cache.unlink()
        server.reset("ok")
        first = enrich(lines, style_key="knowledge", title="测试稿", options=opts(),
                       cache_path=str(hit_cache), timeout=10.0)
        n_after_first = server.count
        second = enrich(lines, style_key="knowledge", title="测试稿", options=opts(),
                        cache_path=str(hit_cache), timeout=10.0)
        ok = (first["source"] == "llm" and second["source"] == "cache"
              and server.count == n_after_first
              and second["lines"] == first["lines"]
              and second["chapter_titles"] == first["chapter_titles"])
        _dump(out, "scenario_cache.json", {
            "first_source": first["source"], "second_source": second["source"],
            "requests_after_first": n_after_first, "requests_after_second": server.count,
            "cache_body": json.loads(hit_cache.read_text(encoding="utf-8")),
            "second_result": second})
        row("缓存命中", "cache / 0 新请求", second["source"], ok,
            f"首次 {n_after_first} 请求 → 第二次仍 {server.count} 请求；"
            f"{_detail(second['notes'])[:44]}", server.count - n_after_first)

        # ---------- 8. 稿子变了 → 缓存失效（重新请求）
        changed = _mock_lines(_MOCK_FIXTURE[:3] + ["这里换了一句完全不同的内容。"])
        res = enrich(changed, style_key="knowledge", title="测试稿", options=opts(),
                     cache_path=str(hit_cache), timeout=10.0)
        ok = res["source"] == "llm" and server.count > n_after_first
        row("稿子改动 → 缓存失效", "llm / 新请求", res["source"], ok,
            f"新请求 {server.count - n_after_first} 次", server.count - n_after_first)

        # ---------- 9. 长稿分批：每批 ≤20 句、每批 prompt ≤6000 字
        many = _mock_lines([f"这是第{i + 1}句用来测试分批的稿子，内容各不相同。" for i in range(45)])
        server.reset("ok")
        res = enrich(many, style_key="news", title="长稿", options=opts(), timeout=10.0)
        reqs = server.state.requests
        per_batch_lines, prompt_chars = [], []
        for r in reqs:
            m = r["body"].get("messages") or []
            u = m[1].get("content", "") if len(m) > 1 else ""
            s_ = m[0].get("content", "") if m else ""
            per_batch_lines.append(len(re.findall(r"^\d+\| ", u, re.M)))
            prompt_chars.append(len(s_) + len(u))
        ok = (res["source"] == "llm" and len(reqs) >= 2
              and all(n <= MAX_BATCH_LINES for n in per_batch_lines)
              and all(c <= MAX_PROMPT_CHARS for c in prompt_chars)
              and len(res["lines"]) == 45)
        _dump(out, "scenario_batch.json", {
            "n_lines": len(many), "requests": len(reqs),
            "lines_per_batch": per_batch_lines, "prompt_chars": prompt_chars,
            "result_lines": len(res["lines"]), "notes": res["notes"]})
        row("长稿分批（45 句）", "≥2 批 / ≤20 句 / ≤6000 字", f"{len(reqs)} 批", ok,
            f"每批句数 {per_batch_lines}；prompt 字数 {prompt_chars}；结果 {len(res['lines'])} 句",
            server.count)

        # ---------- 10. 本地网关无 key：应当可用
        server.reset("ok")
        cfg_local = provider_config({"llm": {"base": server.base, "model": "mock-model-1"}})
        res = enrich(lines, style_key="knowledge", title="测试稿",
                     options={"llm": {"base": server.base, "model": "mock-model-1"}}, timeout=10.0)
        ok = bool(cfg_local["ok"]) and res["source"] == "llm"
        row("本地网关免 key（127.0.0.1）", "ok=True / llm", f"ok={cfg_local['ok']}·{res['source']}", ok,
            "本地地址允许无 key，正常出结果", server.count)

        # ---------- 11. provider 不认 response_format → 自动去头重试
        server.reset("ok")
        server.state.reject_json_mode = True
        res = enrich(lines, style_key="knowledge", title="测试稿", options=opts(), timeout=5.0)
        ok = (res["source"] == "llm" and server.count == 2
              and any("response_format" in n for n in res["notes"]))
        _dump(out, "scenario_json_mode_retry.json", {
            "result": res, "requests": server.count,
            "request_bodies": [r["body"] for r in server.state.requests]})
        row("不认 response_format → 重试", "llm / 2 次请求", res["source"], ok,
            f"请求 {server.count} 次（第 1 次 400，去掉 response_format 后成功）", server.count)

        # ---------- 12. 参数排序：out-of-range 的 i 被丢弃
        server.reset("ok")
        payload = {"title": "", "chapter_titles": {},
                   "lines": [{"i": 999, "card": "keypoint", "data": {"text": "越界"}, "keyword": "越界"}]}
        server.state.payload_override = payload
        res = enrich(lines, style_key="knowledge", title="测试稿", options=opts(), timeout=5.0)
        ok = res["source"] == "rules" and res["lines"] == []
        row("越界 i（999）", "rules / 丢弃", res["source"], ok,
            _detail(res["notes"])[:64], server.count)

        # ---------- 13. 模型给 ```json 围栏 / 前后夹白话 → 仍能解析
        server.reset("ok")
        server.state.wrap_fence = True
        res_fence = enrich(lines, style_key="knowledge", title="测试稿", options=opts(), timeout=5.0)
        inner = json.dumps(_auto_payload("0| 只有一句。", "ok"), ensure_ascii=False)
        parsed_prose = _parse_json_object("好的，结果如下：\n" + inner + "\n以上。")
        ok = (res_fence["source"] == "llm" and bool(res_fence["lines"])
              and "lines" in parsed_prose)
        _dump(out, "scenario_parse_tolerance.json", {
            "fenced_full_chain": {"source": res_fence["source"],
                                  "lines": len(res_fence["lines"])},
            "prose_wrapped": {"ok": "lines" in parsed_prose,
                              "lines": len(parsed_prose.get("lines") or [])}})
        row("解析容错（代码围栏 / 夹白话）", "llm / 都能取出 JSON", res_fence["source"], ok,
            f"围栏包裹后仍出 {len(res_fence['lines'])} 句；夹白话也能解析", server.count)

        # ---------- 14. 脏输入不抛异常（空句 / 缺字段对象 / 缓存目录不可写）
        server.reset("ok")
        class _Slim:                      # 只有 text，没有 kind/hints 的"半个 Line"
            def __init__(self, t):
                self.text = t
        dirty = [_Slim("剪辑不是手艺，是可以被代码化的流程。"), _Slim(""), _Slim("第二句正常内容。")]
        res = enrich(dirty, style_key="knowledge", title="测试稿", options=opts(),
                     cache_path="/dev/null/nope/cache.json", timeout=5.0)
        ok = res["source"] in ("llm", "rules") and isinstance(res["lines"], list)
        _dump(out, "scenario_dirty_input.json", {"result": res, "cache_path": "/dev/null/nope/cache.json"})
        row("脏输入（空句/半个 Line/坏缓存路径）", "不抛异常", res["source"], ok,
            f"{len(res['lines'])} 句可用；缓存写失败被吞掉", server.count)

        # ---------- 15. base 归一化 / provider 识别 / 配置优先级（纯离线，不发请求）
        cases = [
            ("https://api.openai.com/v1", "openai", "https://api.openai.com/v1/chat/completions"),
            ("https://api.deepseek.com", "deepseek", "https://api.deepseek.com/v1/chat/completions"),
            ("http://127.0.0.1:11434", "ollama", "http://127.0.0.1:11434/v1/chat/completions"),
            ("http://127.0.0.1:8080/v1/", "local", "http://127.0.0.1:8080/v1/chat/completions"),
            ("https://gw.example.com/openai/v1", "custom",
             "https://gw.example.com/openai/v1/chat/completions"),
            ("https://api.openai.com/v1/chat/completions", "openai",
             "https://api.openai.com/v1/chat/completions"),
        ]
        norm = []
        for base, want_p, want_e in cases:
            c = provider_config({"llm": {"base": base, "model": "m", "api_key": "k"}})
            norm.append({"base": base, "provider": c["provider"], "endpoint": c["endpoint"],
                         "ok": c["provider"] == want_p and c["endpoint"] == want_e})
        os.environ["KOUBO_LLM_MODEL"] = "env-model"
        os.environ["KOUBO_LLM_BASE"] = "https://api.deepseek.com/v1"
        env_cfg = provider_config()
        opt_cfg = provider_config({"llm": {"model": "opt-model", "api_key": "k"}})
        del os.environ["KOUBO_LLM_MODEL"]
        del os.environ["KOUBO_LLM_BASE"]
        ok = (all(x["ok"] for x in norm) and not env_cfg["ok"]
              and env_cfg["model"] == "env-model" and opt_cfg["model"] == "opt-model"
              and opt_cfg["base"] == "https://api.deepseek.com/v1")
        _dump(out, "scenario_config_matrix.json", {"endpoint_normalization": norm,
                                                   "env_only": {k: v for k, v in env_cfg.items()
                                                                if k != "api_key"},
                                                   "options_win": {k: v for k, v in opt_cfg.items()
                                                                   if k != "api_key"}})
        row("base 归一化 / 配置优先级", "6 条 base 全对 / options 压 env", "ok" if ok else "no", ok,
            "openai·deepseek·ollama·local·custom·写全路径；options.llm.model 压过 KOUBO_LLM_MODEL",
            0)

        # ---------- 16. 卡片 data 强转（enum / list[str] / list[{...}] / 未知字段 / 缺必填）
        raw_cases = [
            ("title", {"title": "测试标题", "align": "center", "bogus": 1}, True),
            ("title", {"title": "测试标题", "align": "middle"}, True),      # 非法 enum → 丢字段
            ("stat", {"items": "3、8"}, True),                              # 字符串 → items[{value,label}]
            ("proscons", {"left_label": "不值", "left": "贵,慢", "right_label": "值", "right": ["快"]}, True),
            ("timeline", {"items": [{"time": "07:40", "text": "写完稿"},
                                    {"time": "08:00", "text": "导出"}]}, True),
            ("tagcloud", {"items": ["完播率", "钩子", "字幕"]}, True),
            ("chapter", {"no": "02", "title": "把字幕变资产", "total": 5}, True),
            ("bignum-bg", {"text": "127", "align": "left"}, True),
            ("keypoint", {}, False),                                        # 缺必填
            ("no-such-card", {"x": 1}, False),                              # 卡片名不存在
            ("stat", {"items": []}, False),                                  # 必填为空
        ]
        results = []
        for card, data, want_ok in raw_cases:
            got_card, got_data, probs = sanitize_card(card, data)
            ok_case = bool(got_card) == want_ok
            if got_card:
                ok_case = ok_case and not cards.validate(got_card, got_data)
            results.append({"in_card": card, "in_data": data, "ok": ok_case,
                            "out_card": got_card, "out_data": got_data, "problems": probs})
        coerced_stat = next(r for r in results if r["in_card"] == "stat" and r["ok"]
                            and r["out_card"] == "stat")
        ok = (all(r["ok"] for r in results)
              and coerced_stat["out_data"]["items"][0] == {"value": "3", "label": ""}
              and next(r for r in results if r["in_card"] == "proscons")["out_data"]["left"]
              == ["贵", "慢"])
        _dump(out, "scenario_schema_coerce.json", {"cases": results})
        row("data 强转 / 必填校验（11 例）", "该成的成、该丢的丢", "ok" if ok else "no", ok,
            "stat.items 字符串→[{value,label}]；proscons 逗号串→list；非法 enum 丢字段；"
            "缺必填/未知卡→None", 0)

        # ---------- 17. broll 正常命中：同一个请求里多要一个字段，每句都合法
        server.reset("ok")
        broll_cache = out / "cache_broll_ok.json"
        if broll_cache.exists():
            broll_cache.unlink()
        res = enrich(lines, style_key="knowledge", title="测试稿", options=opts(),
                     cache_path=str(broll_cache), timeout=10.0)
        req = server.state.requests[0] if server.state.requests else {}
        body = req.get("body") or {}
        msgs = body.get("messages") or []
        sys_txt = msgs[0].get("content", "") if msgs else ""
        user_txt = msgs[1].get("content", "") if len(msgs) > 1 else ""
        prompt_chars = len(sys_txt) + len(user_txt)
        by_i = {it["i"]: it for it in res["lines"]}
        problems = []
        for i, ln in enumerate(lines):
            terms = (by_i.get(i) or {}).get("broll")
            if not isinstance(terms, list) or not (1 <= len(terms) <= BROLL_MAX):
                problems.append(f"第{i + 1}句 broll={terms!r}")
                continue
            for w in terms:
                good, why = _broll_item_ok(w, _norm_cn(ln.text))
                if not good:
                    problems.append(f"第{i + 1}句 {w!r} {why}")
            if res["broll"].get(i) != terms:
                problems.append(f"第{i + 1}句 lines.broll 与 res['broll'] 不一致")
        sys_ok = ("broll" in sys_txt) and ("素材库" in sys_txt)
        b17_requests = server.count
        ok = (res["source"] == "llm" and not problems and sys_ok and b17_requests == 1
              and set(res["broll"]) == set(range(len(lines))))
        _dump(out, "scenario_broll_ok.json", {
            "system_prompt_chars": len(sys_txt), "prompt_chars": prompt_chars,
            "system_prompt_tokens_est": estimate_tokens(sys_txt),
            "max_tokens": body.get("max_tokens"), "requests": server.count,
            "lines": res["lines"], "broll": {str(k): v for k, v in res["broll"].items()},
            "problems": problems,
            "system_prompt_has_broll_spec": sys_ok})
        row("broll 正常命中（同一请求）", "llm / 每句 1-3 个合法词", res["source"], ok,
            "；".join(f"{i}:{'/'.join(v)}" for i, v in list(res["broll"].items())[:4])
            + (f"；{len(problems)} 个问题" if problems else ""), server.count)

        # ---------- 18. broll 脏数据：字符串 / 5 项 / 单字 / 超长 / 停用词 / 抄台词 / 混着来
        dlines = _mock_lines(_BROLL_DIRTY_FIXTURE)
        dirty_payload = {
            "title": "脏 broll 稿",
            "chapter_titles": {"1": "枕头怎么挑"},
            "lines": [
                {"i": 0, "card": "keypoint", "data": {"text": dlines[0].text},
                 "broll": "失眠、枕头"},
                {"i": 1, "card": "keypoint", "data": {"text": dlines[1].text},
                 "broll": ["枕头", "床上", "早起", "汗", "卧室"]},
                {"i": 2, "card": "keypoint", "data": {"text": dlines[2].text},
                 "broll": ["枕"]},
                {"i": 3, "card": "keypoint", "data": {"text": dlines[3].text},
                 "broll": ["记忆棉的支撑力确实很好"]},
                {"i": 4, "card": "keypoint", "data": {"text": dlines[4].text},
                 "broll": ["这个", "东西", "焦虑"]},
                {"i": 5, "card": "keypoint", "data": {"text": dlines[5].text},
                 "broll": ["枕头，我劝你先别买"]},
                {"i": 6, "card": "keypoint", "data": {"text": dlines[6].text},
                 "broll": ["枕套", "这个", "枕头特写", "一条特别长的检索关键词"]},
            ],
        }
        server.reset("ok", payload=dirty_payload)
        res = enrich(dlines, style_key="knowledge", title="脏 broll 稿", options=opts(), timeout=5.0)
        got = {it["i"]: it["broll"] for it in res["lines"]}
        broll_notes = [n for n in res["notes"] if "broll" in n]
        ok = (res["source"] == "llm" and got == _BROLL_DIRTY_EXPECT
              and len(broll_notes) >= 8 and len(res["lines"]) == len(dlines))
        _dump(out, "scenario_broll_dirty.json", {
            "fixture": _BROLL_DIRTY_FIXTURE, "input": dirty_payload["lines"],
            "expect": {str(k): v for k, v in _BROLL_DIRTY_EXPECT.items()},
            "got": {str(k): v for k, v in got.items()},
            "broll_notes": broll_notes, "result": res})
        row("broll 脏数据逐项丢弃（7 例）", "llm / 该留的留该丢的丢", res["source"], ok,
            f"得到 { {k: v for k, v in got.items()} }；丢弃原因 note {len(broll_notes)} 条", server.count)

        # ---------- 19. 返回里完全没有 broll（旧模型 / 旧 prompt）→ 规则兜底，仍算 llm
        nofield = {"title": "旧模型稿", "chapter_titles": {"1": "旧模型章标题"},
                   "lines": [{"i": i, "card": "keypoint", "data": {"text": ln.text},
                              "keyword": _mock_keyword(ln.text), "emphasis": [], "role": "point"}
                             for i, ln in enumerate(lines)]}
        server.reset("ok", payload=nofield)
        res = enrich(lines, style_key="knowledge", title="旧模型稿", options=opts(), timeout=5.0)
        want = {i: broll_from_text(ln.text) for i, ln in enumerate(lines)}
        got = {it["i"]: it["broll"] for it in res["lines"]}
        ok = (res["source"] == "llm" and got == want
              and res["broll"] == want
              and any("没有 broll 字段" in n for n in res["notes"]))
        _dump(out, "scenario_broll_missing_field.json", {
            "result": res, "expect": {str(k): v for k, v in want.items()},
            "response_raw": json.loads(server.state.last_raw or "{}")})
        row("无 broll 字段（旧模型）", "llm / 规则 broll 兜底", res["source"], ok,
            f"{len(got)}/{len(lines)} 句规则兜底；例 0:{want[0]}", server.count)

        # ---------- 20. 旧缓存没有 broll → 仍算 cache 命中，broll 用规则补齐，0 请求
        old_cache = out / "cache_old_nobroll.json"
        if old_cache.exists():
            old_cache.unlink()
        old_payload = {
            "version": CACHE_VERSION, "digest": _digest(lines, "knowledge", "测试稿"),
            "prompt_version": "3", "provider": "mock", "model": "old-model",
            "lines": [{"i": i, "card": None, "data": {}, "keyword": "", "emphasis": [],
                       "role": "point"} for i in range(len(lines))],
            "chapter_titles": {"0": "旧缓存章标题"}, "title": "旧缓存标题", "notes": [],
        }
        old_cache.write_text(json.dumps(old_payload, ensure_ascii=False), encoding="utf-8")
        server.reset("ok")
        res = enrich(lines, style_key="knowledge", title="测试稿", options=opts(),
                     cache_path=str(old_cache), timeout=5.0)
        want = {i: broll_from_text(ln.text) for i, ln in enumerate(lines)}
        ok = (res["source"] == "cache" and res["broll"] == want and server.count == 0
              and all(it.get("broll") == want[it["i"]] for it in res["lines"]))
        _dump(out, "scenario_broll_old_cache.json", {
            "cache_input": old_payload, "result": res, "requests": server.count,
            "expect": {str(k): v for k, v in want.items()}})
        row("旧缓存无 broll（补齐）", "cache / 0 请求 / 规则补齐", res["source"], ok,
            f"{len(want)} 句全补齐；请求 {server.count} 次", server.count)

        # ---------- 21. 规则兜底：没有 key 时 enrich() 也给全句覆盖的 broll
        server.reset("ok")
        res = enrich(lines, style_key="knowledge", title="测试稿",
                     options={"llm": {"base": "https://api.openai.com/v1", "model": "gpt-4o-mini"}},
                     timeout=5.0)
        covered = [i for i, v in res["broll"].items() if v]
        all_valid = all(_broll_item_ok(w, _norm_cn(lines[i].text))[0]
                        for i, v in res["broll"].items() for w in v)
        ok = (res["source"] == "rules" and set(res["broll"]) == set(range(len(lines)))
              and len(covered) >= 5 and all_valid and res["lines"] == [] and server.count == 0)
        _dump(out, "scenario_broll_rules.json", {
            "result": res, "covered_lines": covered, "requests": server.count,
            "note": "source=rules 时 lines 仍为空（老契约不变），broll 表全句覆盖"})
        row("规则兜底 broll（无 key）", "rules / 全句覆盖 / 0 请求", res["source"], ok,
            f"{len(covered)}/{len(lines)} 句有词；全部过校验={all_valid}；lines=[] 老契约不变",
            server.count)

        # ---------- 22. broll 驱动配镜：只用 broll 词查 stock.match()
        stock_report = _broll_stock_report(out)
        stock_info.update({"hit_rate": stock_report["hit_rate"],
                           "items": stock_report.get("items"),
                           "summary": stock_report["summary"]})
        ok = stock_report["ok"]
        _dump(out, "stock_broll_match.json", stock_report)
        row("broll 驱动配镜（stock.match）", "命中率 ≥ 80% / tag 对得上",
            f"{stock_report['hit_rate']:.0%}", ok, stock_report["summary"], 0)

        # ---------- 23. 成本：broll 不额外发请求，只多花 prompt 里的固定说明
        delta_sys = len(SYS_PROMPT) - _PROMPT_CHARS_V3
        delta_prompt_tokens = estimate_tokens(SYS_PROMPT) - _PROMPT_TOKENS_V3
        delta_out_tokens = OUT_TOKENS_PER_LINE - 140
        ok = (b17_requests == 1 and 0 < delta_sys <= 400 and delta_out_tokens > 0
              and prompt_chars <= MAX_PROMPT_CHARS)
        _dump(out, "scenario_broll_cost.json", {
            "requests_for_broll_only": 0, "requests_whole_enrich": b17_requests,
            "prompt_chars": prompt_chars,
            "sys_prompt_chars": len(SYS_PROMPT), "sys_prompt_chars_v3": _PROMPT_CHARS_V3,
            "delta_sys_prompt_chars": delta_sys,
            "sys_prompt_tokens_est": estimate_tokens(SYS_PROMPT),
            "sys_prompt_tokens_est_v3": _PROMPT_TOKENS_V3,
            "delta_sys_prompt_tokens": delta_prompt_tokens,
            "out_tokens_per_line": OUT_TOKENS_PER_LINE,
            "delta_out_tokens_per_line": delta_out_tokens,
            "note": "broll 与卡片/关键词同一次请求；用户 prompt（句子本身）零增量"})
        row("broll 成本增量", "1 次请求 / 增量固定", f"+{delta_sys} 字", ok,
            f"system prompt {_PROMPT_CHARS_V3} → {len(SYS_PROMPT)} 字"
            f"（≈ +{delta_prompt_tokens} tokens/请求）；"
            f"输出预算 +{delta_out_tokens} tokens/句；总 prompt {prompt_chars} 字 ≤ {MAX_PROMPT_CHARS}",
            server.count)

    finally:
        server.stop()
        os.environ.update(saved_env)

    passed = sum(1 for r in rows if r["ok"])
    total = len(rows)
    summary = {"ok": passed == total, "passed": passed, "total": total,
               "max_prompt_chars": MAX_PROMPT_CHARS, "max_batch_lines": MAX_BATCH_LINES,
               "prompt_version": PROMPT_VERSION, "cache_version": CACHE_VERSION,
               "sys_prompt_chars": len(SYS_PROMPT), "sys_prompt_chars_v3": _PROMPT_CHARS_V3,
               "broll": {"max_items": BROLL_MAX, "min_len": BROLL_MIN_LEN,
                         "max_len": BROLL_MAX_LEN,
                         "stock_hit_rate": stock_info["hit_rate"],
                         "stock_items": stock_info["items"]},
               "rows": rows}
    _dump(out, "summary.json", summary)

    buf: list[str] = []

    def say(line: str = "") -> None:
        buf.append(line)
        print(line)

    say()
    say("口播工坊 · LLM 理解层自检（mock OpenAI 服务 @ 127.0.0.1，未访问任何外网）")
    say("─" * 122)
    say(f"{'场景':<30}{'期望':<26}{'实际 source':<16}{'请求':>4}  {'结果'}")
    say("─" * 122)
    for r in rows:
        mark = "PASS" if r["ok"] else "FAIL"
        say(f"{r['scenario']:<30}{r['expect']:<26}{r['got']:<16}{r['requests']:>4}  {mark}")
        if r["detail"]:
            say(f"  └ {r['detail']}")
    say("─" * 122)
    say(f"合计 {passed}/{total} 通过；产物目录 {out}")

    # ---- 附录：规则模式的逐句 broll（人工判断"能不能搜到画面"用）
    try:
        from . import script as script_mod
        ex_dir = Path(config.ROOT) / "examples"
        appendix: list[dict] = []
        for name in ("01-koubo.txt", "03-sales.txt"):
            f = ex_dir / name
            if not f.is_file():
                continue
            parsed = script_mod.parse(f.read_text(encoding="utf-8"))
            say()
            say(f"【附录】规则模式逐句 broll · examples/{name}（{len(parsed.lines)} 句）")
            for i, ln in enumerate(parsed.lines):
                b = broll_from_text(ln.text)
                say(f"  {i + 1:>2}. {'/'.join(b) if b else '（空）':<22} ← {ln.text}")
                appendix.append({"file": name, "i": i, "text": ln.text, "broll": b})
        _dump(out, "examples_broll.json", appendix)
    except Exception as exc:                     # pragma: no cover
        say(f"（附录生成失败：{type(exc).__name__}: {exc}）")

    say()
    say("产物：")
    for p_ in sorted(out.glob("*.json")):
        say(f"  · {p_.name}")
    try:
        (out / "selftest.txt").write_text("\n".join(buf) + "\n", encoding="utf-8")
    except OSError:                              # pragma: no cover
        pass
    return 0 if passed == total else 1


# ================================================================ CLI

def _cli(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m koubo.llm",
                                 description="口播工坊 LLM 理解层（挑卡 / 抽词 / 角色 / 章标题 / B-roll 检索词）")
    ap.add_argument("--selftest", action="store_true", help="本地 mock 自检（不联网）")
    ap.add_argument("--check", action="store_true", help="打印当前配置与可用性")
    ap.add_argument("--menu", action="store_true", help="打印发给模型的卡片清单")
    ap.add_argument("--demo", metavar="TEXT", help="对一段文字跑一次 enrich 并打印 JSON")
    ap.add_argument("--broll", metavar="TEXT",
                    help="只跑规则 broll 抽词（不联网）：打印这句的素材检索词，可选 --stock-dir 一起验证命中")
    ap.add_argument("--stock-dir", default="assets/stock/test",
                    help="--broll 时顺带用 stock.match 验证命中（默认 assets/stock/test）")
    ap.add_argument("--style", default="knowledge", help="风格 key")
    ap.add_argument("--title", default="", help="视频原题")
    ap.add_argument("--cache", default="", help="缓存文件路径")
    ap.add_argument("--timeout", type=float, default=60.0, help="单次请求超时（秒）")
    ap.add_argument("--verbose", action="store_true", help="打印过程（含 token 估算）")
    ap.add_argument("--probe", action="store_true",
                    help="显式探测：发一条极小的真实请求（会花你的钱，只在你自己配了 key 后跑）")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
    if args.menu:
        print(card_menu())
        return 0
    if args.check or args.probe:
        cfg = provider_config()
        shown = {k: v for k, v in cfg.items() if k not in ("api_key",)}
        shown["api_key_hint"] = cfg["api_key_hint"]
        print(json.dumps(shown, ensure_ascii=False, indent=2))
        print("available():", json.dumps(available(), ensure_ascii=False))
        if args.probe:
            if not cfg["ok"]:
                print("未配置可用通道，probe 取消。")
                return 1
            try:
                resp = _post_json(cfg["endpoint"],
                                  {"model": cfg["model"], "stream": False,
                                   "messages": [{"role": "user", "content": "只回复一个词：好"}]},
                                  {"Content-Type": "application/json",
                                   **({"Authorization": f"Bearer {cfg['api_key']}"} if cfg["api_key"] else {})},
                                  timeout=args.timeout)
                print("probe 成功：", _content_of(resp)[:120])
                return 0
            except LLMError as exc:
                print(f"probe 失败：{exc}")
                return 1
        return 0
    if args.demo:
        lines = _mock_lines([s for s in re.split(r"(?<=[。！？])", args.demo) if s.strip()])
        res = enrich(lines, style_key=args.style, title=args.title,
                     options={"llm": {"verbose": args.verbose}},
                     cache_path=args.cache or None, timeout=args.timeout)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["source"] != "rules" else 2
    if args.broll:
        terms = broll_from_text(args.broll)
        out = {"text": args.broll, "broll": terms}
        stock_dir = Path(config.ROOT) / args.stock_dir
        if terms and stock_dir.is_dir():
            try:
                from . import stock
                index = stock.scan([str(stock_dir)])
                m = stock.match(" ".join(terms), index)
                out["stock"] = None if not m else {
                    "rel": m["rel"], "score": m["score"], "reason": m["reason"],
                    "tags": [t for t in m["tags"] if t in " ".join(terms)][:6]}
            except Exception as exc:          # pragma: no cover
                out["stock_error"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if terms else 2
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
