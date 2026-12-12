"""语义检索（semantic）：给 B-roll 配镜补一层"概念"，让台词里没有的词也能召回素材。

问题
----
``stock.match()`` 原来只做**词面重叠**：台词抽词 ∩ 素材 tags。素材 tag 写
``["床","枕头","卧室"]``，台词说"我总在半夜醒来"→ 2-gram 里没有一个词等于这些 tag，
命中率直接掉到 0；反过来素材只写"失眠"、台词说"睡觉"也配不上。LLM 已经能给出
``broll`` 画面词，但只要匹配层还是词面，没被 broll 覆盖到的语义关系就还是漏。

做法（纯代码、零联网、零模型权重）
--------------------------------
1. **概念图谱**（本文件 ``_GRAPH`` / ``CONCEPTS``）：口播常见题材 → 概念节点。
   每个节点有

   =========  ============================================================
   字段        含义
   =========  ============================================================
   ``id``     概念 id（``sleep`` / ``money`` …）
   ``zh``     中文名（睡眠）
   ``domain`` 主题域（13 个：睡眠/餐饮/数码/办公/运动/钱/时间/情绪/健康/家居/
              出行/学习/自然 …）
   ``aliases`` 同义词：**台词侧**出现的词（失眠/入睡/睡不着/半夜醒来/睡过头…）
   ``parents`` 上位概念（``bedding`` 的父是 ``sleep``）
   ``peers``   关联概念（``sleep`` ↔ ``night``；多跳扩散用）
   ``implies`` **素材 tag**：这个概念在该题材素材里最可能出现哪些 tag（床/枕头/卧室…）
   ``related`` 弱关联 tag（台灯/夜色/闹钟…，命中只给弱分）
   =========  ============================================================

   概念之间的 上位/下位（``parents`` 自动反推 children）+ 关联（``peers``）构成一张图，
   查询侧只需要命中一个概念的 alias，就能沿图扩散到相邻概念（多跳衰减，最多两跳）。

2. **打分**（:func:`semantic_score` / :class:`Expansion`）::

       direct(lexical) = Σ_{q∈query_terms ∩ item_tags} w_q × w_tag     # 词面，权重最高
       concept         = 0.75 × Σ_i w_i × 0.5^(i-1)   # i = 命中 implies 的 tag 按权排序
       related         = 0.35 × Σ_i w_i × 0.5^(i-1)   # 弱关联（同样边际递减）
       多跳           : 第 2 跳整体 ×0.5（最多两跳）
       final           = max(lexical, semantic) + 0.25 × min(lexical, semantic)

   边际递减（``SEM_TAIL_DECAY=0.5``）是为了别让"tag 写得多的素材"压过"更贴题的素材"：
   一条素材命中 3 个语义 tag 就够说明问题，第 4、5 个 tag 只该加一点点。

   融合（而不是替换）是为了"词面强命中不被语义稀释"：词面 2.34 的素材，
   不会因为某个弱语义链路 0.4 就掉到 2.0 以下；而词面 0、语义 1.9 的素材能凭空被召回。

3. **可解释**：每个语义命中都带一条链路字符串，例如
   ``失眠→睡眠→床(+0.75)``，``stock.match()`` 的 ``reason`` 里直接能看到它，
   UI/日志里贴出来就知道"为什么这一段素材被配给了这句话"。

4. **确定性**：只依赖字符串查表和浮点累加，遍历一律 ``sorted``，同输入同输出；
   不联网、不读模型权重、不写随机数。

5. **可关闭**：``KOUBO_SEMANTIC=0``（或 ``match(..., semantic=False)``）关闭后，
   ``stock`` 走的是**原来那条代码路径**（``sem=None``），结果与接线前逐位一致
   ——自检里会 import HEAD 版本的 ``stock.py`` 逐条比对。

用法
----
::

    from koubo import semantic
    semantic.score_query("我总在半夜醒来", index)      # 评测/调试：看一眼 Top-N 与链路
    semantic.semantic_score({"失眠":1.0}, {"床":1.25}) # 纯函数，给单条素材打分
    semantic.expand(terms, text="我总在半夜醒来")      # 查询扩展（stock 内部用这个）

命令行::

    ./.venv/bin/python -m koubo.semantic --selftest   # 完整自检 + 评测 + 性能
    ./.venv/bin/python -m koubo.semantic --graph      # 打印概念图谱
    ./.venv/bin/python -m koubo.semantic --query "我总在半夜醒来" --index <index.json>
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "CONCEPTS", "DOMAINS", "Concept", "Expansion",
    "W_IMPLIES", "W_RELATED", "HOP_DECAY", "MAX_HOPS", "FUSE_RATIO",
    "SEM_TAIL_DECAY", "MIN_TAG_WEIGHT", "ENV_KEY",
    "enabled", "concept_of", "activate", "propagate",
    "expand", "fuse", "semantic_score", "explain", "graph_json",
    "score_query", "rank", "evaluate", "eval_cases", "load_eval", "graph_stats",
]

# ------------------------------------------------------------------ 常量（可调）

W_IMPLIES = 0.75        # 概念命中：query 词 → 概念 → implies tag 的权重
W_RELATED = 0.35        # 弱关联：related tag 的权重
HOP_DECAY = 0.5         # 多跳衰减：第二跳 ×0.5
MAX_HOPS = 2            # 最多两跳（A→B→C）
FUSE_RATIO = 0.25       # final = max + 0.25 × min
SEM_TAIL_DECAY = 0.5    # 同一素材上第 2、3… 个语义 tag 的边际权重（几何衰减）
MIN_TAG_WEIGHT = 0.15   # 扩展 tag 的权重下限（多跳尾巴剪掉，减噪声也提速）
ENV_KEY = "KOUBO_SEMANTIC"

_OFF_VALUES = {"0", "false", "off", "no", "none", "disable", "disabled", "关", "关闭"}
_EXPAND_CACHE: dict[tuple, "Expansion"] = {}
_EXPAND_CACHE_MAX = 2048

ROOT = Path(__file__).resolve().parent.parent
SELFTEST_DIR = ROOT / "projects" / "_selftest" / "semantic"
EVAL_SCRIPT = ROOT / "scripts" / "make_semantic_eval.py"


# ------------------------------------------------------------------ 概念图谱
#
# 结构：concept id → {zh, domain, aliases, implies, related, parents, peers}
#
#   aliases  台词侧同义词（命中即激活这个概念）
#   implies  该题材素材最可能有的 tag（强，0.75）
#   related  弱关联 tag（0.35）
#   parents  上位概念（自动反推 children）
#   peers    关联概念（双向，多跳扩散用）
#
# 覆盖 13 个主题域：睡眠/床品、餐饮/咖啡、数码/手机、办公/电脑、运动/健身、
# 钱/消费、时间/效率、情绪/焦虑、健康/身体、家居/收纳、出行/通勤、学习/教育、自然/户外。

_GRAPH: dict[str, dict[str, Any]] = {
    # ---------------------------------------------------------- 睡眠 / 床品
    "sleep": {
        "zh": "睡眠", "domain": "睡眠/床品",
        "aliases": ["失眠", "入睡", "睡不着", "睡不踏实", "睡眠", "半夜醒来", "半夜",
                    "夜里醒", "醒来", "醒了", "睡过头", "早醒", "犯困", "困了", "补觉",
                    "打盹", "睡", "睡觉", "睡着", "赖床", "瘫", "起不来"],
        "implies": ["睡觉", "睡眠", "床", "卧室", "休息", "枕头", "被子"],
        "related": ["暗", "闹钟", "台灯", "夜色", "时钟", "灯光"],
        "parents": ["health"],
        "peers": ["emotion"],
    },
    "bedding": {
        "zh": "床品", "domain": "睡眠/床品",
        "aliases": ["枕头", "枕套", "枕", "床垫", "被子", "床单", "记忆棉", "颈椎",
                    "脖子", "落枕", "侧睡", "睡姿", "床品", "床上用品", "肩颈", "床"],
        "implies": [("枕头", 1.0), ("枕套", 0.9), ("床", 1.0), ("被子", 0.9),
                    ("记忆棉", 1.0), ("颈椎", 0.8), ("卧室", 0.8)],
        "related": ["睡觉", "睡眠", "家", "暖色"],
        "parents": ["sleep"],
    },
    # ---------------------------------------------------------- 餐饮 / 咖啡
    "coffee": {
        "zh": "咖啡", "domain": "餐饮/咖啡",
        "aliases": ["咖啡", "拿铁", "美式", "手冲", "浓缩", "咖啡因", "提神", "续命",
                    "醒神", "没精神", "提不起精神", "犯困"],
        "implies": [("咖啡", 1.0), ("咖啡杯", 0.9), ("热饮", 0.9), ("早餐", 0.7)],
        "related": ["暖色", "桌面", "办公", "电脑", "台灯"],
        "parents": ["food"],
        "peers": ["time"],
    },
    "food": {
        "zh": "吃饭", "domain": "餐饮/咖啡",
        "aliases": ["吃饭", "做饭", "下厨", "厨房", "美食", "早餐", "午餐", "晚餐",
                    "外卖", "火锅", "饿了", "好吃", "家常菜", "菜"],
        "implies": [("厨房", 1.0), ("做饭", 1.0), ("美食", 1.0), ("家常菜", 0.9),
                    ("早餐", 0.8), ("暖色", 0.7)],
        "related": ["家", "桌上", "外卖", "朋友"],
        "parents": [],
        "peers": ["home", "coffee"],
    },
    # ---------------------------------------------------------- 数码 / 手机
    "phone": {
        "zh": "手机", "domain": "数码/手机",
        "aliases": ["手机", "屏幕", "刷手机", "刷视频", "短视频", "评论区", "点赞",
                    "弹窗", "消息", "微信", "视频", "投屏", "解锁"],
        "implies": [("手机", 1.0), ("屏幕", 1.0), ("文字", 0.7), ("刷视频", 0.6)],
        "related": ["暗", "夜景", "手指", "床", "支付"],
        "parents": [],
        "peers": ["computer", "night"],
    },
    # ---------------------------------------------------------- 办公 / 电脑
    "computer": {
        "zh": "电脑", "domain": "办公/电脑",
        "aliases": ["电脑", "笔记本", "键盘", "打字", "代码", "编程", "程序", "程序员",
                    "脚本", "终端", "工位", "bug", "写代码"],
        "implies": [("电脑", 1.0), ("键盘", 1.0), ("打字", 0.9), ("代码", 1.0),
                    ("屏幕", 0.8), ("办公", 0.8)],
        "related": ["冷色", "科技", "桌面", "文字", "工作"],
        "parents": ["work"],
        "peers": ["phone"],
    },
    "work": {
        "zh": "工作", "domain": "办公/电脑",
        "aliases": ["工作", "上班", "职场", "打工", "汇报", "老板", "同事", "开会",
                    "会议", "办公室", "白板", "项目", "讨论", "业绩", "工位"],
        "implies": [("办公室", 1.0), ("会议", 1.0), ("讨论", 0.9), ("工作", 1.0),
                    ("白板", 0.8), ("文字", 0.6)],
        "related": ["电脑", "键盘", "咖啡", "城市", "通勤"],
        "parents": [],
    },
    # ---------------------------------------------------------- 运动 / 健身
    "fitness": {
        "zh": "健身", "domain": "运动/健身",
        "aliases": ["健身", "健身卡", "撸铁", "哑铃", "深蹲", "训练", "减脂", "增肌",
                    "运动", "锻炼", "出汗", "跑步", "晨跑", "力量", "器械", "结实",
                    "身材", "卡路里"],
        "implies": [("健身", 1.0), ("健身房", 1.0), ("哑铃", 0.9), ("运动", 1.0),
                    ("训练", 0.9), ("力量", 0.9), ("跑步", 0.8), ("晨跑", 0.8)],
        "related": ["户外", "公园", "绿色", "汗"],
        "parents": ["health"],
    },
    # ---------------------------------------------------------- 钱 / 消费
    "money": {
        "zh": "钱", "domain": "钱/消费",
        "aliases": ["钱", "花钱", "钱包", "瘪了", "预算", "存款", "工资", "收入",
                    "账单", "还款", "花呗", "信用卡", "现金", "支付", "付款", "扫码",
                    "消费", "月光", "攒钱", "负债", "余额", "房租", "卡里", "存钱",
                    "省钱", "吃土", "见底", "三位数"],
        "implies": [("钱", 1.0), ("钞票", 1.0), ("现金", 0.9), ("支付", 0.9),
                    ("扫码", 0.8), ("购物", 0.8), ("价格", 0.7)],
        "related": ["手机", "快递", "账单"],
        "parents": [],
    },
    "price": {
        "zh": "价格", "domain": "钱/消费",
        "aliases": ["价格", "便宜", "贵", "性价比", "原价", "打折", "优惠", "到手价",
                    "划算", "多少钱"],
        "implies": [("价格", 1.0), ("原价", 0.9), ("钱", 0.8), ("购物", 0.8),
                    ("库存", 0.6)],
        "related": ["钞票", "链接", "账单"],
        "parents": ["money"],
    },
    "goods": {
        "zh": "库存", "domain": "钱/消费",
        "aliases": ["库存", "仓库", "发货", "快递", "打包", "囤货", "拍完", "下单",
                    "秒杀", "链接", "带货", "复购", "上架", "货架"],
        "implies": [("库存", 1.0), ("仓库", 1.0), ("快递", 0.9), ("包装", 0.9),
                    ("货架", 0.8), ("囤货", 0.9), ("原价", 0.7)],
        "related": ["钱", "价格", "手机"],
        "parents": ["money"],
        "peers": ["shopping"],
    },
    "shopping": {
        "zh": "购物", "domain": "钱/消费",
        "aliases": ["购物", "逛逛", "商品", "客服", "退款", "买它", "剁手"],
        "implies": [("购物", 1.0), ("手机", 0.7), ("支付", 0.7), ("价格", 0.6)],
        "related": ["钱", "快递"],
        "parents": ["money"],
    },
    # ---------------------------------------------------------- 时间 / 效率
    "time": {
        "zh": "时间", "domain": "时间/效率",
        "aliases": ["时间", "效率", "拖延", "番茄钟", "日程", "计划", "碎片时间",
                    "节省", "来不及", "一整天", "早起", "闹钟", "闹铃"],
        "implies": [("时钟", 1.0), ("时间", 1.0), ("闹钟", 0.9), ("早起", 0.8)],
        "related": ["台灯", "夜景", "电脑", "咖啡"],
        "parents": [],
    },
    "night": {
        "zh": "深夜", "domain": "时间/效率",
        "aliases": ["深夜", "半夜", "夜里", "凌晨", "两点", "三点", "熬夜", "关灯",
                    "夜色", "夜景", "天黑", "睡前", "加班到", "通宵", "加班"],
        "implies": [("夜景", 1.0), ("暗", 1.0), ("灯光", 0.9), ("城市", 0.8),
                    ("卧室", 0.8)],
        "related": ["台灯", "手机", "咖啡", "睡觉"],
        "parents": ["time"],
        "peers": [],
    },
    # ---------------------------------------------------------- 情绪 / 健康
    "emotion": {
        "zh": "情绪", "domain": "情绪/焦虑",
        "aliases": ["焦虑", "内耗", "压力", "情绪", "崩溃", "迷茫", "烦躁", "心累",
                    "抑郁", "紧张", "放松", "安全感", "孤独"],
        "implies": [("人像", 1.0), ("人物", 1.0), ("暗", 0.8), ("低饱和", 0.8),
                    ("有人像", 0.9)],
        "related": ["卧室", "夜景", "台灯", "沙发"],
        "parents": ["health"],
        "peers": ["sleep"],
    },
    "health": {
        "zh": "健康", "domain": "健康/身体",
        "aliases": ["健康", "身体", "体检", "免疫力", "亚健康", "养生", "颈椎", "腰",
                    "肩膀", "酸痛", "眼睛", "干涩", "气血", "腰酸背痛"],
        "implies": [("人像", 1.0), ("人物", 0.9), ("床", 0.8), ("枕头", 0.8),
                    ("休息", 0.8), ("健身", 0.6), ("户外", 0.6)],
        "related": ["医院", "药", "沙发"],
        "parents": [],
    },
    # ---------------------------------------------------------- 家居 / 收纳
    "home": {
        "zh": "家", "domain": "家居/收纳",
        "aliases": ["家里", "居家", "客厅", "沙发", "卧室", "干净", "收纳", "整理",
                    "打扫", "衣柜", "搬家", "房间", "居家好物", "躺着"],
        "implies": [("家", 1.0), ("客厅", 1.0), ("沙发", 1.0), ("卧室", 0.9),
                    ("桌面", 0.7), ("厨房", 0.7)],
        "related": ["暖色", "窗", "台灯", "干净"],
        "parents": [],
        "peers": ["sleep", "food"],
    },
    # ---------------------------------------------------------- 出行 / 通勤
    "travel": {
        "zh": "通勤", "domain": "出行/通勤",
        "aliases": ["通勤", "地铁", "公交", "打车", "堵车", "堵", "早高峰", "高峰",
                    "上路", "出门", "出差", "旅行", "路上", "走路", "街头", "城市",
                    "站台"],
        "implies": [("城市", 1.0), ("通勤", 0.9), ("街头", 0.7), ("地铁", 0.7),
                    ("走路", 0.7), ("车", 0.6)],
        "related": ["夜景", "灯光", "户外", "手机"],
        "parents": [],
        "peers": ["work", "nature"],
    },
    # ---------------------------------------------------------- 学习 / 教育
    "study": {
        "zh": "学习", "domain": "学习/教育",
        "aliases": ["学习", "读书", "看书", "阅读", "笔记", "备考", "考试", "考前",
                    "上课", "课程", "网课", "知识", "背单词", "自律", "复习", "书",
                    "书架"],
        "implies": [("书", 1.0), ("书架", 1.0), ("阅读", 1.0), ("笔记", 0.9),
                    ("白板", 0.7), ("文字", 0.7)],
        "related": ["暖色", "桌面", "台灯", "咖啡"],
        "parents": [],
        "peers": ["work"],
    },
    # ---------------------------------------------------------- 自然 / 户外
    "nature": {
        "zh": "自然", "domain": "自然/户外",
        "aliases": ["自然", "户外", "森林", "海边", "山", "公园", "绿色", "露营",
                    "爬山", "旅行", "放空", "走走"],
        "implies": [("自然", 1.0), ("森林", 1.0), ("户外", 1.0), ("树", 0.9),
                    ("绿色", 0.9), ("公园", 0.8)],
        "related": ["暖色", "跑步", "旅行"],
        "parents": [],
        "peers": ["travel", "fitness"],
    },
    "sky": {
        "zh": "天空", "domain": "自然/户外",
        "aliases": ["日出", "日落", "天空", "太阳", "傍晚", "黄昏", "蓝天"],
        "implies": [("天空", 1.0), ("日落", 1.0), ("暖色", 0.8), ("自然", 0.6),
                    ("户外", 0.6)],
        "related": ["户外", "旅行", "跑步"],
        "parents": ["nature"],
    },
}

DOMAINS: tuple[str, ...] = tuple(dict.fromkeys(v["domain"] for v in _GRAPH.values()))


# ------------------------------------------------------------------ 图谱装载

def _tag_pairs(raw: Any) -> tuple[tuple[str, float], ...]:
    """implies/related 允许 ``["床", "枕头"]`` 或 ``[("床", 1.0)]`` 两种写法。"""
    out: list[tuple[str, float]] = []
    seen: set[str] = set()
    for item in raw or ():
        if isinstance(item, str):
            tag, w = item, 1.0
        else:
            tag, w = item[0], float(item[1])
        tag = str(tag).strip()
        if not tag or tag in seen:
            continue
        seen.add(tag)
        out.append((tag, round(max(0.0, w), 3)))
    return tuple(out)


def _str_tuple(raw: Any) -> tuple[str, ...]:
    return tuple(str(x).strip() for x in (raw or ()) if str(x).strip())


@dataclass(frozen=True)
class Concept:
    """一个概念节点（同义 / 上位 / 下位 / 关联 + 素材 tag 两侧）。"""

    id: str
    zh: str
    domain: str
    aliases: tuple[str, ...]
    implies: tuple[tuple[str, float], ...]
    related: tuple[tuple[str, float], ...]
    parents: tuple[str, ...]
    peers: tuple[str, ...]


def _build_concepts() -> dict[str, Concept]:
    out: dict[str, Concept] = {}
    for cid, raw in _GRAPH.items():
        out[cid] = Concept(
            id=cid,
            zh=str(raw.get("zh") or cid),
            domain=str(raw.get("domain") or "其它"),
            aliases=_str_tuple(raw.get("aliases")),
            implies=_tag_pairs(raw.get("implies")),
            related=_tag_pairs(raw.get("related")),
            parents=_str_tuple(raw.get("parents")),
            peers=_str_tuple(raw.get("peers")),
        )
    # 下位由上位反推，parents/peers 里出现未定义的 id 直接报错（图谱写错要早发现）
    for c in list(out.values()):
        for pid in c.parents + c.peers:
            if pid not in out:
                raise ValueError(f"概念 {c.id} 引用了不存在的概念 {pid}")
    return out


CONCEPTS: dict[str, Concept] = _build_concepts()

# 下位 = 别人的 parents 里有我
CHILDREN: dict[str, tuple[str, ...]] = {
    cid: tuple(sorted(o.id for o in CONCEPTS.values() if cid in o.parents))
    for cid in CONCEPTS
}

# 无向邻接（上位 + 下位 + 关联概念），用于多跳扩散；排序保证确定性
_NEIGHBOUR_SET: dict[str, set[str]] = {cid: set() for cid in CONCEPTS}
for _cid, _c in CONCEPTS.items():
    for _other in _c.parents:
        _NEIGHBOUR_SET[_cid].add(_other)
        _NEIGHBOUR_SET[_other].add(_cid)
    for _other in _c.peers:
        _NEIGHBOUR_SET[_cid].add(_other)
        _NEIGHBOUR_SET[_other].add(_cid)
NEIGHBOURS: dict[str, tuple[str, ...]] = {
    cid: tuple(sorted(nb)) for cid, nb in _NEIGHBOUR_SET.items()
}

# alias → 概念（一个 alias 可以属于多个概念，例如"颈椎"同属 health / bedding）
ALIAS_INDEX: dict[str, tuple[str, ...]] = {}
for _cid in sorted(CONCEPTS):
    for _alias in CONCEPTS[_cid].aliases:
        ALIAS_INDEX[_alias] = tuple(sorted(set(ALIAS_INDEX.get(_alias, ())) | {_cid}))

# implies/related 全集（自检用：图谱词覆盖率、排序输出）
TAG_VOCAB: dict[str, float] = {}


def _collect_tag_vocab() -> None:
    for c in CONCEPTS.values():
        for tag, w in c.implies:
            TAG_VOCAB[tag] = max(TAG_VOCAB.get(tag, 0.0), w)


_collect_tag_vocab()


def concept_of(word: str) -> tuple[str, ...]:
    """这个（台词里的）词属于哪些概念；不是 alias 就返回空。"""
    return ALIAS_INDEX.get(str(word or "").strip(), ())


def graph_stats() -> dict:
    """图谱体检：节点数、主题域、tag 词表规模、孤立节点。"""
    isolated = [cid for cid in CONCEPTS
                if not (CONCEPTS[cid].parents or CONCEPTS[cid].peers
                        or CHILDREN[cid])]
    return {
        "concepts": len(CONCEPTS),
        "domains": len(DOMAINS),
        "domain_names": list(DOMAINS),
        "aliases": sum(len(c.aliases) for c in CONCEPTS.values()),
        "implies_tags": len({t for c in CONCEPTS.values() for t, _ in c.implies}),
        "related_tags": len({t for c in CONCEPTS.values() for t, _ in c.related}),
        "edges": sum(len(NEIGHBOURS[c]) for c in CONCEPTS) // 2,
        "isolated": isolated,
    }


def graph_json() -> dict:
    """图谱的 JSON 形式（可原样落盘给 UI / 报告用）。"""
    return {
        "version": 1,
        "weights": {"implies": W_IMPLIES, "related": W_RELATED, "hop_decay": HOP_DECAY,
                    "max_hops": MAX_HOPS, "fuse_ratio": FUSE_RATIO},
        "concepts": {
            c.id: {
                "zh": c.zh, "domain": c.domain, "aliases": list(c.aliases),
                "implies": [[t, w] for t, w in c.implies],
                "related": [[t, w] for t, w in c.related],
                "parents": list(c.parents), "children": list(CHILDREN[c.id]),
                "peers": list(c.peers),
            }
            for c in CONCEPTS.values()
        },
    }


# ------------------------------------------------------------------ 开关

def enabled() -> bool:
    """语义层是否开启（``KOUBO_SEMANTIC=0`` 关闭；每次调用都读环境变量）。"""
    raw = os.environ.get(ENV_KEY)
    if raw is None:
        return True
    return raw.strip().lower() not in _OFF_VALUES


# ------------------------------------------------------------------ 激活 / 扩散

def _alias_strength(alias: str, terms: Mapping[str, float], text: str | None) -> float:
    """台词词表 / 原文里，这个 alias 被命中的强度（0~1）。

    - alias 直接出现在原文里：1.0（最可信）
    - 查询词 == alias：0.6 + 0.4×w（内容词 w=1.0 → 1.0；2-gram w=0.5 → 0.8）
    - 查询词与 alias 互相包含：再乘覆盖率（长度比），避免"睡"蹭"睡过头"
    - 1 个字长的 alias 打 0.85 折（"钱/贵/床"这种单字噪声更大）
    """
    if not alias:
        return 0.0
    damp = 0.85 if len(alias) == 1 else 1.0
    best = 0.0
    if text and alias in text:
        best = 1.0
    for term, w in terms.items():
        term = str(term or "")
        if not term:
            continue
        span = 0.6 + 0.4 * min(float(w), 1.0)
        if term == alias:
            s = span
        elif len(term) >= 2 and len(alias) >= 2 and (alias in term or term in alias):
            short, long_ = (alias, term) if len(alias) <= len(term) else (term, alias)
            s = 0.75 * span * (len(short) / len(long_))
        else:
            continue
        if s > best:
            best = s
    return round(min(1.0, best * damp), 4)


def activate(query_terms: Mapping[str, float], *, text: str | None = None) -> dict[str, dict]:
    """查询 → 直接命中的概念（不做扩散）。

    返回 ``{concept_id: {"strength": float, "alias": str}}``，只保留 strength > 0 的。
    """
    acts: dict[str, dict] = {}
    for cid in sorted(CONCEPTS):
        best, best_alias = 0.0, ""
        for alias in CONCEPTS[cid].aliases:
            s = _alias_strength(alias, query_terms or {}, text)
            if s > best:
                best, best_alias = s, alias
        if best > 0:
            acts[cid] = {"strength": best, "alias": best_alias}
    return acts


def propagate(acts: Mapping[str, dict], *, max_hops: int = MAX_HOPS,
              decay: float = HOP_DECAY) -> dict[str, dict]:
    """概念激活沿 上位/下位/关联 边扩散：第 2 跳 ×0.5，最多两跳。

    返回 ``{concept_id: {"strength", "hops", "path": (触发词, 概念名, …), "alias"}}``。
    同强度时保留跳数更少的那条路径（链路更短更好解释）。
    """
    out: dict[str, dict] = {}
    for cid in sorted(acts):
        a = acts[cid]
        out[cid] = {"strength": round(float(a["strength"]), 4), "hops": 0,
                    "path": (str(a.get("alias") or ""), CONCEPTS[cid].zh),
                    "alias": str(a.get("alias") or "")}
    frontier = [(cid, out[cid]["strength"], out[cid]["path"]) for cid in sorted(out)]
    for hop in range(1, max_hops + 1):
        nxt: list[tuple[str, float, tuple[str, ...]]] = []
        for cid, strength, path in frontier:
            for nb in NEIGHBOURS[cid]:
                ns = round(strength * decay, 4)
                if ns <= 0:
                    continue
                cur = out.get(nb)
                if cur is not None and cur["strength"] >= ns - 1e-12:
                    continue        # 已有更强（或同强更短）的路径，保留它
                new_path = path + (CONCEPTS[nb].zh,)
                out[nb] = {"strength": ns, "hops": hop, "path": new_path,
                           "alias": path[0]}
                nxt.append((nb, ns, new_path))
        frontier = nxt
    return out


# ------------------------------------------------------------------ 查询扩展

@dataclass
class Expansion:
    """查询的语义扩展结果：**素材 tag → 权重** + 每个 tag 的可解释链路。"""

    tags: dict[str, float] = field(default_factory=dict)
    chains: dict[str, str] = field(default_factory=dict)
    origins: dict[str, float] = field(default_factory=dict)   # concept id → 强度
    hops: dict[str, int] = field(default_factory=dict)
    text: str = ""
    _idf_ref: Any = field(default=None, repr=False, compare=False)
    _idf_weights: dict[str, float] | None = field(default=None, repr=False, compare=False)

    def __bool__(self) -> bool:
        return bool(self.tags)

    def __len__(self) -> int:
        return len(self.tags)

    def score(self, item_tags_weight: Mapping[str, float],
              idf: Mapping[str, float] | None = None,
              *, detail: bool = True) -> tuple[float, list[tuple[str, float, str]]]:
        """这个扩展对一条素材的语义分（不含词面分）。

        返回 ``(semantic_sum, [(tag, contribution, chain), …])``，
        hits 按贡献降序、tag 名字升序（确定性）。
        """
        if not self.tags or not item_tags_weight:
            return 0.0, []
        weights = self._weights(idf)
        get_w = weights.get
        raw: list[tuple[str, float]] = []
        for tag, tw in item_tags_weight.items():
            w = get_w(tag)
            if w:
                raw.append((tag, w * float(tw or 0.0)))
        if not raw:
            return 0.0, []
        chains = self.chains
        if len(raw) == 1:                     # 单条命中是最常见的情况，省掉排序
            tag, contrib = raw[0]
            hits = [(tag, round(contrib, 3), chains.get(tag) or f"→{tag}")] if detail else []
            return round(contrib, 4), hits
        raw.sort(key=lambda x: (-x[1], x[0]))
        total = 0.0
        hits = []
        for i, (tag, contrib) in enumerate(raw):
            eff = contrib * (SEM_TAIL_DECAY ** i)      # 同一素材上第 2、3… 个 tag 边际递减
            total += eff
            if detail:
                hits.append((tag, round(eff, 3), chains.get(tag) or f"→{tag}"))
        return round(total, 4), hits

    def _weights(self, idf: Mapping[str, float] | None) -> Mapping[str, float]:
        """语义权重 × idf 缓存的版本（同一 index 的 idf 在整条片子里不变）。

        用**对象同一性**判断缓存是否还有效（并持有引用，避免 id() 复用导致的脏缓存）。
        """
        if idf is None:
            return self.tags
        if self._idf_weights is not None and self._idf_ref is idf:
            return self._idf_weights
        self._idf_ref = idf
        self._idf_weights = {t: w * max(0.5, float(idf.get(t, 1.0)))
                             for t, w in self.tags.items()}
        return self._idf_weights

    def as_dict(self, *, limit: int = 12) -> dict:
        top = sorted(self.tags.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
        return {
            "concepts": {k: round(v, 3) for k, v in
                         sorted(self.origins.items(), key=lambda kv: (-kv[1], kv[0]))},
            "tags": {t: round(w, 3) for t, w in top},
            "chains": {t: self.chains[t] for t, _ in top if t in self.chains},
        }


def expand(query_terms: Mapping[str, float], *, text: str | None = None) -> Expansion:
    """台词词表（+ 原文）→ 语义扩展。

    纯函数：同一输入必然同一输出（内部只做排序 + 查表 + 浮点乘加）。
    """
    terms = {str(k): float(v) for k, v in (query_terms or {}).items()
             if str(k or "").strip()}
    if not terms and not text:
        return Expansion(text=text or "")
    key = (text or "", tuple(sorted((k, round(v, 4)) for k, v in terms.items())))
    cached = _EXPAND_CACHE.get(key)
    if cached is not None:
        return cached

    acts = activate(terms, text=text)
    prop = propagate(acts) if acts else {}
    exp = Expansion(text=text or "")
    # 强度高的概念先写；同一个 tag 由多个概念指向时保留权重最高的那条链路
    order = sorted(prop, key=lambda cid: (-prop[cid]["strength"], prop[cid]["hops"], cid))
    for cid in order:
        info = prop[cid]
        strength = float(info["strength"])
        hops = int(info["hops"])
        path = _chain_path(info["path"])
        concept = CONCEPTS[cid]
        for weight, pairs in ((W_IMPLIES, concept.implies), (W_RELATED, concept.related)):
            for tag, tag_w in pairs:
                w = round(weight * strength * tag_w, 4)
                if w < MIN_TAG_WEIGHT or w <= exp.tags.get(tag, 0.0) + 1e-9:
                    continue
                exp.tags[tag] = w
                exp.hops[tag] = hops
                nominal = weight * tag_w
                if hops > 0:
                    tail = f"(+{w:.2f}={nominal:.2f}×{HOP_DECAY:g}^{hops})"
                elif abs(strength - 1.0) < 1e-9:
                    tail = f"(+{nominal:.2f})"
                else:
                    tail = f"(+{w:.2f}={nominal:.2f}×{strength:.2f})"
                exp.chains[tag] = f"{'→'.join(path)}→{tag}{tail}"
        exp.origins[cid] = strength

    if len(_EXPAND_CACHE) >= _EXPAND_CACHE_MAX:
        _EXPAND_CACHE.clear()
    _EXPAND_CACHE[key] = exp
    return exp


def _chain_path(parts: tuple[str, ...]) -> tuple[str, ...]:
    """链路整理：去掉空段 + 合并相邻重复（"价格→价格→价格" → "价格"）。"""
    out: list[str] = []
    for part in parts:
        if not part or (out and out[-1] == part):
            continue
        out.append(part)
    return tuple(out) or ("?",)


# ------------------------------------------------------------------ 打分 / 融合

def fuse(lexical: float, semantic: float) -> float:
    """词面分与语义分的融合：``max + 0.25 × min``（不稀释强词面命中）。"""
    hi = max(float(lexical), float(semantic))
    lo = min(float(lexical), float(semantic))
    return round(hi + FUSE_RATIO * lo, 4)


def lexical_score(query_terms: Mapping[str, float],
                  item_tags: Mapping[str, float]) -> float:
    """直接命中（词面）分：Σ w_q × w_tag。"""
    total = 0.0
    for term, w in (query_terms or {}).items():
        tw = (item_tags or {}).get(term)
        if tw:
            total += float(w) * float(tw)
    return round(total, 4)


def semantic_score(query_terms: Mapping[str, float],
                   item_tags: Mapping[str, float], *, text: str | None = None) -> float:
    """语义打分（含词面融合）——给"一条台词 × 一条素材"用。

    ::

        final = max(lexical, semantic) + 0.25 × min(lexical, semantic)

    - ``lexical``：``query_terms ∩ item_tags`` 的加权重叠（权重最高）
    - ``semantic``：概念 implies（0.75）+ 弱关联 related（0.35），多跳 ×0.5

    注意：这是**不含** stock 的画幅/分辨率/idf/抖动加成的纯函数；stock 内部走
    :meth:`Expansion.score` 保持与词面分同一套 idf。
    """
    lex = lexical_score(query_terms, item_tags)
    exp = expand(query_terms, text=text)
    sem, _ = exp.score(item_tags)
    return fuse(lex, sem)


def explain(query_terms: Mapping[str, float], item_tags: Mapping[str, float],
            *, text: str | None = None) -> dict:
    """把一次打分解开：词面分、语义分、融合分、链路、命中明细。"""
    lex = lexical_score(query_terms, item_tags)
    exp = expand(query_terms, text=text)
    sem, hits = exp.score(item_tags)
    return {
        "lexical": lex,
        "semantic": sem,
        "fused": fuse(lex, sem),
        "concepts": dict(exp.origins),
        "hits": [{"tag": t, "contribution": c, "chain": chain} for t, c, chain in hits],
        "chains": [chain for _, _, chain in hits],
    }


# ------------------------------------------------------------------ 检索（评测 / UI）

def _stock():
    """延迟 import stock（stock → semantic 是顶层 import，semantic → stock 只能延迟）。"""
    from . import stock as stock_mod
    return stock_mod


def rank(query: Any, index: dict, *, semantic: bool | None = None,
         aspect: str | None = None, want_seconds: float | None = None,
         limit: int = 10) -> list[dict]:
    """按 stock 的打分给一句台词排素材（评测/UI/日志用）。

    ``semantic=None`` 跟随 ``KOUBO_SEMANTIC``；``False`` 强制关闭（= 现在的行为）。
    返回 ``[{"id", "path", "rel", "score", "reasons", "semantic"}]``，分高在前。
    """
    stock_mod = _stock()
    line = None if isinstance(query, str) else query
    text = (query if isinstance(query, str)
            else str(getattr(query, "text", "") or ""))
    terms = stock_mod._query_terms(text, line=line)
    use_sem = enabled() if semantic is None else bool(semantic)
    exp = expand(terms, text=text) if (use_sem and terms) else None
    idf = stock_mod._idf(index)
    rows: list[tuple[float, str, dict, list[str]]] = []
    for it in index.get("items") or []:
        score, reasons = stock_mod._score_item(
            it, terms, aspect=aspect, idf=idf, want_seconds=want_seconds,
            jitter=0.0, sem=exp)
        rows.append((score, str(it.get("id")), it, reasons))
    rows.sort(key=lambda r: (-r[0], r[1]))
    out: list[dict] = []
    for score, _iid, it, reasons in rows[:max(1, limit)]:
        out.append({
            "id": it.get("id"), "path": it.get("path"), "rel": it.get("rel"),
            "score": round(score, 4), "reasons": list(reasons),
            "semantic": exp.as_dict() if exp is not None else None,
        })
    return out


def score_query(query: Any, index: dict, *, semantic: bool | None = None,
                aspect: str | None = None, top: int = 5) -> dict:
    """调试/展示用：一句话 → Top-N + 语义链路字符串。"""
    rows = rank(query, index, semantic=semantic, aspect=aspect, limit=top)
    text = query if isinstance(query, str) else str(getattr(query, "text", "") or "")
    return {
        "query": text,
        "semantic": (enabled() if semantic is None else bool(semantic)),
        "top": rows,
        "chains": [r for row in rows for r in row["reasons"] if r.startswith("语义")],
    }


# ------------------------------------------------------------------ 评测

def load_eval(path: str | Path) -> dict:
    """读评测集（由 ``scripts/make_semantic_eval.py`` 生成）。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
        raise ValueError(f"评测集格式不对：{path}")
    return raw


