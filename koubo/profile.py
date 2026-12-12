"""口播工坊 —— 账号画像（account profile）。

一个画像 = ``profiles/<名字>/profile.json`` 一份 JSON，六个维度：

    定位 positioning / 受众 audience / 声音 voice / 平台 platforms /
    风格 style（视觉 + 节奏）/ 红线 guardrails + 长期记忆 memory

画像的作用是**贯穿**，不是一次性提示词：
发现（这份画像要做什么号）→ 策划（标题公式、卡片偏好、节奏）→ 创作（LLM prompt 里的
「账号画像」段 + banned_words 过滤）→ 发布（标签/正文语气/平台选择）→ 归因（记住哪类
选题有效、哪类翻车，下一轮回写进 memory）。

对外（契约见 docs/reports/profile.md）：

    list_profiles(root=None) -> list[dict]          # 列目录里所有画像（含 _ok/_problems）
    load(name_or_path, root=None) -> dict          # 读一份，支持 extends 继承链深合并
    validate(p) -> dict                            # {"ok", "problems", "warnings"}
    check(name_or_path, root=None) -> dict         # load + validate（继承成环也在这里被拦）
    apply_to_options(pid_or_meta, profile) -> dict # 把画像合进 meta.options，返回 diff
    summarize(profile) -> str                      # 一段人能读的摘要（LLM prompt 用）
    remember(profile, *, worked=None, failed=None) -> dict   # 表现回写 + 落盘
    save(profile, path=None) -> str                # 手写一份画像（strip 掉 _ 元数据）
    card_templates() -> list[str]                  # 校验 card_bias 用的卡片名清单

设计约束（写给后面接线的人）：
1. **不选画像 = 逐字节不变**：profile 为 None 时 apply_to_options 一个字节都不改，
   连 ``options`` 键都不会新建（自检里有 sha256 证明）。
2. **不覆盖用户**：除了 ``profile / profile_prompt / profile_chain`` 三个"画像自己的键"，
   其余键只在缺失时写入；项目里已有显式值一律保留，并在 diff 里标 ``kept``。
3. **可解释**：每条 diff 都带 ``why``（这项影响哪一步），自检把 diff 落成 JSON 给人看。
4. 本模块不 import cards/llm/visuals（只在需要卡片名时惰性 import，61ms 一次性开销），
   CLI 启动不被视觉模块拖慢。

自检：

    ./.venv/bin/python -m koubo.profile --selftest      # 产物落 projects/_selftest/profile/
    ./.venv/bin/python -m koubo.profile --list
    ./.venv/bin/python -m koubo.profile --show 科技数码
    ./.venv/bin/python -m koubo.profile --validate 科技数码
    ./.venv/bin/python -m koubo.profile --apply <项目id> --profile 科技数码
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config, store

__all__ = [
    "ProfileError", "PROFILES_DIR", "PROFILE_FILE", "ASPECTS", "BGM_MOODS",
    "list_profiles", "load", "validate", "check", "apply_to_options",
    "summarize", "remember", "save", "card_templates",
]

# ---------------------------------------------------------------- 常量

PROFILES_DIR = Path(os.environ.get("KOUBO_PROFILES", config.ROOT / "profiles")).expanduser()
PROFILE_FILE = "profile.json"

# 画幅偏好：6 个平台规格里出现过的画幅 + 方形（朋友圈/公众号配图会要）
ASPECTS: tuple[str, ...] = ("9:16", "16:9", "3:4", "1:1")
BGM_MOODS: tuple[str, ...] = tuple(config.BGM_MOOD_ALIASES)      # calm/tech/upbeat/emotional

# 顶层允许的键（多一个就是拼错了，宁可直接报错也别静默忽略）
TOP_KEYS: tuple[str, ...] = (
    "name", "positioning", "audience", "voice", "platforms", "style",
    "guardrails", "title_formula", "tags", "memory", "extends",
)
# 这三个键是画像自己的，重跑时永远以当前画像为准（其它键不覆盖用户已有设置）
MANAGED_KEYS: tuple[str, ...] = ("profile", "profile_prompt", "profile_chain")

MEMORY_LIMIT = 20          # memory.worked / failed 各自最多留多少条（防止无限长）
MAX_EXTENDS = 8            # 继承链最大深度（防手滑写出 500 层）
SUMMARY_ITEM_MAX = 46      # 摘要里单条记忆最多多少字

# 每项"为什么能改行为"，diff 里原样给用户看
_WHY: dict[str, str] = {
    "profile": "画像身份：记录这条项目用的哪张画像（重跑时据此重新加载画像）",
    "profile_prompt": "画像摘要 → 注入 LLM prompt 的「账号画像」段（llm.enrich 接线后生效）",
    "profile_chain": "继承链 → 可解释：这张画像合并了哪些父画像",
    "llm.templates": "style.card_bias → 约束 LLM 可选卡片（llm.card_menu 今天就生效，无需接线）",
    "bgm_mood": "style.bgm_mood → pick_bgm 挑曲（pipeline 现在只看 style，接线后画像优先）",
    "shot_pace": "style.shot_pace → 乘到 B-roll 单镜时长，紧凑/舒展（visuals 接线）",
    "title_formula": "title_formula → 影响标题生成（publish.build_pack / title_variants 接线）",
    "tags": "tags → 影响标签生成（publish.tags_for 接线）",
    "banned_words": "voice.banned_words → 所有文案出口过滤，语气红线落地（publish 接线）",
    "guardrails": "guardrails → 红线清单，标题/正文/标签生成后逐条过滤（publish 接线）",
    "profile_platforms": "platforms → 主发/附带平台与画幅偏好（cli/server 选平台时用）",
}


class ProfileError(ValueError):
    """画像读取/继承出错（文件不存在、JSON 坏了、extends 找不到或成环）。"""


# ---------------------------------------------------------------- 内部小工具

def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _same(a: Any, b: Any) -> bool:
    """列表去重/合并用：dict 比内容，其它比等值。"""
    if isinstance(a, dict) and isinstance(b, dict):
        return json.dumps(a, sort_keys=True, ensure_ascii=False) == \
            json.dumps(b, sort_keys=True, ensure_ascii=False)
    return a == b


def _public(profile: dict) -> dict:
    """去掉 ``_`` 开头的元数据（_path/_chain…），只留能落盘的字段。"""
    return {k: copy.deepcopy(v) for k, v in profile.items() if not str(k).startswith("_")}


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ProfileError(f"画像文件不存在：{path}") from None
    except json.JSONDecodeError as exc:
        raise ProfileError(f"画像 JSON 解析失败：{path} 第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}") from None
    except OSError as exc:
        raise ProfileError(f"画像文件读不了：{path}：{exc}") from None
    if not isinstance(data, dict):
        raise ProfileError(f"画像必须是一个 JSON 对象：{path}（读到的顶层是 {type(data).__name__}）")
    return data


def _read_json_lenient(path: Path) -> dict:
    """列目录/按 name 找画像时用：单个文件坏了不该让整个列表挂掉。"""
    try:
        return _read_json(path)
    except ProfileError:
        return {}


def _roots(root: str | Path | None) -> list[Path]:
    """查找画像的目录顺序：先调用方给的 root，再内置 profiles/（用户画像可 extends 内置画像）。"""
    out: list[Path] = []
    if root:
        out.append(Path(root).expanduser().resolve())
    builtin = Path(PROFILES_DIR).resolve()
    if builtin not in out:
        out.append(builtin)
    return out


def _available_names(root: str | Path | None = None) -> list[str]:
    names: list[str] = []
    for base in _roots(root):
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            f = d / PROFILE_FILE
            if not f.is_file():
                continue
            nm = _read_json_lenient(f).get("name") or d.name
            names.append(f"{d.name}" if nm == d.name else f"{d.name}（{nm}）")
    return names


def _find_extends(ext: str, child_path: Path, root: str | Path | None) -> Path:
    """extends 解析顺序：子画像同目录相对路径 → root/内置目录按目录名 / name 字段。"""
    rel = (child_path.parent / ext).expanduser()
    if rel.is_file():
        return rel.resolve()
    if rel.is_dir() and (rel / PROFILE_FILE).is_file():
        return (rel / PROFILE_FILE).resolve()
    return _find(ext, root)


def _find(name_or_path: str | Path, root: str | Path | None = None) -> Path:
    """把「画像名 / 目录 / profile.json 路径」统一解析成一个 json 文件路径。"""
    s = str(name_or_path).strip()
    if not s:
        raise ProfileError("画像名或路径不能为空")
    p = Path(s).expanduser()
    if p.is_file():
        return p.resolve()
    if p.is_dir():
        f = p / PROFILE_FILE
        if f.is_file():
            return f.resolve()
        raise ProfileError(f"{p} 不是画像目录（里面没有 {PROFILE_FILE}）")

    # 1) 目录名（快，不解析 JSON）
    for base in _roots(root):
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            if d.is_dir() and not d.name.startswith(".") and d.name.casefold() == s.casefold():
                f = d / PROFILE_FILE
                if f.is_file():
                    return f.resolve()
    # 2) profile.json 里的 name 字段（中文名当目录名不方便时的兜底）
    for base in _roots(root):
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            f = d / PROFILE_FILE
            if not (d.is_dir() and f.is_file()):
                continue
            if str(_read_json_lenient(f).get("name") or "").strip() == s:
                return f.resolve()
    raise ProfileError(f"找不到画像「{s}」；找过的目录：{', '.join(str(b) for b in _roots(root))}；"
                       f"可用画像：{', '.join(_available_names(root)) or '（空）'}")


# ---------------------------------------------------------------- 继承 / 合并

def _merge_value(parent: Any, child: Any) -> Any:
    """深合并的单个值：dict 递归；list 追加去重；其它子覆盖父。"""
    if isinstance(parent, dict) and isinstance(child, dict):
        out = copy.deepcopy(parent)
        for k, v in child.items():
            out[k] = _merge_value(out[k], v) if k in out else copy.deepcopy(v)
        return out
    if isinstance(parent, list) and isinstance(child, list):
        out = [copy.deepcopy(x) for x in parent]
        for item in child:
            # 「-值」= 从父画像的列表里删掉这个值（不写的话子画像没法去掉父画像的项）
            if isinstance(item, str) and item.startswith("-") and len(item) > 1:
                out = [x for x in out if x != item[1:]]
                continue
            if not any(_same(x, item) for x in out):
                out.append(copy.deepcopy(item))
        return out
    return copy.deepcopy(child)


def _merge(parent: dict, child: dict) -> dict:
    out = copy.deepcopy(parent)
    for k, v in child.items():
        out[k] = _merge_value(out[k], v) if k in out else copy.deepcopy(v)
    return out


def _load_path(path: Path, seen: list[Path], root: str | Path | None) -> tuple[dict, list[str]]:
    """递归加载 + 合并，返回 (合并后的画像, 继承链目录名列表)。"""
    path = path.resolve()
    if path in seen:
        names = " → ".join([p.parent.name for p in seen] + [path.parent.name])
        raise ProfileError(f"画像继承成环：{names}（extends 不能指向自己或自己的子孙画像）")
    if len(seen) >= MAX_EXTENDS:
        names = " → ".join([p.parent.name for p in seen] + [path.parent.name])
        raise ProfileError(f"画像继承层数超过上限 {MAX_EXTENDS}：{names}（画像不是类继承，别套太深）")
    raw = _read_json(path)
    parent: dict = {}
    chain: list[str] = []
    ext = raw.get("extends")
    if isinstance(ext, str) and ext.strip():
        ppath = _find_extends(ext.strip(), path, root)
        parent, chain = _load_path(ppath, seen + [path], root)
    elif ext is not None and not isinstance(ext, str):
        raise ProfileError(f"extends 必须是画像名字符串：{path}（读到的类型是 {type(ext).__name__}）")
    merged = _merge(parent, raw)
    return merged, chain + [path.parent.name]


def load(name_or_path: str | Path, root: str | Path | None = None) -> dict:
    """读一份画像，顺着 ``extends`` 合并继承链。

    - 入参可以是画像名（目录名或 profile.json 里的 name）、画像目录、profile.json 路径；
    - 父画像先在同一个 root 里找，找不到再回落到仓库自带的 ``profiles/``；
    - 合并规则：dict 递归、list 追加去重（``"-项"`` 表示从父级删掉该项）、其它子覆盖父；
    - 返回的 dict 除了画像字段，还带元数据：
      ``_path``（源文件）、``_dir``（目录名）、``_chain``（继承链目录名，父→子）、``_extends``。

    继承成环 / 层数超限 / 父画像找不到 / JSON 坏了 → 抛 ``ProfileError``（消息说清是哪一层）。
    """
    path = _find(name_or_path, root)
    merged, chain = _load_path(path, [], root)
    merged["_path"] = str(path)
    merged["_dir"] = path.parent.name
    merged["_chain"] = chain
    if isinstance(merged.get("extends"), str):
        merged["_extends"] = merged["extends"]
    return merged


# ---------------------------------------------------------------- 校验

_CARD_NAMES: list[str] | None = None


def card_templates() -> list[str]:
    """可用卡片名（延迟 import cards，只在第一次校验时付 61ms，之后走缓存）。"""
    global _CARD_NAMES
    if _CARD_NAMES is None:
        try:
            from . import cards
            _CARD_NAMES = list(cards.list_templates())
        except Exception:  # noqa: BLE001 —— 卡片模块坏了也得能校验画像
            _CARD_NAMES = sorted(p.stem for p in (config.TEMPLATES / "templates").glob("*.html"))
    return list(_CARD_NAMES)


def _is_str(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _is_str_list(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) and x.strip() for x in v)


def validate(p: dict) -> dict:
    """结构校验，返回 ``{"ok": bool, "problems": [具体问题...], "warnings": [...]}``。

    problems 非空即不可用（接线时应当拒绝应用）；warnings 只是建议。
    具体规则：

    | 字段 | 规则 |
    |---|---|
    | name | 非空字符串 |
    | positioning | 非空字符串 |
    | audience.who / .pain / .want | 三个都必填（缺一个画像就说不清写给谁） |
    | voice.persona / .tone | 必填 |
    | voice.banned_words | 必须是非空字符串列表（**空列表直接报错**：没有忌讳词的画像等于没立规矩） |
    | platforms.primary | 必须是 config.PLATFORMS 里的平台 |
    | platforms.extra | 可省略；给了就得全是已知平台 |
    | platforms.aspect_pref | 必须是 9:16 / 16:9 / 3:4 / 1:1 |
    | style.style_key | 必须是 config.STYLES 里的风格 |
    | style.card_bias | 可省略；给了就得是真实卡片名 |
    | style.bgm_mood | 可省略；给了就得是 calm/tech/upbeat/emotional |
    | style.shot_pace | 可省略；给了就得是 (0.3, 3.0] 的数 |
    | guardrails | 非空字符串列表 |
    | title_formula | 非空字符串列表（建议带 {占位符}） |
    | tags | 非空字符串列表 |
    | memory | 可省略；给了就得是对象，worked/failed 是字符串列表，updated_at 为 null 或字符串 |
    | extends | 可省略；给了就得是非空字符串（成环由 load 拦） |
    | 其它顶层键 | 未知键直接报错（拼错字段名是最常见的坑） |
    """
    problems: list[str] = []
    warnings: list[str] = []

    if not isinstance(p, dict):
        return {"ok": False, "problems": [f"画像必须是 JSON 对象，读到的是 {type(p).__name__}"],
                "warnings": []}

    def bad(field: str, msg: str) -> None:
        problems.append(f"{field}：{msg}")

    def warn(field: str, msg: str) -> None:
        warnings.append(f"{field}：{msg}")

    # ---- 未知字段（拼错保护）
    allowed = set(TOP_KEYS) | {k for k in p if str(k).startswith("_")}
    for k in p:
        if k not in allowed:
            bad(k, f"未知字段（允许的顶层字段：{'、'.join(TOP_KEYS)}；疑似拼错）")

    # ---- 身份 / 定位
    if not _is_str(p.get("name")):
        bad("name", "必填，非空字符串（例：\"科技数码\"）")
    elif len(str(p["name"]).strip()) > 24:
        warn("name", f"名字 {len(str(p['name']))} 字，建议 ≤ 24 字（列表/日志里好认）")
    if not _is_str(p.get("positioning")):
        bad("positioning", "必填，非空字符串（一句话说清这个号是干什么的、凭什么看）")
    elif len(str(p["positioning"]).strip()) < 8:
        warn("positioning", "太短了：定位至少一句话，否则 prompt 里等于没说")

    # ---- 受众
    aud = p.get("audience")
    if not isinstance(aud, dict):
        bad("audience", "必填，且必须是对象 {who, pain, want}")
    else:
        for key, hint in (("who", "写给谁（年龄/职业/处境）"), ("pain", "他现在卡在哪"),
                          ("want", "他想从这条视频拿走什么")):
            if not _is_str(aud.get(key)):
                bad(f"audience.{key}", f"必填，非空字符串 —— {hint}")

    # ---- 声音
    voice = p.get("voice")
    if not isinstance(voice, dict):
        bad("voice", "必填，且必须是对象 {persona, banned_words, tone}")
    else:
        for key, hint in (("persona", "以什么身份说话（例：踩过坑的理工朋友）"),
                          ("tone", "语气（例：直接、短句、少形容词）")):
            if not _is_str(voice.get(key)):
                bad(f"voice.{key}", f"必填，非空字符串 —— {hint}")
        bw = voice.get("banned_words")
        if not isinstance(bw, list):
            bad("voice.banned_words", "必填，字符串列表（例：[\"赋能\", \"闭环\"]）")
        elif not bw:
            bad("voice.banned_words", "不能为空 —— 画像要明确「绝不说哪些词」，空列表等于没立规矩")
        elif not _is_str_list(bw):
            bad("voice.banned_words", f"只能是字符串且不能有空白项，现在是 {bw!r}")
        elif len(bw) > 40:
            warn("voice.banned_words", f"{len(bw)} 个词，建议 ≤ 40（太多会误伤正常文案）")

    # ---- 平台
    plats = p.get("platforms")
    if not isinstance(plats, dict):
        bad("platforms", "必填，且必须是对象 {primary, extra, aspect_pref}")
    else:
        known = list(config.PLATFORMS)
        primary = plats.get("primary")
        if not _is_str(primary):
            bad("platforms.primary", "必填，非空字符串")
        elif primary not in config.PLATFORMS:
            bad("platforms.primary", f"「{primary}」不是已知平台（可选：{' / '.join(known)}）")
        extra = plats.get("extra")
        if extra is not None:
            if not isinstance(extra, list):
                bad("platforms.extra", "必须是字符串列表（没有就写 []）")
            else:
                for i, item in enumerate(extra):
                    if not _is_str(item):
                        bad(f"platforms.extra[{i}]", f"不是非空字符串：{item!r}")
                    elif item not in config.PLATFORMS:
                        bad(f"platforms.extra[{i}]", f"「{item}」不是已知平台（可选：{' / '.join(known)}）")
                    elif item == primary:
                        warn("platforms.extra", f"「{item}」和 primary 重复了，可以删掉")
        aspect = plats.get("aspect_pref")
        if aspect is not None and aspect not in ASPECTS:
            bad("platforms.aspect_pref", f"「{aspect}」不是支持的画幅（可选：{' / '.join(ASPECTS)}）")
        elif _is_str(primary) and primary in config.PLATFORMS and aspect is not None:
            native = config.PLATFORMS[primary].aspect_hint
            if native and aspect != native:
                warn("platforms.aspect_pref",
                     f"和主平台 {primary} 的原生画幅 {native} 不一致，多平台分发时会各渲一版")

    # ---- 风格（视觉 + 节奏）
    style = p.get("style")
    if not isinstance(style, dict):
        bad("style", "必填，且必须是对象 {style_key, card_bias, bgm_mood, shot_pace}")
    else:
        sk = style.get("style_key")
        styles = list(config.STYLES)
        if not _is_str(sk):
            bad("style.style_key", "必填，非空字符串")
        elif sk not in config.STYLES:
            bad("style.style_key", f"「{sk}」不是有效风格（可选：{' / '.join(styles)}）")
        bias = style.get("card_bias")
        if bias is not None:
            if not isinstance(bias, list):
                bad("style.card_bias", "必须是字符串列表")
            else:
                names = card_templates()
                for i, item in enumerate(bias):
                    if not _is_str(item):
                        bad(f"style.card_bias[{i}]", f"不是非空字符串：{item!r}")
                    elif item not in names:
                        bad(f"style.card_bias[{i}]", f"「{item}」不是真实卡片（可选：{' / '.join(names)}）")
                if len(set(bias)) != len(bias):
                    warn("style.card_bias", "有重复项，合并后会自动去重")
        mood = style.get("bgm_mood")
        if mood is not None and mood not in BGM_MOODS:
            bad("style.bgm_mood", f"「{mood}」不是有效情绪（可选：{' / '.join(BGM_MOODS)}）")
        pace = style.get("shot_pace")
        if pace is not None:
            if isinstance(pace, bool) or not isinstance(pace, (int, float)):
                bad("style.shot_pace", f"必须是数字（1.0 = 标准，<1 更紧凑，>1 更舒展），现在是 {pace!r}")
            elif not (0.3 < float(pace) <= 3.0):
                bad("style.shot_pace", f"{pace} 超出合理范围 (0.3, 3.0]（再大就成 PPT 了）")

    # ---- 红线 / 公式 / 标签
    if not _is_str_list(p.get("guardrails")):
        bad("guardrails", "必填，非空字符串列表（例：[\"不做绝对化承诺\", \"不写价格诱导\"]）")
    tf = p.get("title_formula")
    if not _is_str_list(tf):
        bad("title_formula", "必填，非空字符串列表（例：[\"{痛点}？{结论}\"]）")
    else:
        for i, formula in enumerate(tf):
            if "{" not in formula or "}" not in formula:
                warn(f"title_formula[{i}]", f"「{formula}」没有 {{占位符}}，只能当固定文案用")
    tags = p.get("tags")
    if not _is_str_list(tags):
        bad("tags", "必填，非空字符串列表（例：[\"数码\", \"效率工具\"]）")
    else:
        if len(tags) > 12:
            warn("tags", f"{len(tags)} 个标签，建议 ≤ 12（平台最多也就 8 个）")
        for i, t in enumerate(tags):
            if len(t.strip()) > 12:
                warn(f"tags[{i}]", f"「{t}」超过 12 字，多数平台会被截断")

    # ---- 记忆
    mem = p.get("memory")
    if mem is not None:
        if not isinstance(mem, dict):
            bad("memory", "必须是对象 {worked, failed, updated_at}")
        else:
            for key in ("worked", "failed"):
                if key in mem and not _is_str_list(mem[key]):
                    bad(f"memory.{key}", "必须是字符串列表")
                elif key in mem and len(mem[key]) > MEMORY_LIMIT:
                    warn(f"memory.{key}", f"{len(mem[key])} 条，超过 {MEMORY_LIMIT} 条会被 remember 截断")
            ts = mem.get("updated_at")
            if ts is not None and not isinstance(ts, str):
                bad("memory.updated_at", "必须是 ISO 时间字符串或 null")

    # ---- extends（成环由 load 拦，这里只查类型）
    ext = p.get("extends")
    if ext is not None and not _is_str(ext):
        bad("extends", "必须是画像名字符串（例：\"科技数码\"）")

    return {"ok": not problems, "problems": problems, "warnings": warnings}


def check(name_or_path: str | Path, root: str | Path | None = None) -> dict:
    """``load`` + ``validate`` 一次做完：继承成环 / 父画像找不到也在这里变成 problems。"""
    try:
        p = load(name_or_path, root=root)
    except ProfileError as exc:
        return {"ok": False, "problems": [str(exc)], "warnings": [], "profile": None}
    res = validate(p)
    res["profile"] = p
    return res


# ---------------------------------------------------------------- 摘要（给 LLM / 给人看）

def _clip(text: Any, limit: int = SUMMARY_ITEM_MAX) -> str:
    s = str(text or "").strip().replace("\n", " ")
    return s if len(s) <= limit else s[:limit - 1] + "…"


def _cn_platforms(keys: list[str]) -> str:
    return "、".join(config.PLATFORMS[k].name for k in keys if k in config.PLATFORMS)


def summarize(profile: dict) -> str:
    """把画像压成一段人能读的中文摘要（~400-700 字），给 LLM prompt 或人工核对用。

    只写"会影响输出"的信息：定位、受众、人设语气、忌讳词、平台、视觉/节奏、红线、
    标题公式、标签、记忆要点。缺字段会跳过对应行，不会抛异常。
    """
    if not isinstance(profile, dict):
        raise ProfileError(f"summarize 需要画像 dict，读到的是 {type(profile).__name__}")
    name = str(profile.get("name") or profile.get("_dir") or "未命名账号").strip()
    lines = [f"【账号画像】{name}"]

    if _is_str(profile.get("positioning")):
        lines.append(f"定位：{_clip(profile['positioning'], 80)}")

    aud = profile.get("audience") if isinstance(profile.get("audience"), dict) else {}
    aud_bits = [f"写给 {_clip(aud['who'], 40)}" if _is_str(aud.get("who")) else "",
                f"卡点 {_clip(aud['pain'], 40)}" if _is_str(aud.get("pain")) else "",
                f"想要 {_clip(aud['want'], 40)}" if _is_str(aud.get("want")) else ""]
    aud_bits = [b for b in aud_bits if b]
    if aud_bits:
        lines.append("受众：" + "；".join(aud_bits))

    voice = profile.get("voice") if isinstance(profile.get("voice"), dict) else {}
    v_bits = [f"人设 {_clip(voice['persona'], 36)}" if _is_str(voice.get("persona")) else "",
              f"语气 {_clip(voice['tone'], 40)}" if _is_str(voice.get("tone")) else ""]
    v_bits = [b for b in v_bits if b]
    if v_bits:
        lines.append("声音：" + "；".join(v_bits))
    banned = voice.get("banned_words")
    if _is_str_list(banned):
        lines.append("忌讳词（一个都不许出现）：" + "、".join(_clip(x, 12) for x in banned))

    plats = profile.get("platforms") if isinstance(profile.get("platforms"), dict) else {}
    if plats:
        primary = plats.get("primary")
        bits = []
        if primary in config.PLATFORMS:
            bits.append(f"{config.PLATFORMS[primary].name}为主")
        extra = [k for k in (plats.get("extra") or []) if k in config.PLATFORMS and k != primary]
        if extra:
            bits.append(f"另发 {_cn_platforms(extra)}")
        if plats.get("aspect_pref"):
            bits.append(f"画幅偏好 {plats['aspect_pref']}")
        if bits:
            lines.append("平台：" + "；".join(bits))

    style = profile.get("style") if isinstance(profile.get("style"), dict) else {}
    s_bits = []
    if style.get("style_key") in config.STYLES:
        s_bits.append(f"{config.STYLES[style['style_key']].name}（{style['style_key']}）视觉")
    bias = [t for t in (style.get("card_bias") or []) if _is_str(t)]
    if bias:
        s_bits.append("偏爱卡片 " + "/".join(bias[:8]))
    if style.get("bgm_mood"):
        s_bits.append(f"BGM {style['bgm_mood']}")
    if isinstance(style.get("shot_pace"), (int, float)) and not isinstance(style.get("shot_pace"), bool):
        s_bits.append(f"镜头节奏 ×{float(style['shot_pace']):g}")
    if s_bits:
        lines.append("视觉：" + "；".join(s_bits))

    if _is_str_list(profile.get("guardrails")):
        lines.append("红线：")
        for g in profile["guardrails"][:6]:
            lines.append(f"  - {_clip(g, 60)}")

    if _is_str_list(profile.get("title_formula")):
        lines.append("标题公式：" + " ｜ ".join(_clip(x, 40) for x in profile["title_formula"][:4]))
    if _is_str_list(profile.get("tags")):
        lines.append("常用标签：" + "、".join(profile["tags"][:8]))

    mem = profile.get("memory") if isinstance(profile.get("memory"), dict) else {}
    worked = [x for x in (mem.get("worked") or []) if _is_str(x)]
    failed = [x for x in (mem.get("failed") or []) if _is_str(x)]
    if worked or failed:
        bit = []
        if worked:
            bit.append(f"有效 {len(worked)} 条：" + "；".join(_clip(x) for x in worked[-2:]))
        if failed:
            bit.append(f"翻车 {len(failed)} 条：" + "；".join(_clip(x) for x in failed[-2:]))
        if mem.get("updated_at"):
            bit.append(f"更新于 {mem['updated_at']}")
        lines.append("记忆：" + " ｜ ".join(bit))

    return "\n".join(lines)


# ---------------------------------------------------------------- 记忆回写

def remember(profile: dict, *, worked: list[str] | None = None,
             failed: list[str] | None = None) -> dict:
    """把这一轮的表现回写进 ``memory``（追加、去重、截断到最近 20 条），返回同一个 dict。

    - ``worked`` / ``failed`` 是"这次验证有效/翻车"的具体做法（写人话，别写指标名）；
    - 如果 profile 是 ``load()`` 出来的（带 ``_path``），会顺手把 memory 写回那个文件；
      写回时只替换 memory 字段，其它字段保持文件原样（不会把继承来的配置拍平）；
    - 没有 ``_path``（手工构造的 dict）只改内存，不落盘。
    """
    if not isinstance(profile, dict):
        raise ProfileError(f"remember 需要画像 dict，读到的是 {type(profile).__name__}")
    mem = profile.get("memory")
    if not isinstance(mem, dict):
        mem = {}
        profile["memory"] = mem
    for key, items in (("worked", worked), ("failed", failed)):
        if items is None:
            continue
        if isinstance(items, str) or not isinstance(items, (list, tuple)):
            raise ProfileError(f"remember 的 {key} 必须是字符串列表，读到的是 {type(items).__name__}")
        bucket = mem.get(key)
        if not isinstance(bucket, list):
            bucket = []
        for item in items:
            text = str(item).strip()
            if not text:
                continue
            if text not in bucket:
                bucket.append(text)
        mem[key] = bucket[-MEMORY_LIMIT:]
    mem["updated_at"] = _now_iso()
    if not isinstance(mem.get("worked"), list):
        mem["worked"] = []
    if not isinstance(mem.get("failed"), list):
        mem["failed"] = []

    path = profile.get("_path")
    if path and Path(path).is_file():
        raw = _read_json(Path(path))
        raw["memory"] = copy.deepcopy(mem)
        save(raw, path)
    return profile


def save(profile: dict, path: str | Path | None = None) -> str:
    """把画像写到磁盘（原子写，strip 掉 ``_`` 元数据），返回文件路径。

    - 给了 path 就写 path（目录会自动补 ``profile.json``）；
    - 没给就用 ``_path``；再没有就 ``profiles/<_dir 或 name>/profile.json``。
    """
    if not isinstance(profile, dict):
        raise ProfileError(f"save 需要画像 dict，读到的是 {type(profile).__name__}")
    target: Path | None = None
    if path is not None:
        p = Path(path).expanduser()
        target = p / PROFILE_FILE if p.is_dir() else p
    elif profile.get("_path"):
        target = Path(profile["_path"])
    elif profile.get("_dir") or profile.get("name"):
        slug = str(profile.get("_dir") or profile.get("name")).strip()
        target = Path(PROFILES_DIR) / slug / PROFILE_FILE
    if target is None:
        raise ProfileError("save 不知道写到哪：给 path，或让 profile 带 _path/_dir/name")
    target.parent.mkdir(parents=True, exist_ok=True)
    store.atomic_write_json(target, _public(profile))
    return str(target)


# ---------------------------------------------------------------- 合进项目 options

def _get_opt(opts: dict, key: str) -> Any:
    if key == "llm.templates":
        llm = opts.get("llm")
        return llm.get("templates") if isinstance(llm, dict) else None
    return opts.get(key)


def _desired(profile: dict) -> list[tuple[str, Any, str]]:
    """画像 → 要写进 options 的键（空值不写，免得把画像的空字段塞进项目）。"""
    style = profile.get("style") if isinstance(profile.get("style"), dict) else {}
    plats = profile.get("platforms") if isinstance(profile.get("platforms"), dict) else {}
    voice = profile.get("voice") if isinstance(profile.get("voice"), dict) else {}
    chain = [str(x) for x in (profile.get("_chain") or [])]
    try:
        bias = [t for t in (style.get("card_bias") or []) if t in card_templates()]
    except Exception:  # noqa: BLE001
        bias = [t for t in (style.get("card_bias") or []) if isinstance(t, str)]
    rows: list[tuple[str, Any, str]] = [
        ("profile", str(profile.get("name") or profile.get("_dir") or "").strip(), _WHY["profile"]),
        ("profile_prompt", summarize(profile), _WHY["profile_prompt"]),
        ("profile_chain", chain, _WHY["profile_chain"]),
        ("llm.templates", bias, _WHY["llm.templates"]),
        ("bgm_mood", style.get("bgm_mood"), _WHY["bgm_mood"]),
        ("shot_pace", style.get("shot_pace"), _WHY["shot_pace"]),
        ("title_formula", profile.get("title_formula") or [], _WHY["title_formula"]),
        ("tags", profile.get("tags") or [], _WHY["tags"]),
        ("banned_words", voice.get("banned_words") or [], _WHY["banned_words"]),
        ("guardrails", profile.get("guardrails") or [], _WHY["guardrails"]),
        ("profile_platforms", dict(plats), _WHY["profile_platforms"]),
    ]
    out: list[tuple[str, Any, str]] = []
    for key, value, why in rows:
        if value is None or value == "" or value == [] or value == {} or value is False:
            continue
        out.append((key, copy.deepcopy(value), why))
    return out


def apply_to_options(pid_or_meta: str | dict, profile: dict | str | None) -> dict:
    """把画像合进 ``meta["options"]``，返回"画像改了什么"的可解释 diff。

    - ``pid_or_meta``：项目 id（走 ``store.read_meta``，有改动会自动写回 project.json）
      或 meta dict（就地改 ``meta["options"]``，不落盘）。
    - ``profile``：画像 dict（``load()`` 的结果）、画像名/路径字符串，或 ``None``。
      **``None`` 时什么都不做**：不新建 options、不改键序、不写文件 —— 没选画像的项目
      输出与现在逐字节一致（自检里用 sha256 证明）。
    - 只补缺：除 ``profile / profile_prompt / profile_chain`` 三个画像自己的键，
      已有显式值的键一律保留，并在 diffs 里标 ``status="kept"``。
    - 画像结构校验不过时不应用（``ok=False``），meta 保持不变。

    返回::

        {"ok": True, "applied": True,            # applied = 真的有键被写入/更新
         "profile": "科技数码", "chain": ["_template", "科技数码"],
         "path": ".../profiles/科技数码/profile.json",
         "options": {...}, "meta": {...},        # 合并后的（与 meta.options 同一个对象）
         "diffs": [{"key": "options.title_formula", "status": "applied",
                    "before": None, "after": [...], "why": "title_formula → 影响标题生成…"}],
         "problems": []}
    """
    meta, pid = _coerce_meta(pid_or_meta)
    result: dict[str, Any] = {
        "ok": True, "applied": False, "profile": None, "chain": [], "path": None,
        "options": meta.get("options") if isinstance(meta.get("options"), dict) else {},
        "meta": meta, "diffs": [], "problems": [], "wrote": False,
    }

    # ---- 没选画像：一个字节都不动（这是"不破坏现状"的硬约束）
    if profile is None:
        return result

    if isinstance(profile, (str, Path)):
        try:
            profile = load(profile)
        except ProfileError as exc:
            result.update({"ok": False, "problems": [str(exc)]})
            return result
    if not isinstance(profile, dict):
        result.update({"ok": False, "problems": [f"profile 必须是 dict 或画像名字符串，读到 {type(profile).__name__}"]})
        return result

    v = validate(profile)
    if not v["ok"]:
        result.update({"ok": False, "problems": v["problems"]})
        return result

    name = str(profile.get("name") or "").strip()
    result.update({"profile": name, "chain": list(profile.get("_chain") or []),
                   "path": profile.get("_path")})

    opts = meta.get("options")
    if opts is None:
        opts = {}
        meta["options"] = opts
    elif not isinstance(opts, dict):
        # options 是脏数据（list/str）：别默默覆盖，报出来让人修
        result.update({"ok": False, "problems": [
            f"meta.options 不是对象（读到 {type(opts).__name__}），画像不敢改它；"
            f"先修好 project.json 的 options 再 apply"]})
        return result
    result["options"] = opts

    changed = 0
    for key, value, why in _desired(profile):
        before = _get_opt(opts, key)
        if key == "llm.templates":
            llm = opts.get("llm")
            if llm is None:
                opts["llm"] = {"templates": list(value)}
                result["diffs"].append({"key": "options.llm.templates", "status": "applied",
                                        "before": None, "after": list(value), "why": why})
                changed += 1
            elif isinstance(llm, dict):
                if "templates" not in llm:
                    llm["templates"] = list(value)
                    result["diffs"].append({"key": "options.llm.templates", "status": "applied",
                                            "before": None, "after": list(value), "why": why})
                    changed += 1
                elif not _same(llm["templates"], value):
                    result["diffs"].append({"key": "options.llm.templates", "status": "kept",
                                            "before": llm["templates"], "after": list(value),
                                            "why": "项目里已有 llm.templates（用户显式设置），画像不覆盖"})
            else:
                result["diffs"].append({"key": "options.llm.templates", "status": "kept",
                                        "before": llm, "after": list(value),
                                        "why": "options.llm 不是对象，画像不敢动它（会破坏别的 LLM 设置）"})
            continue

        if key in MANAGED_KEYS:
            # 画像自己的键：以当前画像为准（重跑时画像改了就跟着变）
            if before == value or _same(before, value):
                continue
            opts[key] = value
            result["diffs"].append({"key": f"options.{key}", "status": "applied",
                                    "before": before, "after": value, "why": why})
            changed += 1
            continue

        if key in opts:
            if not _same(before, value):
                result["diffs"].append({"key": f"options.{key}", "status": "kept",
                                        "before": before, "after": value,
                                        "why": "项目里已有显式值，画像不覆盖（想用画像就删掉这个键）"})
            continue
        opts[key] = value
        result["diffs"].append({"key": f"options.{key}", "status": "applied",
                                "before": None, "after": value, "why": why})
        changed += 1

    result["applied"] = changed > 0
    if pid and changed:
        try:
            store.write_meta(pid, options=opts)
            result["wrote"] = True
        except Exception as exc:  # noqa: BLE001 —— 接线处不能因为写 meta 失败而中断渲染
            result["write_error"] = f"{type(exc).__name__}: {exc}"
    return result


def _coerce_meta(pid_or_meta: str | dict) -> tuple[dict, str | None]:
    if isinstance(pid_or_meta, dict):
        return pid_or_meta, None
    if isinstance(pid_or_meta, (str, Path)):
        pid = str(pid_or_meta)
        return store.read_meta(pid), pid
    raise ProfileError(f"第一个参数必须是项目 id 或 meta dict，读到 {type(pid_or_meta).__name__}")


# ---------------------------------------------------------------- 列目录

def list_profiles(root: str | Path | None = None) -> list[dict]:
    """列出一个目录里的画像（默认仓库 ``profiles/``），按目录名排序。

    每项 = 合并后的完整画像 + ``_dir`` / ``_path`` / ``_chain`` / ``_ok`` / ``_problems``。
    坏画像不会让列表挂掉，``_ok=False`` 并在 ``_problems`` 里说原因。
    """
    bases = [Path(root).expanduser().resolve()] if root else [Path(PROFILES_DIR).resolve()]
    out: list[dict] = []
    seen: set[Path] = set()
    for base in bases:
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            f = d / PROFILE_FILE
            if not f.is_file():
                continue
            path = f.resolve()
            if path in seen:
                continue
            seen.add(path)
            try:
                p = load(str(path))
            except ProfileError as exc:
                p = {**_read_json_lenient(path), "_path": str(path), "_dir": d.name}
                out.append({**p, "_ok": False, "_problems": [str(exc)], "_warnings": []})
                continue
            res = validate(p)
            out.append({**p, "_ok": res["ok"], "_problems": res["problems"],
                        "_warnings": res["warnings"]})
    return out


# ---------------------------------------------------------------- 自检

def _selftest(out_dir: str | Path | None = None) -> int:
    """端到端自检：3 好 5 坏 / 3 层继承 / apply diff / 逐字节一致 / 1000 次性能。"""
    work = Path(out_dir) if out_dir else config.WORKSPACE / "_selftest" / "profile"
    work.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    checks: list[dict] = []

    def say(msg: str = "") -> None:
        print(msg)
        lines.append(msg)

    def check_row(name: str, ok: bool, detail: str = "") -> bool:
        checks.append({"name": name, "ok": ok, "detail": detail})
        say(f"  {'✓' if ok else '✗'} {name:<28} {detail}")
        return ok

    say("口播工坊 · 画像自检  python -m koubo.profile --selftest")
    say(f"仓库 {config.ROOT}")
    say(f"产物 {work}")
    say()

    # ---------------- 1) 列目录
    say("=== 1) 画像目录（profiles/）===")
    rows = list_profiles()
    say(f"  {'目录':<12} {'名字':<10} {'继承':<22} {'OK':<4} 平台")
    for r in rows:
        chain = " → ".join(r.get("_chain") or []) or "-"
        plats = (r.get("platforms") or {}).get("primary", "")
        say(f"  {r.get('_dir', ''):<12} {str(r.get('name', '')):<10} {chain:<22} "
            f"{'✓' if r['_ok'] else '✗':<4} {plats}")
    expect_dirs = {"_template", "科技数码", "家居好物", "知识付费"}
    got_dirs = {r.get("_dir") for r in rows}
    check_row("profiles 目录齐全", expect_dirs <= got_dirs,
              f"{len(got_dirs)} 个：{'、'.join(sorted(got_dirs))}")
    check_row("全部画像可加载且校验通过", all(r["_ok"] for r in rows),
              "坏画像 0 个" if all(r["_ok"] for r in rows)
              else "；".join(f"{r['_dir']}: {r['_problems'][0]}" for r in rows if not r["_ok"]))
    (work / "profiles.json").write_text(
        json.dumps([{k: v for k, v in r.items() if k != "profile_prompt"} for r in rows],
                   ensure_ascii=False, indent=2), encoding="utf-8")
    say()

    # ---------------- 2) 3 个示例画像
    say("=== 2) 示例画像校验（validate）===")
    examples = ("科技数码", "家居好物", "知识付费")
    ok_examples = True
    for nm in examples:
        res = check(nm)
        p = res.get("profile") or {}
        ok_examples &= res["ok"]
        check_row(f"示例「{nm}」", res["ok"],
                  f"平台 {p.get('platforms', {}).get('primary', '')} / 风格 "
                  f"{p.get('style', {}).get('style_key', '')} / 红线 {len(p.get('guardrails') or [])} 条"
                  + (f"；{'；'.join(res['problems'])}" if res["problems"] else ""))
    say()

    # ---------------- 3) 5 个坏画像
    say("=== 3) 坏画像必须被拦（5 种）===")
    bad_dir = work / "bad"
    bad_dir.mkdir(parents=True, exist_ok=True)
    tpl = json.loads((Path(PROFILES_DIR) / "_template" / PROFILE_FILE).read_text(encoding="utf-8"))

    def dump(sub: str, data: dict) -> Path:
        d = bad_dir / sub
        d.mkdir(parents=True, exist_ok=True)
        f = d / PROFILE_FILE
        f.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return f

    miss = copy.deepcopy(tpl)
    miss.pop("positioning", None)
    miss["name"] = "坏画像-缺字段"
    miss_f = dump("01-missing-field", miss)

    enum = copy.deepcopy(tpl)
    enum["name"] = "坏画像-枚举错"
    enum["platforms"]["primary"] = "weibo"
    enum["style"]["style_key"] = "cinematic"
    enum["style"]["bgm_mood"] = "jazz"
    enum["style"]["card_bias"] = ["no-such-card"]
    enum_f = dump("02-bad-enum", enum)

    a = copy.deepcopy(tpl)
    a["name"] = "坏画像-环A"
    a["extends"] = "../b"
    b = copy.deepcopy(tpl)
    b["name"] = "坏画像-环B"
    b["extends"] = "../a"
    dump("03-cycle/a", a)
    dump("03-cycle/b", b)
    cycle_f = bad_dir / "03-cycle" / "a" / PROFILE_FILE

    empty = copy.deepcopy(tpl)
    empty["name"] = "坏画像-空忌讳词"
    empty["voice"]["banned_words"] = []
    empty_f = dump("04-empty-banned", empty)

    noplat = copy.deepcopy(tpl)
    noplat.pop("platforms", None)
    noplat["name"] = "坏画像-无平台"
    noplat_f = dump("05-no-platforms", noplat)

    cases = [
        ("缺必填字段 positioning", miss_f, "positioning"),
        ("枚举值错（平台/风格/情绪/卡片）", enum_f, "不是已知平台"),
        ("extends 成环", cycle_f, "成环"),
        ("banned_words 为空", empty_f, "banned_words"),
        ("platforms 缺失", noplat_f, "platforms"),
    ]
    bad_report: list[dict] = []
    ok_bad = True
    for title, f, needle in cases:
        res = check(str(f), root=bad_dir)
        hit = needle in "；".join(res["problems"])
        ok_bad &= res["ok"] is False and hit
        first = res["problems"][0] if res["problems"] else "（没报问题！）"
        check_row(f"拦下：{title}", (not res["ok"]) and hit, first[:90])
        bad_report.append({"case": title, "file": str(f.relative_to(work)),
                           "rejected": not res["ok"], "expected_keyword": needle,
                           "keyword_hit": hit, "problems": res["problems"]})
    (bad_dir / "report.json").write_text(json.dumps(bad_report, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
    say()

    # ---------------- 4) 3 层继承
    say("=== 4) 3 层继承：_template（base）→ 科技数码 → 我的账号 ===")
    tmp_root = work / "tmp" / "profiles"
    mine_dir = tmp_root / "我的账号"
    mine_dir.mkdir(parents=True, exist_ok=True)
    mine = {
        "extends": "科技数码",
        "name": "我的账号",
        "positioning": "我自己的数码号：只评测我自己买过的设备，先讲缺点",
        "audience": {"who": "预算 3000-6000、想换手机但怕买错的上班族"},
        "voice": {"persona": "自己掏钱买、说缺点的那种人",
                  "banned_words": ["-闭环", "充值", "首发必买"]},
        "platforms": {"extra": ["-douyin", "kuaishou"]},
        "style": {"card_bias": ["-terminal", "proscons"], "shot_pace": 0.95},
        "guardrails": ["只评测自己买过的设备"],
        "title_formula": ["{预算}块换{品类}，我为什么不推荐{对象}"],
        "tags": ["数码", "换机"],
        "memory": {"worked": ["先讲缺点再讲优点，评论里骂声少"], "failed": []},
    }
    (mine_dir / PROFILE_FILE).write_text(json.dumps(mine, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
    child = load(str(mine_dir), root=tmp_root)
    res_child = validate(child)
    chain = child.get("_chain") or []
    ok_chain = check_row("继承链 3 层", chain == ["_template", "科技数码", "我的账号"], " → ".join(chain))
    ok_child = check_row("合并结果校验通过", res_child["ok"],
                         "；".join(res_child["problems"]) or "无问题")
    ok_rm = check_row("「-项」删除生效",
                      "shipinhao" not in (child["platforms"].get("extra") or [])
                      and "kuaishou" in (child["platforms"].get("extra") or []),
                      f"extra={child['platforms'].get('extra')}")
    ok_ban = check_row("banned_words 子覆盖+去重",
                       "闭环" not in child["voice"]["banned_words"]
                       and "充值" in child["voice"]["banned_words"]
                       and "赋能" in child["voice"]["banned_words"],
                       f"{len(child['voice']['banned_words'])} 个："
                       + "、".join(child["voice"]["banned_words"]))
    say(f"  合并后 card_bias = {child['style']['card_bias']}")
    say(f"  合并后 guardrails = {child['guardrails']}")
    say(f"  合并后 tags      = {child['tags']}")
    say(f"  合并后 memory    = worked {len(child['memory']['worked'])} 条 / failed {len(child['memory']['failed'])} 条")
    merge_dump = {
        "chain": chain,
        "layers": {
            # 每一层贴的是**磁盘上的原始文件**（不是合并结果），合并后的样子在 merged 里
            "_template": json.loads((Path(PROFILES_DIR) / "_template" / PROFILE_FILE)
                                    .read_text(encoding="utf-8")),
            "科技数码": json.loads((Path(PROFILES_DIR) / "科技数码" / PROFILE_FILE)
                                   .read_text(encoding="utf-8")),
            "我的账号": mine,
        },
        "layer_sources": {"_template": str(Path(PROFILES_DIR) / "_template" / PROFILE_FILE),
                          "科技数码": str(Path(PROFILES_DIR) / "科技数码" / PROFILE_FILE),
                          "我的账号": str(mine_dir / PROFILE_FILE)},
        "merged": {k: v for k, v in child.items() if not k.startswith("_")},
        "merged_meta": {"_path": child["_path"], "_chain": chain},
        "validate": res_child,
    }
    (work / "merge_chain.json").write_text(json.dumps(merge_dump, ensure_ascii=False, indent=2),
                                           encoding="utf-8")
    say(f"  合并明细：{work / 'merge_chain.json'}")
    say()

    # ---------------- 5) apply_to_options：无画像 vs 有画像
    say("=== 5) apply_to_options：无画像 vs 有画像 ===")
    meta_src = {
        "id": "selftest-profile", "title": "这条枕头我劝你先别买", "style": "knowledge",
        "platform": "douyin",
        "options": {
            "brand": "口播工坊", "watermark": "", "seed": 7, "talking_video": None,
            "llm": {"provider": "openai", "model": "gpt-4o-mini", "verbose": False},
        },
    }
    meta_ref = copy.deepcopy(meta_src)
    before_bytes = json.dumps(meta_ref, ensure_ascii=False, sort_keys=True).encode("utf-8")
    res_none = apply_to_options(meta_ref, None)
    after_bytes = json.dumps(meta_ref, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ok_none = check_row("无画像：meta 逐字节相同", before_bytes == after_bytes,
                        f"sha256 {hashlib.sha256(before_bytes).hexdigest()[:16]}… "
                        f"({len(before_bytes)} bytes)")
    meta_no_opts = {"id": "x", "title": "t", "style": "knowledge", "platform": "douyin"}
    res_no_opts = apply_to_options(meta_no_opts, None)
    ok_no_opts = check_row("无画像：meta 没有 options 时不新建键", "options" not in meta_no_opts,
                           f"options={'缺失' if 'options' not in meta_no_opts else meta_no_opts['options']}"
                           f"，返回的 options={res_no_opts['options']}")

    # 真项目文件级证明：把 workspace 临时指到自检目录，走 store 写一份 project.json
    ws = work / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    old_ws = config.WORKSPACE
    config.WORKSPACE = ws
    file_proof: dict[str, Any] = {}
    try:
        pid = "selftest-profile"
        d = config.project_dir(pid)
        (d / "script.txt").write_text("这条枕头我劝你先别买。\n", encoding="utf-8")
        store.atomic_write_json(d / "project.json", copy.deepcopy(meta_src))
        f = d / "project.json"
        raw_before = f.read_bytes()
        opts_before = json.dumps(meta_src["options"], ensure_ascii=False, sort_keys=True)
        apply_to_options(pid, None)
        raw_after = f.read_bytes()
        opts_after = json.dumps(json.loads(raw_after)["options"], ensure_ascii=False, sort_keys=True)
        file_proof = {
            "project_json_sha256_before": hashlib.sha256(raw_before).hexdigest(),
            "project_json_sha256_after": hashlib.sha256(raw_after).hexdigest(),
            "file_bytes_identical": raw_before == raw_after,
            "options_identical": opts_before == opts_after,
            "file": str(f.relative_to(work)),
        }
        ok_file = check_row("无画像：project.json 逐字节相同", raw_before == raw_after,
                            f"{len(raw_before)} bytes，sha256 "
                            f"{file_proof['project_json_sha256_before'][:16]}…")
    finally:
        config.WORKSPACE = old_ws

    meta_prof = copy.deepcopy(meta_src)
    prof = load("科技数码")
    res_prof = apply_to_options(meta_prof, prof)
    opts_after_prof = meta_prof["options"]
    guarded = [k for k in ("brand", "watermark", "seed", "talking_video")
               if opts_after_prof.get(k) == meta_src["options"].get(k)]
    ok_keep = check_row("有画像：已有键全部保留", len(guarded) == 4, f"{guarded}")
    ok_llm = check_row("有画像：llm 其它键保留 + templates 写入",
                       opts_after_prof["llm"].get("provider") == "openai"
                       and opts_after_prof["llm"].get("model") == "gpt-4o-mini"
                       and opts_after_prof["llm"].get("templates") == prof["style"]["card_bias"],
                       f"templates={opts_after_prof['llm'].get('templates')}")
    ok_managed = check_row("有画像：profile/profile_prompt 写入",
                           opts_after_prof.get("profile") == "科技数码"
                           and "【账号画像】科技数码" in (opts_after_prof.get("profile_prompt") or ""),
                           f"prompt {len(opts_after_prof.get('profile_prompt') or '')} 字")
    ok_diff = check_row("diff 可解释（每条带 why）",
                        bool(res_prof["diffs"]) and all(d.get("why") for d in res_prof["diffs"]),
                        f"{len(res_prof['diffs'])} 条改动")
    second = apply_to_options(meta_prof, prof)
    ok_idem = check_row("重复 apply 幂等（无更多改动）", second["applied"] is False,
                        f"第二次 diff {len(second['diffs'])} 条")

    say("  —— 画像带来的 options 变化 ——")
    for it in res_prof["diffs"]:
        if it["status"] != "applied":
            continue
        after = it["after"]
        if isinstance(after, str) and len(after) > 60:
            after = after.replace("\n", " / ")[:60] + "…"
        say(f"    {it['key']:<28} {after!r:<52} ← {it['why']}")
    diff_dump = {
        "profile": res_prof["profile"], "chain": res_prof["chain"],
        "options_before": meta_src["options"], "options_after": opts_after_prof,
        "diffs": res_prof["diffs"],
        "checks": {"existing_keys_kept": ok_keep, "llm_keys_kept": ok_llm,
                   "managed_written": ok_managed, "idempotent": ok_idem},
        "no_profile": {"in_memory_identical": ok_none, **file_proof},
    }
    (work / "apply_diff.json").write_text(json.dumps(diff_dump, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    (work / "no_profile_identical.txt").write_text(
        "无画像时 apply_to_options 不做任何修改（逐字节一致）\n\n"
        f"内存 meta（sort_keys 后）\n  before sha256: {hashlib.sha256(before_bytes).hexdigest()}\n"
        f"  after  sha256: {hashlib.sha256(after_bytes).hexdigest()}\n"
        f"  identical: {before_bytes == after_bytes}\n\n"
        f"真实 project.json 文件（projects/_selftest/profile/workspace/selftest-profile/project.json）\n"
        f"  before sha256: {file_proof.get('project_json_sha256_before')}\n"
        f"  after  sha256: {file_proof.get('project_json_sha256_after')}\n"
        f"  identical: {file_proof.get('file_bytes_identical')}\n"
        f"  options identical: {file_proof.get('options_identical')}\n",
        encoding="utf-8")
    say(f"  diff 明细：{work / 'apply_diff.json'}")
    say(f"  逐字节证明：{work / 'no_profile_identical.txt'}")
    say()

    # ---------------- 6) 记忆回写
    say("=== 6) remember：表现回写 memory + 落盘 ===")
    mem_dir = work / "tmp" / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    mem_file = mem_dir / PROFILE_FILE
    mem_split = copy.deepcopy(tpl)
    mem_split["name"] = "记忆测试"
    mem_split["memory"] = {"worked": ["开场先给结论"], "failed": [], "updated_at": None}
    mem_file.write_text(json.dumps(mem_split, ensure_ascii=False, indent=2), encoding="utf-8")
    mp = load(str(mem_dir))
    remember(mp, worked=["结尾加一句「下期讲什么」", "开场先给结论"],
             failed=["一上来念参数", "一上来念参数"])
    raw_after = json.loads(mem_file.read_text(encoding="utf-8"))
    ok_rem = check_row("追加 + 去重", mp["memory"]["worked"] == ["开场先给结论", "结尾加一句「下期讲什么」"]
                       and mp["memory"]["failed"] == ["一上来念参数"],
                       f"worked={mp['memory']['worked']}，failed={mp['memory']['failed']}")
    ok_rem_file = check_row("写回文件（其它字段原样）",
                            raw_after["memory"] == mp["memory"]
                            and raw_after["positioning"] == mem_split["positioning"],
                            f"{mem_file.relative_to(work)}，updated_at={mp['memory']['updated_at']}")
    re = load(str(mem_dir))
    ok_rem_reload = check_row("重新加载后记忆还在", re["memory"]["worked"] == mp["memory"]["worked"]
                              and validate(re)["ok"], f"{len(re['memory']['worked'])} 条有效 / "
                                                       f"{len(re['memory']['failed'])} 条翻车")
    many = load(str(mem_dir))
    remember(many, worked=[f"第{i}条经验" for i in range(30)])
    ok_rem_cap = check_row(f"记忆截断到 {MEMORY_LIMIT} 条",
                           len(many["memory"]["worked"]) == MEMORY_LIMIT,
                           f"塞 31 条后剩 {len(many['memory']['worked'])} 条")
    say()

    # ---------------- 7) 摘要
    say("=== 7) summarize（给 LLM prompt 用）===")
    summary_text = summarize(prof)
    (work / "summarize.txt").write_text(f"# 科技数码\n{summary_text}\n\n# 我的账号（3 层合并后）\n"
                                        f"{summarize(child)}\n", encoding="utf-8")
    say(summary_text)
    say()
    ok_sum = check_row("摘要长度合理（<1200 字）", len(summary_text) < 1200,
                       f"{len(summary_text)} 字（含换行）")

    # ---------------- 8) 性能
    say("=== 8) 性能：load + validate × 1000 ===")
    for _ in range(3):          # 预热：卡片名清单是惰性 import 的，别把 61ms 算进去
        validate(load("科技数码"))
    t0 = time.perf_counter()
    for _ in range(1000):
        validate(load("科技数码"))
    elapsed = time.perf_counter() - t0
    ok_perf = check_row("1000 次 < 1s", elapsed < 1.0, f"{elapsed * 1000:.0f} ms（{elapsed:.3f}s）")
    n_ok = sum(1 for c in checks if c["ok"])
    say()
    say("=== 结论 ===")
    say(f"  {n_ok}/{len(checks)} 项通过" + ("" if n_ok == len(checks)
                                          else "：" + "；".join(c["name"] for c in checks if not c["ok"])))
    all_ok = all(c["ok"] for c in checks)
    summary = {
        "ok": all_ok, "checks": checks, "passed": n_ok, "total": len(checks),
        "profiles": [{k: v for k, v in r.items() if k != "profile_prompt"} for r in rows],
        "bad_profiles": bad_report,
        "merge": {"chain": chain, "card_bias": child["style"]["card_bias"],
                  "guardrails": child["guardrails"], "tags": child["tags"]},
        "apply": {"diffs": len(res_prof["diffs"]), "applied": res_prof["applied"],
                  "no_profile_identical": ok_none, "no_options_key_added": ok_no_opts,
                  "existing_keys_kept": ok_keep, "llm_keys_kept": ok_llm,
                  "idempotent": ok_idem},
        "remember": {"append_dedupe": ok_rem, "persisted": ok_rem_file,
                     "reload_ok": ok_rem_reload, "capped": ok_rem_cap},
        "summarize_chars": len(summary_text),
        "perf": {"load_validate_1000_ms": round(elapsed * 1000, 1)},
        "artifacts": sorted(str(p.relative_to(work)) for p in work.rglob("*") if p.is_file()),
    }
    (work / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    (work / "selftest.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    say(f"  产物目录：{work}")
    return 0 if all_ok else 1


# ---------------------------------------------------------------- CLI

def _cmd_list() -> int:
    rows = list_profiles()
    if not rows:
        print(f"还没有画像：在 {PROFILES_DIR}/<名字>/{PROFILE_FILE} 建一份（可复制 _template）")
        return 0
    print(f"{'目录':<12} {'名字':<10} {'继承':<26} {'平台':<12} {'风格':<10} OK")
    for r in rows:
        p = r.get("platforms") or {}
        s = r.get("style") or {}
        print(f"{str(r.get('_dir', '')):<12} {str(r.get('name', '')):<10} "
              f"{' → '.join(r.get('_chain') or []) or '-':<26} "
              f"{p.get('primary', ''):<12} {s.get('style_key', ''):<10} {'✓' if r['_ok'] else '✗'}")
        for prob in r.get("_problems") or []:
            print(f"     ! {prob}")
    return 0


def _cmd_show(name: str) -> int:
    res = check(name)
    if res.get("profile") is None:
        print(f"读不了画像「{name}」：{res['problems'][0] if res['problems'] else '未知原因'}")
        return 1
    p = res["profile"]
    print(f"文件：{p['_path']}")
    print(f"继承链：{' → '.join(p['_chain'])}")
    print()
    print(summarize(p))
    print()
    print(f"校验：{'✓ 通过' if res['ok'] else '✗ 不通过'}")
    for prob in res["problems"]:
        print(f"  ✗ {prob}")
    for w in res["warnings"]:
        print(f"  ! {w}")
    return 0 if res["ok"] else 1


def _cmd_validate(name: str) -> int:
    res = check(name)
    print(f"画像「{name}」：{'✓ 通过' if res['ok'] else '✗ 不通过'}"
          f"（problems {len(res['problems'])} / warnings {len(res['warnings'])}）")
    for prob in res["problems"]:
        print(f"  ✗ {prob}")
    for w in res["warnings"]:
        print(f"  ! {w}")
    return 0 if res["ok"] else 1


def _cmd_apply(pid: str, name: str) -> int:
    try:
        res = apply_to_options(pid, name)
    except Exception as exc:  # noqa: BLE001
        print(f"应用失败：{type(exc).__name__}: {exc}")
        return 1
    if not res["ok"]:
        print("画像校验不通过，已拒绝应用（项目没被改动）：")
        for prob in res["problems"]:
            print(f"  ✗ {prob}")
        return 1
    print(f"已应用画像「{res['profile']}」（继承链 {' → '.join(res['chain'])}）"
          + ("，已写回 project.json" if res["wrote"] else "，无改动"))
    for it in res["diffs"]:
        mark = "改" if it["status"] == "applied" else "留"
        after = it["after"]
        if isinstance(after, str) and len(after) > 48:
            after = after.replace("\n", " / ")[:48] + "…"
        print(f"  [{mark}] {it['key']:<28} {after!r}  ← {it['why']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser("koubo.profile", description="口播工坊 · 账号画像")
    ap.add_argument("--selftest", action="store_true", help="端到端自检（产物落 projects/_selftest/profile/）")
    ap.add_argument("--list", action="store_true", help="列出 profiles/ 里的画像")
    ap.add_argument("--show", metavar="NAME", help="打印画像摘要 + 校验结果")
    ap.add_argument("--validate", metavar="NAME", help="只做校验")
    ap.add_argument("--apply", metavar="PID", help="把画像合进某个项目的 project.json")
    ap.add_argument("--profile", metavar="NAME", help="配合 --apply 指定画像名")
    ap.add_argument("--out", metavar="DIR", help="自检产物目录（默认 projects/_selftest/profile）")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest(args.out)
    if args.list:
        return _cmd_list()
    if args.show:
        return _cmd_show(args.show)
    if args.validate:
        return _cmd_validate(args.validate)
    if args.apply:
        if not args.profile:
            print("--apply 需要同时给 --profile 画像名", file=sys.stderr)
            return 2
        return _cmd_apply(args.apply, args.profile)
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
