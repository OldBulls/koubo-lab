#!/usr/bin/env python
"""口播工坊 —— 出片质量闸门（audit + frames 的 CLI 包装）。

一条命令跑完"出片前"的两件事：

    python scripts/quality_gate.py <项目 id 或目录> [--per card] [--json] [--md]

    1. koubo.audit.audit(plan, video=...)  整片审计（有 out/final_*.mp4 就带成片量响度/黑场）
    2. koubo.frames.contact_sheet(...)     关键帧联系表 + review.md

产物默认落在 ``<项目>/out/quality/``：
    audit.json / audit.md / contact_sheet_card.png / review.md / frames/*.png / gate.json

退出码：0 = 审计通过；1 = 审计不通过（有 error 或 score < 70）；2 = 用法/文件问题。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from koubo import audit as audit_mod  # noqa: E402
from koubo import config  # noqa: E402
from koubo import frames as frames_mod  # noqa: E402
from koubo.models import Plan  # noqa: E402


def _resolve(project: str) -> Path:
    p = Path(project).expanduser()
    if p.is_dir():
        return p
    return config.WORKSPACE / str(project)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="quality_gate.py",
                                 description="口播工坊 · 出片质量闸门（整片审计 + 关键帧审看）")
    ap.add_argument("project", help="项目 id（projects/<id>）或项目目录")
    ap.add_argument("--per", default="card", choices=frames_mod.PER_CHOICES)
    ap.add_argument("--max-frames", type=int, default=24)
    ap.add_argument("--out-dir", default=None, help="产物目录（默认 <项目>/out/quality）")
    ap.add_argument("--no-frames", action="store_true", help="只跑审计，不出联系表")
    ap.add_argument("--no-video", action="store_true", help="不带成片（不量响度/黑场）")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    project = _resolve(args.project)
    plan_path = project / "plan.json"
    if not plan_path.is_file():
        print(f"[gate] 找不到 plan：{plan_path}", file=sys.stderr)
        return 2
    plan = Plan.load(str(plan_path))
    out_dir = Path(args.out_dir) if args.out_dir else project / "out" / "quality"
    out_dir.mkdir(parents=True, exist_ok=True)

    video = None
    if not args.no_video:
        video = audit_mod._find_video(project, plan)  # noqa: SLF001 - 同仓 CLI 复用
    result = audit_mod.audit(plan, video=video, style_key=plan.style)
    result["metrics"]["project_dir"] = str(project)
    (out_dir / "audit.json").write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    (out_dir / "audit.md").write_text(
        audit_mod.format_markdown(result, title=plan.title, plan=plan), encoding="utf-8")
    if not args.quiet:
        audit_mod._print_result(result)  # noqa: SLF001

    gate = {"ok": bool(result["ok"]), "score": result["score"],
            "video": video, "audit": str(out_dir / "audit.json")}
    if not args.no_frames:
        sheet = frames_mod.contact_sheet(
            plan, out_path=str(out_dir / "contact_sheet_card.png"), per=args.per,
            max_frames=args.max_frames, project_dir=str(project))
        gate["frames"] = {k: sheet.get(k) for k in ("ok", "reason", "sheet", "review",
                                                    "source", "metrics")}
        if not args.quiet:
            frames_mod._print_result(sheet)  # noqa: SLF001
            if not sheet.get("ok"):
                print(f"[gate] 注意：联系表没出来（{sheet.get('reason')}），"
                      f"审计结论不受影响", file=sys.stderr)
    (out_dir / "gate.json").write_text(json.dumps(gate, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    tag = "PASS ✅" if result["ok"] else "FAIL ❌"
    print(f"[gate] {tag}  score={result['score']}  "
          f"error={result['metrics']['errors']} warn={result['metrics']['warns']}  "
          f"→ {out_dir}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