def eval_cases(path: str | Path | None = None) -> list[dict]:
    """评测用例列表（默认读自检产物目录里的 eval.json）。"""
    p = Path(path) if path else SELFTEST_DIR / "eval.json"
    return list(load_eval(p).get("cases") or [])


def _resolve_expect(case: dict, index: dict) -> list[str]:
    """把用例里的 expect_rel 解析成当前索引的 item id（rel 稳定，id 会随 mtime 变）。"""
    by_rel = {it.get("rel"): it.get("id") for it in index.get("items") or []}
    out: list[str] = []
    for rel in case.get("expect_rel") or []:
        iid = by_rel.get(rel)
        if iid:
            out.append(iid)
    if not out:                       # 兼容只有 id 的旧评测集
        out = [x for x in (case.get("expect_item_ids") or [])
               if any(it.get("id") == x for it in index.get("items") or [])]
    return out


def evaluate(index: dict, cases: list[dict], *, semantic: bool,
             aspect: str | None = None, min_score: float = 1.0,
             top_k: int = 3) -> dict:
    """跑一遍评测：Top-1 命中率 / Top-3 召回 / 无关组误召回。

    返回按类型分组的数字 + 明细，便于报告直接贴。
    """
    by_type: dict[str, dict[str, Any]] = {}
    rows: list[dict] = []
    for case in cases:
        ctype = str(case.get("type") or "未分类")
        expect = _resolve_expect(case, index)
        ranked = rank(case.get("query") or "", index, semantic=semantic,
                      aspect=aspect, limit=max(top_k, 3))
        ids = [r["id"] for r in ranked]
        scores = [r["score"] for r in ranked]
        # "命中"统一走 match() 的口径：分数必须 ≥ min_score，避免 0.15 的凑数也算命中
        above = [(i, s) for i, s in zip(ids, scores) if s >= min_score]
        hit = bool(expect) and bool(above) and above[0][0] in expect
        recall = bool(expect) and any(i in expect for i, _s in above[:top_k])
        # 无关组：超过阈值就算误召回（宁缺勿滥，阈值与 match 的 min_score 一致）
        false_hit = (not expect) and bool(above)
        row = {
            "query": case.get("query"), "type": ctype,
            "expect": expect, "top": ids[:top_k], "scores": scores[:top_k],
            "hit1": hit, "hit3": recall, "false_hit": false_hit,
            "chains": ranked[0]["reasons"] if ranked else [],
        }
        rows.append(row)
        g = by_type.setdefault(ctype, {"n": 0, "hit1": 0, "hit3": 0, "false": 0,
                                       "rows": []})
        g["n"] += 1
        g["hit1"] += int(hit)
        g["hit3"] += int(recall)
        g["false"] += int(false_hit)
        g["rows"].append(row)

    scored = [r for r in rows if r["expect"]]
    neg = [r for r in rows if not r["expect"]]
    summary = {
        "semantic": bool(semantic),
        "n": len(rows),
        "top1": round(sum(1 for r in scored if r["hit1"]) / max(1, len(scored)), 3),
        "top3": round(sum(1 for r in scored if r["hit3"]) / max(1, len(scored)), 3),
        "false_recall": sum(1 for r in neg if r["false_hit"]),
        "false_recall_rate": round(sum(1 for r in neg if r["false_hit"]) / max(1, len(neg)), 3),
        "n_scored": len(scored), "n_negative": len(neg),
    }
    groups = {}
    for ctype, g in by_type.items():
        is_neg = ctype == "无关"
        groups[ctype] = {
            "n": g["n"],
            "top1": round(g["hit1"] / g["n"], 3) if g["n"] else 0.0,
            "top3": round(g["hit3"] / g["n"], 3) if g["n"] else 0.0,
            "false": g["false"] if is_neg else None,
            "false_rate": round(g["false"] / g["n"], 3) if (is_neg and g["n"]) else None,
        }
    return {"summary": summary, "groups": groups, "rows": rows}


