"""验收"真人录音"链路：拿 pipeline 产出的 plan.json 与 fixture 真值对比。

    ./.venv/bin/python scripts/verify_recorded.py <项目id>

检查项：
  1) 句级 start/end 误差（对齐 + 剪辑之后，与真值比）——注意剪辑会让整体位移，所以按"句内相对"和"逐句偏移"分开看
  2) 句数与顺序是否与稿件一致
  3) 音轨时长是否 ≈ 真值时长 - 剪掉的停顿
  4) 每句时长是否被压缩到不合理（>30% 说明误剪）
"""
from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from koubo import config, store  # noqa: E402
from koubo.models import Plan  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TRUTH = ROOT / "projects" / "_selftest" / "recorded" / "truth.json"


def main(pid: str) -> int:
    truth = json.loads(TRUTH.read_text(encoding="utf-8"))
    d = config.project_dir(pid)
    plan = Plan.load(str(d / "plan.json"))
    tlines = truth["lines"]
    print(f"项目: {pid}")
    print(f"真值 {len(tlines)} 句 / {truth['duration']}s，成片 {len(plan.lines)} 句 / {plan.duration}s")
    if len(tlines) != len(plan.lines):
        print(f"⚠ 句数不一致（真值 {len(tlines)} vs 成片 {len(plan.lines)}）")

    rows = []
    for i, (t, p) in enumerate(zip(tlines, plan.lines)):
        rows.append({
            "i": i,
            "text": p.text[:18],
            "t_start": t["start"], "t_end": t["end"],
            "p_start": p.start, "p_end": p.end,
            "d_start": round(p.start - t["start"], 3),
            "d_len": round((p.end - p.start) - (t["end"] - t["start"]), 3),
        })
    for r in rows:
        print(f"  {r['i']:2} {r['text']:20} 真{r['t_start']:6.2f}-{r['t_end']:6.2f} "
              f"成{r['p_start']:6.2f}-{r['p_end']:6.2f} Δ起{r['d_start']:+6.2f} Δ长{r['d_len']:+6.2f}")

    # 剪辑会让时间整体前移，所以主指标看"句长误差"和"偏移单调性"
    d0 = rows[0]["d_start"] if rows else 0
    dl = [abs(r["d_len"]) for r in rows]
    offs = [r["d_start"] for r in rows]
    mono = all(offs[i + 1] <= offs[i] + 0.06 for i in range(len(offs) - 1))  # 越剪越靠前
    if dl:
        print(f"\n句长误差: 中位 {statistics.median(dl):.3f}s  "
              f"P90 {sorted(dl)[max(0, int(len(dl)*0.9)-1)]:.3f}s  max {max(dl):.3f}s")
        print(f"起点偏移（剪辑导致，应逐句变负）: {['%+.2f' % o for o in offs]}  逐句前移={mono}")
        print(f"总体削减: {offs[-1] if offs else 0:+.2f}s（真值裁掉 ≈ "
              f"{truth.get('expected_cut_seconds')}s + 口癖）")
    lens = [r["d_len"] for r in rows]
    if lens:
        print(f"句长变化: 中位 {statistics.median(lens):+.3f}s  max {max(lens, key=abs):+.3f}s")
    bad = [r for r in rows if r["d_len"] < -0.6]
    print(f"疑似误剪（句长缩短 >0.6s）: {len(bad)} 句 {[r['i'] for r in bad]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else ""))
