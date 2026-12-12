#!/usr/bin/env python3
"""造语义检索评测集：80 条「台词 → 应该配到的素材」。

为什么需要它
------------
``koubo/stock.py`` 原来只做词面匹配，``koubo/semantic.py`` 加了概念图谱。要证明
"语义真的补上了词面补不到的那部分"，得有**固定、可复现、覆盖各类失败模式**的题。

分组（共 80 条，``type`` 字段）：

========  ====  ==================================================================
类型       条数  测什么
========  ====  ==================================================================
词面       20    台词里直接有素材 tag 的词 —— baseline 本来就该命中（回归基线）
同义       20   台词说的是别称/口语（失眠、撸铁、卡里只剩三位数），素材 tag 写的是
                 正名（睡觉/健身/钞票）—— 词面为 0，只能靠语义
上位       15   台词说上位概念或身体感受（脖子发僵、东西越来越贵、开会开到天黑），
                 素材是具体物件（枕头/钞票/会议室）
弱关联     15   只有间接线索（加班到两点 → 咖啡/夜色；朋友圈晒旅行 → 自然）
无关       10   **不该命中**的闲聊句，用来量误召回；语义层乱扩概念就会在这里露馅
========  ====  ==================================================================

每条用例字段::

    {"id": "syn-01", "type": "同义", "query": "我总在半夜醒来",
     "expect_rel": ["sleep/bed_room_卧室睡觉.jpg"],   # 相对素材库根，稳定
     "expect_item_ids": ["7c502fe9a6f1"],             # 生成时的索引 id（会随 mtime 变）
     "note": "没有任何一个字面 tag 命中"}

``expect_rel`` 是判分依据（素材重新生成后 id 会变，路径不会）；``expect_item_ids``
只是方便人肉核对。``evaluate()`` 会按 rel 现场解析 id。

用法::

    ./.venv/bin/python scripts/make_semantic_eval.py                # 默认输出到自检目录
    ./.venv/bin/python scripts/make_semantic_eval.py --out /tmp/eval.json --check
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_LIB = ROOT / "assets" / "stock" / "test"
DEFAULT_OUT = ROOT / "projects" / "_selftest" / "semantic" / "eval.json"
DEFAULT_CACHE = ROOT / "projects" / "_selftest" / "semantic" / "_eval_index.json"

# ------------------------------------------------------------------ 素材路径
SLEEP_BED = "sleep/bed_room_卧室睡觉.jpg"
SLEEP_ALARM = "sleep/alarm_闹钟.mp4"
COFFEE_LATTE = "coffee/coffee_latte_咖啡杯.jpg"
COFFEE_POUR = "coffee/coffee_pour_倒咖啡.mp4"
GYM_DUMBBELL = "gym/dumbbell_健身房哑铃.jpg"
GYM_WORKOUT = "gym/workout_训练.mp4"
MONEY_CASH = "money/cash_钞票现金.jpg"
MONEY_PAY = "money/pay_scan_扫码支付.mp4"
WORK_KEYS = "work/keyboard_键盘代码.jpg"
WORK_TYPING = "work/typing_code_打字.mp4"
OFFICE_LAPTOP = "office/office_laptop_笔记本电脑.jpg"
OFFICE_MEET = "office/meeting_会议室.mp4"
OFFICE_BOARD = "office/meeting_whiteboard_会议白板.jpg"
PHONE_SCREEN = "phone/phone_screen_手机屏幕.jpg"
PHONE_SCROLL = "phone/phone_scroll_刷手机.mp4"
CITY_NIGHT = "city/city_night_城市夜景.jpg"
CITY_WALK = "city/city_walk_城市街头.mp4"
FOREST = "nature/forest_森林.mp4"
SUNSET = "nature/sunset_sky_日落天空.jpg"
BOOKS = "book/books_阅读笔记.jpg"
KITCHEN = "kitchen/cooking_做饭美食.jpg"
WAREHOUSE = "stock/warehouse_仓库库存.jpg"
PORTRAIT = "people/portrait_friend_人像朋友.jpg"
RUN_OUTDOOR = "sport/run_outdoor_跑步户外.jpg"
RUN_MORNING = "sport/run_morning_晨跑.mp4"

# (类型, 台词, 应命中的素材, 备注)
CASES: list[tuple[str, str, list[str], str]] = [
    # ---------------------------------------------------------- 词面 20（回归基线）
    ("词面", "这杯咖啡真香", [COFFEE_LATTE, COFFEE_POUR], "咖啡 直接是 tag"),
    ("词面", "我在健身房练深蹲", [GYM_DUMBBELL, GYM_WORKOUT], "健身房/健身"),
    ("词面", "键盘敲得手疼", [WORK_KEYS, WORK_TYPING], "键盘/打字"),
    ("词面", "会议室里没人说话", [OFFICE_MEET], "会议"),
    ("词面", "仓库还有三百件库存", [WAREHOUSE], "仓库/库存"),
    ("词面", "一沓钞票摊在桌上", [MONEY_CASH], "钞票"),
    ("词面", "扫码支付就行", [MONEY_PAY, PHONE_SCREEN], "扫码/支付"),
    ("词面", "城市的夜景真亮", [CITY_NIGHT], "城市/夜景"),
    ("词面", "森林里全是绿色", [FOREST], "森林"),
    ("词面", "日落时候的天空", [SUNSET], "日落/天空"),
    ("词面", "枕头和被子都换了", [SLEEP_BED], "枕头/被子"),
    ("词面", "闹钟一响就得起", [SLEEP_ALARM], "闹钟"),
    ("词面", "摊开的书和笔记本", [BOOKS, OFFICE_LAPTOP], "书/笔记本"),
    ("词面", "白板上写满了流程", [OFFICE_BOARD], "白板"),
    ("词面", "电脑屏幕还亮着", [OFFICE_LAPTOP], "电脑/屏幕"),
    ("词面", "朋友对着镜头说话", [PORTRAIT], "朋友/镜头"),
    ("词面", "手机屏幕一直在亮", [PHONE_SCREEN, PHONE_SCROLL], "手机/屏幕（两条都算贴题）"),
    ("词面", "早晨公园里跑步", [RUN_OUTDOOR, RUN_MORNING], "公园/跑步"),
    ("词面", "厨房里刚做好饭", [KITCHEN], "厨房/做饭"),
    ("词面", "街头人来人往", [CITY_WALK, CITY_NIGHT], "街头"),

    # ---------------------------------------------------------- 同义 20（词面为 0）
    ("同义", "我总在半夜醒来", [SLEEP_BED], "半夜醒来 ≠ 睡觉/床/卧室"),
    ("同义", "最近老是失眠", [SLEEP_BED], "失眠 ≠ 睡眠（tag 表里没这个词）"),
    ("同义", "翻来覆去睡不着", [SLEEP_BED], "睡不着 ≠ 睡觉"),
    ("同义", "天没亮就醒了", [SLEEP_BED, SLEEP_ALARM], "醒了 ≠ 早起/闹钟"),
    ("同义", "每天两杯美式", [COFFEE_LATTE, COFFEE_POUR], "美式 ≠ 咖啡"),
    ("同义", "手冲的香气飘满屋子", [COFFEE_POUR, COFFEE_LATTE], "手冲 ≠ 咖啡"),
    ("同义", "一杯提神的就行", [COFFEE_LATTE, COFFEE_POUR], "提神 ≠ 咖啡"),
    ("同义", "撸铁一小时", [GYM_DUMBBELL, GYM_WORKOUT], "撸铁 ≠ 健身/哑铃"),
    ("同义", "练完深蹲腿是软的", [GYM_WORKOUT, GYM_DUMBBELL], "深蹲 ≠ 训练"),
    ("同义", "想减脂先管住嘴", [GYM_DUMBBELL, GYM_WORKOUT], "减脂 ≠ 健身"),
    ("同义", "钱包瘪了", [MONEY_CASH], "钱包 ≠ 钱/钞票（词面只能蹭到\"钱\"）"),
    ("同义", "卡里只剩三位数", [MONEY_CASH], "卡里/余额 ≠ 钱"),
    ("同义", "月底就吃土", [MONEY_CASH], "吃土 ≠ 钱"),
    ("同义", "花呗又超了", [MONEY_CASH, MONEY_PAY], "花呗 ≠ 支付/钱"),
    ("同义", "程序员的一天", [WORK_KEYS, WORK_TYPING], "程序员 ≠ 代码"),
    ("同义", "工位上一坐就是八小时", [OFFICE_LAPTOP, WORK_KEYS], "工位 ≠ 办公"),
    ("同义", "一躺下就刷短视频", [PHONE_SCROLL, PHONE_SCREEN], "短视频 ≠ 刷视频"),
    ("同义", "闹铃响了三遍", [SLEEP_ALARM], "闹铃 ≠ 闹钟"),
    ("同义", "一顿外卖解决", [KITCHEN], "外卖 ≠ 做饭/厨房"),
    ("同义", "拖延症又犯了", [SLEEP_ALARM], "拖延 ≠ 时间/闹钟"),

    # ---------------------------------------------------------- 上位 15
    ("上位", "脖子发僵", [SLEEP_BED], "脖子（症状）→ 枕头/床"),
    ("上位", "落枕了好难受", [SLEEP_BED], "落枕 → 枕头/床"),
    ("上位", "晚上老是睡不踏实", [SLEEP_BED], "睡不踏实 → 睡觉/床"),
    ("上位", "早上起不来", [SLEEP_ALARM, SLEEP_BED], "起不来 → 闹钟/早起"),
    ("上位", "一到下午就犯困", [SLEEP_BED], "犯困 → 睡觉"),
    ("上位", "提不起精神", [COFFEE_LATTE, COFFEE_POUR], "没精神 → 提神/咖啡"),
    ("上位", "东西越来越贵", [MONEY_CASH, WAREHOUSE], "贵 → 价格/原价"),
    ("上位", "想让自己更结实", [GYM_DUMBBELL, GYM_WORKOUT], "结实 → 健身"),
    ("上位", "一周去三次器械区", [GYM_DUMBBELL, GYM_WORKOUT], "器械 → 健身房"),
    ("上位", "开会开到天黑", [OFFICE_MEET], "开会 → 会议/办公室"),
    ("上位", "每周一都要汇报", [OFFICE_MEET], "汇报 → 会议/工作"),
    ("上位", "考前一周最痛苦", [BOOKS], "考前 → 看书/笔记"),
    ("上位", "报了个网课", [BOOKS], "网课 → 书/阅读/笔记"),
    ("上位", "不想再熬夜了", [SLEEP_BED, CITY_NIGHT], "熬夜 → 深夜/睡觉"),
    ("上位", "下班回家只想躺着", [SLEEP_BED], "家/躺 → 卧室/床"),

    # ---------------------------------------------------------- 弱关联 15
    ("弱关联", "加班到两点", [CITY_NIGHT], "加班到深夜 → 夜色/灯光"),
    ("弱关联", "路上堵了一个小时", [CITY_WALK], "堵 → 通勤/街头"),
    ("弱关联", "每天挤早高峰", [CITY_WALK], "早高峰 → 通勤"),
    ("弱关联", "点开评论区全是骂的", [PHONE_SCREEN, PHONE_SCROLL], "评论区 → 手机/屏幕"),
    ("弱关联", "发了一条视频没人看", [PHONE_SCREEN, PHONE_SCROLL], "视频 → 手机/刷视频"),
    ("弱关联", "手抖着点开余额", [MONEY_CASH], "余额 → 钱/钞票"),
    ("弱关联", "晚上关灯躺下", [CITY_NIGHT, SLEEP_BED], "关灯/深夜 → 夜景/卧室"),
    ("弱关联", "腰酸背痛", [SLEEP_BED, PORTRAIT], "腰酸 → 床/人像"),
    ("弱关联", "周末去爬山", [FOREST], "爬山 → 森林/户外"),
    ("弱关联", "看了一场日出", [SUNSET], "日出 → 日落/天空（近义词错位）"),
    ("弱关联", "朋友圈都在晒旅行", [SUNSET, FOREST], "旅行 → 自然/天空"),
    ("弱关联", "一个人吃了顿火锅", [KITCHEN], "火锅 → 美食/厨房"),
    ("弱关联", "老板画的饼真大", [OFFICE_MEET], "老板/职场 → 会议室"),
    ("弱关联", "地铁上站了四十分钟", [CITY_WALK], "地铁 → 通勤/街头"),
    ("弱关联", "周末只想瘫着", [SLEEP_BED], "瘫 → 床/睡觉"),

    # ---------------------------------------------------------- 无关 10（必须不命中）
    ("无关", "我们明天再聊这件事", [], "闲聊，无画面"),
    ("无关", "你把这个方案再看一遍", [], "方案是抽象词"),
    ("无关", "我觉得这样也行吧", [], "全是口语虚词"),
    ("无关", "他说了三遍我还是没听懂", [], "无画面"),
    ("无关", "这个问题先放一放", [], "无画面"),
    ("无关", "咱们重新来一遍", [], "无画面"),
    ("无关", "你先别急着下结论", [], "无画面"),
    ("无关", "我不同意这个说法", [], "无画面"),
    ("无关", "事情没那么复杂", [], "无画面"),
    ("无关", "先这样吧", [], "无画面"),
]


# ---------------------------------------------------------------- 留出集（holdout）
#
# 这 20 条**不参与**图谱调参：写出来之后只在最后跑一次，用来看"没被调过的新句子"
# 还灵不灵。期望列得宽（1~3 个都算对），因为自然口语本来就多解。故意混进了几个
# 图谱里没有的词（发票、打印机、静音、空调），失败是诚实的、也是要写进报告的。

HOLDOUT: list[tuple[str, str, list[str], str]] = [
    ("留出", "凌晨一点还在改稿", [CITY_NIGHT, WORK_KEYS, OFFICE_LAPTOP], "深夜 + 工作"),
    ("留出", "孩子半夜哭着醒来", [SLEEP_BED], "半夜/醒来"),
    ("留出", "这杯奶茶比咖啡还提神", [COFFEE_LATTE, COFFEE_POUR], "奶茶/提神"),
    ("留出", "整包薯片一口气吃完了", [KITCHEN], "吃 → 厨房/美食"),
    ("留出", "坐我对面的同事一直在打哈欠", [OFFICE_MEET, PORTRAIT], "同事/办公室"),
    ("留出", "手机一响就心慌", [PHONE_SCREEN, PHONE_SCROLL], "手机/消息"),
    ("留出", "空调开到二十六度还是热", [SLEEP_BED, KITCHEN], "居家（图谱外的词）"),
    ("留出", "体检报告上多了三个箭头", [PORTRAIT, SLEEP_BED], "体检 → 健康"),
    ("留出", "闹钟设了七个还是起不来", [SLEEP_ALARM], "闹钟/起不来"),
    ("留出", "楼下便利店的灯还亮着", [CITY_NIGHT], "灯/夜里"),
    ("留出", "他把发票揉成一团", [MONEY_CASH, MONEY_PAY], "发票（图谱外的词）"),
    ("留出", "打印机卡纸了", [WORK_KEYS], "打印机（图谱外的词）"),
    ("留出", "我在地铁上看完了半本书", [BOOKS, CITY_WALK], "地铁 + 书"),
    ("留出", "跑步机上走了二十分钟", [GYM_WORKOUT, RUN_OUTDOOR], "跑步机/跑步"),
    ("留出", "窗外的树被风吹得乱晃", [FOREST], "树/窗外"),
    ("留出", "键盘上洒了咖啡", [WORK_KEYS, COFFEE_LATTE], "键盘 + 咖啡"),
    ("留出", "他数了三遍还是少一百", [MONEY_CASH], "数钱"),
    ("留出", "这道菜有点咸", [KITCHEN], "菜 → 厨房"),
    ("留出", "会议纪要还没写", [OFFICE_MEET, WORK_TYPING], "会议/写字"),
    ("留出", "把手机静音才睡得着", [SLEEP_BED, PHONE_SCROLL], "手机 + 睡觉"),
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def build(out: Path = DEFAULT_OUT, *, lib: Path = DEFAULT_LIB,
          cache: Path = DEFAULT_CACHE, quiet: bool = False) -> dict:
    """生成评测集（顺便校验素材路径 / 条数 / 分类配额）。"""
    from koubo import stock

    index = stock.scan([str(lib)], cache_path=str(cache))
    by_rel = {it["rel"]: it["id"] for it in index.get("items") or []}

    cases: list[dict] = []
    problems: list[str] = []
    seen: dict[str, str] = {}
    counts: dict[str, int] = {}
    for n, (ctype, query, expects, note) in enumerate(CASES, 1):
        if query in seen:
            problems.append(f"台词重复：{query!r}（{seen[query]} 与 {ctype}）")
        seen[query] = ctype
        counts[ctype] = counts.get(ctype, 0) + 1
        for rel in expects:
            if rel not in by_rel:
                problems.append(f"{query!r} 期望的素材不存在：{rel}")
        if ctype == "无关" and expects:
            problems.append(f"无关组不该有期望素材：{query!r}")
        if ctype != "无关" and not expects:
            problems.append(f"{ctype} 组缺期望素材：{query!r}")
        cases.append({
            "id": f"{_type_code(ctype)}-{counts[ctype]:02d}",
            "type": ctype,
            "query": query,
            "expect_rel": list(expects),
            "expect_item_ids": [by_rel[rel] for rel in expects if rel in by_rel],
            "note": note,
        })

    want = {"词面": 20, "同义": 20, "上位": 15, "弱关联": 15, "无关": 10}
    if len(cases) != 80:
        problems.append(f"总条数 {len(cases)}（要求 80）")
    for k, v in want.items():
        if counts.get(k) != v:
            problems.append(f"「{k}」{counts.get(k)} 条（要求 {v}）")

    holdout: list[dict] = []
    for n, (ctype, query, expects, note) in enumerate(HOLDOUT, 1):
        for rel in expects:
            if rel not in by_rel:
                problems.append(f"留出集 {query!r} 期望的素材不存在：{rel}")
        holdout.append({
            "id": f"hold-{n:02d}", "type": ctype, "query": query,
            "expect_rel": list(expects),
            "expect_item_ids": [by_rel[rel] for rel in expects if rel in by_rel],
            "note": note,
        })

    payload = {
        "version": 1,
        "built_at": _now_iso(),
        "library": str(lib),
        "n": len(cases),
        "counts": counts,
        "problems": problems,
        "cases": cases,
        "holdout_cases": holdout,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if not quiet:
        print(f"评测集 {len(cases)} 条（另有留出集 {len(holdout)} 条）→ {out}")
        print("分类：" + "、".join(f"{k} {v}" for k, v in counts.items()))
        print(f"素材库 {len(by_rel)} 条（{lib}），"
              f"期望里出现的素材 {len({r for _, _, e, _ in CASES for r in e})} 种")
        if problems:
            print("问题：")
            for p in problems:
                print("  ✗ " + p)
        else:
            print("校验通过 ✓（80 条 / 分类配额 / 期望素材都存在 / 台词不重复）")
    return payload


def _type_code(ctype: str) -> str:
    return {"词面": "lex", "同义": "syn", "上位": "hyp",
            "弱关联": "rel", "无关": "neg"}.get(ctype, "x")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="造语义检索评测集（80 条：台词 → 应命中的素材）")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--lib", default=str(DEFAULT_LIB))
    ap.add_argument("--cache", default=str(DEFAULT_CACHE))
    ap.add_argument("--check", action="store_true", help="只校验（有问题返回 1）")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    payload = build(Path(args.out), lib=Path(args.lib), cache=Path(args.cache),
                    quiet=args.quiet)
    if args.check and payload["problems"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
