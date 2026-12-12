"""口播工坊 —— 本地 Web 工作台服务（FastAPI）。

职责边界：
  * 只做 HTTP / 文件 / 任务编排，**不直接调 ffmpeg**；一切生产走
    `koubo.pipeline.run_project(pid, from_stage=..., on_event=cb)`。
  * 进度事件写 `store.emit`（落 events.jsonl），SSE 用 store.read_events 的
    offset 增量读取，因此断线重连、刷新页面、多标签页都能补历史，不依赖内存队列。
  * 任务在线程池里跑；job 注册表提供"停止"（尽力而为）与运行态查询。

接口清单见 docs/CONTRACTS.md（server.py + web 一节）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import config, pipeline, store
from .models import Plan

APP_VERSION = "1.0.0"
WEB_DIR = config.ROOT / "web"
LOG = logging.getLogger("koubo.server")

DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"
SAMPLE_PREVIEW_TEXT = "大家好，今天用一分钟，把这件事讲清楚。"

# 事件协议里合法的 stage / level（见 CONTRACTS.md）
STAGES: list[str] = list(getattr(pipeline, "STAGES", [
    "script", "tts", "subs", "visuals", "audio", "render", "cover", "publish",
]))
STAGE_LABELS = {
    "script": "文稿", "tts": "配音", "subs": "字幕", "visuals": "画面",
    "audio": "混音", "render": "渲染", "cover": "封面", "publish": "发布",
}
LEVELS = ("info", "warn", "error")

PID_RE = re.compile(r"^[0-9A-Za-z\u4e00-\u9fa5][0-9A-Za-z\u4e00-\u9fa5._-]{0,79}$")
RATE_RE = re.compile(r"^[+-]\d{1,3}%$")


# ---------------------------------------------------------------- 工具

def _now() -> float:
    return time.time()


def _check_pid(pid: str) -> str:
    if not PID_RE.match(pid or ""):
        raise HTTPException(status_code=404, detail=f"项目 id 不合法：{pid}")
    return pid


def _meta_or_404(pid: str) -> dict:
    _check_pid(pid)
    # 注意：store.read_meta -> pdir() 会 mkdir，读接口不能让它给不存在的项目建目录
    if not (config.WORKSPACE / pid / "project.json").is_file():
        raise HTTPException(status_code=404, detail=f"项目不存在：{pid}")
    try:
        return store.read_meta(pid)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"项目不存在：{pid}")


def _safe_meta(pid: str) -> dict:
    if not (config.WORKSPACE / pid / "project.json").is_file():
        return {}
    try:
        return store.read_meta(pid)
    except Exception:
        return {}


def _project_root(pid: str) -> Path:
    """不 mkdir：静态文件/探针对不存在项目只读。"""
    return (config.WORKSPACE / pid).resolve()


# ---------------------------------------------------------------- 项目锁
# 约定：projects/<id>/.lock 由流水线入口（CLI / server 都有可能）写入，内容是
# pid + 开始时间 + owner。server **只读**：
#   * 锁在且 pid 存活 → 有另一个入口正在跑，绝不碰它的 meta；
#   * 锁在且 pid 已死 → 僵死锁，才允许把 running 标成 interrupted；
#   * 没有锁 → 只有 meta.updated 超过 180 秒才算僵死。

LOCK_NAME = ".lock"
STALE_RUNNING_SECONDS = 180.0
RECOVERY_DELAY_SECONDS = 8.0
LOCK_UNKNOWN_MAX_AGE = 600.0


def _lock_path(pid: str) -> Path:
    return _project_root(pid) / LOCK_NAME


def _pid_alive(pid: Any) -> bool | None:
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    if value == os.getpid():
        return True
    try:
        os.kill(value, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:  # noqa: BLE001
        return None
    return True


def _parse_lock_text(text: str) -> tuple[int | None, float | None, str | None]:
    pid_val: Any = None
    started: Any = None
    owner: Any = None
    data: Any = None
    try:
        data = json.loads(text)
    except Exception:
        data = None
    if isinstance(data, dict):
        for key in ("pid", "process", "process_id", "server_pid"):
            if data.get(key) is not None:
                pid_val = data[key]
                break
        for key in ("started", "start", "timestamp", "ts", "time", "at", "created"):
            if data.get(key) is not None:
                started = data[key]
                break
        for key in ("owner", "entry", "source", "by", "mode", "entrypoint", "cmd", "command"):
            if data.get(key) is not None:
                owner = data[key]
                break
    if pid_val is None:
        m = re.search(r"\bpid\b\s*[:=]\s*['\"]?(\d{2,8})", text, re.I)
        if m:
            pid_val = m.group(1)
    if pid_val is None:
        # 取第一个短整数（2-8 位；10 位时间戳不会误当 pid）
        m = re.search(r"(?<![\w.-])(\d{2,8})(?![\w.-])", text)
        if m:
            pid_val = m.group(1)
    if started is None:
        m = re.search(r"\b(?:started|start|timestamp|ts|time|at|created)\b\s*[:=]\s*['\"]?"
                      r"(\d{10,13}(?:\.\d+)?)", text, re.I)
        if m:
            started = m.group(1)
    if owner is None:
        m = re.search(r"\b(?:owner|entry|source|by|mode|entrypoint|cmd|command)\b\s*[:=]\s*"
                      r"['\"]?([^\s'\",;)]+)", text, re.I)
        if m:
            owner = m.group(1)
    pid_int = None
    try:
        pid_int = int(pid_val) if pid_val is not None else None
    except (TypeError, ValueError):
        pid_int = None
    started_float = None
    if started is not None:
        try:
            started_float = float(started)
            if started_float > 1e12:  # 毫秒时间戳
                started_float /= 1000.0
        except (TypeError, ValueError):
            started_float = None
    owner_str = str(owner).strip() if owner is not None else None
    return pid_int, started_float, owner_str or None


def _read_lock(pid: str) -> dict:
    path = _lock_path(pid)
    info: dict[str, Any] = {"exists": False}
    if not path.is_file():
        return info
    try:
        stat = path.stat()
        text = path.read_text(encoding="utf-8", errors="ignore")[:2000]
    except OSError:
        return info
    lock_pid, started, owner = _parse_lock_text(text)
    info.update({
        "exists": True,
        "pid": lock_pid,
        "started": started,
        "owner": owner,
        "age": round(_now() - stat.st_mtime, 1),
        "mtime": stat.st_mtime,
        "alive": _pid_alive(lock_pid),
    })
    return info


def _external_info(pid: str, meta: dict | None = None) -> dict:
    """是否有「另一个入口」正在跑这个项目（只读判断，不创建任何锁）。"""
    meta = meta if meta is not None else _safe_meta(pid)
    lock = _read_lock(pid)
    with JOBS_LOCK:
        local = JOBS.get(pid)
        local_running = bool(local and local.status == "running")
    result: dict[str, Any] = {
        "running": False,
        "reason": None,
        "pid": lock.get("pid"),
        "owner": lock.get("owner"),
        "updated_age": None,
        "lock": lock,
    }
    if local_running:
        return result
    if lock.get("exists"):
        alive = lock.get("alive")
        if alive is True:
            result.update(running=True, reason="lock")
            return result
        if alive is None and float(lock.get("age") or 0) < LOCK_UNKNOWN_MAX_AGE:
            result.update(running=True, reason="lock-unknown")
            return result
    if meta.get("status") == "running":
        updated = float(meta.get("updated") or 0)
        age = (_now() - updated) if updated else None
        result["updated_age"] = round(age, 1) if age is not None else None
        if age is not None and age < STALE_RUNNING_SECONDS:
            result.update(running=True, reason="fresh-running-meta")
    return result


def _mark_interrupted(pid: str, msg: str) -> bool:
    """把确实僵死的 running 项目标成 failed；任何“可能还活着”的迹象都放弃。"""
    current = _safe_meta(pid)
    if not current or current.get("status") != "running":
        return False
    with JOBS_LOCK:
        local = JOBS.get(pid)
        if local and local.status == "running":
            return False
    lock = _read_lock(pid)
    if lock.get("exists") and lock.get("alive") is not False:
        return False
    try:
        stage = current.get("stage") if current.get("stage") in STAGES else STAGES[0]
        store.emit(pid, stage, float(current.get("pct") or 0), msg, "warn")
        store.write_meta(pid, status="failed", error=msg, error_at=_now())
        _BROKER.notify(pid)
        LOG.info("marked interrupted: %s — %s", pid, msg)
        return True
    except Exception:  # pragma: no cover
        LOG.exception("failed to mark interrupted: %s", pid)
        return False


def _recover_stale_projects() -> dict:
    touched: list[str] = []
    for meta in store.list_projects(limit=500):
        pid = str(meta.get("id") or "")
        if not pid or meta.get("status") != "running":
            continue
        with JOBS_LOCK:
            local = JOBS.get(pid)
            if local and local.status == "running":
                continue
        lock = _read_lock(pid)
        if lock.get("exists"):
            if lock.get("alive") is not False:  # 存活或无法确认：不动
                continue
            if _mark_interrupted(
                    pid, f"任务锁进程 {lock.get('pid')} 已不存在，标记为中断"):
                touched.append(pid)
            continue
        updated = float(meta.get("updated") or 0)
        age = (_now() - updated) if updated else (STALE_RUNNING_SECONDS + 1)
        if age < STALE_RUNNING_SECONDS:
            continue
        if _mark_interrupted(pid, f"项目已 {int(age)} 秒没有进度更新，标记为中断"):
            touched.append(pid)
    return {"touched": touched}


def _rel_url(pid: str, rel: str) -> str:
    return f"/files/{quote(pid)}/{quote(rel, safe='/')}"


def _validate_rate(rate: str | None) -> str:
    rate = (rate or "+0%").strip() or "+0%"
    if not RATE_RE.match(rate):
        raise HTTPException(status_code=400, detail="rate 需要形如 +0% / -10% / +15%")
    if abs(int(rate[1:-1])) > 100:
        raise HTTPException(status_code=400, detail="rate 幅度不能超过 ±100%")
    return rate


def _validate_style(key: str | None) -> str:
    key = (key or "knowledge").strip() or "knowledge"
    if key not in config.STYLES:
        raise HTTPException(status_code=400,
                            detail=f"未知风格：{key}（可选：{', '.join(config.STYLES)}）")
    return key


def _validate_platform(key: str | None) -> str:
    key = (key or "douyin").strip() or "douyin"
    if key not in config.PLATFORMS:
        raise HTTPException(status_code=400,
                            detail=f"未知平台：{key}（可选：{', '.join(config.PLATFORMS)}）")
    return key


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except Exception:
        return None


def _read_json(path: Path) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


# ---------------------------------------------------------------- 事件广播

class _Broker:
    """SSE 唤醒器：真正的数据仍从 events.jsonl 按 offset 读，这里只负责"有新东西"。

    这样即使服务重启、浏览器重连，也不会丢事件或重复补发。
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._waiters: dict[str, set[asyncio.Event]] = {}

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def register(self, pid: str) -> asyncio.Event:
        ev = asyncio.Event()
        self._waiters.setdefault(pid, set()).add(ev)
        return ev

    def unregister(self, pid: str, ev: asyncio.Event) -> None:
        bucket = self._waiters.get(pid)
        if bucket is not None:
            bucket.discard(ev)
            if not bucket:
                self._waiters.pop(pid, None)

    def notify(self, pid: str) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._wake, pid)
        except RuntimeError:
            pass

    def notify_all(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._wake_all)
        except RuntimeError:
            pass

    def _wake(self, pid: str) -> None:
        for ev in list(self._waiters.get(pid, ())):
            ev.set()

    def _wake_all(self) -> None:
        for bucket in list(self._waiters.values()):
            for ev in list(bucket):
                ev.set()


