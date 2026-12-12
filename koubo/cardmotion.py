"""Remotion 卡片动效引擎（可选路径）。

默认出片走"PNG 多帧 + ffmpeg 硬切"（快）。这个模块把同一张卡交给
`remotion/render-card.mjs` 渲成 **带 alpha 的 WebM**（30fps 连续插值），
给需要"动效是主角"的片子用。

实测（见 docs/reports/remotion.md）：每张卡 14.8s vs 现有 5.1s（≈2.9×），
但单帧跳变降 50-70%，数字滚动从"跳 4 下"变成一条连续曲线。
所以它只在你显式打开 `options.motion_engine = "remotion"` 时才启用，
并且**任何失败都退回 PNG 路径**，不会让出片挂掉。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import cache as _cache
from . import config

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "remotion" / "render-card.mjs"
NODE = shutil.which("node") or "/usr/local/bin/node"
TIMEOUT = float(os.environ.get("KOUBO_REMOTION_TIMEOUT", "90"))


def available() -> dict:
    if not CLI.exists():
        return {"ok": False, "reason": f"缺少 {CLI}"}
    if not Path(NODE).exists():
        return {"ok": False, "reason": "没找到 node"}
    if not (ROOT / "remotion" / "node_modules").exists():
        return {"ok": False, "reason": "remotion/node_modules 未安装（pnpm install --registry=https://registry.npmmirror.com）"}
    return {"ok": True, "engine": "remotion", "cli": str(CLI), "timeout": TIMEOUT}


def render(template: str, data: dict, *, style_key: str, width: int, duration: float,
           fps: int = 30, out_dir: str | Path | None = None,
           project_dir: str | Path | None = None) -> Path | None:
    """把一张卡渲成带 alpha 的 WebM；失败返回 None（调用方退回 PNG 帧）。"""
    if not available()["ok"]:
        return None
    payload = dict(data or {})
    # 动效参数：CLI 认的是 data._schedule（绝对秒），这里换算成"卡内相对秒"
    start = float(payload.get("_start") or 0.0)
    sched = payload.get("_schedule") or []
    if sched:
        payload["_schedule"] = [round(max(0.0, float(x) - start), 3) for x in sched]
    ck = _cache.key("remotion", template, payload, style_key, width, round(duration, 3), fps, "v1")
    cache_root = Path(project_dir) if project_dir else ROOT
    hit = _cache.get("motion", ck, ".webm")          # 全局：同一张卡跨项目复用
    if hit is not None:
        return hit

    outdir = Path(out_dir) if out_dir else (cache_root / "out" / "motion")
    outdir.mkdir(parents=True, exist_ok=True)
    dst = outdir / f"card_{ck}.webm"
    with tempfile.TemporaryDirectory(prefix="koubo-rm-") as td:
        data_file = Path(td) / "card.json"
        body = {k: v for k, v in payload.items() if k != "_start"}
        data_file.write_text(json.dumps({
            "template": template, "style": style_key, "width": width,
            "duration": duration, "data": body,
        }, ensure_ascii=False), encoding="utf-8")
        cmd = [NODE, str(CLI), "--data", str(data_file), "--out", str(dst),
               "--fps", str(fps), "--style", style_key, "--template", template,
               "--duration", f"{duration:.3f}", "--width", str(width),
               "--timeout", str(int(TIMEOUT))]
        t0 = time.time()
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT + 30)
        except subprocess.TimeoutExpired:
            return None
        if res.returncode != 0 or not dst.exists() or dst.stat().st_size < 1000:
            return None
        _ = round(time.time() - t0, 2)
    _cache.put("motion", ck, dst)
    return dst


def probe_size(path: str | Path) -> tuple[int, int]:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                              "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        w, h = out.split(",")[:2]
        return int(float(w)), int(float(h))
    except Exception:  # noqa: BLE001
        return (0, 0)


def selftest() -> int:
    info = available()
    print(json.dumps(info, ensure_ascii=False, indent=2))
    if not info["ok"]:
        return 1
    data = {"kicker": "演示", "items": ["字幕逐词高亮", "画面自动配素材", "封面一起生成"],
            "schedule": [0.2, 1.5, 2.8]}
    t0 = time.time()
    p = render("steps", data, style_key="knowledge", width=880, duration=4.0,
               out_dir=ROOT / "projects" / "_selftest" / "motion")
    print(f"render: {'ok' if p else 'failed'}  {time.time() - t0:.1f}s  {p}")
    if p:
        print("size:", probe_size(p))
    return 0 if p else 1


if __name__ == "__main__":  # pragma: no cover
    import sys
    sys.exit(selftest())
