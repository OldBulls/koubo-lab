#!/usr/bin/env python
"""造「批量出片队列」的自检稿：3 短 / 2 中 / 1 条故意坏。

    ./.venv/bin/python scripts/make_batch_fixtures.py            # 只在缺失时补
    ./.venv/bin/python scripts/make_batch_fixtures.py --force    # 全部重写
    ./.venv/bin/python scripts/make_batch_fixtures.py --check    # 只检查不写

产物：
    projects/_selftest/batch/scripts/01..05-*.txt|md   5 条能出片的稿
    projects/_selftest/batch/scripts/06-broken-空白稿.txt   0 字节（流水线必然失败）
    projects/_selftest/batch/README.md                 清单（进 mock 用）

为什么第 6 条是空文件：口播工坊在最前面就会拒绝空稿
（`PipelineError: 文案是空的，先在项目里贴一段口播稿`），
失败可复现、报错可读、耗时近乎 0，正好用来验证"单条失败不拖垮整条队列"。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "projects" / "_selftest" / "batch" / "scripts"
README = ROOT / "projects" / "_selftest" / "batch" / "README.md"

# (文件名, 类型, 文案)  —— 短稿 80~120 字，中稿 200~300 字（按非空白字符算）
FIXTURES_SPEC: list[tuple[str, str, str]] = [
    (
        "01-short-字幕时间轴.txt",
        "short",
        "字幕做不快，不是手慢，是流程错了。\n"
        "一条三分钟的口播，逐句对时间点要四十分钟。\n"
        "我的做法是让音轨先出，词级时间跟着音轨走，字幕只是最后一步渲染。\n"
        "效率差十倍，就在这一步。\n"
        "关注我，下一期拆封面。\n",
    ),
    (
        "02-short-三个坑.md",
        "short",
        "## 三个让人白干的坑\n\n"
        "第一，稿子没有钩子，前三秒就划走。\n"
        "第二，画面和台词各说各的，观众只记住乱。\n"
        "第三，封面用默认模板，点开率直接腰斩。\n"
        "这三件事，改一件就多一分播放。\n"
        "先改第一件。\n",
    ),
    (
        "03-short-报价单.txt",
        "short",
        "报价单发出去三天没回音，问题不在价格。\n"
        "客户先看你有没有同类案例，再看你交付要多久。\n"
        "把这两行放进第一屏，回音率能翻一倍。\n"
        "我见过最快的团队，二十四小时就能回。\n"
        "剩下的细节，见面再谈。\n",
    ),
    (
        "04-medium-八步流水线.txt",
        "medium",
        "我把一条口播视频拆成八步。\n\n"
        "第一步解析稿件，断句、标出重点词。\n"
        "第二步合成配音，逐句对齐词级时间。\n"
        "第三步生成字幕，按平台安全区排版。\n"
        "第四步编排画面，没有素材就用代码生成。\n"
        "第五步混音，人声在前，背景乐自动闪避。\n"
        "第六步渲染，镜头之间留呼吸。\n"
        "第七步出封面，三版比例一次出齐。\n"
        "第八步写发布包，标题正文标签都备好。\n\n"
        "每一步都能单独重跑：字幕不满意只重烧字幕，封面不喜欢只换封面。\n"
        "这就是整条流水线的样子，也是我每天能稳定更三条的原因。\n",
    ),
    (
        "05-medium-账号复盘.md",
        "medium",
        "## 四个月，从两千粉到六万粉的复盘\n\n"
        "这个号我做了四个月，前三个月只涨了两千粉。\n"
        "复盘下来，问题不是更新少，是每一条都在换方向。\n"
        "今天讲工具，明天讲情绪，后天讲带货，算法不知道把你推给谁。\n\n"
        "第四个月我砍到只剩一个主题：把内容生产流程讲清楚。\n"
        "选题固定，封面固定，开头三秒固定，数据才开始往上走。\n"
        "第二个发现是发布时间，晚上九点到十一点，完播率比早上高两成。\n"
        "第三个发现是长度，九十秒到两分钟，最容易被完整看完。\n\n"
        "这三件事听起来很小，但它们决定同一条片子有没有人看到。\n",
    ),
    ("06-broken-空白稿.txt", "broken", ""),
]

ICON = {"short": "短", "medium": "中", "broken": "坏"}


def count_chars(text: str) -> int:
    """字数 = 非空白字符数（中文字幕稿习惯这么算）。"""
    return len(re.sub(r"\s", "", text))


def build(force: bool = False, check: bool = False) -> int:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    ok = True
    for name, kind, text in FIXTURES_SPEC:
        p = FIXTURES / name
        if check:
            if not p.exists():
                print(f"✗ 缺文件：{p}", file=sys.stderr)
                ok = False
                continue
        elif force or not p.exists():
            p.write_text(text, encoding="utf-8")
        got = p.read_text(encoding="utf-8") if p.exists() else ""
        n = count_chars(got)
        rows.append({"file": name, "kind": kind, "chars": n,
                     "bytes": p.stat().st_size if p.exists() else 0,
                     "expect": "failed" if kind == "broken" else "done"})

    # 长度断言：短稿 80~120，中稿 200~300，坏稿必须 0 字节
    for r in rows:
        if r["kind"] == "short":
            good = 80 <= r["chars"] <= 120
            hint = "80-120 字"
        elif r["kind"] == "medium":
            good = 200 <= r["chars"] <= 300
            hint = "200-300 字"
        else:
            good = r["bytes"] == 0
            hint = "0 字节"
        r["ok"] = good
        ok = ok and good
        if not good:
            print(f"✗ {r['file']}：{r['chars']} 字 / {r['bytes']} 字节，不符合 {hint}",
                  file=sys.stderr)

    if not check:
        _write_readme(rows)
    _print_table(rows)
    if not check:
        print(f"\n稿子目录：{FIXTURES}")
        print(f"清单：{README}")
        print(f"期望：{sum(1 for r in rows if r['expect'] == 'done')} 条成功 / "
              f"{sum(1 for r in rows if r['expect'] == 'failed')} 条失败")
    return 0 if ok else 1


def _write_readme(rows: list[dict]) -> None:
    lines = [
        "# 批量出片 · 自检稿（make_batch_fixtures.py 生成，别手改）",
        "",
        "`python -m koubo.batch --selftest` 会把这些稿子丢进队列跑一遍，",
        "用来验证：续跑 skip、失败隔离、断点续跑、预算停止。",
        "",
        "| 文件 | 类型 | 字数 | 期望状态 |",
        "|---|---|---:|---|",
    ]
    for r in rows:
        lines.append(f"| `scripts/{r['file']}` | {ICON[r['kind']]} | {r['chars']} | "
                     f"{'❌ 失败（空稿）' if r['expect'] == 'failed' else '✅ 完成'} |")
    lines += [
        "",
        "第 6 条是 0 字节空稿：流水线在 script 阶段就会报",
        "`文案是空的，先在项目里贴一段口播稿`，用来验证单条失败不拖垮队列。",
        "",
        "重造：`./.venv/bin/python scripts/make_batch_fixtures.py --force`",
    ]
    README.parent.mkdir(parents=True, exist_ok=True)
    README.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (README.parent / "fixtures.json").write_text(
        json.dumps({"fixtures": rows, "generator": "scripts/make_batch_fixtures.py"},
                   ensure_ascii=False, indent=2), encoding="utf-8")


def _print_table(rows: list[dict]) -> None:
    print(f"{'文件':40} {'类型':6} {'字数':>5} {'字节':>6}  期望")
    for r in rows:
        mark = "✓" if r.get("ok") else "✗"
        print(f"{mark} {r['file']:38} {ICON[r['kind']]:6} {r['chars']:5} "
              f"{r['bytes']:6}  {r['expect']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser("make_batch_fixtures",
                                 description="造批量出片自检稿（3 短 / 2 中 / 1 空稿）")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的稿子")
    ap.add_argument("--check", action="store_true", help="只检查，不写文件")
    args = ap.parse_args(argv)
    return build(force=args.force, check=args.check)


if __name__ == "__main__":
    raise SystemExit(main())
