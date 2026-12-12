"""口播工坊 —— 批量出片队列（攒一晚上稿子，睡前排队，早上收片）。

一条命令把一堆稿子丢进队列：排队跑完 → 出报告 → 失败不拖垮其他条 → 中断能续跑。

    # 目录里所有 .txt/.md 递归收
    python -m koubo.batch ~/稿件/今晚
    # 指定报告根目录 / 并行 2 条 / 每条重试 1 次 / 只跑 90 分钟
    python -m koubo.batch 稿1.txt 稿2.md --out projects/_batch --parallel 2 \
        --retries 1 --budget-minutes 90
    # 只看排期不渲染
    python -m koubo.batch ~/稿件/今晚 --plan-only
    # 端到端自检（隔离工作区，见下）
    python -m koubo.batch --selftest

两个入口（cli.py 就是接这两个）：

    plan_jobs(inputs, ...) -> [job]
    run_queue(jobs, ...)   -> {"ok": n, "failed": n, "skipped": n, "report_json": ...}

状态机
    plan 阶段（每条稿）：new | reuse | skip
        new   = 没跑过 / 稿子改过（sha 变了）
        reuse = 项目在但没跑完（status=running/failed/created）→ 复用项目 id，从断点续跑
        skip  = sha 一致且 meta.status=="done" 且成片还在 → 完全不重新渲染
    run 阶段（每条 job）：done | failed | skipped | not_started
        not_started = 预算到点没轮到（不是在跑的任务，不打断已在跑的）

续跑判据（唯一的真相是稿件内容 sha256，不是文件名、不是修改时间）
    1. 项目 project.json 里的 batch.sha 是"上次入队时的内容指纹"；
    2. 每条存量项目还会用 script.txt 现算一次 sha（手动改过 script.txt 也能对上）；
    3. 命中后：done + 成片在 → skip；否则 reuse，from_stage 看 meta.stage
       （stage=error 时回看 events.jsonl 最后一个业务阶段），plan.json 缺就从头跑。

失败策略
    单条异常不外抛：error 记异常消息（可读）+ traceback 前 20 行；重试 retries 次，
    每次重试前清掉该项目的 .lock（只清死锁/自己的锁，活进程的锁不动），
    从"上次断掉的阶段"接着跑（省掉重跑 TTS）；还失败就 failed，接着下一条。

并发
    jobs_parallel 默认 1，上限 2（ffmpeg 吃多核，再多互相抢核反而更慢），超过就 warn 夹到 2。
    每条项目有各自的 .lock，互不干扰；同 sha 的重复稿在 plan 阶段就被去重，不会两个线程
    抢同一个 project。

预算
    budget_minutes 到点后不再启动新任务，已在跑的不打断；报告里 stopped_by_budget=true。

报告
    <out>/<时间戳>/report.json + report.md：成片绝对路径写全，早上直接拖去发布。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import config, store

SCHEMA = "koubo.batch/1"
# 和 pipeline.STAGES 保持一致（cli.py 用 pipeline.STAGES 做 --from 的选择）
STAGES = ["script", "tts", "subs", "visuals", "audio", "render", "cover", "publish"]
MAX_PARALLEL = 2                 # ffmpeg 吃多核：并发上限硬夹到 2
BATCH_DIRNAME = "_batch"
SCRIPT_SUFFIXES = {".txt", ".md", ".markdown"}

SELFTEST_ENV = "KOUBO_BATCH_SELFTEST"          # 自检子进程标记（防递归）
SELFTEST_WORKSPACE = ("projects", "_selftest", "batch")   # 自检隔离工作区
SELFTEST_ROOT = config.ROOT / "projects" / "_selftest" / "batch"
FIXTURES = SELFTEST_ROOT / "scripts"

EventFn = Callable[[dict], None]


# ================================================================ 小工具

def _warn(msg: str) -> None:
    print(f"[batch] {msg}", file=sys.stderr, flush=True)


def _pdir(pid: str) -> Path:
    """项目目录（不 mkdir，避免顺手给不存在的项目造壳）。"""
    return config.WORKSPACE / str(pid)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _stamp() -> str:
    return time.strftime("%y%m%d-%H%M%S")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize(text: str) -> str:
    """归一化：只抹掉平台差异（CRLF/全角空格/行尾空白），不改正文。

    改一个字 → sha 变 → 整条重跑；这是刻意的（宁可多重跑，不要出旧片）。
    """
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u3000", " ")
    t = "\n".join(ln.rstrip() for ln in t.split("\n"))
    return t.strip("\n") + "\n" if t.strip() else ""


def _count_chars(text: str) -> int:
    return len(re.sub(r"\s", "", text or ""))


def _read_text(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def _fmt_sec(sec: float | None) -> str:
    if sec is None or sec < 0:
        return "—"
    sec = float(sec)
    if sec < 60:
        return f"{sec:.1f}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{int(m)}m{int(s):02d}s"
    h, m = divmod(int(m), 60)
    return f"{h}h{m:02d}m{int(s):02d}s"


def _fmt_duration(sec: float | None) -> str:
    """成片时长（秒）→ 0:38 这种。"""
    if not sec:
        return "—"
    sec = float(sec)
    m, s = divmod(sec, 60)
    if m >= 60:
        h, m = divmod(int(m), 60)
        return f"{h}:{int(m):02d}:{int(s):02d}"
    return f"{int(m)}:{int(s):02d}"


def _video_of(pid: str, meta: dict | None) -> tuple[str, str]:
    """(成片绝对路径, 相对项目目录的路径)；成片不在就返回 ("", 相对路径)。"""
    out = (meta or {}).get("outputs") or {}
    rel = out.get("video") if isinstance(out, dict) else None
    if not rel:
        return "", ""
    p = _pdir(pid) / str(rel)
    return (str(p) if p.is_file() else ""), str(rel)


def _safe_meta(pid: str) -> dict:
    try:
        return store.read_meta(pid)
    except Exception:  # noqa: BLE001 - 项目没了/写坏了都当"没有"
        return {}


def _read_events(pid: str) -> list[dict]:
    try:
        evs, _ = store.read_events(pid)
        return evs
    except Exception:  # noqa: BLE001
        return []


def _clamp_parallel(n: int) -> int:
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 1
    if n < 1:
        n = 1
    if n > MAX_PARALLEL:
        _warn(f"jobs_parallel={n} 超过上限 {MAX_PARALLEL}（ffmpeg 吃多核，再多只会互相拖），"
              f"已夹到 {MAX_PARALLEL}")
        n = MAX_PARALLEL
    return n


def _pipeline():
    from . import pipeline
    return pipeline


def _lock_owner(pid: str) -> int | None:
    """返回正在渲染该项目的**别的**进程 pid；None = 没人在跑（或锁是自己的/死的）。"""
    info = None
    try:
        info = _pipeline().lock_info(pid)
    except Exception:  # noqa: BLE001
        return None
    if not info:
        return None
    try:
        owner = int(info.get("pid") or 0)
    except (TypeError, ValueError):
        return -1
    if owner and owner == os.getpid():
        return None          # 自己上次半截留下的锁：run_project 会自己接管
    return owner or -1


def _clear_stale_lock(pid: str) -> bool:
    """重试前"换干净环境"：只清死锁/自己的锁，活进程的锁一根手指都不动。"""
    lock = _pdir(pid) / ".lock"
    if not lock.exists():
        return False
    owner = _lock_owner(pid)
    if owner is not None and owner not in (0, -1):
        _warn(f"{pid} 的 .lock 被活进程 {owner} 持有，不动它（这条会记为失败，别硬抢）")
        return False
    try:
        lock.unlink()
        return True
    except OSError:
        return False


# ================================================================ 输入展开

def _path_like(line: str) -> bool:
    s = line.strip()
    return "/" in s or "\\" in s or Path(s).suffix.lower() in SCRIPT_SUFFIXES


def _looks_like_manifest(lines: list[str]) -> bool:
    """所有非注释行都是**存在的文件路径** → 这是个清单，不是稿子。

    全都"像路径"但有不存在 → 是清单写错了，直接报错（别把它当稿子静默出片）。
    """
    real = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]
    if not real:
        return False
    exists = [Path(ln).expanduser().is_file() for ln in real]
    if all(exists):
        return True
    if all(_path_like(ln) for ln in real):
        missing = [ln for ln, ok in zip(real, exists) if not ok]
        raise FileNotFoundError("清单里有不存在的稿子：" + "、".join(missing[:5]))
    return False


def _expand_input(raw: str) -> list[tuple[str, str, bool]]:
    """一个 input → [(路径, 正文, 是否内联)]. 支持目录 / 文件 / 清单 / 一行一条稿。"""
    p = Path(raw).expanduser()
    if p.is_dir():
        out: list[tuple[str, str, bool]] = []
        for f in sorted(p.rglob("*")):
            if not f.is_file() or f.suffix.lower() not in SCRIPT_SUFFIXES:
                continue
            rel_parts = f.relative_to(p).parts
            if any(part.startswith((".", "_")) for part in rel_parts):
                continue          # 跳过 .git / _draft 这类
            out.append((str(f.resolve()), _read_text(f), False))
        return out
    if p.is_file():
        text = _read_text(p)
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if _looks_like_manifest(lines):
            got: list[tuple[str, str, bool]] = []
            for ln in lines:
                if ln.strip().startswith("#"):
                    continue
                got.extend(_expand_input(ln.strip()))
            return got
        return [(str(p.resolve()), text, False)]

    # 不是路径：先挡住"路径写错了"（否则会被当成一行稿子，静默出一条错片）
    looks_like_path = ("/" in raw or "\\" in raw
                       or raw.strip().lower().endswith(tuple(SCRIPT_SUFFIXES)))
    if looks_like_path and "\n" not in raw.strip():
        raise FileNotFoundError(f"输入不存在：{raw}")

    # 当"一行一条稿"的清单处理（每行一条稿子正文）
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) > 1 and _looks_like_manifest(lines):
        got = []
        for ln in lines:
            got.extend(_expand_input(ln))
        return got
    if not lines:
        return []
    return [(f"inline:{i + 1}", ln, True) for i, ln in enumerate(lines)]


# ================================================================ 项目索引（续跑用）

class _ProjectBook:
    """存量项目按稿件 sha 建索引：同 sha = 同一份稿，能 skip 就 skip，能续就续。"""

    def __init__(self) -> None:
        self.by_sha: dict[str, list[dict]] = {}

    @classmethod
    def load(cls) -> "_ProjectBook":
        book = cls()
        try:
            metas = store.list_projects(limit=500)
        except Exception as e:  # noqa: BLE001
            _warn(f"读项目列表失败，本次当没有历史项目：{e}")
            metas = []
        for meta in metas:
            pid = str(meta.get("id") or "")
            if not pid:
                continue
            sp = _pdir(pid) / "script.txt"
            text = _read_text(sp) if sp.is_file() else ""
            sha = _sha(_normalize(text))
            video, _rel = _video_of(pid, meta)
            rec = {
                "pid": pid,
                "meta": meta,
                "sha": sha,
                "status": str(meta.get("status") or ""),
                "done": str(meta.get("status") or "") == "done",
                "video": video,
                "batch": meta.get("batch") or {},
                "updated": float(meta.get("updated") or 0),
            }
            book.by_sha.setdefault(sha, []).append(rec)
        return book

    def pick(self, sha: str, path: str) -> dict | None:
        cands = self.by_sha.get(sha) or []
        if not cands:
            return None
        src = ""
        if path and not str(path).startswith("inline:"):
            src = os.path.abspath(str(path))

        def rank(c: dict) -> tuple:
            b = c.get("batch") or {}
            same_src = bool(src and b.get("source")
                            and os.path.abspath(str(b["source"])) == src)
            return (1 if b.get("sha") == sha else 0, 1 if same_src else 0,
                    1 if c["done"] else 0, c["updated"])

        return max(cands, key=rank)


def _pick_title(text: str, path: str, *, inline: bool) -> str:
    """标题：优先用稿件自己的首行（和 koubo make 一致），空稿退回文件名。"""
    text = text or ""
    if not text.strip():
        return (Path(path).stem if not inline else "未命名稿")[:40]
    title = ""
    try:
        from . import script as script_mod
        title = (script_mod.parse(text).title or "").strip()
    except Exception:  # noqa: BLE001 - 解析失败不该挡排期
        title = ""
    if not title:
        first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        title = re.split(r"[。！？，,!?、\s]", first)[0]
    if not title:
        title = Path(path).stem if not inline else "未命名稿"
    # 稿件里常带 markdown 记号（## 标题 / > 引用 / - 列表），标题里去掉
    title = re.sub(r"^[#>*\-—\s]+", "", title).strip("：:，,。.")
    return (title or Path(path).stem)[:40]


# ================================================================ 排期

def plan_jobs(inputs: list[str], *, out_dir: str | None = None, style: str = "knowledge",
              platform: str = "douyin", platforms: list[str] | None = None,
              rate: str = "+0%", voice: str | None = None,
              options: dict | None = None, resume: bool = True) -> list[dict]:
    """把一堆输入排成队列（不渲染、不建项目，只读存量状态）。

    返回每条：
        {"path","title","script","sha","project_id"|None,"state":"new|reuse|skip", ...}
    额外字段（run_queue 会用，CLI 可忽略）：chars / style / platform / platforms /
        rate / voice / options / out_dir / note / from_stage / existing_status /
        dedupe_of / index。

    inputs: .txt/.md 文件、目录（递归收 *.txt/*.md）、或"一行一条稿"的清单文本。
    resume: False = 忽略历史项目，全部当新稿（run_queue 也会按这个跑）。
    """
    if style not in config.STYLES:
        raise ValueError(f"未知风格 {style!r}，可选：{', '.join(config.STYLES)}")
    plats = [str(p).strip() for p in (platforms or []) if str(p).strip()]
    if platforms:
        bad = [p for p in plats if p not in config.PLATFORMS]
    else:
        bad = []
    if bad:
        raise ValueError(f"未知平台 {bad}，可选：{', '.join(config.PLATFORMS)}")
    if platform not in config.PLATFORMS:
        raise ValueError(f"未知平台 {platform!r}，可选：{', '.join(config.PLATFORMS)}")
    master = plats[0] if plats else platform
    extras = plats[1:]

    entries: list[tuple[str, str, bool]] = []
    for raw in inputs or []:
        got = _expand_input(str(raw))
        if not got:
            _warn(f"这个输入里没有稿子，跳过：{raw}")
        entries.extend(got)
    if not entries:
        raise ValueError("没有可跑的稿子：inputs 里没有 .txt/.md 文件，也没有稿子文本")

    book = _ProjectBook.load() if resume else None
    jobs: list[dict] = []
    seen: dict[str, int] = {}

    for path, text, inline in entries:
        script = _normalize(text)
        sha = _sha(script)
        title = _pick_title(script, path, inline=inline)
        job: dict = {
            "path": path,
            "title": title,
            "script": script,
            "sha": sha,
            "project_id": None,
            "state": "new",
            "chars": _count_chars(script),
            "style": style,
            "platform": master,
            "platforms": extras,
            "rate": rate,
            "voice": voice,
            "options": dict(options or {}),
            "out_dir": str(out_dir) if out_dir else "",
            "note": "",
            "from_stage": "",
            "existing_status": "",
            "dedupe_of": None,
            "index": len(jobs),
        }
        first = seen.get(sha)
        if first is not None:
            job.update(state="skip", project_id=jobs[first]["project_id"],
                       dedupe_of=first,
                       note=f"和 #{(jobs[first]['index'] + 1)} 是同一份稿（内容 sha 相同），不重复跑")
            jobs.append(job)
            continue
        seen[sha] = len(jobs)

        cand = book.pick(sha, path) if book else None
        if cand:
            job["project_id"] = cand["pid"]
            job["existing_status"] = cand["status"]
            owner = _lock_owner(cand["pid"])
            if cand["done"] and cand["video"]:
                job.update(state="skip", note="已出过片且稿件没变（sha 一致）")
            elif cand["done"] and not cand["video"]:
                job.update(state="reuse",
                           note="标记完成但成片不见了，从头重跑")
                job["from_stage"] = "all"
            elif owner is not None and owner not in (0, -1):
                job.update(state="skip",
                           note=f"项目正被进程 {owner} 渲染，本批不碰（避免锁死别人的任务）")
            else:
                job.update(state="reuse",
                           note=f"接着上次跑（status={cand['status'] or '?'}）")
                job["from_stage"] = _infer_from_stage(cand["pid"], cand["meta"])
        jobs.append(job)
    return jobs


# ================================================================ 断点

def _infer_from_stage(pid: str, meta: dict | None = None) -> str:
    """从哪一阶段接着跑：meta.stage 优先，其次 events.jsonl 最后一个业务阶段。

    返回 "all" 表示从头来（plan.json 没了 / 成片被删了 / 压根没跑过）。
    """
    meta = meta if isinstance(meta, dict) and meta else _safe_meta(pid)
    d = _pdir(pid)
    if not (d / "plan.json").is_file():
        return "all"
    if str(meta.get("status") or "") == "done":
        video, _rel = _video_of(pid, meta)
        if not video:
            # 成片被删了：单独重跑 publish 救不回来，只能整条重来
            return "all"
    stage = meta.get("stage")
    if stage in STAGES:
        return str(stage)
    for ev in reversed(_read_events(pid)):
        if ev.get("stage") in STAGES:
            return str(ev["stage"])
    return "all"


# ================================================================ 跑一条

def _run_one(job: dict, *, retries: int, batch_id: str, resume: bool,
             on_event: EventFn | None = None) -> dict:
    """跑一条：建/复用项目 → 从断点跑 → 失败重试 → 返回 item（永不抛异常）。"""
    t0 = time.time()
    title = str(job.get("title") or "未命名")
    path = str(job.get("path") or "")
    state = str(job.get("state") or "new")
    pid = job.get("project_id")
    master = str(job.get("platform") or "douyin")
    extras = [str(p) for p in (job.get("platforms") or []) if str(p) and str(p) != master]
    from_stage = ""
    meta: dict = {}

    # ---------------- 建项目 / 复用项目
    if state == "new" or not pid or not resume:
        try:
            meta = store.create(title, str(job.get("script") or ""),
                                voice=job.get("voice"), style=str(job.get("style") or "knowledge"),
                                platform=master, rate=str(job.get("rate") or "+0%"),
                                options=dict(job.get("options") or {}))
            pid = str(meta["id"])
            state = "new"
        except Exception as e:  # noqa: BLE001
            return _item(job, status="failed", elapsed=round(time.time() - t0, 1),
                         error=f"建项目失败：{e}",
                         traceback_head="\n".join(traceback.format_exc().splitlines()[:20]))
    else:
        meta = _safe_meta(pid)
        if not meta:                      # 项目目录被删了：当新稿处理
            try:
                meta = store.create(title, str(job.get("script") or ""),
                                    voice=job.get("voice"),
                                    style=str(job.get("style") or "knowledge"),
                                    platform=master, rate=str(job.get("rate") or "+0%"),
                                    options=dict(job.get("options") or {}))
                pid = str(meta["id"])
                state = "new"
            except Exception as e:  # noqa: BLE001
                return _item(job, status="failed", elapsed=round(time.time() - t0, 1),
                             error=f"建项目失败：{e}",
                             traceback_head="\n".join(
                                 traceback.format_exc().splitlines()[:20]))
        else:
            state = "reuse"
            try:
                store.write_meta(pid, batch={**dict(meta.get("batch") or {}),
                                             "sha": job.get("sha"), "path": path,
                                             "batch_id": batch_id,
                                             "out_dir": str(job.get("out_dir") or "")})
            except Exception as e:  # noqa: BLE001
                _warn(f"{pid} 写 batch 标记失败（不影响出片）：{e}")

    # 新项目也留一条 batch 标记：下次续跑靠它 + script.txt 的 sha 双保险
    if state == "new" and pid:
        try:
            store.write_meta(pid, batch={"sha": job.get("sha"), "path": path,
                                         "batch_id": batch_id, "title": title,
                                         "out_dir": str(job.get("out_dir") or "")})
        except Exception as e:  # noqa: BLE001
            _warn(f"{pid} 写 batch 标记失败（不影响出片）：{e}")

    # ---------------- 跑（失败重试，每次换干净环境）
    attempts = 0
    ok = False
    error = ""
    tb_head = ""
    try:
        pipeline = _pipeline()
    except Exception as e:  # noqa: BLE001
        return _item(job, status="failed", elapsed=round(time.time() - t0, 1),
                     error=f"pipeline 导入失败：{e}",
                     traceback_head="\n".join(traceback.format_exc().splitlines()[:20]))

    from_stage = str(job.get("from_stage") or _infer_from_stage(pid, meta))
    while True:
        attempts += 1
        try:
            meta = pipeline.run_project(pid, from_stage=from_stage,
                                        platforms=extras or None, on_event=None)
            ok = True
            break
        except Exception as e:  # noqa: BLE001 - 单条失败不许拖垮队列
            error = str(e) or type(e).__name__
            tb_head = "\n".join(traceback.format_exc().splitlines()[:20])
            if attempts > retries:
                break
            _warn(f"第 {attempts} 次失败（{title}）：{error} — 清理后重试"
                  f"（第 {attempts + 1}/{retries + 1} 次）")
            _clear_stale_lock(pid)       # 换一次干净环境
            time.sleep(0.8)              # 让上一位 ffmpeg 子进程彻底收尸
            try:
                meta = _safe_meta(pid)
                from_stage = _infer_from_stage(pid, meta)
            except Exception:  # noqa: BLE001
                from_stage = "all"

    elapsed = round(time.time() - t0, 1)
    meta = meta if isinstance(meta, dict) and meta else _safe_meta(pid)
    video, video_rel = _video_of(pid, meta)
    if ok and not video:
        ok = False
        error = "流水线跑完了但找不到成片（outputs.video 为空或文件已删）"
        tb_head = tb_head or ""
    out = (meta.get("outputs") or {}) if isinstance(meta, dict) else {}
    duration = out.get("duration") if isinstance(out, dict) else None
    if duration is None:
        duration = meta.get("duration") if isinstance(meta, dict) else None
    return _item(job, status="done" if ok else "failed", elapsed=elapsed, error=error,
                 traceback_head=tb_head, pid=pid, state=state, video=video,
                 video_rel=video_rel, attempts=attempts, from_stage=from_stage,
                 duration=duration,
                 project_error=str(meta.get("error") or "") if isinstance(meta, dict) else "")


def _item(job: dict, *, status: str, elapsed: float = 0.0, error: str = "",
          traceback_head: str = "", pid: str = "", state: str = "",
          video: str = "", video_rel: str = "", attempts: int = 0,
          from_stage: str = "", duration: float | None = None,
          project_error: str = "", note: str = "") -> dict:
    return {
        "index": int(job.get("index", 0)) + 1,
        "job_index": int(job.get("index", 0)),
        "path": str(job.get("path") or ""),
        "file": Path(str(job.get("path") or "")).name
                if job.get("path") and not str(job.get("path")).startswith("inline:")
                else str(job.get("path") or ""),
        "title": str(job.get("title") or ""),
        "sha": str(job.get("sha") or ""),
        "chars": int(job.get("chars") or 0),
        "project_id": pid or job.get("project_id") or "",
        "state": state or str(job.get("state") or "new"),
        "status": status,
        "elapsed": round(float(elapsed), 1),
        "duration": duration,
        "video": video,
        "video_rel": video_rel,
        "error": error or None,
        "project_error": project_error or None,
        "traceback": traceback_head or None,
        "attempts": attempts,
        "from_stage": from_stage or None,
        "note": note or job.get("note") or "",
    }


def _skip_item(i: int, job: dict, *, reason: str) -> dict:
    pid = str(job.get("project_id") or "")
    meta = _safe_meta(pid) if pid else {}
    video, video_rel = _video_of(pid, meta) if pid else ("", "")
    out = (meta.get("outputs") or {}) if isinstance(meta, dict) else {}
    duration = out.get("duration") if isinstance(out, dict) else None
    return _item(job, status="skipped", elapsed=0.0, pid=pid,
                 state=str(job.get("state") or "skip"), video=video,
                 video_rel=video_rel, duration=duration or meta.get("duration"),
                 note=reason)


def _not_started_item(i: int, job: dict, *, reason: str) -> dict:
    return _item(job, status="not_started", state=str(job.get("state") or "new"),
                 note=reason)


# ================================================================ 队列

def run_queue(jobs: list[dict], *, jobs_parallel: int = 1, retries: int = 1,
              on_event: EventFn | None = None, resume: bool = True,
              budget_minutes: float | None = None) -> dict:
    """跑队列：并发 ≤2、单条失败隔离、到预算不再启动、最后出报告。

    on_event 回调（单线程顺序调用，从不会被多线程交错）：
        {"state": "start|done|fail|skip", "index": 0, "job_index": 0, "no": 1,
         "total": 6, "title": "...", "pct": 33.3, ...}
        index 从 0 开始（= jobs 下标，打印时 +1）；pct = 整体完成百分比；
        done/fail 额外带 elapsed/video/error/project_id。
    """
    jobs = list(jobs or [])
    if not jobs:
        raise ValueError("队列是空的")
    parallel = _clamp_parallel(jobs_parallel)
    retries = max(0, int(retries))
    budget_s = None if budget_minutes is None else max(0.0, float(budget_minutes)) * 60.0

    batch_id = _stamp()
    out_root = ""
    for j in jobs:
        if j.get("out_dir"):
            out_root = str(j["out_dir"])
            break
    report_base = Path(out_root) if out_root else (config.WORKSPACE / BATCH_DIRNAME)
    batch_dir = _resolve_batch_dir(report_base, batch_id)
    batch_dir.mkdir(parents=True, exist_ok=True)

    total = len(jobs)
    started_at = _now_iso()
    t0 = time.time()
    progress = {"finished": 0}
    items: list[dict | None] = [None] * total
    stopped = False
    interrupted = False
    fatal: BaseException | None = None

    def emit(state: str, i: int, job: dict, **extra) -> None:
        if on_event is None:
            return
        ev = {
            "state": state,
            "index": i,            # 0 起（= jobs 下标），CLI 里 ev["index"] + 1 就是 [1/N]
            "job_index": i,        # 同上，语义更明确
            "no": i + 1,           # 1 起，给"直接打印"用
            "total": total,
            "title": str(job.get("title") or "")[:40],
            "pct": round(100.0 * progress["finished"] / total, 1) if total else 0.0,
        }
        ev.update(extra)
        try:
            on_event(ev)
        except Exception:  # noqa: BLE001 - 回调坏了不级联
            pass

    def planned_skip(job: dict) -> bool:
        if job.get("dedupe_of") is not None:
            return True          # 同批重复稿：永远不跑第二遍
        return bool(resume and job.get("state") == "skip" and job.get("project_id"))

    def drain(futs: dict) -> None:
        done_futs, _ = wait(list(futs.keys()), return_when=FIRST_COMPLETED)
        for fut in done_futs:
            i = futs.pop(fut)
            try:
                item = fut.result()
            except BaseException as e:  # noqa: BLE001 - 兜底：worker 不该抛
                item = _item(jobs[i], status="failed",
                             error=f"worker 异常：{e}",
                             traceback_head="\n".join(
                                 traceback.format_exc().splitlines()[:20]))
            items[i] = item
            progress["finished"] += 1
            ok = item["status"] == "done"
            emit("done" if ok else "fail", i, jobs[i],
                 elapsed=item["elapsed"], video=item.get("video") or "",
                 error=item.get("error"), project_id=item.get("project_id"))

    futs: dict = {}
    pool = ThreadPoolExecutor(max_workers=parallel)
    try:
        for i, job in enumerate(jobs):
            if planned_skip(job):
                items[i] = _skip_item(i, job, reason=job.get("note") or "已完成，跳过")
                progress["finished"] += 1
                emit("skip", i, job, video=items[i].get("video") or "",
                     project_id=items[i].get("project_id"))
                continue
            if stopped:
                items[i] = _not_started_item(i, job, reason="预算到点，未启动")
                continue
            while len(futs) >= parallel:
                drain(futs)
            if budget_s is not None and (time.time() - t0) >= budget_s:
                stopped = True
                _warn(f"预算 {_fmt_sec(budget_s)} 已到，不再启动新任务"
                      f"（第 {i + 1}/{total} 条起不跑；正在跑的 {len(futs)} 条不打断）")
                items[i] = _not_started_item(i, job, reason="预算到点，未启动")
                continue
            emit("start", i, job, project_id=job.get("project_id") or "",
                 from_stage=job.get("from_stage") or "")
            futs[pool.submit(_run_one, job, retries=retries, batch_id=batch_id,
                             resume=resume)] = i
            while len(futs) >= parallel:
                drain(futs)
        while futs:
            drain(futs)
    except KeyboardInterrupt:
        interrupted = True
        _warn("收到中断：不再启动新任务，等正在跑的收尾后写报告…")
    except BaseException as e:  # noqa: BLE001
        fatal = e
        traceback.print_exc()
    finally:
        pool.shutdown(wait=True)
        elapsed = round(time.time() - t0, 1)
        for i in range(total):
            if items[i] is None:
                items[i] = _not_started_item(
                    i, jobs[i],
                    reason="队列中断，未启动" if (interrupted or fatal) else "预算到点，未启动")
        result = {
            "schema": SCHEMA,
            "batch_id": batch_id,
            "started_at": started_at,
            "finished_at": _now_iso(),
            "elapsed": elapsed,
            "ok": sum(1 for it in items if it and it["status"] == "done"),
            "failed": sum(1 for it in items if it and it["status"] == "failed"),
            "skipped": sum(1 for it in items if it and it["status"] == "skipped"),
            "not_started": sum(1 for it in items if it and it["status"] == "not_started"),
            "total": total,
            "stopped_by_budget": bool(stopped),
            "budget_minutes": budget_minutes,
            "jobs_parallel": parallel,
            "retries": retries,
            "resume": bool(resume),
            "interrupted": bool(interrupted),
            "workspace": str(config.WORKSPACE),
            "out_dir": str(batch_dir),
            "items": [it for it in items if it],
        }
        try:
            report_json, report_md = _write_reports(batch_dir, result)
            result["report_json"] = report_json
            result["report_md"] = report_md
        except Exception as e:  # noqa: BLE001 - 报告写挂了也别丢结果
            _warn(f"报告写入失败：{e}")
            result["report_json"] = ""
            result["report_md"] = ""
    if fatal is not None:
        raise fatal
    return result


def _resolve_batch_dir(base: Path, batch_id: str) -> Path:
    d = base / batch_id
    n = 1
    while d.exists():            # 同一秒跑两批：加后缀，不覆盖上一批的报告
        n += 1
        d = base / f"{batch_id}-{n}"
    return d


# ================================================================ 报告

def _write_reports(batch_dir: Path, res: dict) -> tuple[str, str]:
    batch_dir.mkdir(parents=True, exist_ok=True)
    json_path = batch_dir / "report.json"
    md_path = batch_dir / "report.md"
    payload = {**res, "report_json": str(json_path), "report_md": str(md_path)}
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(_render_md(res), encoding="utf-8")
    return str(json_path), str(md_path)


def _md_cell(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def _render_md(res: dict) -> str:
    items = res.get("items") or []
    ok = res.get("ok", 0)
    failed = res.get("failed", 0)
    skipped = res.get("skipped", 0)
    not_started = res.get("not_started", 0)
    budget = res.get("budget_minutes")
    head = [
        f"# 批量出片报告 · {res.get('batch_id', '')}",
        "",
        f"- 队列 **{res.get('total', len(items))} 条**：成功 **{ok}** · 失败 **{failed}** · "
        f"跳过 **{skipped}** · 未启动 **{not_started}**",
        f"- 总耗时 **{_fmt_sec(res.get('elapsed'))}**"
        f"（{res.get('started_at', '')} → {res.get('finished_at', '')}）",
        f"- 并发 {res.get('jobs_parallel')} · 每条最多重试 {res.get('retries')} 次 · "
        f"续跑 {'开' if res.get('resume') else '关'}",
    ]
    if budget is None:
        head.append("- 预算：未设")
    elif res.get("stopped_by_budget"):
        head.append(f"- 预算 **{budget} 分钟**：⏹ **已到点停止**（正在跑的任务不打断，"
                    f"后 {not_started} 条没启动）")
    else:
        head.append(f"- 预算 {budget} 分钟：未触发停止")
    if res.get("interrupted"):
        head.append("- ⚠️ 本批被中断（Ctrl-C），报告只覆盖已完成的条目")
    head += ["", f"- 工作区 `{res.get('workspace', '')}`", f"- 报告目录 `{res.get('out_dir', '')}`", ""]

    # ---- 全表
    rows = ["## 全部稿件", "",
            "| # | 稿子 | 标题 | 字数 | 时长 | 状态 | 耗时 | 成片（绝对路径） |",
            "|--:|---|---|--:|--:|---|---:|---|"]
    icon = {"done": "✅ 完成", "failed": "❌ 失败",
            "skipped": "⏭ 跳过", "not_started": "⏸ 未启动"}
    for it in items:
        video = it.get("video") or ""
        rows.append(
            f"| {it.get('index')} | {_md_cell(it.get('file'))} | {_md_cell(it.get('title'))} | "
            f"{it.get('chars')} | {_fmt_duration(it.get('duration'))} | "
            f"{icon.get(it.get('status'), it.get('status'))} | "
            f"{_fmt_sec(it.get('elapsed'))} | "
            f"{f'`{video}`' if video else '—'} |")
    out = head + rows

    # ---- 成片清单（早上直接拖去发布）
    videos = [it for it in items if it.get("status") == "done" and it.get("video")]
    if videos:
        out += ["", "## 成片（直接拖去发布）", ""]
        for it in videos:
            out.append(f"{it.get('index')}. `{it.get('video')}`  "
                       f"— {_md_cell(it.get('title'))}（{_fmt_duration(it.get('duration'))}）")

    # ---- 失败
    bad = [it for it in items if it.get("status") == "failed"]
    if bad:
        out += ["", "## 失败（不影响其他条目）", ""]
        for it in bad:
            out.append(f"### #{it.get('index')} · {it.get('file')} · {it.get('title')}")
            out.append("")
            out.append(f"- 原因：`{it.get('error') or '未知'}`")
            out.append(f"- 尝试：{it.get('attempts') or 0} 次"
                       f"（每次重试前清理 .lock）")
            if it.get("from_stage"):
                out.append(f"- 断点：`{it.get('from_stage')}`")
            out.append(f"- 稿件：`{it.get('path')}`")
            if it.get("project_id"):
                out.append(f"- 项目目录：`{_pdir(str(it['project_id']))}`")
            if it.get("note"):
                out.append(f"- 备注：{_md_cell(it.get('note'))}")
            if it.get("traceback"):
                out.append("")
                out.append("<details><summary>traceback（前 20 行）</summary>")
                out.append("")
                out.append("```")
                out.append(str(it["traceback"]))
                out.append("```")
                out.append("</details>")
            out.append("")

    # ---- 跳过
    skips = [it for it in items if it.get("status") == "skipped"]
    if skips:
        out += ["", "## 跳过（续跑 / 去重）", "",
                "| # | 稿子 | 复用项目 | 原因 | 成片 |", "|--:|---|---|---|---|"]
        for it in skips:
            out.append(f"| {it.get('index')} | {_md_cell(it.get('file'))} | "
                       f"`{it.get('project_id') or '—'}` | {_md_cell(it.get('note'))} | "
                       f"{f'`{it.get('video')}`' if it.get('video') else '—'} |")

    # ---- 未启动
    ns = [it for it in items if it.get("status") == "not_started"]
    if ns:
        out += ["", "## 未启动", "",
                "| # | 稿子 | 标题 | 原因 |", "|--:|---|---|---|"]
        for it in ns:
            out.append(f"| {it.get('index')} | {_md_cell(it.get('file'))} | "
                       f"{_md_cell(it.get('title'))} | {_md_cell(it.get('note'))} |")

    out += ["", "---", "",
            "报告由 `python -m koubo.batch` 生成；`report.json` 是同一份数据的机器可读版。", ""]
    return "\n".join(out)


# ================================================================ CLI

_ICON = {"start": "▶", "done": "✓", "fail": "✗", "skip": "⏭"}


def _console_events(ev: dict) -> None:
    st = str(ev.get("state") or "")
    icon = _ICON.get(st, "·")
    title = str(ev.get("title") or "")[:22]
    tail = ""
    if st in ("done", "fail"):
        tail = f"  {_fmt_sec(ev.get('elapsed'))}"
        if st == "fail" and ev.get("error"):
            tail += f"  {str(ev['error'])[:56]}"
        elif ev.get("video"):
            tail += f"  {Path(str(ev['video'])).name}"
    elif st == "start" and ev.get("from_stage"):
        tail = f"  from {ev['from_stage']}"
    print(f"[{ev.get('no', ev['index'] + 1):>2}/{ev['total']}] {icon} {st:<5} {title}{tail}",
          flush=True)


def _print_plan(jobs: list[dict]) -> None:
    print(f"\n排期：{len(jobs)} 条")
    for j in jobs:
        extra = f"   ← {j['note']}" if j.get("note") else ""
        pid = f" [{j['project_id']}]" if j.get("project_id") else ""
        print(f"  {j['index'] + 1:>2}. {j['state']:<5} {j['chars']:>4}字  "
              f"{j['title'][:26]:<26} {j['path']}{pid}{extra}")


def _print_summary(res: dict) -> None:
    print()
    print(f"队列完成：成功 {res['ok']} · 失败 {res['failed']} · 跳过 {res['skipped']} · "
          f"未启动 {res['not_started']} · 总耗时 {_fmt_sec(res['elapsed'])}")
    if res.get("stopped_by_budget"):
        print(f"  ⏹ 预算 {res.get('budget_minutes')} 分钟到点，后 {res['not_started']} 条没启动")
    for it in res.get("items") or []:
        mark = {"done": "✓", "failed": "✗", "skipped": "⏭", "not_started": "⏸"}.get(
            it["status"], "?")
        tail = it.get("video") or it.get("error") or it.get("note") or ""
        print(f"  {mark} {it['index']:>2}. {it['title'][:22]:<22} "
              f"{it.get('chars', 0):>4}字 {_fmt_sec(it.get('elapsed')):>6}  {tail}")
    if res.get("report_md"):
        print(f"\n报告：{res['report_md']}")
        print(f"      {res['report_json']}")


def _cmd_run(args: argparse.Namespace) -> int:
    if not args.inputs:
        print("没有输入：给 .txt/.md 文件、目录，或一行一条稿的清单（--help 看用法）",
              file=sys.stderr)
        return 2
    platforms = [p.strip() for p in (args.platforms or "").split(",") if p.strip()]
    try:
        jobs = plan_jobs(args.inputs, out_dir=args.out, style=args.style,
                         platform=args.platform, platforms=platforms or None,
                         rate=args.rate, voice=args.voice, resume=not args.no_resume)
    except (ValueError, FileNotFoundError) as e:
        print(f"排期失败：{e}", file=sys.stderr)
        return 2
    _print_plan(jobs)
    if args.plan_only:
        print("\n--plan-only：只排期，不渲染")
        return 0
    res = run_queue(jobs, jobs_parallel=args.parallel, retries=args.retries,
                    on_event=None if args.quiet else _console_events,
                    resume=not args.no_resume, budget_minutes=args.budget_minutes)
    _print_summary(res)
    return 0 if res["failed"] == 0 and not res["interrupted"] else 1


# ================================================================ 自检

EVIDENCE = config.WORKSPACE / "evidence"


def _evidence(name: str, data: dict) -> str:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    p = EVIDENCE / f"{name}.json"
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  证据：{p}")
    return str(p)


def _check(cond: object, label: str, detail: str = "") -> bool:
    ok = bool(cond)
    print(f"  {'✓' if ok else '✗'} {label}" + (f"   {detail}" if detail else ""))
    return ok


def _mtime(path: str) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def _video_stats(items: list[dict]) -> dict:
    els = sorted(float(it.get("elapsed") or 0) for it in items if it.get("status") == "done")
    if not els:
        return {"n": 0}
    mid = els[len(els) // 2]
    return {"n": len(els), "min": els[0], "median": mid, "max": els[-1],
            "mean": round(sum(els) / len(els), 1)}


def _phase_full() -> dict:
    print("\n=== [1/4] 全量跑：6 条稿（预计 5 成功 / 1 失败）===")
    jobs = plan_jobs([str(FIXTURES)], out_dir=str(config.ROOT / "projects" / BATCH_DIRNAME),
                     style="knowledge")
    _print_plan(jobs)
    res = run_queue(jobs, jobs_parallel=1, retries=1, on_event=_console_events)
    _print_summary(res)
    items = res["items"]
    done = [it for it in items if it["status"] in ("done", "skipped")]
    bad = [it for it in items if it["status"] == "failed"]
    checks = {
        "6 条稿全部入队": len(jobs) == 6,
        "最终 5 条有片（本次新渲染 + 续跑跳过）": (res["ok"] + res["skipped"]) == 5,
        "1 条失败": res["failed"] == 1,
        "报告 json 生成": bool(res.get("report_json") and Path(res["report_json"]).is_file()),
        "报告 md 生成": bool(res.get("report_md") and Path(res["report_md"]).is_file()),
        "失败原因可读（空稿）": bool(bad and "文案是空的" in str(bad[0].get("error"))),
        "失败条带 traceback": bool(bad and bad[0].get("traceback")),
        "5 条都有成片文件": all(it.get("video") and Path(it["video"]).is_file() for it in done),
        "成片路径是绝对路径": all(str(it["video"]).startswith("/") for it in done),
    }
    stats = _video_stats(done)
    print(f"\n  单条耗时：最短 {_fmt_sec(stats.get('min'))} · 中位 {_fmt_sec(stats.get('median'))} "
          f"· 最长 {_fmt_sec(stats.get('max'))} · 均值 {_fmt_sec(stats.get('mean'))}")
    ev = {
        "phase": "full",
        "ok": all(checks.values()),
        "checks": checks,
        "result": {k: res[k] for k in ("started_at", "finished_at", "elapsed", "ok", "failed",
                                       "skipped", "not_started", "total", "stopped_by_budget",
                                       "jobs_parallel", "retries", "report_json", "report_md")},
        "elapsed_stats": stats,
        "new_renders": res["ok"],
        "resumed_skips": res["skipped"],
        "items": [{k: it.get(k) for k in ("index", "path", "file", "title", "chars", "duration",
                                          "status", "elapsed", "video", "project_id", "error",
                                          "attempts")} for it in items],
        "video_mtimes": {it["project_id"]: _mtime(it.get("video") or "")
                         for it in done},
    }
    ev["evidence"] = _evidence("01-full", ev)
    return ev


def _phase_resume() -> dict:
    print("\n=== [2/4] 续跑：立刻再跑一次（5 条应全 skip，0 次重新渲染）===")
    jobs = plan_jobs([str(FIXTURES)], style="knowledge")
    _print_plan(jobs)
    pids = {j["project_id"] for j in jobs if j["state"] == "skip" and j.get("project_id")}
    before = {}
    for j in jobs:
        if j.get("project_id"):
            meta = _safe_meta(j["project_id"])
            before[j["project_id"]] = _mtime(_video_of(j["project_id"], meta)[0])
    res = run_queue(jobs, jobs_parallel=1, retries=1, on_event=_console_events)
    _print_summary(res)
    after = {}
    for j in jobs:
        if j.get("project_id"):
            meta = _safe_meta(j["project_id"])
            after[j["project_id"]] = _mtime(_video_of(j["project_id"], meta)[0])
    unchanged = all(before.get(pid) == after.get(pid) for pid in before)
    rerendered = [pid for pid in before if before[pid] != after.get(pid)]
    checks = {
        "5 条直接 skip": sum(1 for j in jobs if j["state"] == "skip") == 5,
        "本轮 0 条成功重跑": res["ok"] == 0,
        "本轮 5 条 skipped": res["skipped"] == 5,
        "成片文件一个都没被重写（mtime 不变）": unchanged,
        "空稿仍失败（重试后放弃，不拖队列）": res["failed"] == 1,
    }
    ev = {
        "phase": "resume",
        "ok": all(checks.values()),
        "checks": checks,
        "plan": [{"file": Path(j["path"]).name, "state": j["state"], "project_id": j["project_id"],
                  "from_stage": j.get("from_stage"), "note": j.get("note")} for j in jobs],
        "result": {k: res[k] for k in ("elapsed", "ok", "failed", "skipped", "not_started",
                                       "total", "report_json", "report_md")},
        "rerendered": rerendered,
        "video_mtimes_before": before,
        "video_mtimes_after": after,
        "skipped_pids": sorted(pids),
    }
    ev["evidence"] = _evidence("02-resume", ev)
    return ev


def _phase_break(full: dict) -> dict:
    print("\n=== [3/4] 断点续跑：把一条项目改成 status=running / stage=visuals，重跑应从 visuals 接上 ===")
    done = [it for it in full["items"] if it["status"] == "done"]
    if not done:
        print("  ✗ 没有已完成的项目可测试")
        return {"phase": "break", "ok": False,
                "checks": {"有已完成项目": False}}
    target = done[0]
    pid, path = target.get("project_id") or "", target.get("path") or ""
    if not pid or not path:
        print(f"  ✗ 证据里缺项目/稿件路径：{target}")
        return {"phase": "break", "ok": False,
                "checks": {"有已完成项目": True, "证据里有 path/project_id": False}}
    d = _pdir(pid)
    ev_before = len(_read_events(pid))
    video_before = _mtime(target.get("video") or "")
    meta = store.read_meta(pid)
    print(f"  选中：{target['file']} → {pid}")
    print(f"  改前：status={meta.get('status')} stage={meta.get('stage')} "
          f"成片 mtime={video_before}")
    store.write_meta(pid, status="running", stage="visuals")
    print("  改后：status=running stage=visuals（模拟头天晚上渲染到一半被关机）")

    meta_before = {"status": meta.get("status"), "stage": meta.get("stage")}
    jobs = plan_jobs([path], style="knowledge")
    _print_plan(jobs)
    job = jobs[0]
    res = run_queue(jobs, jobs_parallel=1, retries=0, on_event=_console_events)
    _print_summary(res)
    item = res["items"][0]
    stages = [str(e.get("stage")) for e in _read_events(pid)[ev_before:]]
    first_stage = next((s for s in stages if s in STAGES), "")
    video_after = _mtime(item.get("video") or "")
    checks = {
        "计划判为 reuse": job["state"] == "reuse",
        "计划断点 = visuals": job.get("from_stage") == "visuals",
        "实际第一条事件 = visuals": first_stage == "visuals",
        "没有重跑 tts": "tts" not in stages,
        "没有重跑 script": "script" not in stages,
        "成片重新生成（mtime 变了）": video_after != video_before and video_after > 0,
        "跑完状态回到 done": item["status"] == "done",
        "报告条目记录 from_stage": item.get("from_stage") == "visuals",
    }
    print(f"\n  本次新产生的事件阶段序列：{' → '.join(stages[:14]) or '（空）'}")
    ev = {
        "phase": "break",
        "ok": all(checks.values()),
        "checks": checks,
        "project_id": pid,
        "meta_before": meta_before,
        "meta_injected": {"status": "running", "stage": "visuals"},
        "plan_state": job["state"],
        "plan_from_stage": job.get("from_stage"),
        "events_after": stages,
        "first_stage": first_stage,
        "video_mtime_before": video_before,
        "video_mtime_after": video_after,
        "result": {k: res[k] for k in ("elapsed", "ok", "failed", "report_json", "report_md")},
        "item": {k: item.get(k) for k in ("status", "from_stage", "elapsed", "video", "chars")},
    }
    ev["evidence"] = _evidence("03-breakpoint", ev)
    return ev


def _write_budget_scripts() -> Path:
    """预算测试用 3 条独立短稿（内容与自检稿不同，保证是"新稿"）。"""
    bdir = SELFTEST_ROOT / "budget_scripts"
    bdir.mkdir(parents=True, exist_ok=True)
    base = [
        "预算测试第一条。一条稿子从配音跑到成片大约要一分钟。"
        "队列在预算到点时不再启动新任务，正在跑的那条也不会被打断。"
        "这条就是被启动的第一条。",
        "预算测试第二条。它大概率轮不到启动，报告里应该标成未启动。",
        "预算测试第三条。它同样应该被预算拦在队列外面。",
    ]
    for i, text in enumerate(base, 1):
        p = bdir / f"{i:02d}-budget-{i}.txt"
        if not p.exists():
            p.write_text(text + "\n", encoding="utf-8")
    return bdir


def _phase_budget() -> dict:
    print("\n=== [4/4] 预算：budget_minutes=0.05（3 秒）应该只启动 1 条就停 ===")
    bdir = _write_budget_scripts()
    # resume=False：每次都当新稿，预算测试结果不受上一次自检影响（会多留 1 个项目，见报告 §9）
    jobs = plan_jobs([str(bdir)], style="minimal", resume=False)
    _print_plan(jobs)
    res = run_queue(jobs, jobs_parallel=1, retries=0, budget_minutes=0.05,
                    on_event=_console_events, resume=False)
    _print_summary(res)
    rj = {}
    try:
        rj = json.loads(Path(res["report_json"]).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        rj = {}
    checks = {
        "报告标了 stopped_by_budget": res["stopped_by_budget"] is True,
        "report.json 里也有 stopped_by_budget": rj.get("stopped_by_budget") is True,
        "只启动了 1 条（1<=启动数<=2）": 1 <= (res["ok"] + res["failed"]) <= 2,
        "后面的条目标成未启动": res["not_started"] >= 1,
        "启动的那条是完整跑完的": res["ok"] == 1 and res["failed"] == 0,
    }
    ev = {
        "phase": "budget",
        "ok": all(checks.values()),
        "checks": checks,
        "budget_minutes": 0.05,
        "result": {k: res[k] for k in ("elapsed", "ok", "failed", "skipped", "not_started",
                                       "total", "stopped_by_budget", "report_json", "report_md")},
        "items": [{k: it.get(k) for k in ("index", "file", "status", "elapsed", "note")}
                  for it in res["items"]],
    }
    ev["evidence"] = _evidence("04-budget", ev)
    return ev


def _print_final_table(full: dict) -> None:
    print("\n" + "=" * 78)
    print("全量跑的 6 条（稿子 / 字数 / 状态 / 耗时 / 成片）")
    print("=" * 78)
    print(f"{'稿子':34} {'字数':>4} {'状态':<8} {'耗时':>8} {'时长':>7}  成片")
    for it in full["items"]:
        v = it.get("video") or it.get("error") or ""
        print(f"{it['file']:34} {it['chars']:>4} {it['status']:<8} "
              f"{_fmt_sec(it['elapsed']):>8} {_fmt_duration(it.get('duration')):>7}  {v}")


def _selftest(args: argparse.Namespace) -> int:
    phases = [p.strip() for p in (args.phases or "").split(",") if p.strip()]
    if any(p in ("resume", "break") for p in phases) and "full" not in phases:
        phases.insert(0, "full")
    print("=" * 78)
    print("口播工坊 · 批量出片队列自检（python -m koubo.batch --selftest）")
    print(f"隔离工作区：{config.WORKSPACE}")
    print(f"自检稿：{FIXTURES}")
    print(f"证据：{EVIDENCE}")
    print(f"阶段：{', '.join(phases)}")
    print("=" * 78)

    print("\n=== [0/4] 造 6 条自检稿 ===")
    gen = config.ROOT / "scripts" / "make_batch_fixtures.py"
    rc = subprocess.call([sys.executable, str(gen)], cwd=str(config.ROOT))
    ok = _check(rc == 0, "自检稿齐了（3 短 / 2 中 / 1 空稿）")

    results: dict[str, dict] = {}
    full: dict = {}

    def run_phase(name: str, fn, *a) -> dict:
        try:
            r = fn(*a)
        except Exception as e:  # noqa: BLE001 - 一个阶段崩了，别把后面的阶段也带走
            traceback.print_exc()
            r = {"phase": name, "ok": False, "error": str(e),
                 "checks": {f"{name} 阶段没抛异常": False}}
        results[name] = r
        return r

    if "full" in phases:
        full = run_phase("full", _phase_full)
        ok &= bool(full.get("ok"))
    if "resume" in phases:
        ok &= bool(run_phase("resume", _phase_resume).get("ok"))
    if "break" in phases:
        ok &= bool(run_phase("break", _phase_break, full).get("ok"))
    if "budget" in phases:
        ok &= bool(run_phase("budget", _phase_budget).get("ok"))

    if full:
        _print_final_table(full)
    print("\n" + "=" * 78)
    print("自检结论")
    print("=" * 78)
    for name, r in results.items():
        checks = r.get("checks") or {}
        passed = sum(1 for v in checks.values() if v)
        print(f"  {'✓' if r.get('ok') else '✗'} {name:<7} {passed}/{len(checks)} 项通过")
        for label, good in checks.items():
            if not good:
                print(f"      ✗ {label}")
    summary = {
        "when": _now_iso(),
        "workspace": str(config.WORKSPACE),
        "fixtures": str(FIXTURES),
        "ok": bool(ok),
        "phases": {k: {"ok": v.get("ok"), "checks": v.get("checks"),
                       "evidence": v.get("evidence")} for k, v in results.items()},
    }
    p = _evidence("00-summary", summary)
    print(f"\n总结果：{'全部通过 ✓' if ok else '有失败项 ✗'}  证据：{p}")
    return 0 if ok else 1


# ================================================================ 入口

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        "koubo.batch",
        description="批量出片队列：一堆稿子排队跑完，出报告，失败不拖垮其他条，中断能续跑",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""例子：
  python -m koubo.batch ~/稿件/今晚                     # 目录递归收 *.txt/*.md
  python -m koubo.batch a.txt b.md --parallel 2        # 并发 2（上限 2）
  python -m koubo.batch 稿子/ --budget-minutes 90      # 90 分钟后不再启动新任务
  python -m koubo.batch 稿子/ --plan-only              # 只排期，不渲染
  python -m koubo.batch --selftest                     # 端到端自检（隔离工作区）
""")
    p.add_argument("inputs", nargs="*",
                   help=".txt/.md 文件、目录（递归收稿）、或一行一条稿的清单")
    p.add_argument("--style", default="knowledge", choices=list(config.STYLES))
    p.add_argument("--platform", default="douyin", choices=list(config.PLATFORMS))
    p.add_argument("--platforms", default="", help="多平台：douyin,bilibili（首个为主平台）")
    p.add_argument("--voice", default=None, help="edge-tts 音色（默认走 tts.DEFAULT_VOICE）")
    p.add_argument("--rate", default="+0%")
    p.add_argument("--parallel", type=int, default=1, help="同时跑几条（1-2，默认 1）")
    p.add_argument("--retries", type=int, default=1, help="单条失败重试次数（默认 1）")
    p.add_argument("--budget-minutes", type=float, default=None,
                   help="排队预算：到点不再启动新任务，正在跑的不打断")
    p.add_argument("--out", default=None, help="报告根目录（默认 <workspace>/_batch）")
    p.add_argument("--no-resume", action="store_true", help="忽略已有项目，全部重出")
    p.add_argument("--plan-only", action="store_true", help="只排期，不渲染")
    p.add_argument("--quiet", action="store_true", help="不打印逐条进度")
    p.add_argument("--selftest", action="store_true", help="端到端自检（隔离到 _selftest/batch）")
    p.add_argument("--phases", default="full,resume,break,budget",
                   help="自检阶段：full,resume,break,budget（逗号分隔）")
    return p


def _reexec_selftest(argv: list[str]) -> int:
    """自检隔离工作区：所有项目/报告都落在 projects/_selftest/batch/ 下。"""
    ws = config.ROOT.joinpath(*SELFTEST_WORKSPACE)
    env = dict(os.environ)
    env["KOUBO_WORKSPACE"] = str(ws)
    env[SELFTEST_ENV] = "1"
    print(f"[batch] 自检隔离工作区：{ws}")
    return subprocess.call([sys.executable, "-m", "koubo.batch", *argv],
                           cwd=str(config.ROOT), env=env)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv and not os.environ.get(SELFTEST_ENV):
        return _reexec_selftest(argv)
    args = build_parser().parse_args(argv)
    if args.selftest:
        return _selftest(args)
    return _cmd_run(args)


if __name__ == "__main__":
    raise SystemExit(main())