# ------------------------------------------------------------------ 自检

def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _dw(text: Any) -> int:
    """显示宽度（中文/全角算 2）。"""
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1
               for c in str(text))


def _trim(text: Any, width: int) -> str:
    """按显示宽度截断（超宽加 …），配合 _pad 做表格。"""
    s = str(text)
    if _dw(s) <= width:
        return s
    out = ""
    for ch in s:
        if _dw(out) + _dw(ch) > width - 1:
            break
        out += ch
    return out + "…"


def _pad(text: Any, width: int, *, right: bool = False) -> str:
    s = str(text)
    gap = max(0, width - _dw(s))
    return (" " * gap + s) if right else (s + " " * gap)


def _print(msg: str = "") -> None:
    print(msg, flush=True)


def _ensure_test_library(root: Path) -> Path:
    """素材库不存在就造一份（和 stock 自检同一个脚本，30 个文件）。"""
    lib = root / "assets" / "stock" / "test"
    if not any(lib.rglob("*.jpg")):
        subprocess.run([sys.executable, str(root / "scripts" / "make_test_library.py"),
                        "--out", str(lib)], cwd=str(root), check=False)
    return lib


def _load_legacy_stock(root: Path, out_dir: Path):
    """从 git HEAD 取接线前的 stock.py，独立 import 作为"逐位一致"的对照组。

    用 ``spec_from_file_location("koubo._stock_legacy", …)`` 让 ``from . import script``
    这种相对 import 仍然指回 ``koubo`` 包。取不到（非 git 仓库 / HEAD 已含本改动）时返回 None。
    """
    import importlib.util
    try:
        src = subprocess.run(["git", "show", "HEAD:koubo/stock.py"], cwd=str(root),
                             capture_output=True, text=True, timeout=30)
        if src.returncode != 0 or "def match(" not in src.stdout:
            return None
        path = out_dir / "_stock_legacy.py"
        path.write_text(src.stdout, encoding="utf-8")
        spec = importlib.util.spec_from_file_location("koubo._stock_legacy", str(path))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["koubo._stock_legacy"] = mod
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def _fmt_pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


