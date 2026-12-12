"""口播工坊命令行。

  koubo make script.txt --title "标题" --platform douyin --style knowledge
  koubo run 251126-xxx --from render
  koubo serve --port 7788
  koubo list
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from . import config, store


def _app():
    from . import pipeline
    return pipeline


def cmd_make(args: argparse.Namespace) -> int:
    script = Path(args.script).read_text(encoding="utf-8") if args.script else (
        sys.stdin.read() if not sys.stdin.isatty() else "")
    if not script.strip():
        print("没有文案：用 --script 文件路径或管道输入", file=sys.stderr)
        return 2
    plats = [k.strip() for k in (args.platforms or "").split(",") if k.strip()]
    master = plats[0] if plats else args.platform
    meta = store.create(
        args.title or script.strip().splitlines()[0][:24],
        script,
        voice=args.voice, style=args.style, platform=master, rate=args.rate,
        options={
            "recorded_audio": args.recorded_audio,
            "asr_model": args.asr_model,
            "cut_pauses": not args.no_cut,
            "cut_fillers": not args.no_cut,
            "talking_video": args.talking_video,
            "material_dirs": args.material or [],
            "watermark": args.watermark or "",
            "brand": args.brand or "口播工坊",
            "drop_fillers": args.drop_fillers,
            "profile": getattr(args, "profile", "") or "",
        })
    print(f"项目：{meta['id']}  目录：{config.project_dir(meta['id'])}")
    extras = list(args.extra_platform or [])
    for k in plats[1:] + [args.platform]:
        if k and k not in extras and k != meta["platform"]:
            extras.append(k)
    if extras:
        print(f"额外画幅：{', '.join(extras)}（并行渲染）")
    return _run(meta["id"], "all", extras, no_cache=getattr(args, "no_cache", False))


def _run(pid: str, from_stage: str, extra: list[str] | None,
         no_cache: bool = False) -> int:
    from . import cache as _cache
    _cache.set_enabled(not no_cache)
    pipeline = _app()

    def on_event(ev: dict) -> None:
        bar = int(ev.get("pct", 0) / 4)
        print(f"\r[{'#' * bar}{'.' * (25 - bar)}] {ev.get('pct', 0):5.1f}% "
              f"{ev.get('stage', ''):8} {ev.get('msg', '')[:70]}", end="", flush=True)
        if ev.get("level") in ("error", "warn"):
            print(flush=True)

    try:
        meta = pipeline.run_project(pid, from_stage=from_stage, on_event=on_event,
                                    platforms=extra or [])
    except Exception as e:  # noqa: BLE001
        print(f"\n失败：{e}", file=sys.stderr)
        return 1
    print()
    d = config.project_dir(pid)
    print(f"完成，用时 {meta.get('elapsed')}s")
    for k, v in (meta.get("outputs") or {}).items():
        if isinstance(v, str):
            print(f"  {k:10} {d / v}")
        elif isinstance(v, list):
            for item in v:
                print(f"  {k:10} {d / item}")
        elif isinstance(v, dict):
            for kk, vv in v.items():
                print(f"  {k}.{kk:8} {vv if isinstance(vv, str) else ''}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    return _run(args.project, args.from_stage, args.extra_platform,
                no_cache=getattr(args, "no_cache", False))


def cmd_list(args: argparse.Namespace) -> int:
    rows = store.list_projects()
    if not rows:
        print("还没有项目")
        return 0
    for m in rows:
        out = (m.get("outputs") or {}).get("video", "")
        print(f"{m['id']:28} {m.get('status','?'):8} {m.get('pct',0):5.0f}%  "
              f"{(m.get('title') or '')[:22]:24} {out}")
    return 0


def cmd_voices(args: argparse.Namespace) -> int:
    from . import tts
    for v in tts.VOICES:
        print(f"{v['id']:34} {v['name']:22} {v['style']}")
    return 0


def cmd_styles(args: argparse.Namespace) -> int:
    for s in config.STYLES.values():
        print(f"{s.key:10} {s.name:8} accent={s.accent} bg={s.bg_from}->{s.bg_to} "
              f"sub={s.sub_style} bgm={s.bgm_mood}")
    return 0


def cmd_platforms(args: argparse.Namespace) -> int:
    for p in config.PLATFORMS.values():
        print(f"{p.key:12} {p.name:10} {p.width}x{p.height} 标题<={p.title_limit} 标签<={p.tag_count}")
    return 0


def cmd_profile(args: argparse.Namespace) -> int:
    from . import profile
    if not args.name:
        for p in profile.list_profiles():
            print(f"  {p.get('name')}  {profile.summarize(p).splitlines()[1][:60]}")
        return 0
    p = profile.load(args.name)
    v = profile.validate(p)
    print(profile.summarize(p))
    if not v.get("ok", True):
        print("\n校验问题：")
        for prob in v.get("problems") or []:
            print("  -", prob)
        return 1
    return 0


def cmd_cache(args: argparse.Namespace) -> int:
    from . import cache
    if args.prune:
        got = cache.prune(keep_days=args.keep_days, max_mb=args.max_mb)
        print(f"清理：{got['files']} 个文件 / {got['mb']} MB")
    st = cache.stats()
    if not st:
        print("缓存是空的")
    for ns, info in st.items():
        print(f"  {ns:8} {info['files']:5} 个文件  {info['mb']:7.1f} MB")
    return 0


def cmd_batch(args: argparse.Namespace) -> int:
    from . import batch
    plats = [k.strip() for k in (args.platforms or "").split(",") if k.strip()]
    jobs = batch.plan_jobs(args.inputs, style=args.style, platform=args.platform,
                           platforms=plats or None, rate=args.rate, voice=args.voice)
    print(f"队列：{len(jobs)} 条稿子 "
          f"（新建 {sum(1 for j in jobs if j['state'] == 'new')} / "
          f"复用 {sum(1 for j in jobs if j['state'] == 'reuse')}）")

    def on_event(ev: dict) -> None:
        if ev.get("state") == "start":
            print(f"\n[{ev.get('index', 0) + 1}/{ev.get('total', len(jobs))}] {ev.get('title', '')} …", flush=True)
        elif ev.get("state") in ("done", "fail", "skip"):
            extra = ev.get("error") or ev.get("video") or ""
            print(f"  {ev['state']}: {str(extra)[:100]}", flush=True)

    res = batch.run_queue(jobs, jobs_parallel=max(1, min(2, args.jobs)),
                          on_event=on_event, resume=not args.no_resume,
                          budget_minutes=args.budget or None)
    print(f"\n完成 {res['ok']} 条 / 失败 {res['failed']} 条 / 跳过 {res['skipped']} 条"
          f"，用时 {res['elapsed']:.0f}s")
    print(f"报告：{res.get('report_md')}")
    return 0 if res["failed"] == 0 else 1


def cmd_asr(args: argparse.Namespace) -> int:
    from . import asr
    info = asr.available()
    print(json.dumps(info, ensure_ascii=False, indent=2))
    if not info.get("ok"):
        return 1
    got = asr.transcribe(args.audio, model=args.model)
    print(f"engine={got.get('engine')} dur={got.get('duration'):.2f}s words={len(got.get('words') or [])}")
    for w in (got.get("words") or [])[:20]:
        print(f"  {w['start']:6.2f}-{w['end']:6.2f} {w['text']}")
    return 0


def cmd_cut(args: argparse.Namespace) -> int:
    from . import asr, cutter
    got = asr.transcribe(args.audio, model="small")
    words = got.get("words") or []
    edl = cutter.build_edl(words, float(got.get("duration") or 0), audio=args.audio,
                           cut_fillers=not args.no_fillers)
    print(json.dumps(edl.get("stats"), ensure_ascii=False, indent=2))
    out = args.out or str(Path(args.audio).with_suffix(".cut.wav"))
    if edl.get("cuts"):
        cutter.apply_edl(args.audio, edl, out)
        print("output:", out)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn
    uvicorn.run("koubo.server:app", host=args.host, port=args.port, reload=args.reload)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    ok = True

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and cond
        print(f"{'✓' if cond else '✗'} {name:16} {detail}")

    check("python", sys.version_info >= (3, 10), sys.version.split()[0])
    check("ffmpeg", shutil.which("ffmpeg") is not None, shutil.which("ffmpeg") or "")
    check("ffprobe", shutil.which("ffprobe") is not None, "")
    check("chrome", config.CHROME is not None, config.CHROME or "未找到（卡片/封面会用兜底绘制）")
    for mod in ("edge_tts", "PIL", "fastapi", "uvicorn", "numpy"):
        try:
            __import__(mod)
            check(mod, True)
        except ImportError:
            check(mod, False, "未安装")
    for mod in ("subtitles", "cards", "audio", "cover", "publish", "filler", "server"):
        try:
            __import__(f"koubo.{mod}")
            check(f"koubo.{mod}", True)
        except Exception as e:  # noqa: BLE001
            check(f"koubo.{mod}", False, str(e)[:60])
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser("koubo", description="口播工坊 · 代码生成的自媒体口播工作台")
    sub = p.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("make", help="从文案一键出片")
    m.add_argument("script", nargs="?", help="文案文件（.txt/.md），不传则读 stdin")
    m.add_argument("--title", default="", help="标题（默认取首行）")
    m.add_argument("--voice", default="zh-CN-YunxiNeural")
    m.add_argument("--style", default="knowledge", choices=list(config.STYLES))
    m.add_argument("--platform", default="douyin", choices=list(config.PLATFORMS))
    m.add_argument("--rate", default="+0%")
    m.add_argument("--recorded-audio", default=None,
                   help="用你自己的录音代替 TTS（会自动 ASR 对齐 + 剪停顿/口癖）")
    m.add_argument("--asr-model", default="small", choices=["base", "small", "medium"],
                   help="ASR 模型（越大越准越慢；首次会自动下载）")
    m.add_argument("--no-cut", action="store_true", help="不剪停顿/口癖，保留原始录音节奏")
    m.add_argument("--no-cache", action="store_true",
                   help="不用增量缓存（配音/卡片/片段全部重算，排查问题时用）")
    m.add_argument("--profile", default="", help="账号画像名字（profiles/<名字>）")
    m.add_argument("--talking-video", default=None, help="口播 A-roll / 数字人视频")
    m.add_argument("--material", action="append", help="素材目录（可多次）")
    m.add_argument("--watermark", default="", help="画面水印文字")
    m.add_argument("--brand", default="口播工坊")
    m.add_argument("--drop-fillers", action="store_true", help="删掉嗯/啊/那个等口癖")
    m.add_argument("--platforms", default="",
                   help="一条稿同时出多平台成片：douyin,xiaohongshu,bilibili（逗号分隔，首个为主平台）")
    m.add_argument("--extra-platform", action="append", default=[],
                   help="额外画幅（如 bilibili、xiaohongshu）")
    m.set_defaults(func=cmd_make)

    r = sub.add_parser("run", help="重跑某个项目")
    r.add_argument("project")
    r.add_argument("--from", dest="from_stage", default="all",
                   choices=["all"] + __import__("koubo.pipeline", fromlist=["STAGES"]).STAGES)
    r.add_argument("--extra-platform", action="append", default=[])
    r.add_argument("--no-cache", action="store_true", help="不用增量缓存")
    r.set_defaults(func=cmd_run)

    ls = sub.add_parser("list", help="列出项目")
    ls.set_defaults(func=cmd_list)

    v = sub.add_parser("voices", help="列出音色")
    v.set_defaults(func=cmd_voices)

    s = sub.add_parser("styles", help="列出风格")
    s.set_defaults(func=cmd_styles)

    pl = sub.add_parser("platforms", help="列出平台")
    pl.set_defaults(func=cmd_platforms)

    sv = sub.add_parser("serve", help="起 Web 工作台")
    sv.add_argument("--port", type=int, default=7788)
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--reload", action="store_true")
    sv.set_defaults(func=cmd_serve)

    pf = sub.add_parser("profile", help="账号画像：列出 / 查看 / 校验")
    pf.add_argument("name", nargs="?", default="")
    pf.set_defaults(func=cmd_profile)

    cc = sub.add_parser("cache", help="增量缓存：看占用 / 清理")
    cc.add_argument("--prune", action="store_true", help="清理全局缓存")
    cc.add_argument("--keep-days", type=float, default=None)
    cc.add_argument("--max-mb", type=float, default=None)
    cc.set_defaults(func=cmd_cache)

    b = sub.add_parser("batch", help="批量出片：一堆稿子排队跑，跑完出报告")
    b.add_argument("inputs", nargs="+", help="稿子文件 / 目录 / 清单")
    b.add_argument("--style", default="knowledge")
    b.add_argument("--platform", default="douyin")
    b.add_argument("--platforms", default="", help="额外画幅，逗号分隔")
    b.add_argument("--voice", default=None)
    b.add_argument("--rate", default="+0%")
    b.add_argument("--jobs", type=int, default=1, help="并发条数（1-2）")
    b.add_argument("--budget", type=float, default=0, help="时间预算（分钟），到点不再启动新任务")
    b.add_argument("--no-resume", action="store_true", help="不跳过已完成的稿子")
    b.set_defaults(func=cmd_batch)

    a = sub.add_parser("asr", help="对一个音频做语音识别（调试用）")
    a.add_argument("audio")
    a.add_argument("--model", default="small", choices=["base", "small", "medium"])
    a.set_defaults(func=cmd_asr)

    c = sub.add_parser("cut", help="对一个音频做停顿/口癖自动剪辑（调试用）")
    c.add_argument("audio")
    c.add_argument("--out", default="", help="输出 wav 路径")
    c.add_argument("--no-fillers", action="store_true")
    c.set_defaults(func=cmd_cut)

    d = sub.add_parser("doctor", help="环境自检")
    d.set_defaults(func=cmd_doctor)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
