"""发布前校验（照着麦田发布助手的做法）。

麦田的思路：**在填表之前就把不合格的拦下来**，而不是填到平台页面上才发现标题超字数、
标签没带、正文里有链接和微信号被限流。我们照这个做一层本地校验，产出人可读的清单。

用法：
    ./.venv/bin/python -m koubo.prepublish <项目id>          # 打印校验结果
    ./.venv/bin/python -m koubo.prepublish <项目id> --json
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import config, store

# 各平台的硬限制（超出会被截断或直接拒绝）
LIMITS: dict[str, dict] = {
    "douyin": {"title": 30, "desc": 1000, "tags": 3, "aspect": "9:16", "no_link": True},
    "shipinhao": {"title": 22, "desc": 1000, "tags": 3, "aspect": "9:16", "no_link": True},
    "kuaishou": {"title": 30, "desc": 1000, "tags": 3, "aspect": "9:16", "no_link": True},
    "xiaohongshu": {"title": 20, "desc": 1000, "tags": 4, "aspect": "3:4", "no_link": True},
    "bilibili": {"title": 80, "desc": 2000, "tags": 3, "aspect": "16:9", "no_link": False},
    "youtube": {"title": 100, "desc": 5000, "tags": 3, "aspect": "16:9", "no_link": False},
}

# 国内平台正文里出现这些会被限流/判引流
_LINK_RE = re.compile(r"(https?://|www\.|\.com|\.cn\b|\.top\b|加我|看我主页|公众号|威信|vx|wx[:：]|二维码)", re.I)

BANNED_GENERIC = ["百分之百", "最有效", "第一品牌", "国家级", "根治", "永久有效", "稳赚"]


def _ratio(platform_key: str) -> tuple[float, float] | None:
    p = config.PLATFORMS.get(platform_key)
    return (p.width, p.height) if p else None


def check(pack: dict, *, project_dir: str | Path | None = None,
          banned_words: list[str] | None = None,
          project_master: str | None = None) -> dict:
    """对一个 publish.json 做逐平台校验。返回 {ok, problems, per_platform}。"""
    problems: list[dict] = []
    per: dict[str, dict] = {}
    banned = list(BANNED_GENERIC) + list(banned_words or [])

    for key, item in (pack.get("platforms") or {}).items():
        lim = LIMITS.get(key)
        if not lim:
            continue
        local: list[dict] = []

        def add(level: str, code: str, msg: str) -> None:
            local.append({"level": level, "code": code, "msg": msg})

        title = (item.get("title") or "").strip()
        desc = item.get("desc") or ""
        tags = item.get("tags") or []

        if not title:
            add("error", "title_empty", "标题是空的")
        elif len(title) > lim["title"]:
            add("error", "title_long",
                f"标题 {len(title)} 字，{config.PLATFORMS[key].name} 上限 {lim['title']} 字")
        if len(desc) > lim["desc"]:
            add("error", "desc_long", f"正文 {len(desc)} 字，上限 {lim['desc']}")
        if len(tags) < lim["tags"]:
            add("warn", "tags_few", f"只有 {len(tags)} 个标签，建议 ≥{lim['tags']}")
        if lim["no_link"]:
            hit = _LINK_RE.search(desc) or _LINK_RE.search(title)
            if hit:
                add("error", "link_or_qr",
                    f"正文/标题里有「{hit.group(0)}」——{config.PLATFORMS[key].name} 会判引流")
        for w in banned:
            if w and (w in title or w in desc):
                add("warn", "banned_word", f"出现风险词「{w}」（绝对化/承诺类用语）")

        # 封面画幅要和平台一致（拿 3:4 去发 B站 是最常见的错）
        cover = item.get("cover") or ""
        aspect = lim["aspect"]
        if cover and project_dir:
            want = {"9:16": "_9x16", "3:4": "_3x4", "16:9": "_16x9"}[aspect]
            if want not in Path(cover).stem:
                add("warn", "cover_aspect", f"封面是 {Path(cover).name}，{config.PLATFORMS[key].name} 更适配 {aspect}")

        # 视频文件与画幅
        video = item.get("video") or ""
        if video and project_dir:
            vp = Path(project_dir) / video
            if not vp.exists():
                add("error", "video_missing", f"成片不存在：{video}")
            else:
                size_mb = vp.stat().st_size / 1e6
                if size_mb > 4096:
                    add("warn", "video_huge", f"成片 {size_mb:.0f}MB，部分平台有体积上限")
        if video and f"_{key}" not in video:
            master = config.PLATFORMS.get(project_master or "", None)
            if master and abs(master.width / master.height - config.PLATFORMS[key].width / config.PLATFORMS[key].height) > 0.04:
                add("warn", "video_aspect",
                    f"用的是主画幅 {master.width}x{master.height}，{config.PLATFORMS[key].name} 是 "
                    f"{config.PLATFORMS[key].width}x{config.PLATFORMS[key].height}；建议先出该画幅"
                    f"（run --from render --extra-platform {key}）")

        per[key] = {"name": config.PLATFORMS[key].name, "problems": local,
                    "ok": not any(p["level"] == "error" for p in local)}
        for p in local:
            problems.append({"platform": key, **p})

    errors = [p for p in problems if p["level"] == "error"]
    return {"ok": not errors, "errors": len(errors),
            "warns": len([p for p in problems if p["level"] == "warn"]),
            "problems": problems, "per_platform": per}


def check_project(pid: str, *, profile: dict | None = None) -> dict:
    d = config.project_dir(pid)
    path = d / "publish" / "publish.json"
    if not path.exists():
        return {"ok": False, "reason": "还没有发布包，先跑一遍 publish 阶段",
                "errors": 1, "warns": 0, "problems": [], "per_platform": {}}
    pack = json.loads(path.read_text(encoding="utf-8"))
    banned = list((profile or {}).get("voice", {}).get("banned_words") or [])
    meta = store.read_meta(pid)
    return check(pack, project_dir=d, banned_words=banned,
                 project_master=meta.get("platform"))


def report_md(res: dict) -> str:
    lines = ["# 发布前校验", ""]
    lines.append(f"- 结论：{'✅ 可以发' if res.get('ok') else '❌ 有必须修的问题'}")
    lines.append(f"- 错误 {res.get('errors', 0)} 条 / 提醒 {res.get('warns', 0)} 条")
    lines.append("")
    for key, item in (res.get("per_platform") or {}).items():
        lines.append(f"## {item['name']} ({key}) — {'✅' if item['ok'] else '❌'}")
        if not item["problems"]:
            lines.append("- 无问题")
        for p in item["problems"]:
            mark = "⛔" if p["level"] == "error" else "⚠️"
            lines.append(f"- {mark} {p['msg']}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="koubo.prepublish", description="发布前校验")
    ap.add_argument("pid")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--write", action="store_true", help="把清单写进 publish/发布前校验.md")
    args = ap.parse_args(argv)

    res = check_project(args.pid)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        md = report_md(res)
        print(md)
        if args.write:
            out = config.project_dir(args.pid) / "publish" / "发布前校验.md"
            out.write_text(md, encoding="utf-8")
            print(f"\n已写入：{out}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":  # pragma: no cover
    import sys
    sys.exit(main())