_BROKER = _Broker()


# ---------------------------------------------------------------- 任务注册表

@dataclass
class Job:
    pid: str
    from_stage: str
    started: float = field(default_factory=_now)
    stop: threading.Event = field(default_factory=threading.Event)
    status: str = "running"          # running | done | failed | stopped
    error: str | None = None
    finished: float | None = None


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()


def _job_public(pid: str | None = None) -> dict | None:
    job = JOBS.get(pid) if pid else None
    if job is None:
        return None
    return {
        "pid": job.pid,
        "from_stage": job.from_stage,
        "status": job.status,
        "started": round(job.started, 3),
        "finished": round(job.finished, 3) if job.finished else None,
        "error": job.error,
        "stop_requested": job.stop.is_set(),
    }


class _StopSignal(BaseException):
    """停止信号。

    故意继承 BaseException：pipeline 的 `_emit` 与多数实现用 `except Exception`
    兜住回调异常，用 BaseException 才能穿透，在下一个事件点中断渲染。
    """


EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="koubo-job")


def _stage_of(ev: dict, from_stage: str, meta: dict) -> str:
    stage = str(ev.get("stage") or "").strip()
    if stage not in STAGES:
        stage = meta.get("stage") if meta.get("stage") in STAGES else None
        if stage is None:
            stage = from_stage if from_stage in STAGES else STAGES[0]
    return stage