def _run_selftest(argv: list[str] | None = None) -> int:
    root = ROOT
    out_dir = SELFTEST_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    fail: list[str] = []
    report: dict[str, Any] = {"started_at": _now_iso(), "steps": {}}
    saved_env = os.environ.get(ENV_KEY)

    _print("=" * 78)
    _print("koubo.semantic 自检（语义检索：概念图谱 + 语义打分 + 评测 + 性能）")
    _print("=" * 78)

    # ---------------- 0) 图谱 ----------------
    _print("\n[0] 概念图谱")
    st = graph_stats()
    _print(f"    概念 {st['concepts']} 个 / 主题域 {st['domains']} 个 / "
           f"alias {st['aliases']} 个 / implies tag {st['implies_tags']} 个 / "
           f"related tag {st['related_tags']} 个 / 概念边 {st['edges']} 条")
    _print("    主题域：" + "、".join(st["domain_names"]))
    _print("    节点：" + "、".join(f"{c.zh}({c.id})" for c in CONCEPTS.values()))
    if st["concepts"] < 12:
        fail.append(f"概念只有 {st['concepts']} 个（要求 ≥12）")
    if st["domains"] < 12:
        fail.append(f"主题域只有 {st['domains']} 个（要求 ≥12）")
    if st["isolated"]:
        fail.append(f"孤立概念（没有上下位/关联边）：{st['isolated']}")
    empty = [c.id for c in CONCEPTS.values() if not (c.aliases and c.implies)]
    if empty:
        fail.append(f"概念缺 alias/implies：{empty}")
    bad_edges = [c.id for c in CONCEPTS.values()
                 if any(p not in CONCEPTS for p in c.parents + c.peers)]
    if bad_edges:
        fail.append(f"概念引用了不存在的节点：{bad_edges}")
    (out_dir / "graph.json").write_text(
        json.dumps(graph_json(), ensure_ascii=False, indent=2), encoding="utf-8")
    report["steps"]["graph"] = {"stats": st, "file": str(out_dir / "graph.json")}

    # ---------------- 1) 打分单元 ----------------
    _print("\n[1] 打分单元（融合 / 概念 / 弱关联 / 多跳 / 确定性 / 关闭）")
    checks: list[tuple[str, bool, str]] = []

    f = fuse(2.34, 0.4)
    checks.append(("融合 = max + 0.25×min", abs(f - (2.34 + 0.25 * 0.4)) < 1e-9,
                   f"fuse(2.34, 0.4) = {f}"))
    checks.append(("词面强命中不被稀释", f >= 2.34, f"fuse = {f} ≥ 词面 2.34"))

    bed = {"睡觉": 1.25, "睡眠": 1.25, "床": 1.25, "卧室": 1.25, "休息": 1.25,
           "枕头": 1.25, "被子": 1.25, "暗": 0.9}
    q = {"半夜": 0.5, "夜醒": 0.5, "醒来": 0.5}
    e = explain(q, bed, text="我总在半夜醒来")
    checks.append(("半夜醒来 → 床/卧室/睡觉（词面 0）",
                   e["lexical"] == 0.0 and e["fused"] > 1.0,
                   f"词面 {e['lexical']} / 语义 {e['semantic']} → {e['fused']}"))
    chain_ok = any("睡眠" in c and "床" in c and "+0.75" in c for c in e["chains"])
    checks.append(("链路可解释（…→睡眠→床(+0.75)）", chain_ok,
                   e["chains"][0] if e["chains"] else "无链路"))
    e2 = explain(q, {"睡觉": 1.25, "睡眠": 1.25}, text="我总在半夜醒来")
    checks.append(("只写\"睡眠\"的素材也能召回", e2["fused"] > 1.0, f"fused = {e2['fused']}"))

    cash = {"钱": 1.25, "钞票": 1.25, "现金": 1.25, "价格": 1.25, "购物": 1.25}
    e3 = explain({"钱包": 0.5, "包瘪": 0.5, "瘪了": 0.5}, cash, text="钱包瘪了")
    checks.append(("钱包瘪了 → 钞票/现金", e3["fused"] > 1.0,
                   f"fused = {e3['fused']}｜{e3['chains'][0] if e3['chains'] else '无'}"))

    e4 = explain({"脖子": 1.0}, bed, text="脖子发僵")
    checks.append(("脖子发僵 → 枕头/床（上位）", e4["fused"] > 1.0,
                   f"fused = {e4['fused']}"))

    e5 = explain({"失眠": 1.0}, {"台灯": 1.25}, text="失眠")
    checks.append(("弱关联单独命中：低分但非 0", 0 < e5["semantic"] < e["semantic"],
                   f"related 语义 {e5['semantic']}"))

    one_hop = explain({"失眠": 1.0}, bed, text="失眠")
    two_hop = explain({"焦虑": 1.0}, bed, text="焦虑")
    checks.append(("多跳：焦虑→情绪→睡眠（衰减且变弱）",
                   "sleep" in two_hop["concepts"] and two_hop["semantic"] < one_hop["semantic"],
                   f"直接 {one_hop['semantic']} vs 两跳 {two_hop['semantic']}"))

    neg = expand({"我们": 0.5, "明天": 0.5, "再聊": 0.5}, text="我们明天再聊这件事")
    checks.append(("无关台词不激活概念", len(neg.tags) == 0, f"扩展 tag {len(neg.tags)} 个"))

    a1 = expand(q, text="我总在半夜醒来")
    a2 = expand(dict(sorted(q.items(), reverse=True)), text="我总在半夜醒来")
    checks.append(("确定性：同输入同输出（字典顺序无关）",
                   a1.tags == a2.tags and a1.chains == a2.chains, f"{len(a1.tags)} 个 tag 一致"))
    checks.append(("确定性：semantic_score 可重复",
                   semantic_score(q, bed, text="我总在半夜醒来")
                   == semantic_score(q, bed, text="我总在半夜醒来"), "两次相同"))

    try:
        os.environ[ENV_KEY] = "0"
        off_ok = (not enabled())
    finally:
        _restore_env(saved_env)
    checks.append(("KOUBO_SEMANTIC=0 → enabled() 为假", off_ok,
                   f"设 0 时 enabled()={not off_ok}"))

    try:
        stock_mod0 = _stock()
        probe = list((_ensure_test_library(root)).rglob("*.jpg"))[:1] or []
        probe_index = stock_mod0.scan([str(_ensure_test_library(root))],
                                      cache_path=str(out_dir / "index.json"))
        same_score = True
        for q in ("我总在半夜醒来", "钱包瘪了", "加班到两点"):
            terms = stock_mod0._query_terms(q)
            ex = expand(terms, text=q)
            idf0 = stock_mod0._idf(probe_index)
            for it in probe_index["items"]:
                a, _ = stock_mod0._score_item(it, terms, aspect="9:16", idf=idf0, sem=ex)
                b, _ = stock_mod0._score_item(it, terms, aspect="9:16", idf=idf0, sem=ex,
                                              detail=False)
                if a != b:
                    same_score = False
                    break
        checks.append(("detail=False 只省理由、不改分数", same_score,
                       "3 句 × 全部素材逐条比对"))
    except Exception as exc:                       # pragma: no cover
        checks.append(("detail=False 只省理由、不改分数", False, f"{type(exc).__name__}: {exc}"))

    for name, ok, detail in checks:
        _print(f"    {'✓' if ok else '✗'} {name}：{detail}")
        if not ok:
            fail.append(f"打分单元：{name}（{detail}）")
    report["steps"]["unit"] = [{"name": n, "ok": ok, "detail": d} for n, ok, d in checks]

    # ---------------- 2) 索引 ----------------
    _print("\n[2] 素材库索引（assets/stock/test）")
    lib = _ensure_test_library(root)
    stock_mod = _stock()
    t0 = time.perf_counter()
    index = stock_mod.scan([str(lib)], cache_path=str(out_dir / "index.json"))
    scan_ms = round((time.perf_counter() - t0) * 1000, 1)
    all_tags = {t for it in index["items"] for t in it.get("tags") or []}
    cov = {tag for tag in TAG_VOCAB if tag in all_tags}
    _print(f"    {len(index['items'])} 条素材（图 {index['stats'].get('images')} /"
           f" 视频 {index['stats'].get('videos')}），{scan_ms} ms"
           f"（缓存命中 {index['stats'].get('cache_hits')}）")
    _print(f"    图谱 tag 词在素材库里的覆盖率：{len(cov)}/{len(TAG_VOCAB)} = "
           f"{len(cov) / max(1, len(TAG_VOCAB)):.0%}（图谱是通用词表，不只为这个库写）")
    report["steps"]["index"] = {"items": len(index["items"]), "scan_ms": scan_ms,
                                "tag_coverage": f"{len(cov)}/{len(TAG_VOCAB)}"}

    # ---------------- 3) 评测集 ----------------
    _print("\n[3] 评测集（scripts/make_semantic_eval.py）")
    cases: list[dict] = []
    holdout: list[dict] = []
    if not EVAL_SCRIPT.exists():
        fail.append("缺 scripts/make_semantic_eval.py")
    else:
        rc = subprocess.run([sys.executable, str(EVAL_SCRIPT), "--out",
                             str(out_dir / "eval.json"), "--quiet"],
                            cwd=str(root)).returncode
        if rc != 0:
            fail.append(f"make_semantic_eval 退出码 {rc}")
        raw = load_eval(out_dir / "eval.json")
        cases = list(raw.get("cases") or [])
        holdout = list(raw.get("holdout_cases") or [])
        counts: dict[str, int] = {}
        for c in cases:
            counts[str(c.get("type"))] = counts.get(str(c.get("type")), 0) + 1
        _print(f"    {len(cases)} 条（+ 留出集 {len(holdout)} 条，不参与调参）："
               + "、".join(f"{k} {v}" for k, v in counts.items()))
        want = {"词面": 20, "同义": 20, "上位": 15, "弱关联": 15, "无关": 10}
        if len(cases) != 80:
            fail.append(f"评测集 {len(cases)} 条（要求 80）")
        for k, v in want.items():
            if counts.get(k) != v:
                fail.append(f"评测集「{k}」{counts.get(k)} 条（要求 {v}）")
        if raw.get("problems"):
            fail.extend(f"评测集问题：{p}" for p in raw["problems"])
        report["steps"]["eval_set"] = {"n": len(cases), "counts": counts,
                                       "holdout": len(holdout)}

    # ---------------- 4) 关闭语义 = 与接线前逐位一致 ----------------
    _print("\n[4] 关闭语义后与接线前（git HEAD 的 stock.py）逐位一致")
    legacy = _load_legacy_stock(root, out_dir)
    if legacy is None:
        _print("    （跳过：取不到 HEAD 版本，或 HEAD 已含本改动）")
        report["steps"]["legacy"] = {"skipped": True}
    else:
        queries = [c["query"] for c in cases + holdout]
        lines8 = _sales_lines()
        try:
            os.environ[ENV_KEY] = "0"
            same_n = diff_match = 0
            for text in queries:
                new = stock_mod.match(text, index, aspect=None)
                old = legacy.match(text, index, aspect=None)
                if (new is None) != (old is None):
                    diff_match += 1
                    continue
                if new is None:
                    same_n += 1
                    continue
                if (new["id"], new["score"], new["reason"]) != (
                        old["id"], old["score"], old["reason"]):
                    diff_match += 1
                else:
                    same_n += 1
            new_picks = stock_mod.pick_for_lines(lines8, index, aspect="9:16")
            old_picks = legacy.pick_for_lines(lines8, index, aspect="9:16")
            same_pick = sum(1 for a, b in zip(new_picks, old_picks)
                            if (a.get("item_id"), a.get("score"), a.get("reason"))
                            == (b.get("item_id"), b.get("score"), b.get("reason")))
        finally:
            _restore_env(saved_env)
        _print(f"    KOUBO_SEMANTIC=0 → match() {same_n}/{len(queries)} 条完全相同"
               f"（id/score/reason 三个字段），差异 {diff_match} 条")
        _print(f"    KOUBO_SEMANTIC=0 → pick_for_lines() {same_pick}/{len(lines8)} 句完全相同")
        if diff_match:
            fail.append(f"关闭语义后 match 与 HEAD 不一致 {diff_match} 条")
        if same_pick != len(lines8):
            fail.append("关闭语义后 pick_for_lines 与 HEAD 不一致")
        report["steps"]["legacy"] = {"match_same": same_n, "match_total": len(queries),
                                     "pick_same": same_pick, "pick_total": len(lines8)}

    # ---------------- 5) 对比评测 ----------------
    _print("\n[5] 对比评测：baseline（词面）vs semantic（词面 + 概念图谱）")
    if cases:
        base = evaluate(index, cases, semantic=False)
        sem = evaluate(index, cases, semantic=True)
        id2rel = {it["id"]: it["rel"] for it in index["items"]}
        order = [t for t in ("词面", "同义", "上位", "弱关联", "无关") if t in sem["groups"]]
        _print(f"    {_pad('类型', 8)}{_pad('条数', 6)}{_pad('Top-1 词面', 12)}"
               f"{_pad('Top-1 语义', 12)}{_pad('Top-3 词面', 12)}{_pad('Top-3 语义', 12)}误召回")
        for t in order:
            gb, gs = base["groups"][t], sem["groups"][t]
            if t == "无关":
                _print(f"    {_pad(t, 8)}{_pad(gs['n'], 6)}{_pad('—', 12)}{_pad('—', 12)}"
                       f"{_pad('—', 12)}{_pad('—', 12)}{gb['false']} → {gs['false']} 条")
            else:
                _print(f"    {_pad(t, 8)}{_pad(gs['n'], 6)}"
                       f"{_pad(_fmt_pct(gb['top1']), 12)}{_pad(_fmt_pct(gs['top1']), 12)}"
                       f"{_pad(_fmt_pct(gb['top3']), 12)}{_pad(_fmt_pct(gs['top3']), 12)}—")
        sb, ss = base["summary"], sem["summary"]
        _print(f"    {_pad('合计', 8)}{_pad(ss['n'], 6)}"
               f"{_pad(_fmt_pct(sb['top1']), 12)}{_pad(_fmt_pct(ss['top1']), 12)}"
               f"{_pad(_fmt_pct(sb['top3']), 12)}{_pad(_fmt_pct(ss['top3']), 12)}"
               f"{sb['false_recall']} → {ss['false_recall']} 条")
        _print("    口径：分数 ≥1.0（= match 的 min_score）才算命中；"
               "无关组「命中」= 误召回")
        _print(f"    match() 口径（≥1.0 才算配到）：词面召回 "
               f"{_match_recall(index, cases, semantic=False)}/70 → 语义召回 "
               f"{_match_recall(index, cases, semantic=True)}/70")
        neg_cases = [c for c in cases
                     if not (c.get("expect_rel") or c.get("expect_item_ids"))]
        neg_false = sum(1 for c in neg_cases
                        if stock_mod.match(c["query"], index, aspect=None, semantic=True))
        _print(f"    match() 口径无关组误召回：{neg_false}/{len(neg_cases)}"
               f"（语义把所有概念都往上贴才会在这里露馅）")
        if neg_false:
            fail.append(f"无关组 match() 误召回 {neg_false}/{len(neg_cases)}")
        gained = [rb["query"] for rb, rs in zip(base["rows"], sem["rows"])
                  if not rb["hit1"] and rs["hit1"]]
        lost = [rb["query"] for rb, rs in zip(base["rows"], sem["rows"])
                if rb["hit1"] and not rs["hit1"]]
        _print(f"    新增命中 {len(gained)} 条（例：{'、'.join(gained[:4])}）；"
               f"回归 {len(lost)} 条" + (f"（{'、'.join(lost[:4])}）" if lost else ""))

        # 逐条明细（失败 + 新增样例）落到报告里，方便复查
        detail = {
            "semantic_miss": [{"query": r["query"], "type": r["type"],
                               "top1": id2rel.get(r["top"][0]) if r["top"] else None,
                               "score": r["scores"][0] if r["scores"] else 0.0,
                               "expect": [id2rel.get(x) for x in r["expect"]]}
                              for r in sem["rows"] if r["expect"] and not r["hit1"]],
            "baseline_miss_semantic_hit": [
                {"query": rs["query"], "top1": id2rel.get(rs["top"][0]),
                 "score": rs["scores"][0]} for rb, rs in zip(base["rows"], sem["rows"])
                if not rb["hit1"] and rs["hit1"]],
        }
        _print(f"    语义未命中 {len(detail['semantic_miss'])} 条"
               + ("：" + "、".join(x["query"] for x in detail["semantic_miss"][:5])
                  if detail["semantic_miss"] else ""))

        # 留出集：写出来之后没调过，单独跑
        ho = {}
        if holdout:
            hb = evaluate(index, holdout, semantic=False)
            hs = evaluate(index, holdout, semantic=True)
            _print(f"    留出集（{len(holdout)} 条，不参与调参）：相对词面 Top-1 "
                   f"{_fmt_pct(hb['summary']['top1'])} → {_fmt_pct(hs['summary']['top1'])}，"
                   f"Top-3 {_fmt_pct(hb['summary']['top3'])} → {_fmt_pct(hs['summary']['top3'])}")
            miss = [r["query"] for r in hs["rows"] if r["expect"] and not r["hit1"]]
            if miss:
                _print(f"      留出集未命中 {len(miss)} 条：{'、'.join(miss[:6])}")
            ho = {"n": len(holdout), "baseline": hb["summary"], "semantic": hs["summary"],
                  "miss": miss,
                  "rows": [{"query": r["query"],
                            "top1": id2rel.get(r["top"][0]) if r["top"] else None,
                            "score": r["scores"][0] if r["scores"] else 0.0,
                            "expect": [id2rel.get(x) for x in r["expect"]],
                            "hit1": r["hit1"], "hit3": r["hit3"]} for r in hs["rows"]]}

        compact_groups = {
            k: {kk: vv for kk, vv in v.items() if kk != "rows"}
            for k, v in {t: {"baseline": base["groups"][t], "semantic": sem["groups"][t]}
                         for t in order}.items()}
        report["steps"]["eval"] = {
            "baseline": sb, "semantic": ss,
            "groups": {t: {"baseline": {k: v for k, v in base["groups"][t].items()
                                        if k != "rows"},
                           "semantic": {k: v for k, v in sem["groups"][t].items()
                                        if k != "rows"}} for t in order},
            "gained": gained, "lost": lost, "detail": detail, "holdout": ho,
        }
        (out_dir / "eval_result.json").write_text(
            json.dumps({"baseline": base, "semantic": sem,
                        "holdout": {"baseline": ho.get("baseline"),
                                    "semantic": ho.get("semantic"),
                                    "rows": ho.get("rows")}},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        if sem["summary"]["top1"] <= base["summary"]["top1"]:
            fail.append("语义开启后 Top-1 没有提升")
        if sem["summary"]["top1"] < 0.8:
            fail.append(f"语义 Top-1 只有 {sem['summary']['top1']:.0%}（要求 ≥80%）")
        if sem["summary"]["false_recall"] > 1:
            fail.append(f"无关组误召回 {sem['summary']['false_recall']}/10（要求 ≤1）")
        if lost:
            fail.append(f"词面组出现回归 {len(lost)} 条：{lost[:3]}")

    # ---------------- 6) 真实剧本端到端 ----------------
    _print("\n[6] 真实剧本：examples/03-sales.txt × assets/stock/test（9:16）")
    lines8 = _sales_lines()
    id2rel = {it["id"]: it["rel"] for it in index["items"]}

    def _rel(p: dict) -> str:
        return id2rel.get(p.get("id") or p.get("item_id") or "", "—")

    off_rows = [stock_mod.match(ln["text"], index, aspect="9:16", semantic=False)
                for ln in lines8]
    on_rows = [stock_mod.match(ln["text"], index, aspect="9:16", semantic=True)
               for ln in lines8]
    n_off = sum(1 for r in off_rows if r)
    n_on = sum(1 for r in on_rows if r)
    avg_off = sum(r["score"] for r in off_rows if r) / max(1, n_off)
    avg_on = sum(r["score"] for r in on_rows if r) / max(1, n_on)
    _print(f"    逐句 match()（不受占比/多样性约束）：词面 {n_off}/8 句，"
           f"均分 {avg_off:.2f}｜语义 {n_on}/8 句，均分 {avg_on:.2f}")
    def _short(rel: str | None) -> str:
        return _trim(os.path.basename(rel or "—"), 22)

    _print(f"    {_pad('句', 4)}{_pad('台词', 24)}{_pad('词面命中素材', 24)}{_pad('分', 6)}"
           f"{_pad('语义命中素材', 24)}{_pad('分', 6)}语义链路")
    for i, (ln, ro, rn) in enumerate(zip(lines8, off_rows, on_rows), 1):
        why = ""
        if rn:
            why = next((r for r in rn["reason"].split(" ｜ ") if r.startswith("语义")), "")
        _print(f"    {_pad(i, 4)}{_pad(_trim(ln['text'], 22), 24)}"
               f"{_pad(_short(_rel(ro) if ro else None), 24)}"
               f"{_pad(f'{ro[chr(115)+chr(99)+chr(111)+chr(114)+chr(101)]:.2f}' if ro else '—', 6)}"
               f"{_pad(_short(_rel(rn) if rn else None), 24)}"
               f"{_pad(f'{rn[chr(115)+chr(99)+chr(111)+chr(114)+chr(101)]:.2f}' if rn else '—', 6)}"
               f"{why[:52]}")

    picks_off = stock_mod.pick_for_lines(lines8, index, aspect="9:16", semantic=False)
    picks_on = stock_mod.pick_for_lines(lines8, index, aspect="9:16", semantic=True)
    cov_off = stock_mod.coverage(picks_off, lines8)
    cov_on = stock_mod.coverage(picks_on, lines8)
    p_off = sum(p["score"] for p in picks_off if p["item_id"]) / max(1, cov_off["material_shots"])
    p_on = sum(p["score"] for p in picks_on if p["item_id"]) / max(1, cov_on["material_shots"])
    _print(f"    pick_for_lines()（默认约束：占比 ≤45% / 同素材 ≤2 次且间隔 ≥6s / 连镜 ≤2）："
           f"词面 {cov_off['material_shots']}/8 句（均分 {p_off:.2f}），"
           f"语义 {cov_on['material_shots']}/8 句（均分 {p_on:.2f}）")
    _print(f"      约束检查：同素材最多 {cov_on['max_uses']} 次｜最短间隔 "
           f"{cov_on['min_gap_s']}s｜连续素材镜 {cov_on['max_run']} 个"
           f"（占比 {cov_on['ratio']:.0%}，这是 45% 上限在卡，不是语义没命中）")
    for name, cov in (("词面", cov_off), ("语义", cov_on)):
        if (cov["max_uses"] > 2 or cov["ratio"] > 0.45 or cov["max_run"] > 2
                or (cov["min_gap_s"] is not None and cov["min_gap_s"] < 6.0)):
            fail.append(f"端到端（{name}）破坏多样性约束：{cov}")
    again = stock_mod.pick_for_lines(lines8, index, aspect="9:16", semantic=True)
    if [p.get("item_id") for p in picks_on] != [p.get("item_id") for p in again]:
        fail.append("语义开启后 pick_for_lines 结果不确定")
    report["steps"]["e2e"] = {
        "match": {"off_hits": n_off, "on_hits": n_on,
                  "off_avg": round(avg_off, 3), "on_avg": round(avg_on, 3)},
        "pick": {"off": cov_off, "on": cov_on,
                 "off_avg": round(p_off, 3), "on_avg": round(p_on, 3)},
        "rows": [{"n": i, "text": ln["text"],
                  "off": _rel(ro) if ro else None, "off_score": ro["score"] if ro else 0.0,
                  "on": _rel(rn) if rn else None, "on_score": rn["score"] if rn else 0.0,
                  "on_reason": rn["reason"] if rn else ""}
                 for i, (ln, ro, rn) in enumerate(zip(lines8, off_rows, on_rows), 1)],
    }
    (out_dir / "picks_e2e.json").write_text(
        json.dumps(report["steps"]["e2e"], ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------------- 7) 性能 ----------------
    _print("\n[7] 性能：1000 个素材 × 100 条台词（预算 <1s）")
    perf_index = _perf_index(index)
    perf_lines = _perf_lines(100)

    def _time_pick(sem: bool, reps: int = 3) -> list[tuple[float, float]]:
        """跑 reps 次取最好成绩，返回 [(墙钟 ms, CPU ms)]。

        墙钟在同机有别的重活时会被拖慢好几倍（load1 47 时见过 3 倍抖动），
        所以**判定用 CPU 时间**（单线程，CPU 时间就是算法成本），墙钟只作参考。
        """
        out: list[tuple[float, float]] = []
        for _ in range(reps):
            c0 = time.process_time()
            t0 = time.perf_counter()
            stock_mod.pick_for_lines(perf_lines, perf_index, aspect="9:16", semantic=sem)
            out.append((round((time.perf_counter() - t0) * 1000, 1),
                        round((time.process_time() - c0) * 1000, 1)))
        return out

    off_runs = _time_pick(False)
    on_runs = _time_pick(True)
    ms_off = min(c for _w, c in off_runs)
    ms_on = min(c for _w, c in on_runs)
    wall_off = min(w for w, _c in off_runs)
    wall_on = min(w for w, _c in on_runs)
    expansions = [expand(stock_mod._query_terms(ln["text"]), text=ln["text"])
                  for ln in perf_lines]
    _EXPAND_CACHE.clear()                      # 量"冷"的查询扩展，不吃缓存
    t0 = time.perf_counter()
    for ln in perf_lines:
        expand(stock_mod._query_terms(ln["text"]), text=ln["text"])
    ms_expand = round((time.perf_counter() - t0) * 1000, 1)
    _EXPAND_CACHE.clear()
    t0 = time.perf_counter()
    for exp in expansions:
        for it in perf_index["items"]:
            exp.score(it["tags_weight"])
    ms_score = round((time.perf_counter() - t0) * 1000, 1)
    _print(f"    pick_for_lines：词面 CPU {ms_off} ms（墙钟 {wall_off}）｜ "
           f"语义 CPU {ms_on} ms（墙钟 {wall_on}）（净增 {ms_on - ms_off:+.1f} ms CPU）")
    _print(f"    三次：词面 {off_runs} ｜ 语义 {on_runs}（(墙钟, CPU) 取最好成绩）")
    _print(f"    只算语义层：100 句查询扩展 {ms_expand} ms + 100×1000 条语义打分 {ms_score} ms")
    try:
        load = os.getloadavg()[0]
    except OSError:                              # pragma: no cover
        load = -1.0
    _print(f"    机器负载 load1 = {load:.1f}（并行任务多时墙钟会飘，所以判定用 CPU 时间）")
    _print(f"    素材 {len(perf_index['items'])} 条（按测试库真实 tag 复制，平均 "
           f"{sum(len(it['tags']) for it in perf_index['items']) / max(1, len(perf_index['items'])):.1f}"
           f" 个 tag/条）× 台词 {len(perf_lines)} 条")
    if ms_on > 1000:
        fail.append(f"1000×100 开启语义 CPU {ms_on}ms > 1s")
    if ms_off > 1000:
        fail.append(f"1000×100 关闭语义 CPU {ms_off}ms > 1s（基线就超了）")
    report["steps"]["perf"] = {"load1": round(load, 2), "off_ms": ms_off, "on_ms": ms_on,
                               "wall_off_ms": wall_off, "wall_on_ms": wall_on,
                               "off_runs": off_runs, "on_runs": on_runs,
                               "expand_ms": ms_expand, "score_ms": ms_score,
                               "items": len(perf_index["items"]),
                               "lines": len(perf_lines)}

    # ---------------- 汇总 ----------------
    report["finished_at"] = _now_iso()
    report["failures"] = fail
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    _print("\n" + "=" * 78)
    if fail:
        _print(f"自检失败 {len(fail)} 项：")
        for f in fail:
            _print("  ✗ " + f)
        _print(f"明细：{out_dir / 'report.json'}")
        return 1
    _print(f"自检全部通过 ✓   产物目录：{out_dir}")
    _print("=" * 78)
    return 0


def _restore_env(saved: str | None) -> None:
    if saved is None:
        os.environ.pop(ENV_KEY, None)
    else:
        os.environ[ENV_KEY] = saved


def _match_recall(index: dict, cases: list[dict], *, semantic: bool) -> int:
    """用 match() 的 min_score 口径数一遍：非无关组里能配到素材的条数。"""
    stock_mod = _stock()
    n = 0
    for case in cases:
        if not (case.get("expect_rel") or case.get("expect_item_ids")):
            continue
        hit = stock_mod.match(case["query"], index, aspect=None, semantic=semantic)
        if hit is not None:
            n += 1
    return n


def _sales_lines() -> list[dict]:
    """examples/03-sales.txt 的 8 行 → 带确定性时间的 lines（口播语速 ~4.5 字/秒）。"""
    path = ROOT / "examples" / "03-sales.txt"
    rows = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    lines: list[dict] = []
    t = 0.0
    for text in rows:
        dur = round(max(2.2, 0.22 * len(text) + 0.9), 2)
        lines.append({"text": text, "start": round(t, 2), "end": round(t + dur, 2)})
        t += dur + 0.35
    return lines


def _perf_index(real_index: dict) -> dict:
    """1000 条素材的性能索引：把测试库的 27 条真实条目复制成 1000 条（保留真实 tag 数）。"""
    real = real_index.get("items") or []
    if not real:
        return {"items": []}
    items: list[dict] = []
    for k in range(1000):
        src = real[k % len(real)]
        it = dict(src)
        it["id"] = f"{str(src.get('id'))[:8]}{k:04d}"
        it["path"] = f"/perf/{k}.jpg"
        items.append(it)
    return {"items": items}


def _perf_lines(n: int) -> list[dict]:
    """100 条互不相同的台词（把常见的口播句子轮着用，语义/词面都有活）。"""
    pool = [
        "这个枕头我劝你先别买", "我总在半夜醒来", "钱包瘪了怎么办", "加班到两点才睡",
        "咖啡喝多了心慌", "健身卡办了就没去过", "孩子写作业写到十点", "手机屏幕太亮了",
        "开会开到天黑", "周末只想瘫着", "库存只剩三百件", "价格还能再便宜吗",
        "每天都在赶时间", "焦虑得睡不着", "下雨天不想出门", "键盘敲到手指疼",
        "楼下咖啡店换了招牌", "地铁上人人都在刷手机", "颈椎不舒服", "月底就吃土",
    ]
    out: list[dict] = []
    for i in range(n):
        text = f"第{i}句，{pool[i % len(pool)]}，{pool[(i * 7 + 3) % len(pool)]}"
        dur = round(max(2.0, 0.22 * len(text) + 0.9), 2)
        out.append({"text": text, "start": round(i * 4.0, 2),
                    "end": round(i * 4.0 + dur, 2)})
    return out


# ------------------------------------------------------------------ CLI

def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog="koubo.semantic",
                                 description="B-roll 语义检索：概念图谱 / 语义打分 / 评测")
    ap.add_argument("--selftest", action="store_true", help="跑完整自检 + 评测 + 性能")
    ap.add_argument("--graph", action="store_true", help="打印概念图谱")
    ap.add_argument("--query", default=None, help="试一句话的语义召回")
    ap.add_argument("--index", default=None, help="索引缓存路径（--query 用）")
    ap.add_argument("--lib", default=str(ROOT / "assets" / "stock" / "test"),
                    help="--query 时的素材目录")
    ap.add_argument("--top", type=int, default=5, help="--query 显示前几名")
    ap.add_argument("--off", action="store_true", help="--query 时强制关闭语义（对照组）")
    args = ap.parse_args(argv)

    if args.selftest:
        return _run_selftest(argv)

    if args.graph:
        gj = graph_json()
        _print(f"概念 {len(gj['concepts'])} 个 / 主题域 "
               f"{len({c['domain'] for c in gj['concepts'].values()})} 个")
        for cid, c in gj["concepts"].items():
            imp = "、".join(f"{t}×{w:g}" if w != 1.0 else t for t, w in c["implies"])
            rel = "、".join(t for t, _ in c["related"])
            rel_c = "、".join(c["parents"] + c["children"] + c["peers"])
            _print(f"\n{c['zh']}({cid})  ·  {c['domain']}")
            _print(f"  同义：{'、'.join(c['aliases'])}")
            _print(f"  implies（素材 tag）：{imp}")
            _print(f"  related（弱关联）：{rel}")
            _print(f"  关系：{rel_c or '—'}")
        return 0

    if args.query:
        stock_mod = _stock()
        if args.index:
            index = stock_mod.load(args.index)
        else:
            index = stock_mod.scan([args.lib],
                                   cache_path=str(SELFTEST_DIR / "index.json"))
        res = score_query(args.query, index, semantic=False if args.off else True,
                          aspect=None, top=args.top)
        _print(f"台词：{res['query']}（语义 {'关' if args.off else '开'}）")
        exp = rank(args.query, index, semantic=False if args.off else True,
                   aspect=None, limit=1)
        if exp and exp[0].get("semantic"):
            sem = exp[0]["semantic"]
            _print("  激活概念：" + "、".join(
                f"{CONCEPTS[c].zh}({v:g})" for c, v in sem["concepts"].items()))
            _print("  扩展 tag：" + "、".join(
                f"{t}({w:g})" for t, w in list(sem["tags"].items())[:12]))
        for n, row in enumerate(res["top"], 1):
            _print(f"  {n}. {row['rel']}  {row['score']}")
            for r in row["reasons"]:
                _print(f"       {r}")
        if not res["top"]:
            _print("  （没匹配到）")
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":                        # pragma: no cover
    raise SystemExit(main())
