"""动效素材库：把"卡的动效"从每项目现渲，变成全局一次渲、处处复用。

背景：Remotion 出的动效 WebM 单卡 ~14s，比 PNG 多帧贵 2.9 倍；但它**只取决于卡的内容**
（模板 + data + 风格 + 宽度 + 时长），跟项目无关。所以：

* 同一张卡在**第二次**出现（重跑、换画幅、批量里的相似条目、演示/模板卡）→ 0 成本；
* 想彻底避开首渲成本 → `motionlib.build()` 提前把常用卡渲好（睡前预热、CI 预热）。

一条命令：

    ./.venv/bin/python -m koubo.motionlib --stats          # 看库里有什么
    ./.venv/bin/python -m koubo.motionlib --build <项目id>  # 预热某项目的动效卡
    ./.venv/bin/python -m koubo.motionlib --prune --keep-days 30
"""
from __future__ import annotations

import json
import time
import zipfile
from pathlib import Path

from . import cache, config, store

NS = "motion"


def stats() -> dict:
    base = cache.root(NS)
    if not base.exists():
        return {"files": 0, "mb": 0.0, "hours": 0.0, "seconds_saved": 0.0}
    files = [p for p in base.iterdir() if p.is_file() and p.suffix == ".webm"]
    total = sum(p.stat().st_size for p in files)
    # 经验值：单卡 Remotion 渲染 ≈ 14s（docs/reports/remotion.md）
    return {"files": len(files), "mb": round(total / 1e6, 1),
            "hours": round(len(files) * 14 / 3600, 2),
            "seconds_saved": len(files) * 14.0}


def build(project_ids: list[str] | None = None, *, limit: int = 40,
          on_event=None) -> dict:
    """把指定项目（或最近的 N 个已完成项目）里的动效卡预渲进全局缓存。"""
    from . import cardmotion, config as cfg, pipeline, store
    from .config import resolve_style
    from .models import Plan

    info = cardmotion.available()
    if not info.get("ok"):
        return {"ok": False, "reason": info.get("reason"), "built": 0}

    if not project_ids:
        project_ids = [p["id"] for p in store.list_projects(limit=limit)
                       if p.get("status") == "done"]

    built = done = skipped = failed = 0
    t0 = time.time()
    for pid in project_ids:
        try:
            meta = store.read_meta(pid)
            d = cfg.project_dir(pid)
            plan = Plan.load(str(d / "plan.json"))
        except Exception:  # noqa: BLE001 - 项目坏了就跳过
            failed += 1
            continue
        style = resolve_style(meta.get("style"))
        idx_path = d / "cards" / "_index.json"
        if not idx_path.exists():
            continue
        entries = store.load_json_tolerant(idx_path) or []
        for item in entries:
            data = item.get("data") or {}
            if not data.get("_motion"):
                continue
            width = int(min(float(item.get("width") or 880), plan.width * 0.94))
            base = {k: v for k, v in data.items() if not k.startswith("_")}
            base["_start"] = float(item.get("start") or 0.0)
            base["_schedule"] = data.get("_schedule") or []
            try:
                before = time.time()
                got = cardmotion.render(item["tpl"], base, style_key=style.key, width=width,
                                        duration=max(0.5, float(item["end"]) - float(item["start"])),
                                        fps=plan.fps, project_dir=d)
                took = time.time() - before
                if got is None:
                    failed += 1
                elif took < 0.5:
                    skipped += 1          # 命中缓存（几乎不耗时）
                else:
                    built += 1
                if on_event:
                    on_event({"state": "hit" if took < 0.5 else "built",
                              "tpl": item["tpl"], "pid": pid, "elapsed": round(took, 1)})
            except Exception:  # noqa: BLE001
                failed += 1
    return {"ok": True, "built": built, "skipped": skipped, "failed": failed,
            "projects": len(project_ids), "elapsed": round(time.time() - t0, 1),
            **stats()}


def prune(keep_days: float | None = 30, max_mb: float | None = 500) -> dict:
    return cache.prune(keep_days=keep_days, max_mb=max_mb)


def _fmt(d: dict) -> str:
    return (f"库内 {d.get('files', 0)} 张卡 / {d.get('mb', 0)} MB，"
            f"相当于省掉 {d.get('seconds_saved', 0):.0f}s 渲染")


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="koubo.motionlib", description="动效素材库")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--build", nargs="*", default=None, metavar="PID")
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--prune", action="store_true")
    ap.add_argument("--keep-days", type=float, default=30)
    ap.add_argument("--max-mb", type=float, default=500)
    args = ap.parse_args(argv)

    if args.prune:
        print("清理：", prune(keep_days=args.keep_days, max_mb=args.max_mb))
    if args.build is not None:
        def cb(ev: dict) -> None:
            print(f"  {'缓存' if ev['state'] == 'hit' else '渲染'} {ev['tpl']:10} "
                  f"{ev['elapsed']:5.1f}s  {ev['pid']}", flush=True)
        res = build(args.build or None, limit=args.limit, on_event=cb)
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0 if res.get("ok") else 1
    print(_fmt(stats()))
    return 0


if __name__ == "__main__":  # pragma: no cover
    import sys
    sys.exit(main())