def _run_job(job: Job) -> None:
    pid = job.pid

    def cb(ev: Any) -> None:
        if job.stop.is_set():
            raise _StopSignal()
        if not isinstance(ev, dict):
            return
        meta = _safe_meta(pid)
        stage = _stage_of(ev, job.from_stage, meta)
        level = ev.get("level") if ev.get("level") in LEVELS else "info"
        try:
            pct = float(ev.get("pct") or 0)
        except (TypeError, ValueError):
            pct = float(meta.get("pct") or 0)
        store.emit(pid, stage, pct, str(ev.get("msg") or ""), level)
        _BROKER.notify(pid)

    try:
        result = pipeline.run_project(pid, from_stage=job.from_stage, on_event=cb)
        if job.stop.is_set():
            raise _StopSignal()
        patch: dict[str, Any] = {}
        if isinstance(result, dict) and result.get("outputs") is not None:
            patch["outputs"] = result["outputs"]
        store.emit(pid, STAGES[-1], 100.0, "渲染完成，产物已就绪", "info")
        store.write_meta(pid, status="done", error=None, stage=STAGES[-1],
                         pct=100.0, error_at=None, **patch)
        job.status = "done"
        job.error = None
    except _StopSignal:
        meta = _safe_meta(pid)
        stage = meta.get("stage") if meta.get("stage") in STAGES else (
            job.from_stage if job.from_stage in STAGES else STAGES[0]
        )
        store.emit(pid, stage, float(meta.get("pct") or 0), "任务已停止", "warn")
        store.write_meta(pid, status="stopped", error="已停止", error_at=_now())
        job.status = "stopped"
        job.error = "已停止"
    except NotImplementedError as exc:
        msg = ("流水线尚未接通：koubo.pipeline.run_project 仍为 stub"
               "（NotImplementedError）。失败路径已按契约记录。")
        if str(exc):
            msg = f"{msg}（{exc}）"
        _fail_job(job, msg)
    except Exception as exc:  # noqa: BLE001 —— 任何渲染异常都要变成结构化失败
        if isinstance(exc, HTTPException):  # 理论上不会出现，防御
            _fail_job(job, str(exc.detail))
        elif isinstance(exc, getattr(pipeline, "PipelineError", ())):
            _fail_job(job, f"PipelineError: {exc}")
        else:
            _fail_job(job, f"{type(exc).__name__}: {exc}")
    finally:
        job.finished = _now()
        _BROKER.notify(pid)


def _fail_job(job: Job, msg: str) -> None:
    pid = job.pid
    meta = _safe_meta(pid)
    stage = meta.get("stage") if meta.get("stage") in STAGES else (
        job.from_stage if job.from_stage in STAGES else STAGES[0]
    )
    try:
        store.emit(pid, stage, float(meta.get("pct") or 0), msg, "error")
        store.write_meta(pid, status="failed", error=msg, error_at=_now())
    finally:
        job.status = "failed"
        job.error = msg
        _BROKER.notify(pid)


# ---------------------------------------------------------------- 产物扫描

def _scan_artifacts(pid: str, meta: dict) -> dict:
    root = _project_root(pid)
    out = root / "out"
    audio = root / "audio"

    videos: list[dict] = []
    if out.is_dir():
        candidates = [p for p in sorted(out.glob("*"))
                      if p.suffix.lower() in (".mp4", ".webm", ".mov")]
        finals = [p for p in candidates if re.match(r"final[_-][A-Za-z0-9]+$", p.stem)]
        # 有 final_<platform>.mp4 就只当成品；否则退而取所有视频（旧项目兼容）
        candidates = sorted(finals, key=lambda p: p.name) or sorted(candidates)
        for p in candidates:
            stem = p.stem
            platform = ""
            m = re.match(r"final[_-]([A-Za-z0-9]+)$", stem)
            if m:
                platform = m.group(1).lower()
            videos.append({
                "name": p.name,
                "path": f"out/{p.name}",
                "url": _rel_url(pid, f"out/{p.name}"),
                "size": p.stat().st_size,
                "mtime": p.stat().st_mtime,
                "platform": platform,
            })

    covers: list[dict] = []
    if out.is_dir():
        for p in sorted(out.glob("*")):
            if not p.name.lower().startswith("cover") or p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
                continue
            covers.append({
                "name": p.name,
                "path": f"out/{p.name}",
                "url": _rel_url(pid, f"out/{p.name}"),
                "size": p.stat().st_size,
                "mtime": p.stat().st_mtime,
            })

    audios: list[dict] = []
    if audio.is_dir():
        for p in sorted(audio.glob("*")):
            if p.suffix.lower() not in (".mp3", ".wav", ".m4a"):
                continue
            audios.append({
                "name": p.name,
                "path": f"audio/{p.name}",
                "url": _rel_url(pid, f"audio/{p.name}"),
                "size": p.stat().st_size,
                "mtime": p.stat().st_mtime,
            })

    return {"videos": videos, "covers": covers, "audios": audios,
            "publish": _read_publish(pid)}


def _read_publish(pid: str) -> dict:
    pub_dir = _project_root(pid) / "publish"
    f = pub_dir / "publish.json"
    data = _read_json(f) if f.is_file() else None
    files = []
    if pub_dir.is_dir():
        for p in sorted(pub_dir.glob("*")):
            if p.is_file():
                files.append({
                    "name": p.name,
                    "url": _rel_url(pid, f"publish/{p.name}"),
                    "size": p.stat().st_size,
                })
    texts: dict[str, str] = {}
    for p in sorted(pub_dir.glob("*.txt")) if pub_dir.is_dir() else []:
        txt = _read_text(p)
        if txt is not None:
            texts[p.stem] = txt
    markdown = None
    for name in ("发布清单.md", "publish.md"):
        txt = _read_text(pub_dir / name) if pub_dir.is_dir() else None
        if txt is not None:
            markdown = txt
            break
    return {
        "exists": f.is_file(),
        "data": data,
        "files": files,
        "texts": texts,
        "markdown": markdown,
    }


def _detail(pid: str) -> dict:
    meta = _meta_or_404(pid)
    root = _project_root(pid)
    script = _read_text(root / "script.txt")
    if script is None:
        script = meta.get("script") or ""
    plan = _read_json(root / "plan.json") if (root / "plan.json").is_file() else None
    return {
        "ok": True,
        "meta": meta,
        "script": script,
        "plan": plan,
        "artifacts": _scan_artifacts(pid, meta),
        "job": _job_public(pid),
        "external": _external_info(pid, meta),
        "events_size": store.events_size(pid),
    }


# ---------------------------------------------------------------- 语音清单

try:  # edge-tts 是可选的运行期依赖：装不上也要能给出兜底清单
    import edge_tts  # type: ignore
except Exception:  # pragma: no cover
    edge_tts = None  # type: ignore

ZH_PREFIXES = ("zh-CN", "zh-HK", "zh-TW")

LOCALE_CN = {"zh-CN": "普通话", "zh-HK": "粤语", "zh-TW": "台湾国语"}
CATEGORY_CN = {
    "News": "资讯播报", "Novel": "小说叙事", "Sports": "赛事解说",
    "Cartoon": "动画角色", "General": "通用", "Dialect": "方言",
    "Conversation": "对话", "Narration": "旁白",
}
PERSONALITY_CN = {
    "Warm": "温柔", "Lively": "活泼", "Sunshine": "阳光", "Passion": "激情",
    "Professional": "专业", "Reliable": "稳重", "Friendly": "亲和",
    "Positive": "正向", "Cute": "可爱", "Humorous": "幽默", "Bright": "明亮",
}

