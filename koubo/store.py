"""口播工坊 —— 项目状态存储。

一个项目 = projects/<id>/ 一个目录：
    project.json    元信息 + 状态
    plan.json       画面蓝图
    script.txt      原始文案
    audio/          narration.wav、words.json、每句切片
    cards/          卡片 PNG
    clips/          单镜片段缓存
    out/            final_*.mp4、cover_*.png
    publish/        publish.json、各平台文案、发布清单
    events.jsonl    渲染日志（SSE 推送用）
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from . import config


def new_id(title: str) -> str:
    slug = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fa5]+", "-", title).strip("-")[:24] or "video"
    return f"{time.strftime('%y%m%d')}-{slug}-{uuid.uuid4().hex[:4]}"


def pdir(pid: str) -> Path:
    return config.project_dir(pid)


def now() -> float:
    return time.time()


_WRITE_LOCK = threading.Lock()


def atomic_write_json(path: Path, data: Any) -> None:
    # 并发写（渲染线程池里的 on_event 会同时进来）必须串行 + 各自独立临时文件，
    # 否则两个线程写同一个 .tmp，os.replace 之后留下"半截 JSON"的脏文件。
    with _WRITE_LOCK:
        _atomic_write_json_locked(path, data)


def _atomic_write_json_locked(path: Path, data: Any) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _meta_path(pid: str) -> Path:
    return pdir(pid) / "project.json"


def load_json_tolerant(path: Path) -> dict | list:
    """读 JSON，容忍"尾部多出字节"（多次并发写留下的脏尾巴）。"""
    text = Path(path).read_text(encoding="utf-8", errors="ignore").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    try:
        obj, _ = json.JSONDecoder().raw_decode(text)
        return obj
    except json.JSONDecodeError:
        pass
    # 从尾部一路削，直到能解析（最多削 2% 字节）
    for cut in range(1, max(2, len(text) // 50)):
        try:
            return json.loads(text[:-cut].rstrip().rstrip(",}") + "}")
        except json.JSONDecodeError:
            continue
    raise json.JSONDecodeError("无法修复的 JSON", text, 0)


def read_meta(pid: str) -> dict:
    p = _meta_path(pid)
    if not p.exists():
        raise FileNotFoundError(f"project not found: {pid}")
    data = load_json_tolerant(p)
    if not isinstance(data, dict):
        raise ValueError(f"project.json 结构异常: {p}")
    return data


def write_meta(pid: str, **patch: Any) -> dict:
    meta = {}
    p = _meta_path(pid)
    if p.exists():
        try:
            loaded = load_json_tolerant(p)
            meta = loaded if isinstance(loaded, dict) else {}
        except Exception:  # noqa: BLE001
            meta = {}
        if not meta:
            raise RuntimeError(f"project.json 无法读取，拒绝覆盖（{p}）")
    meta.update(patch)
    meta["updated"] = now()
    atomic_write_json(p, meta)
    return meta


def create(title: str, script: str, *, voice: str, style: str, platform: str,
           rate: str = "+0%", options: dict | None = None) -> dict:
    pid = new_id(title)
    d = pdir(pid)
    (d / "script.txt").write_text(script, encoding="utf-8")
    meta = {
        "id": pid,
        "title": title,
        "voice": voice,
        "rate": rate,
        "style": style,
        "platform": platform,
        "options": options or {},
        "status": "created",      # created|running|done|failed
        "stage": None,
        "pct": 0,
        "created": now(),
        "updated": now(),
        "outputs": {},
        "error": None,
    }
    atomic_write_json(_meta_path(pid), meta)
    return meta


def list_projects(limit: int = 200) -> list[dict]:
    out = []
    if not config.WORKSPACE.exists():
        return out
    for d in config.WORKSPACE.iterdir():
        p = d / "project.json"
        if p.is_file():
            try:
                with open(p, encoding="utf-8") as f:
                    out.append(json.load(f))
            except json.JSONDecodeError:
                continue
    out.sort(key=lambda m: m.get("created", 0), reverse=True)
    return out[:limit]


def emit(pid: str, stage: str, pct: float, msg: str, level: str = "info") -> dict:
    """写一条事件到 events.jsonl，并同步 meta 的 stage/pct。"""
    ev = {"at": now(), "stage": stage, "pct": round(max(0.0, min(100.0, pct)), 1),
          "msg": msg, "level": level}
    d = pdir(pid)
    with open(d / "events.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    try:
        write_meta(pid, stage=stage, pct=ev["pct"])
    except FileNotFoundError:
        pass
    return ev


def read_events(pid: str, offset: int = 0) -> tuple[list[dict], int]:
    """读事件（offset = 已读字节数），返回 (events, new_offset)。"""
    p = pdir(pid) / "events.jsonl"
    if not p.exists():
        return [], 0
    with open(p, "rb") as f:
        f.seek(offset)
        chunk = f.read()
        new_off = f.tell()
    evs = []
    for line in chunk.decode("utf-8", "ignore").splitlines():
        line = line.strip()
        if line:
            try:
                evs.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return evs, new_off


def events_size(pid: str) -> int:
    p = pdir(pid) / "events.jsonl"
    return p.stat().st_size if p.exists() else 0
