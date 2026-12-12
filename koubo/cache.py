"""内容寻址缓存（改稿增量重跑的基础）。

同一个输入 → 同一个 key → 同一份产物。用于三类最贵的中间物：
  * tts    逐句配音（改了第 3 句，只重合成第 3 句）
  * cards  卡片/文字层 PNG（Chrome 出图，一张 0.3-1.1s）
  * clips  镜头片段（ffmpeg 逐镜渲染，一镜 1-3s）

缓存分两种作用域：
  * 全局（`assets/.cache/<ns>/`）：跨项目复用。配音、卡片与项目无关，天然可共享。
  * 项目内（`projects/<id>/.cache/<ns>/`）：只对本项目有意义的东西（比如素材镜头）。

设计原则：**缓存只是加速，命不中就当没有**。任何异常都退化成"直接算"，绝不让缓存
把出片搞挂；产物文件用原子 rename 落盘，避免并发写半个文件。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path

from . import config

GLOBAL_NS = ("tts", "cards", "texts", "covers", "motion", "mix")
HITS: dict[str, int] = {}
MISSES: dict[str, int] = {}
ENABLED = True                     # 全局开关（pipeline 按 options/CLI 设置）


def enabled() -> bool:
    return ENABLED and os.environ.get("KOUBO_NO_CACHE", "") not in ("1", "true", "yes")


def set_enabled(flag: bool) -> None:
    global ENABLED
    ENABLED = bool(flag)


def key(*parts) -> str:
    """把任意可 JSON 化的入参压成稳定短 key。"""
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def root(ns: str, project_dir: str | Path | None = None) -> Path:
    if ns in GLOBAL_NS or project_dir is None:
        base = config.ASSETS / ".cache" / ns
    else:
        base = Path(project_dir) / ".cache" / ns
    return base


def get(ns: str, k: str, suffix: str, project_dir: str | Path | None = None) -> Path | None:
    if not enabled():
        return None
    p = root(ns, project_dir) / f"{k}{suffix}"
    try:
        if p.exists() and p.stat().st_size > 0:
            HITS[ns] = HITS.get(ns, 0) + 1
            return p
    except OSError:
        return None
    MISSES[ns] = MISSES.get(ns, 0) + 1
    return None


def put(ns: str, k: str, src: str | Path, suffix: str | None = None,
        project_dir: str | Path | None = None) -> Path | None:
    """把 src 收进缓存（按内容复制，不改动 src）。"""
    if not enabled():
        return None
    src = Path(src)
    if not src.exists() or src.stat().st_size == 0:
        return None
    sfx = suffix if suffix is not None else src.suffix
    dst = root(ns, project_dir) / f"{k}{sfx}"
    if dst.exists() and dst.stat().st_size == src.stat().st_size:
        return dst
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".tmp-{os.getpid()}-{time.time_ns()}{sfx}")
        shutil.copyfile(src, tmp)
        tmp.replace(dst)
        return dst
    except OSError:
        return None


def restore(ns: str, k: str, suffix: str, dst: str | Path,
            project_dir: str | Path | None = None) -> Path | None:
    """命中就复制到 dst（调用方按原路径使用），返回 dst。"""
    hit = get(ns, k, suffix, project_dir)
    if hit is None:
        return None
    dst = Path(dst)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists() or dst.stat().st_size != hit.stat().st_size:
            shutil.copyfile(hit, dst)
        return dst
    except OSError:
        return None


def counters() -> dict:
    return {"hits": dict(HITS), "misses": dict(MISSES),
            "hit_rate": round(sum(HITS.values()) / max(1, sum(HITS.values()) + sum(MISSES.values())), 3)}


def reset_counters() -> None:
    HITS.clear()
    MISSES.clear()


def stats() -> dict:
    out: dict[str, dict] = {}
    for ns in GLOBAL_NS:
        base = root(ns)
        if not base.exists():
            continue
        files = [p for p in base.iterdir() if p.is_file()]
        out[ns] = {"files": len(files),
                   "mb": round(sum(p.stat().st_size for p in files) / 1e6, 1)}
    return out


def prune(*, keep_days: float | None = None, max_mb: float | None = None) -> dict:
    """按天数或体积清理全局缓存，返回删了多少。"""
    removed = {"files": 0, "mb": 0.0}
    now = time.time()
    for ns in GLOBAL_NS:
        base = root(ns)
        if not base.exists():
            continue
        files = sorted((p for p in base.iterdir() if p.is_file()),
                       key=lambda p: p.stat().st_mtime)
        if keep_days is not None:
            cut = now - keep_days * 86400
            for p in list(files):
                if p.stat().st_mtime < cut:
                    removed["mb"] += p.stat().st_size / 1e6
                    p.unlink(missing_ok=True)
                    removed["files"] += 1
            files = [p for p in files if p.exists()]
        if max_mb is not None:
            total = sum(p.stat().st_size for p in files) / 1e6
            for p in files:
                if total <= max_mb:
                    break
                sz = p.stat().st_size / 1e6
                p.unlink(missing_ok=True)
                total -= sz
                removed["mb"] += sz
                removed["files"] += 1
    removed["mb"] = round(removed["mb"], 1)
    return removed


# ---------------------------------------------------------------- 自检

def selftest() -> int:
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="koubo-cache-"))
    ok = 0
    checks: list[tuple[str, bool]] = []
    k = key({"a": 1, "b": [2, 3]})
    checks.append(("同一个入参 → 同一个 key", k == key({"b": [2, 3], "a": 1})))
    checks.append(("不同入参 → 不同 key", k != key({"a": 1, "b": [2, 4]})))

    src = tmp / "a.txt"
    src.write_text("hello", encoding="utf-8")
    put("tts", k, src, project_dir=tmp)
    hit = get("tts", k, ".txt", project_dir=tmp)
    checks.append(("put 之后 get 能命中", hit is not None and hit.read_text() == "hello"))

    dst = tmp / "out" / "b.txt"
    restored = restore("tts", k, ".txt", dst, project_dir=tmp)
    checks.append(("restore 复制到目标路径", restored is not None and dst.read_text() == "hello"))

    checks.append(("key 不存在时返回 None", get("tts", "nope", ".txt", project_dir=tmp) is None))

    set_enabled(False)
    checks.append(("关掉缓存后命中为 None", get("tts", k, ".txt", project_dir=tmp) is None))
    set_enabled(True)

    empty = tmp / "empty.txt"
    empty.write_text("", encoding="utf-8")
    checks.append(("空文件不入缓存", put("tts", "e", empty, project_dir=tmp) is None))

    print("缓存自检：")
    for name, good in checks:
        print(f"  {'✅' if good else '❌'} {name}")
        ok += bool(good)
    print(f"{ok}/{len(checks)} 通过")
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if ok == len(checks) else 1


if __name__ == "__main__":  # pragma: no cover
    import sys
    sys.exit(selftest())