# 常用中文音色的中文名/定位（不在线列表里时也是兜底清单的来源）
VOICE_META: dict[str, dict] = {
    "zh-CN-XiaoxiaoNeural": {"name": "晓晓", "style": "温柔亲和", "note": "最通用女声，知识/故事都稳", "recommended": True},
    "zh-CN-YunxiNeural": {"name": "云希", "style": "年轻阳光", "note": "口播常用男声，节奏轻快", "recommended": True},
    "zh-CN-YunyangNeural": {"name": "云扬", "style": "新闻播报", "note": "资讯/财经，吐字专业", "recommended": True},
    "zh-CN-YunjianNeural": {"name": "云健", "style": "磁性解说", "note": "体育/解说，情绪有起伏"},
    "zh-CN-XiaoyiNeural": {"name": "晓伊", "style": "活泼少女", "note": "带货/种草，轻快"},
    "zh-CN-YunxiaNeural": {"name": "云夏", "style": "少年轻快", "note": "动画/少年感"},
    "zh-CN-liaoning-XiaobeiNeural": {"name": "晓北", "style": "东北方言", "note": "幽默接地气"},
    "zh-CN-shaanxi-XiaoniNeural": {"name": "晓妮", "style": "陕西方言", "note": "方言口播"},
    "zh-HK-HiuGaaiNeural": {"name": "曉佳", "style": "粤语亲和", "note": "粤语通用女声"},
    "zh-HK-HiuMaanNeural": {"name": "曉曼", "style": "粤语温柔", "note": "粤语故事/情感"},
    "zh-HK-WanLungNeural": {"name": "雲龍", "style": "粤语男声", "note": "粤语资讯"},
    "zh-TW-HsiaoChenNeural": {"name": "曉臻", "style": "台湾亲和", "note": "台湾国语女声"},
    "zh-TW-HsiaoYuNeural": {"name": "曉雨", "style": "台湾温柔", "note": "台湾国语叙事"},
    "zh-TW-YunJheNeural": {"name": "雲哲", "style": "台湾男声", "note": "台湾国语资讯"},
    # 以下为常见历史音色：在线列表偶尔不含它们，仅作兜底展示
    "zh-CN-XiaochenNeural": {"name": "晓辰", "style": "甜美生活", "note": "生活/种草"},
    "zh-CN-XiaohanNeural": {"name": "晓涵", "style": "知性温柔", "note": "知识/访谈"},
    "zh-CN-XiaomoNeural": {"name": "晓墨", "style": "沉稳叙事", "note": "长文旁白"},
    "zh-CN-XiaoxuanNeural": {"name": "晓萱", "style": "干练播报", "note": "新闻/资讯"},
    "zh-CN-YunzeNeural": {"name": "云泽", "style": "成熟浑厚", "note": "财经/品牌"},
    "zh-CN-YunfengNeural": {"name": "云枫", "style": "磁性广告", "note": "广告/宣传片"},
    "zh-CN-YunhaoNeural": {"name": "云皓", "style": "阳光青年", "note": "年轻向"},
    "zh-CN-XiaoruiNeural": {"name": "晓睿", "style": "成熟讲述", "note": "故事/纪录片"},
}

# 兜底清单：在线拉取失败时也要 ≥8 个常用 zh-CN 音色
FALLBACK_RAW = [
    {"ShortName": "zh-CN-XiaoxiaoNeural", "Gender": "Female", "Locale": "zh-CN",
     "VoiceTag": {"ContentCategories": ["Novel", "News"], "VoicePersonalities": ["Warm"]}},
    {"ShortName": "zh-CN-YunxiNeural", "Gender": "Male", "Locale": "zh-CN",
     "VoiceTag": {"ContentCategories": ["Novel"], "VoicePersonalities": ["Lively", "Sunshine"]}},
    {"ShortName": "zh-CN-YunyangNeural", "Gender": "Male", "Locale": "zh-CN",
     "VoiceTag": {"ContentCategories": ["News"], "VoicePersonalities": ["Professional", "Reliable"]}},
    {"ShortName": "zh-CN-YunjianNeural", "Gender": "Male", "Locale": "zh-CN",
     "VoiceTag": {"ContentCategories": ["Sports"], "VoicePersonalities": ["Passion"]}},
    {"ShortName": "zh-CN-XiaoyiNeural", "Gender": "Female", "Locale": "zh-CN",
     "VoiceTag": {"ContentCategories": ["Cartoon"], "VoicePersonalities": ["Lively"]}},
    {"ShortName": "zh-CN-YunxiaNeural", "Gender": "Male", "Locale": "zh-CN",
     "VoiceTag": {"ContentCategories": ["Cartoon"], "VoicePersonalities": ["Cute"]}},
    {"ShortName": "zh-CN-liaoning-XiaobeiNeural", "Gender": "Female", "Locale": "zh-CN-liaoning",
     "VoiceTag": {"ContentCategories": ["Dialect"], "VoicePersonalities": ["Humorous"]}},
    {"ShortName": "zh-CN-shaanxi-XiaoniNeural", "Gender": "Female", "Locale": "zh-CN-shaanxi",
     "VoiceTag": {"ContentCategories": ["Dialect"], "VoicePersonalities": ["Bright"]}},
    {"ShortName": "zh-CN-XiaochenNeural", "Gender": "Female", "Locale": "zh-CN",
     "VoiceTag": {"ContentCategories": ["Novel"], "VoicePersonalities": ["Warm"]}},
    {"ShortName": "zh-CN-XiaohanNeural", "Gender": "Female", "Locale": "zh-CN",
     "VoiceTag": {"ContentCategories": ["General"], "VoicePersonalities": ["Warm"]}},
    {"ShortName": "zh-CN-XiaomoNeural", "Gender": "Female", "Locale": "zh-CN",
     "VoiceTag": {"ContentCategories": ["Novel"], "VoicePersonalities": ["Warm"]}},
    {"ShortName": "zh-CN-XiaoxuanNeural", "Gender": "Female", "Locale": "zh-CN",
     "VoiceTag": {"ContentCategories": ["News"], "VoicePersonalities": ["Professional"]}},
    {"ShortName": "zh-CN-YunzeNeural", "Gender": "Male", "Locale": "zh-CN",
     "VoiceTag": {"ContentCategories": ["News"], "VoicePersonalities": ["Professional"]}},
    {"ShortName": "zh-CN-YunfengNeural", "Gender": "Male", "Locale": "zh-CN",
     "VoiceTag": {"ContentCategories": ["General"], "VoicePersonalities": ["Professional"]}},
    {"ShortName": "zh-HK-HiuGaaiNeural", "Gender": "Female", "Locale": "zh-HK",
     "VoiceTag": {"ContentCategories": ["General"], "VoicePersonalities": ["Friendly"]}},
    {"ShortName": "zh-HK-HiuMaanNeural", "Gender": "Female", "Locale": "zh-HK",
     "VoiceTag": {"ContentCategories": ["General"], "VoicePersonalities": ["Warm"]}},
    {"ShortName": "zh-HK-WanLungNeural", "Gender": "Male", "Locale": "zh-HK",
     "VoiceTag": {"ContentCategories": ["General"], "VoicePersonalities": ["Warm"]}},
    {"ShortName": "zh-TW-HsiaoChenNeural", "Gender": "Female", "Locale": "zh-TW",
     "VoiceTag": {"ContentCategories": ["General"], "VoicePersonalities": ["Friendly"]}},
    {"ShortName": "zh-TW-HsiaoYuNeural", "Gender": "Female", "Locale": "zh-TW",
     "VoiceTag": {"ContentCategories": ["General"], "VoicePersonalities": ["Warm"]}},
    {"ShortName": "zh-TW-YunJheNeural", "Gender": "Male", "Locale": "zh-TW",
     "VoiceTag": {"ContentCategories": ["General"], "VoicePersonalities": ["Warm"]}},
]
FALLBACK_VOICES = [{"ShortName": v["ShortName"], "Gender": v["Gender"],
                    "Locale": v["Locale"], "VoiceTag": v["VoiceTag"]} for v in FALLBACK_RAW]


def _alias_of(sid: str) -> str:
    tail = sid.split("-")[-1]
    return tail[:-6] if tail.endswith("Neural") else tail


def _enrich_voice(v: dict) -> dict:
    sid = str(v.get("ShortName") or "")
    meta = VOICE_META.get(sid, {})
    gender_raw = str(v.get("Gender") or "")
    gender = "女" if gender_raw == "Female" else ("男" if gender_raw == "Male" else "未知")
    locale = str(v.get("Locale") or "")
    locale_label = "方言" if locale.count("-") >= 2 else LOCALE_CN.get(locale, locale)
    tag = v.get("VoiceTag") or {}
    cats = [CATEGORY_CN.get(str(c).strip(), str(c).strip())
            for c in (tag.get("ContentCategories") or []) if str(c).strip()]
    pers = [PERSONALITY_CN.get(str(p).strip(), str(p).strip())
            for p in (tag.get("VoicePersonalities") or []) if str(p).strip()]
    style_parts: list[str] = []
    for part in ([meta["style"]] if meta.get("style") else []) + pers:
        if part and part not in style_parts:
            style_parts.append(part)
    tags: list[str] = []
    for t in [gender + "声", locale_label] + style_parts[:3] + cats[:2]:
        if t and t not in tags:
            tags.append(t)
    return {
        "id": sid,
        "name": meta.get("name") or _alias_of(sid),
        "alias": _alias_of(sid),
        "gender": gender,
        "gender_raw": gender_raw,
        "locale": locale,
        "locale_label": locale_label,
        "categories": cats,
        "personalities": pers,
        "style": " · ".join(style_parts[:3]) or "通用",
        "tags": tags,
        "note": meta.get("note", ""),
        "recommended": bool(meta.get("recommended")),
    }


def _order_voices(voices: list[dict]) -> list[dict]:
    locale_rank = {"普通话": 0, "方言": 1, "粤语": 2, "台湾国语": 3}

    def key(v: dict) -> tuple:
        return (
            locale_rank.get(v["locale_label"], 9),
            0 if v["recommended"] else 1,
            v["locale"],
            0 if v["gender"] == "女" else 1,
            v["id"],
        )

    return sorted(voices, key=key)


def _group_voices(voices: list[dict]) -> list[dict]:
    locale_rank = {"普通话": 0, "方言": 1, "粤语": 2, "台湾国语": 3}
    buckets: dict[tuple[str, str], list[dict]] = {}
    for v in voices:
        buckets.setdefault((v["locale_label"], v["gender"]), []).append(v)
    groups = []
    for (loc, gender), items in sorted(
        buckets.items(),
        key=lambda kv: (locale_rank.get(kv[0][0], 9), 0 if kv[0][1] == "女" else 1),
    ):
        groups.append({
            "key": f"{loc}-{gender}",
            "label": f"{loc} · {gender}声",
            "voices": [v["id"] for v in items],
        })
    return groups


def _build_voice_payload(voices: list[dict], *, source: str, error: str | None = None) -> dict:
    ordered = _order_voices(voices)
    return {
        "ok": True,
        "source": source,              # edge | fallback
        "error": error,
        "count": len(ordered),
        "voices": ordered,
        "groups": _group_voices(ordered),
        "updated": round(_now(), 3),
        "default": DEFAULT_VOICE,
    }


_VOICES_CACHE: dict[str, Any] = {"at": 0.0, "ttl": 600.0, "payload": None}
_VOICES_LOCK = threading.Lock()


async def _load_voices() -> dict:
    now = _now()
    with _VOICES_LOCK:
        cached = _VOICES_CACHE["payload"]
        if cached is not None and now - float(_VOICES_CACHE["at"]) < float(_VOICES_CACHE["ttl"]):
            return cached
    try:
        if edge_tts is None:
            raise RuntimeError("edge-tts 未安装")
        raw = None
        last_error: Exception | None = None
        # 网络时快时慢：一次失败再给一次更长超时，避免误落到兜底列表
        for timeout in (6.0, 12.0):
            try:
                raw = await asyncio.wait_for(edge_tts.list_voices(), timeout=timeout)
                break
            except Exception as exc:  # noqa: BLE001
                last_error = exc
        if raw is None:
            raise last_error or RuntimeError("edge-tts 无响应")
        zhs = [v for v in (raw or [])
               if str(v.get("Locale") or "").startswith(ZH_PREFIXES)]
        if not zhs:
            raise RuntimeError("edge-tts 未返回中文音色")
        payload = _build_voice_payload([_enrich_voice(v) for v in zhs], source="edge")
        ttl = 600.0
    except Exception as exc:  # noqa: BLE001 —— 离线工作台必须能用
        LOG.warning("voices fallback: %s", exc)
        payload = _build_voice_payload(
            [_enrich_voice(v) for v in FALLBACK_VOICES],
            source="fallback",
            error=f"{type(exc).__name__}: {exc}",
        )
        ttl = 120.0
    with _VOICES_LOCK:
        _VOICES_CACHE.update(at=_now(), ttl=ttl, payload=payload)
    return payload


# ---------------------------------------------------------------- 应用

_SHUTTING_DOWN = False


def _install_shutdown_hooks() -> None:
    """让 Ctrl+C / SIGTERM 时 SSE 流立刻收尾。

    uvicorn 优雅退出会等所有长连接结束，而 SSE 永远不结束。这里在 uvicorn 的
    退出信号处理器外面包一层：先唤醒并结束所有事件流，再调用 uvicorn 原处理器。
    仅在主线程、且原处理器可调用（uvicorn 已安装）时生效，避免影响普通 import。
    """
    if threading.current_thread() is not threading.main_thread():
        return
    try:
        import signal as _signal
    except Exception:  # pragma: no cover
        return

    def make_handler(previous):
        def handler(signum, frame):
            global _SHUTTING_DOWN
            _SHUTTING_DOWN = True
            _BROKER.notify_all()
            try:
                previous(signum, frame)
            except Exception:  # pragma: no cover
                pass
        return handler

    for sig in (_signal.SIGTERM, _signal.SIGINT):
        try:
            previous = _signal.getsignal(sig)
            if callable(previous):
                _signal.signal(sig, make_handler(previous))
        except Exception:  # pragma: no cover
            pass


_RECOVERY_TASK: asyncio.Task | None = None


async def _delayed_recovery() -> None:
    """启动后先等几秒再检查僵死任务。

    多入口（CLI / Web / 另一个 server）共用 projects/，刚启动时看到 running 并不
    代表它死了；只有「锁指向的进程不存在」或「180 秒没有进度」才清理。
    """
    try:
        await asyncio.sleep(RECOVERY_DELAY_SECONDS)
        result = await run_in_threadpool(_recover_stale_projects)
        if result.get("touched"):
            LOG.info("stale running recovery: %s", result["touched"])
    except asyncio.CancelledError:
        raise
    except Exception:  # pragma: no cover
        LOG.exception("startup stale-running recovery failed")


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _SHUTTING_DOWN, _RECOVERY_TASK
    _SHUTTING_DOWN = False
    _BROKER.attach(asyncio.get_running_loop())
    _install_shutdown_hooks()
    _RECOVERY_TASK = asyncio.create_task(_delayed_recovery())
    LOG.info("koubo server ready: workspace=%s stages=%s", config.WORKSPACE, STAGES)
    try:
        yield
    finally:
        # SSE 长连接会把优雅退出拖住：先标记、唤醒所有流，让连接尽快收尾
        _SHUTTING_DOWN = True
        _BROKER.notify_all()
        if _RECOVERY_TASK is not None:
            _RECOVERY_TASK.cancel()
            _RECOVERY_TASK = None
        EXECUTOR.shutdown(wait=False, cancel_futures=True)


app = FastAPI(title="口播工坊 Koubo Studio", version=APP_VERSION, lifespan=lifespan)

if WEB_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.exception_handler(HTTPException)
async def _http_error(_: Request, exc: HTTPException) -> JSONResponse:
    detail = exc.detail if isinstance(exc.detail, str) else "请求失败"
    return JSONResponse(
        {"ok": False, "error": detail, "detail": jsonable_encoder(exc.detail)},
        status_code=exc.status_code,
    )


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": "请求参数不合法", "detail": jsonable_encoder(exc.errors())},
        status_code=422,
    )


@app.exception_handler(Exception)
async def _unhandled_error(_: Request, exc: Exception) -> JSONResponse:
    LOG.exception("unhandled error")
    return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status_code=500)


# ---------------------------------------------------------------- 页面

@app.get("/", include_in_schema=False)
def index() -> Response:
    f = WEB_DIR / "index.html"
    if not f.is_file():
        return HTMLResponse("<h1>web/index.html 缺失</h1>", status_code=500)
    return FileResponse(f, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/favicon.svg", include_in_schema=False)
def favicon() -> Response:
    f = WEB_DIR / "favicon.svg"
    if not f.is_file():
        return Response(status_code=204)
    return FileResponse(f, media_type="image/svg+xml", headers={"Cache-Control": "max-age=3600"})


# ---------------------------------------------------------------- 基础信息

@app.get("/api/health")
def health() -> dict:
    ffmpeg = shutil.which("ffmpeg") or ("/opt/homebrew/bin/ffmpeg"
                                       if os.path.exists("/opt/homebrew/bin/ffmpeg") else None)
    return {
        "ok": True,
        "version": APP_VERSION,
        "python": sys.version.split()[0],
        "ffmpeg": ffmpeg,
        "chrome": config.CHROME,
        "workspace": str(config.WORKSPACE),
        "stages": STAGES,
        "stage_labels": STAGE_LABELS,
        "edge_tts": bool(edge_tts),
    }


@app.get("/api/styles")
def styles() -> dict:
    keys = ["key", "name", "accent", "text", "bg_from", "bg_to", "bg_kind",
            "card_theme", "sub_style", "transition", "bgm_mood", "progress_bar", "logo_text"]
    items = []
    for s in config.STYLES.values():
        item = {k: getattr(s, k) for k in keys}
        items.append(item)
    return {"styles": items, "default": "knowledge"}


@app.get("/api/platforms")
def platforms() -> dict:
    keys = ["key", "name", "width", "height", "safe_bottom", "safe_side", "max_seconds",
            "title_limit", "desc_limit", "tag_count", "upload_url", "aspect_hint", "notes"]
    items = [{k: getattr(p, k) for k in keys} for p in config.PLATFORMS.values()]
    return {"platforms": items, "default": "douyin"}


@app.get("/api/voices")
async def voices() -> dict:
    return await _load_voices()


# ---------------------------------------------------------------- 项目

@app.get("/api/projects")
def list_projects() -> dict:
    items = store.list_projects()
    return {"projects": items, "count": len(items)}


class ProjectCreate(BaseModel):
    title: str = ""
    script: str = ""
    voice: str = DEFAULT_VOICE
    style: str = "knowledge"
    platform: str = "douyin"
    rate: str = "+0%"
    options: dict[str, Any] = Field(default_factory=dict)


@app.post("/api/projects")
def create_project(body: ProjectCreate) -> dict:
    title = (body.title or "").strip() or "未命名口播"
    style = _validate_style(body.style)
    platform = _validate_platform(body.platform)
    rate = _validate_rate(body.rate)
    meta = store.create(
        title,
        body.script or "",
        voice=(body.voice or DEFAULT_VOICE).strip() or DEFAULT_VOICE,
        style=style,
        platform=platform,
        rate=rate,
        options=body.options or {},
    )
    return {"ok": True, "meta": meta, "detail": _detail(meta["id"])}


@app.get("/api/projects/{pid}")
def project_detail(pid: str) -> dict:
    return _detail(pid)


class ProjectPatch(BaseModel):
    """契约外的最小增量接口：编辑文稿/参数后落盘，供「一键出片」读取。"""

    title: str | None = None
    script: str | None = None
    voice: str | None = None
    style: str | None = None
    platform: str | None = None
    rate: str | None = None
    options: dict[str, Any] | None = None


@app.patch("/api/projects/{pid}")
def patch_project(pid: str, body: ProjectPatch) -> dict:
    meta = _meta_or_404(pid)
    patch: dict[str, Any] = {}
    if body.title is not None:
        patch["title"] = body.title.strip()[:120] or meta.get("title") or "未命名口播"
    if body.style is not None:
        patch["style"] = _validate_style(body.style)
    if body.platform is not None:
        patch["platform"] = _validate_platform(body.platform)
    if body.voice is not None:
        patch["voice"] = body.voice.strip() or DEFAULT_VOICE
    if body.rate is not None:
        patch["rate"] = _validate_rate(body.rate)
    if body.script is not None:
        (store.pdir(pid) / "script.txt").write_text(body.script, encoding="utf-8")
        patch["script_chars"] = len(body.script)
    if not patch:
        return {"ok": True, "meta": meta}
    meta = store.write_meta(pid, **patch)
    return {"ok": True, "meta": meta}


# ---------------------------------------------------------------- 渲染任务

class RunBody(BaseModel):
    model_config = {"populate_by_name": True}
    from_stage: str = Field(default="all", alias="from")


@app.post("/api/projects/{pid}/run")
def run_project(pid: str, body: RunBody = RunBody()) -> dict:
    meta = _meta_or_404(pid)
    from_stage = (body.from_stage or "all").strip()
    if from_stage not in ["all"] + STAGES:
        raise HTTPException(status_code=400,
                            detail=f"from 必须是 all 或 {', '.join(STAGES)}")
    external = _external_info(pid, meta)
    if external.get("running"):
        who = f"PID {external.get('pid')}" if external.get("pid") else "其他入口"
        if external.get("owner"):
            who += f" · {external['owner']}"
        raise HTTPException(
            status_code=409,
            detail=f"该项目正在被另一个入口渲染（{who}），等它结束或到对应窗口停止",
        )
    with JOBS_LOCK:
        current = JOBS.get(pid)
        if current is not None and current.status == "running":
            raise HTTPException(status_code=409, detail="该项目已有渲染任务在运行")
        job = Job(pid=pid, from_stage=from_stage)
        JOBS[pid] = job

    start_stage = STAGES[0] if from_stage == "all" else from_stage
    label = STAGE_LABELS.get(start_stage, start_stage)
    store.write_meta(pid, status="running", stage=start_stage, pct=0, error=None)
    store.emit(pid, start_stage, 0.0, f"开始渲染（{label}）", "info")
    _BROKER.notify(pid)
    EXECUTOR.submit(_run_job, job)
    return {"ok": True, "pid": pid, "job": _job_public(pid)}


@app.post("/api/projects/{pid}/stop")
def stop_project(pid: str) -> dict:
    _meta_or_404(pid)
    with JOBS_LOCK:
        job = JOBS.get(pid)
        running = job is not None and job.status == "running"
        if running:
            job.stop.set()
    if running:
        meta = _safe_meta(pid)
        stage = meta.get("stage") if meta.get("stage") in STAGES else STAGES[0]
        store.emit(pid, stage, float(meta.get("pct") or 0),
                   "收到停止请求，将在下一个事件点中断（尽力而为）", "warn")
        _BROKER.notify(pid)
        return {"ok": True, "stopped": True, "job": _job_public(pid)}
    external = _external_info(pid)
    if external.get("running"):
        who = f"PID {external.get('pid')}" if external.get("pid") else "其他入口"
        if external.get("owner"):
            who += f" · {external['owner']}"
        return {
            "ok": False, "stopped": False, "external": external,
            "error": f"任务由另一个入口运行（{who}），请在对应窗口停止",
        }
    return {"ok": False, "stopped": False, "job": None,
            "error": "当前没有正在运行的任务"}


# ---------------------------------------------------------------- SSE

def _sse(data: Any, *, event: str | None = None, event_id: int | None = None) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    if event:
        lines.append(f"event: {event}")
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    lines.append(f"data: {payload}")
    return "\n".join(lines) + "\n\n"


def _parse_offset(raw: str | None) -> int:
    if raw is None:
        return 0
    try:
        value = int(str(raw).strip() or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, value)


@app.get("/api/projects/{pid}/events")
async def project_events(pid: str, request: Request, offset: str | None = None):
    meta = _meta_or_404(pid)
    start = _parse_offset(offset)
    last_id = _parse_offset(request.headers.get("last-event-id"))
    if last_id > start:
        start = last_id
    size = store.events_size(pid)
    if start > size:  # 项目被重置/事件文件回滚：从头补
        start = 0

    async def stream():
        wake = _BROKER.register(pid)
        cursor = start
        try:
            yield "retry: 1500\n\n"
            hello_meta = _safe_meta(pid) or meta
            yield _sse({
                "pid": pid,
                "status": hello_meta.get("status"),
                "stage": hello_meta.get("stage"),
                "pct": hello_meta.get("pct"),
                "error": hello_meta.get("error"),
                "offset": cursor,
                "stages": STAGES,
                "stage_labels": STAGE_LABELS,
            }, event="hello")
            last_status = hello_meta.get("status")
            while not _SHUTTING_DOWN:
                if await request.is_disconnected():
                    break
                events, new_offset = store.read_events(pid, cursor)
                if events:
                    cursor = new_offset
                    for ev in events:
                        yield _sse(ev, event_id=cursor)
                current = _safe_meta(pid)
                status = current.get("status")
                if status != last_status:
                    last_status = status
                    yield _sse({
                        "status": status,
                        "stage": current.get("stage"),
                        "pct": current.get("pct"),
                        "error": current.get("error"),
                        "job": _job_public(pid),
                        "events_size": store.events_size(pid),
                    }, event="state")
                if _SHUTTING_DOWN:
                    break
                wake.clear()
                try:
                    await asyncio.wait_for(wake.wait(), timeout=10.0)
                except asyncio.TimeoutError:
                    if _SHUTTING_DOWN:
                        break
                    yield ": ping\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            _BROKER.unregister(pid, wake)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------- 试听

class PreviewBody(BaseModel):
    text: str = ""
    voice: str = DEFAULT_VOICE
    rate: str = "+0%"


def _prune_previews(directory: Path, keep: int = 12) -> None:
    try:
        files = sorted(directory.glob("preview_*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files[keep:]:
            try:
                p.unlink()
            except OSError:
                pass
    except Exception:
        pass


@app.post("/api/projects/{pid}/preview-voice")
async def preview_voice(pid: str, body: PreviewBody) -> dict:
    _meta_or_404(pid)
    if edge_tts is None:
        raise HTTPException(status_code=503, detail="edge-tts 不可用，无法合成试听")
    text = (body.text or "").strip()[:120] or SAMPLE_PREVIEW_TEXT
    voice = (body.voice or DEFAULT_VOICE).strip() or DEFAULT_VOICE
    rate = _validate_rate(body.rate)
    audio_dir = store.pdir(pid) / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^0-9A-Za-z]", "", _alias_of(voice))[:20] or "voice"
    fname = f"preview_{slug}_{int(_now() * 1000)}.mp3"
    out = audio_dir / fname
    try:
        comm = edge_tts.Communicate(text, voice, rate=rate)
        await asyncio.wait_for(comm.save(str(out)), timeout=30.0)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="试听合成超时（edge-tts 30s 无响应）")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502,
                            detail=f"试听合成失败：{type(exc).__name__}: {exc}")
    if not out.is_file() or out.stat().st_size == 0:
        raise HTTPException(status_code=502, detail="试听合成失败：输出文件为空")
    _prune_previews(audio_dir)
    return {
        "ok": True,
        "url": _rel_url(pid, f"audio/{fname}"),
        "voice": voice,
        "text": text,
        "rate": rate,
        "bytes": out.stat().st_size,
    }


# ---------------------------------------------------------------- 发布

def _publish_platforms(data: Any) -> dict[str, dict]:
    """publish.json 的两种常见形状都吃：扁平的 {platform: {...}} 或 {"platforms": {...}}。"""
    if not isinstance(data, dict):
        return {}
    inner = data.get("platforms")
    if isinstance(inner, dict):
        return {str(k): v for k, v in inner.items() if isinstance(v, dict)}
    return {str(k): v for k, v in data.items()
            if isinstance(v, dict) and not k.startswith("_")}


def _video_paths(pid: str, meta: dict) -> dict[str, str]:
    """成片映射：优先 final_<platform>.mp4，避免把 base/video_only 等中间件当成品。"""
    root = _project_root(pid)
    out_dir = root / "out"
    out: dict[str, str] = {}
    if not out_dir.is_dir():
        return out
    files = sorted(out_dir.glob("*.mp4"))
    finals = [p for p in files if re.match(r"final[_-][A-Za-z0-9]+$", p.stem)]
    for p in finals:
        key = re.sub(r"^final[_-]", "", p.stem).lower()
        out.setdefault(key, str(p))
    if not out:
        fallback = meta.get("platform") or "douyin"
        for p in files:
            out.setdefault(fallback, str(p))
            break
    return out


@app.get("/api/projects/{pid}/publish")
def get_publish(pid: str) -> dict:
    meta = _meta_or_404(pid)
    payload = _read_publish(pid)
    payload["ok"] = True
    payload["platforms"] = _publish_platforms(payload.get("data"))
    payload["video_paths"] = _video_paths(pid, meta)
    return payload


@app.post("/api/projects/{pid}/publish/rebuild")
async def rebuild_publish(pid: str) -> dict:
    meta = _meta_or_404(pid)
    try:
        from . import publish as publish_mod  # 另一个 agent 负责，可能还不存在
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"发布模块 koubo/publish.py 尚未就绪（{type(exc).__name__}: {exc}）",
            "hint": "等 publish agent 交付后重试；已有 publish.json 会照常展示。",
        }
    if not hasattr(publish_mod, "build_pack"):
        return {"ok": False, "error": "koubo/publish.py 缺少 build_pack()"}
    plan_path = _project_root(pid) / "plan.json"
    if not plan_path.is_file():
        return {"ok": False, "error": "还没有 plan.json：先跑一次「一键出片」"}
    try:
        plan = Plan.load(str(plan_path))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"plan.json 解析失败：{type(exc).__name__}: {exc}"}
    videos = _video_paths(pid, meta)
    if not videos:
        return {"ok": False, "error": "还没有成片：先跑一次渲染"}

    out_dir = store.pdir(pid) / "publish"

    def work() -> Any:
        return publish_mod.build_pack(
            pid=pid,
            plan=plan,
            style_key=meta.get("style") or "knowledge",
            video_paths=videos,
            out_dir=str(out_dir),
        )

    try:
        result = await run_in_threadpool(work)
    except NotImplementedError as exc:
        return {"ok": False, "error": f"发布模块尚未实现：{exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    _BROKER.notify(pid)
    return {"ok": True, "result": result, "publish": get_publish(pid)}


class OpenBody(BaseModel):
    platform: str = ""


@app.post("/api/projects/{pid}/publish/open")
def open_publish(pid: str, body: OpenBody) -> dict:
    _meta_or_404(pid)
    key = (body.platform or "").strip()
    plat = config.PLATFORMS.get(key)
    if plat is None:
        raise HTTPException(status_code=400,
                            detail=f"未知平台：{key}（可选：{', '.join(config.PLATFORMS)}）")
    url = plat.upload_url
    if sys.platform == "darwin":
        cmd = ["open", url]
    elif shutil.which("xdg-open"):
        cmd = ["xdg-open", url]
    else:
        return {"ok": False, "platform": key, "url": url, "opened": False,
                "error": "当前系统没有 open/xdg-open，可手动打开该链接"}
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "platform": key, "url": url, "opened": False,
                "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "platform": key, "url": url, "opened": True}


# ---------------------------------------------------------------- 静态产物

def _resolve_artifact(pid: str, rel: str) -> Path:
    _check_pid(pid)
    if "\x00" in rel or "\\" in rel:
        raise HTTPException(status_code=400, detail="非法路径")
    root = _project_root(pid)
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise HTTPException(status_code=403, detail="禁止访问项目目录之外的文件")
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在：{rel}")
    return target


def _ranged_file(path: Path, request: Request) -> Response:
    """给视频/音频补 Range 支持（拖进度条、边下边播都靠它）。"""
    size = path.stat().st_size
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-cache"}
    range_header = request.headers.get("range")
    if range_header:
        m = re.match(r"bytes=(\d*)-(\d*)\s*$", range_header.strip())
        if m:
            start_s, end_s = m.groups()
            if start_s == "" and end_s != "":
                length = int(end_s)
                start = max(0, size - length)
                end = size - 1
            else:
                start = int(start_s or 0)
                end = int(end_s) if end_s else size - 1
            if start > end or start >= size or size == 0:
                return Response(status_code=416,
                                headers={"Content-Range": f"bytes */{size}"})
            end = min(end, size - 1)
            length = end - start + 1

            def chunks():
                with open(path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        buf = f.read(min(256 * 1024, remaining))
                        if not buf:
                            break
                        remaining -= len(buf)
                        yield buf

            headers.update({
                "Content-Range": f"bytes {start}-{end}/{size}",
                "Content-Length": str(length),
            })
            return StreamingResponse(chunks(), status_code=206,
                                     media_type=mime, headers=headers)
    headers["Content-Length"] = str(size)
    return FileResponse(path, media_type=mime, headers=headers)


@app.api_route("/files/{pid}/{rel:path}", methods=["GET", "HEAD"])
def serve_file(pid: str, rel: str, request: Request) -> Response:
    target = _resolve_artifact(pid, rel)
    response = _ranged_file(target, request)
    if request.method == "HEAD":
        return Response(status_code=200, headers=dict(response.headers))
    return response


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    # SSE 是长连接，给优雅退出一个上限；用 uvicorn CLI 起服务时也建议加
    # --timeout-graceful-shutdown 5
    uvicorn.run("koubo.server:app", host="127.0.0.1",
                port=int(os.environ.get("KOUBO_PORT", "7788")), reload=False,
                timeout_graceful_shutdown=5)
