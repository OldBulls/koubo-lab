"""生产流水线：唯一编排入口（server / cli 都调它）。

每一步产物都落盘到 projects/<id>/，可以单步重跑（from_stage），
方便"字幕不满意只重烧字幕""换封面不重渲染"。
"""
from __future__ import annotations

import json
import os
import shutil
import time
import traceback
from pathlib import Path

from PIL import Image
from typing import Callable

from . import cache as _cache, config, script as script_mod, store, visuals
from .config import resolve_platform, resolve_style
from .models import Line, Plan, Word

STAGES = ["script", "tts", "subs", "visuals", "audio", "render", "cover", "publish"]

EventFn = Callable[[dict], None]


class PipelineError(RuntimeError):
    pass


def _emit(on_event: EventFn | None, stage: str, pct: float, msg: str, level: str = "info") -> None:
    if on_event is None:
        return
    try:
        on_event({"stage": stage, "pct": round(pct, 1), "msg": msg, "level": level})
    except Exception:  # 事件回调不该拖垮渲染
        pass


def _sha1_of(path) -> str:
    import hashlib
    try:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()[:20]
    except OSError:
        return ""


def _safe_import(name: str):
    try:
        return __import__(f"koubo.{name}", fromlist=["*"])
    except Exception as e:  # noqa: BLE001
        return None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (OSError, ProcessLookupError):
        return False
    return True


def acquire_lock(pid: str) -> Path:
    """项目锁：防止 CLI / Web 两个入口同时渲染同一个项目。"""
    lock = config.project_dir(pid) / ".lock"
    if lock.exists():
        try:
            info = json.loads(lock.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            info = {}
        owner = int(info.get("pid") or 0)
        if owner and owner != os.getpid() and _alive(owner):
            raise PipelineError(f"该项目正在被进程 {owner} 渲染（{info.get('at')}），不要同时跑两个")
        lock.unlink(missing_ok=True)
    lock.write_text(json.dumps({"pid": os.getpid(), "at": time.strftime("%H:%M:%S"),
                                "cmd": " ".join(os.sys.argv[-3:])}, ensure_ascii=False),
                    encoding="utf-8")
    return lock


def release_lock(lock: Path) -> None:
    try:
        lock.unlink(missing_ok=True)
    except OSError:
        pass


def lock_info(pid: str) -> dict | None:
    """给 server 用：返回锁信息（None = 没人在跑）。"""
    lock = config.project_dir(pid) / ".lock"
    if not lock.exists():
        return None
    try:
        info = json.loads(lock.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"pid": 0}
    if info.get("pid") and not _alive(int(info["pid"])):
        return None
    return info


def _platform_dims(platform) -> tuple[int, int]:
    return platform.width, platform.height


# ---------------------------------------------------------------- 各阶段

def stage_script(pid: str, meta: dict, on_event: EventFn | None) -> Plan:
    d = config.project_dir(pid)
    text = (d / "script.txt").read_text(encoding="utf-8") if (d / "script.txt").exists() else ""
    if not text.strip():
        raise PipelineError("文案是空的，先在项目里贴一段口播稿")
    platform = resolve_platform(meta.get("platform"))
    style = resolve_style(meta.get("style"))
    opts = meta.get("options") or {}
    parsed = script_mod.parse(
        text, title=meta.get("title"), drop_fillers=bool(opts.get("drop_fillers")),
        max_chars=style.sub_max_chars * 2)
    plan = Plan(title=parsed.title or meta.get("title") or "未命名",
                lines=parsed.lines, style=style.key, platform=platform.key,
                width=platform.width, height=platform.height,
                duration=parsed.lines[-1].end + 0.5 if parsed.lines else 0.0)
    plan.save(str(d / "plan.json"))
    (d / "typo.json").write_text(json.dumps(
        {"lines": script_mod.outline(parsed.lines), "title": parsed.title},
        ensure_ascii=False, indent=2), encoding="utf-8")
    _emit(on_event, "script", 8, f"文案解析完成：{len(parsed.lines)} 句，约 {plan.duration:.1f} 秒")
    return plan


def stage_tts(pid: str, plan: Plan, meta: dict, on_event: EventFn | None) -> Plan:
    from . import tts

    d = config.project_dir(pid)
    opts = meta.get("options") or {}
    recorded = opts.get("recorded_audio")
    if recorded:
        return _stage_recorded(pid, plan, meta, recorded, on_event)
    voice = meta.get("voice") or tts.DEFAULT_VOICE
    rate = meta.get("rate") or "+0%"
    locked = opts.get("recorded_audio")
    _emit(on_event, "tts", 12, f"配音中…（{voice}）")

    def cb(stage: str, pct: float, msg: str) -> None:
        _emit(on_event, stage, 12 + pct * 0.26, msg)

    info = tts.build_narration(d, plan.lines, voice=voice, rate=rate,
                               on_event=cb, locked_audio=locked)
    plan.duration = round(info["duration"] + 0.85, 3)
    plan.narration = str(Path(info["wav"]).relative_to(d))
    plan.save(str(d / "plan.json"))
    (d / "audio" / "tts_info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2),
                                               encoding="utf-8")
    _emit(on_event, "tts", 40, f"配音完成：{plan.duration:.1f} 秒（{info.get('engine')}）")
    return plan


def _stage_recorded(pid: str, plan: Plan, meta: dict, audio: str,
                    on_event: EventFn | None) -> Plan:
    """真人口播路线：ASR 出词级时间 → 和稿件对齐 → 剪停顿/口癖 → 产出主音轨。

    ASR 不可用（没装/没模型/失败）时退回"按字数比例估"，保证还能出片。
    """
    from . import tts

    d = config.project_dir(pid)
    opts = meta.get("options") or {}
    src = Path(audio)
    if not src.exists():
        raise PipelineError(f"录音文件不存在：{audio}")
    duration = tts.probe_duration(src)
    _emit(on_event, "tts", 12, f"分析录音：{src.name}（{duration:.1f}s）")

    asr = _safe_import("asr")
    words: list[dict] = []
    engine = "proportional"
    aligned: list[dict] = []
    if asr is not None and hasattr(asr, "transcribe"):
        info = asr.available() if hasattr(asr, "available") else {"ok": True}
        if not info.get("ok"):
            _emit(on_event, "tts", 13, f"ASR 不可用（{info.get('reason')}），按字数比例挂时间轴", "warn")
        else:
            try:
                model = opts.get("asr_model") or "small"
                _emit(on_event, "tts", 15, f"语音识别中（{info.get('engine')} / {model}）…")
                got = asr.transcribe(str(src), model=model, cache_dir=str(d / "audio"))
                words = [w for w in (got.get("words") or []) if w.get("text")]
                duration = float(got.get("duration") or duration)
                engine = got.get("engine") or "asr"
                _emit(on_event, "tts", 24, f"识别完成：{len(words)} 个词")
                if hasattr(asr, "to_lines"):
                    aligned = asr.to_lines([ln.text for ln in plan.lines], words, duration)
                    _emit(on_event, "tts", 30, f"与稿件对齐：{len(aligned)} 句")
            except Exception as e:  # noqa: BLE001
                _emit(on_event, "tts", 15, f"识别失败，按字数比例挂时间轴：{e}", "warn")
                words, engine = [], "proportional"

    # 第一遍：剪"重说 / 半截起句 / 连续重复"（做完要重新对齐一次）
    rt = _safe_import("retake")
    if words and rt is not None and hasattr(rt, "build_edl") and opts.get("cut_retakes", True):
        try:
            script_text = "\n".join(ln.text for ln in plan.lines)
            r_edl = rt.build_edl(words, script_text, duration=duration,
                                 aligned=aligned or None, audio=str(src))
            if r_edl.get("cuts"):
                mid = d / "audio" / "narration_retake.wav"
                cutter_mod = _safe_import("cutter")
                if cutter_mod is not None and hasattr(cutter_mod, "apply_edl"):
                    cutter_mod.apply_edl(str(src), r_edl, str(mid))
                    src = mid
                    words = list(r_edl.get("words") or words)
                    duration = float(r_edl.get("new_duration") or duration)
                    if asr is not None and hasattr(asr, "to_lines"):
                        aligned = asr.to_lines([ln.text for ln in plan.lines], words, duration)
                st = r_edl.get("stats") or {}
                _emit(on_event, "tts", 31,
                      f"剪重说：{st.get('retakes', 0)} 处重说 / {st.get('false_starts', 0)} 处半截 / "
                      f"{st.get('repeats', 0)} 处重复，-{st.get('seconds', 0):.2f}s")
        except Exception as e:  # noqa: BLE001
            _emit(on_event, "tts", 31, f"重说检测跳过：{e}", "warn")

    # 第二遍：剪停顿 / 口癖（真人录音最重要的一步）
    cutter = _safe_import("cutter")
    want_cut = bool(opts.get("cut_pauses", True)) or bool(opts.get("cut_fillers", True))
    wav_out = d / "audio" / "narration.wav"
    edl: dict | None = None
    if words and cutter is not None and want_cut and hasattr(cutter, "build_edl"):
        try:
            _emit(on_event, "tts", 33, "检测停顿与口癖…")
            edl = cutter.build_edl(
                words, duration, audio=str(src),
                cut_fillers=bool(opts.get("cut_fillers", True)),
                cuts_only_silence=not bool(opts.get("cut_pauses", True)),
                min_pause=float(opts.get("min_pause", 0.55)))
            stats = edl.get("stats") or {}
            _emit(on_event, "tts", 36,
                  f"剪掉 {stats.get('pauses_cut', 0)} 段停顿 / {stats.get('fillers_cut', 0)} 个口癖，"
                  f"缩短 {duration - float(edl.get('new_duration', duration)):.1f}s")
            if hasattr(cutter, "apply_edl") and (edl.get("cuts") or []):
                cutter.apply_edl(str(src), edl, str(wav_out))
                words = list(edl.get("words") or words)
                duration = float(edl.get("new_duration") or duration)
            else:
                tts.to_wav(src, wav_out)
                edl = None
        except Exception as e:  # noqa: BLE001
            _emit(on_event, "tts", 36, f"自动剪辑失败，用原音：{e}", "warn")
            edl = None
            tts.to_wav(src, wav_out)
    else:
        tts.to_wav(src, wav_out)

    # 把时间轴写回句子
    if aligned and words:
        _apply_alignment(plan.lines, aligned, words, edl)
    else:
        tts._attach_recorded(d, plan.lines, str(src))

    words_path = d / "audio" / "words.json"
    payload = {"engine": engine, "duration": round(duration, 3),
               "words": [{"text": w.get("text", ""), "start": round(float(w.get("start", 0)), 3),
                          "end": round(float(w.get("end", 0)), 3)} for w in words],
               "lines": [{"i": i, "text": ln.text, "start": ln.start, "end": ln.end}
                         for i, ln in enumerate(plan.lines)],
               "cut": (edl or {}).get("stats")}
    words_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    plan.duration = round(duration + 0.85, 3)
    plan.narration = "audio/narration.wav"
    plan.save(str(d / "plan.json"))
    (d / "audio" / "tts_info.json").write_text(json.dumps(
        {"engine": engine, "wav": str(wav_out), "duration": duration,
         "cut_stats": (edl or {}).get("stats")}, ensure_ascii=False, indent=2), encoding="utf-8")
    _emit(on_event, "tts", 40, f"音轨就绪：{duration:.1f}s（{engine}）")
    return plan


def _apply_alignment(lines, aligned: list[dict], words: list[dict], edl: dict | None) -> None:
    """把 ASR 对齐结果写回 Line。

    关键点：**词文本必须来自稿件**，不能直接用 ASR 认出来的词
    （否则 line.text 和 words 对不上，字幕引擎只能退回"按字符均分"）。
    做法：把稿件这句的字符按"对齐词的时间占比"切成 N 段，每段套一个 ASR 词的时间。
    """
    wmap = (edl or {}).get("word_map")
    for ln, al in zip(lines, aligned):
        raw = al.get("words") or []
        # 剪后时间：通过 word_map 把"剪前词"映射到"剪后词"
        timed: list[dict] = []
        for w in raw:
            idx = w.get("src_index")
            if wmap:
                new_idx = wmap[idx] if (idx is not None and idx < len(wmap)) else None
                if new_idx is None:
                    continue
                src = words[new_idx] if new_idx < len(words) else None
                if src:
                    timed.append({"text": src.get("text", ""),
                                  "start": float(src.get("start", 0)),
                                  "end": float(src.get("end", 0))})
            else:
                timed.append({"text": w.get("text", ""),
                              "start": float(w.get("start", 0)),
                              "end": float(w.get("end", 0))})
        chars = [c for c in ln.text if c.strip()]
        if not timed or not chars:
            ln.start = round(float(al.get("start", ln.start)), 3)
            ln.end = round(max(ln.start + 0.4, float(al.get("end", ln.end))), 3)
            continue

        # 按词时长占比把字符切成 len(timed) 段
        durs = [max(0.05, w["end"] - w["start"]) for w in timed]
        total = sum(durs)
        cuts, acc = [0], 0.0
        m = len(chars)
        for i, d in enumerate(durs[:-1]):
            acc += d
            cuts.append(min(m - 1, max(cuts[-1] + 1, round(acc / total * m))))
        cuts.append(m)
        new_words = []
        for i, w in enumerate(timed):
            a, b = cuts[i], cuts[i + 1]
            if b <= a:
                continue
            seg = "".join(chars[a:b])
            new_words.append(Word(text=seg, start=round(float(w["start"]), 3),
                                  end=round(float(w["end"]), 3)))
        if new_words:
            ln.words = new_words
            ln.start = new_words[0].start
            ln.end = max(new_words[-1].end, new_words[0].start + 0.3)
        else:
            ln.start = round(float(al.get("start", ln.start)), 3)
            ln.end = round(max(ln.start + 0.4, float(al.get("end", ln.end))), 3)


def tts_word(d: dict):
    from .models import Word
    return Word(text=d.get("text", ""), start=float(d.get("start", 0)), end=float(d.get("end", 0)))


def stage_subs(pid: str, plan: Plan, meta: dict, on_event: EventFn | None) -> Path | None:
    d = config.project_dir(pid)
    subs = _safe_import("subtitles")
    if subs is None:
        _emit(on_event, "subs", 44, "字幕模块缺失，跳过烧字幕", "warn")
        return None
    try:
        ass = subs.build_ass(plan, out_path=str(d / "out" / "subtitles.ass"),
                             platform_key=plan.platform)
        _emit(on_event, "subs", 48, f"字幕生成：{Path(ass).name}")
        return Path(ass)
    except Exception as e:  # noqa: BLE001
        _emit(on_event, "subs", 48, f"字幕生成失败：{e}", "warn")
        return None


def _layer_order(kind: str) -> int:
    """叠加顺序：巨数字垫底 → 卡片 → 气泡/标签 → 角标/进度点。"""
    if kind == "txt:bignum":
        return 0
    if kind.startswith("txt:"):
        return 2 if kind in ("txt:corner", "txt:dots") else 1
    return 1


def _load_overlays(d: Path) -> list[tuple]:
    """按 _index.json 还原叠加层（顺序即叠加顺序）。"""
    from .models import Overlay

    idx_path = d / "cards" / "_index.json"
    if not idx_path.exists():
        return []
    out: list[tuple] = []
    for item in store.load_json_tolerant(idx_path):
        png = Path(item["png"])
        if not png.exists():
            continue
        o = Overlay(template=item["tpl"], start=item["start"], end=item["end"],
                    data=item.get("data") or {}, animation=item.get("animation", "fade"),
                    anchor=item.get("anchor", "center"), width=item.get("width", 880))
        out.append((o, png))
    return out


def stage_visuals(pid: str, plan: Plan, meta: dict, on_event: EventFn | None) -> Plan:
    d = config.project_dir(pid)
    style = resolve_style(meta.get("style"))
    platform = resolve_platform(plan.platform)
    opts = dict(meta.get("options") or {})
    mat_dirs = [str(d / "material")] + [str(p) for p in (opts.get("material_dirs") or [])]
    materials = visuals.scan_materials(mat_dirs)
    # 文案分析可能被改过（正则/词典升级），这里按当前文本重算提示词，保证画面跟着最新规则走
    for ln in plan.lines:
        ln.hints = script_mod._hints(ln.text)
        if not ln.emph:
            ln.emph = script_mod._pick_emph(ln.text, [], ln.hints)
    chapters = visuals.split_chapters(plan.lines)

    # LLM 语义编排（可选）：有 key 就走模型判断，没有/失败就完全走规则，不影响出片
    llm_mod = _safe_import("llm")
    if llm_mod is not None and hasattr(llm_mod, "enrich"):
        try:
            got = llm_mod.enrich(plan.lines, style_key=style.key, title=plan.title,
                                 options=opts, cache_path=str(d / "plan_llm.json"))
            src = got.get("source")
            brl_map = {int(k): v for k, v in (got.get("broll") or {}).items()}
            if src in ("llm", "cache", "rules"):
                by_index = {item["i"]: item for item in got.get("lines") or []}
                for i, ln in enumerate(plan.lines):
                    item = by_index.get(i)
                    if not item:
                        continue
                    if item.get("card"):
                        ln.hints["llm_card"] = {"card": item["card"], "data": item.get("data") or {}}
                    brl = (item or {}).get("broll") or brl_map.get(i) or []
                    if isinstance(brl, list) and brl:
                        clean = [str(x).strip() for x in brl if str(x).strip()][:3]
                        if clean:
                            ln.hints["llm_broll"] = clean
                    kw = item.get("keyword")
                    if kw and kw in ln.text:
                        ln.emph = [kw] + [e for e in ln.emph if e != kw]
                    em = [e for e in (item.get("emphasis") or []) if e in ln.text][:2]
                    if em:
                        ln.emph = list(dict.fromkeys(em + ln.emph))[:3]
                if brl_map:
                    for i, ln in enumerate(plan.lines):
                        if not ln.hints.get("llm_broll") and brl_map.get(i):
                            ln.hints["llm_broll"] = list(brl_map[i])[:3]
                titles = got.get("chapter_titles") or {}
                for ch in chapters:
                    t = titles.get(str(ch.index)) or titles.get(ch.index)
                    if isinstance(t, str) and t.strip():
                        ch.title = t.strip()[:10]
                _emit(on_event, "visuals", 50,
                      f"AI 语义编排命中（{src}）：{len(by_index)} 句")
        except Exception as e:  # noqa: BLE001 - 模型挂了不能拖垮出片
            _emit(on_event, "visuals", 50, f"AI 编排跳过：{e}", "warn")

    # 素材库：用户素材优先，代码生成的兜底素材补位（stock 负责索引/打分/多样性）
    picks: dict[int, dict] = {}
    stock_mod = _safe_import("stock")
    gen_dir = str(config.ASSETS / "stock" / "generated")
    if stock_mod is not None:
        try:
            aspect = stock_mod.aspect_of(plan.width, plan.height)
            rows = []
            for i, ln in enumerate(plan.lines):
                brl = [w for w in (ln.hints.get("llm_broll") or []) if w not in ln.text]
                # broll 是"画面词"，检索时权重高于台词里顺带提到的词
                query = ln.text + ((" " + " ".join(brl * 2)) if brl else "")
                rows.append({"i": i, "text": query, "emph": ln.emph, "kind": ln.kind,
                             "start": ln.start, "end": ln.end, "broll": brl})
            by_path: dict[str, dict] = {}

            max_total = max(1, int(len(rows) * 0.45))

            def _run(dirs: list[str], only: list[dict] | None = None,
                     exact_aspect: bool = False) -> int:
                if not dirs or not any(Path(d).exists() for d in dirs):
                    return 0
                index = stock_mod.scan(dirs, cache_path=str(d / "material_index.json"))
                items = (index or {}).get("items") or []
                if not items:
                    return 0
                # 生成素材有横竖两版：只提供和画幅一致的那版，避免"模糊铺底"露边
                # （只对生成素材做，用户素材本来就少，别再筛掉）
                if exact_aspect:
                    same = [it for it in items
                            if stock_mod.aspect_of(it.get("width") or 0,
                                                   it.get("height") or 0) == aspect]
                    if same:
                        index = {**index, "items": same}
                for it in items:
                    by_path[it.get("id")] = it
                todo = only if only is not None else rows
                ratio = 0.45 if only is None else max(0.0, (max_total - len(picks)) / max(1, len(todo)))
                if ratio <= 0:
                    return 0
                got = stock_mod.pick_for_lines(todo, index, aspect=aspect,
                                               max_ratio=min(0.45, ratio))
                n = 0
                for row in got or []:
                    item = by_path.get(row.get("item_id")) or {}
                    if item.get("path") and row["line_index"] not in picks:
                        picks[row["line_index"]] = item
                        n += 1
                return n

            n_user = _run(mat_dirs)
            if n_user:
                _emit(on_event, "visuals", 50, f"用户素材命中 {n_user} 句")
            rest = [r for r in rows if r["i"] not in picks and r.get("kind") == "body"]
            n_gen = _run([gen_dir], rest, exact_aspect=True) if rest else 0
            if n_gen:
                _emit(on_event, "visuals", 50, f"生成素材补位 {n_gen} 句")
            # 氛围素材池（生成素材里带 generic tag 的，给完全没命中的句子兜底）
            gen_items = [it for it in by_path.values()
                         if "generated" in str(it.get("path", ""))]
            GEN = ("抽象", "氛围", "背景", "色块", "质感", "abstract", "texture",
                   "科技", "数据", "网格", "粒子", "流动")
            gen_pool = [{"path": it["path"], "kind": it.get("kind") or "video",
                         "width": it.get("width") or 0, "height": it.get("height") or 0}
                        for it in gen_items
                        if set((it.get("tags_weight") or {}).keys()) & set(GEN)]
            if gen_pool:
                opts["_generic_pool"] = gen_pool
        except Exception as e:  # noqa: BLE001
            _emit(on_event, "visuals", 50, f"素材库索引失败，退回文件名匹配：{e}", "warn")
    if picks:
        opts["_picks"] = picks

    _emit(on_event, "visuals", 50,
          f"编排画面：{len(plan.lines)} 句 / {len(chapters)} 章 / 素材 {len(materials)} 个")

    shots = visuals.build_shots(plan.lines, style, platform, opts, materials, chapters)
    overlays = visuals.build_overlays(plan.lines, shots, style, title=plan.title,
                                      options=opts, canvas_w=plan.width,
                                      canvas_h=plan.height, chapters=chapters)
    texts = visuals.build_text_layers(plan.lines, style, options=opts,
                                      canvas_w=plan.width, canvas_h=plan.height,
                                      chapters=chapters, cards=overlays)

    # 出图：卡片走 cards.py，文字层走 textlayer.py，缺模块就跳过那一层
    cards_mod = _safe_import("cards")
    text_mod = _safe_import("textlayer")
    cdir, tdir = d / "cards", d / "texts"
    cdir.mkdir(exist_ok=True)
    tdir.mkdir(exist_ok=True)
    index: list[dict] = []

    def build_frames(o, width: int, out_dir: Path, idx: int) -> tuple[list[str], list[float], list[dict]]:
        """把"会动的卡"渲染成多帧 PNG（数字滚动 / 逐条点亮）。"""
        motion = (o.data or {}).get("_motion")
        if not motion or cards_mod is None or not hasattr(cards_mod, "render_frames"):
            return [], [], []
        base = {k: v for k, v in (o.data or {}).items() if not k.startswith("_")}
        try:
            if motion == "count":
                variants = [{"partial": p} for p in (0.15, 0.4, 0.65, 0.85, 1.0)]
                sched = [o.start + t for t in (0.0, 0.10, 0.20, 0.30, 0.42)]
            elif motion == "steps":
                items = base.get("items") or []
                n = len(items) if isinstance(items, list) else 0
                if n < 2:
                    return [], [], []
                variants = [{"active": i} for i in range(n)]   # 停在最后一条亮着，别再补一帧全亮
                raw = list((o.data or {}).get("_schedule") or [])
                span = max(0.6, o.end - o.start - 0.35)
                sched = []
                for i in range(len(variants)):
                    if i < len(raw):
                        v = float(raw[i])
                    else:
                        # 没有对齐信息就按卡片时长均分，别都挤在最后
                        step = span / max(1, len(variants) - 1)
                        v = o.start + step * i
                    sched.append(min(max(o.start, v), o.end - 0.12))
                sched[0] = o.start
                # 单调化：后一帧必须比前一帧晚，且给最后一帧留出显示时间
                for i in range(1, len(sched)):
                    sched[i] = max(sched[i], sched[i - 1] + 0.3)
                for i in range(len(sched) - 1, -1, -1):
                    cap = o.end - 0.12 * (len(sched) - 1 - i) - 0.05
                    sched[i] = min(sched[i], cap)
            else:
                return [], [], []
            frames = cards_mod.render_frames(o.template, base, width=width,
                                            style_key=style.key,
                                            out_dir=str(out_dir), variants=variants,
                                            prefix=f"{idx:02d}")
            if len(set(Image.open(f).size for f in frames)) > 1:
                _emit(on_event, "visuals", 56, f"{o.template} 多帧尺寸不一致，退回单帧", "warn")
                return [], [], []
            return list(frames), sched, list(variants)
        except Exception as e:  # noqa: BLE001
            _emit(on_event, "visuals", 56, f"{o.template} 动效帧生成失败：{e}", "warn")
            return [], [], []

    def render_one(o, module: str, idx: int, out_dir) -> None:
        width = int(min(o.width, plan.width * 0.94))
        out = out_dir / f"{idx:02d}_{o.template.replace(':', '_')}.png"
        base_data = {k: v for k, v in (o.data or {}).items() if not k.startswith("_")}
        ck = _cache.key("layer", module, o.template, base_data, width, style.key, "v2")
        if not (o.data or {}).get("_motion"):
            hit = _cache.restore("cards" if module == "card" else "texts", ck, ".png", out)
            if hit is not None:
                index.append({"module": module, "tpl": o.template, "png": str(out),
                              "start": o.start, "end": o.end, "anchor": o.anchor,
                              "animation": o.animation, "width": o.width,
                              "data": dict(o.data or {})})
                return
        frames: list[str] = []
        sched: list[float] = []
        try:
            if module == "card" and opts.get("motion_engine") == "remotion" \
                    and (o.data or {}).get("_motion"):
                rm = _safe_import("cardmotion")
                if rm is not None:
                    info = rm.available()
                    if info.get("ok"):
                        base_data = {k: v for k, v in (o.data or {}).items()
                                     if not k.startswith("_")}
                        base_data["_start"] = o.start
                        base_data["_schedule"] = (o.data or {}).get("_schedule") or []
                        webm = rm.render(o.template, base_data, style_key=style.key,
                                         width=width, duration=max(0.5, o.end - o.start),
                                         fps=plan.fps, out_dir=d / "motion", project_dir=d)
                        if webm is not None:
                            index.append({"module": module, "tpl": o.template,
                                          "png": str(webm), "start": o.start, "end": o.end,
                                          "anchor": o.anchor, "animation": "none",
                                          "width": o.width, "data": dict(o.data or {})})
                            return
            if module == "card":
                if cards_mod is None:
                    return
                png = cards_mod.render_card(o.template, o.data, width=width,
                                            style_key=style.key, out_path=str(out))
                if (o.data or {}).get("_motion"):
                    frames, sched, variants = build_frames(o, width, out_dir, idx)
                    if frames:
                        png = frames[-1]
            else:
                if text_mod is None:
                    return
                png = text_mod.render_layer(o.template.split(":", 1)[1], o.data,
                                            width=width, style_key=style.key,
                                            out_path=str(out))
        except Exception as e:  # noqa: BLE001
            _emit(on_event, "visuals", 56, f"{o.template} 出图失败：{e}", "warn")
            return
        if not frames:
            _cache.put("cards" if module == "card" else "texts", ck, png, project_dir=d)
        data = dict(o.data or {})
        if frames:
            data["_frames"] = frames
            data["_schedule"] = sched
            data["_variants"] = variants
        index.append({"module": module, "tpl": o.template, "png": str(png),
                      "start": o.start, "end": o.end, "anchor": o.anchor,
                      "animation": o.animation if not frames else "fade",
                      "width": o.width, "data": data})

    for i, o in enumerate(sorted(overlays, key=lambda x: x.start)):
        render_one(o, "card", i, cdir)
    for i, o in enumerate(sorted(texts, key=lambda x: x.start)):
        render_one(o, "txt", 100 + i, tdir)

    if text_mod is None:
        _emit(on_event, "visuals", 56, "文字层模块缺失，本次只叠卡片", "warn")

    index.sort(key=lambda x: (_layer_order(x["tpl"]), x["start"]))
    plan.shots = shots
    plan.overlays = overlays + texts
    plan.cues = visuals.build_cues(shots, overlays, plan.lines, style, plan.duration, chapters)
    plan.bgm = {"mood": style.bgm_mood, "gain_db": style.bgm_gain_db}
    plan.save(str(d / "plan.json"))
    (cdir / "_index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    n_cards = sum(1 for x in index if x["module"] == "card")
    _emit(on_event, "visuals", 58,
          f"画面编排完成：{len(shots)} 镜 / {n_cards} 卡片 / {len(index) - n_cards} 文字层 / "
          f"{len(plan.cues)} 音效")
    return plan


def stage_audio(pid: str, plan: Plan, meta: dict, on_event: EventFn | None) -> Path:
    from . import tts

    d = config.project_dir(pid)
    narration = d / (plan.narration or "audio/narration.wav")
    if not narration.exists():
        raise PipelineError("找不到人声音轨，先跑 tts 阶段")
    audio = _safe_import("audio")
    style = resolve_style(meta.get("style"))
    out = d / "out" / "mix.wav"
    if audio is None or not hasattr(audio, "mix"):
        _emit(on_event, "audio", 62, "混音模块缺失，直接用人声", "warn")
        shutil.copy(narration, out)
        return out
    opts = meta.get("options") or {}
    bgm_path = config.pick_bgm(opts.get("bgm_mood") or style.bgm_mood,
                               opts.get("bgm_dirs"), opts.get("bgm"))
    # 混音缓存：人声/BGM/音效/风格都没变就不用重混（30s 片约省 3-5s）
    ck = _cache.key("mix", _sha1_of(narration), str(bgm_path), style.key,
                    round(float(plan.duration), 2), style.bgm_gain_db,
                    [(round(float(c.at), 2), c.kind, c.name, round(float(c.gain_db), 1))
                     for c in (plan.cues or [])], "v1")
    if _cache.restore("mix", ck, ".wav", out) is not None:
        _emit(on_event, "audio", 70, "混音命中缓存")
        return out
    try:
        audio.mix(narration=str(narration), out_path=str(out), duration=plan.duration,
                  bgm=bgm_path, bgm_gain_db=style.bgm_gain_db, cues=plan.cues,
                  sfx_dir=str(config.SFX_DIR), style_key=style.key)
        _cache.put("mix", ck, out)
        _emit(on_event, "audio", 70, "混音完成（人声+BGM 闪避+音效）")
    except Exception as e:  # noqa: BLE001
        _emit(on_event, "audio", 70, f"混音失败，退回人声：{e}", "warn")
        shutil.copy(narration, out)
    return out


def stage_render(pid: str, plan: Plan, meta: dict, mix: Path, ass: Path | None,
                 on_event: EventFn | None) -> dict:
    from . import render

    d = config.project_dir(pid)
    style = resolve_style(meta.get("style"))
    platform = resolve_platform(plan.platform)
    w, h = _platform_dims(platform)
    cl = d / "clips"

    def ev(msg: str) -> None:
        _emit(on_event, "render", 74, msg)

    overlays = _load_overlays(d)
    opts = meta.get("options") or {}
    fs = style.sub_size * (h / (1920 if h >= w else 1080))
    sub_top = h - platform.safe_bottom - 2 * fs * 1.3
    has_corner = any(o.template == "txt:corner" for o, _ in overlays)
    watermark = "" if has_corner else opts.get("watermark", "")

    video_only: Path | None = None
    used_segments = False
    seg_mod = _safe_import("segments")
    if seg_mod is not None and opts.get("segment_render", True) and plan.lines:
        try:
            chapters = visuals.split_chapters(plan.lines)
            segs = seg_mod.plan_segments(plan, chapters)
            if len(segs) >= 2:
                _emit(on_event, "render", 76, f"分段渲染：{len(segs)} 章（改一章只重编一章）")
                done: list[dict] = [None] * len(segs)  # type: ignore[list-item]

                def _one(i: int) -> None:
                    seg = segs[i]
                    got = seg_mod.render_segment(
                        plan, seg, out_path=d / "out" / f"seg_{seg['index']:02d}.mp4",
                        w=w, h=h, fps=plan.fps, style=style, overlays=overlays,
                        clips_dir=cl, ass_path=ass, sub_top=sub_top, watermark=watermark,
                        progress={"from": seg["start"], "total": plan.duration},
                        cache_dir=d, on_event=ev)
                    done[i] = got
                    flag = "缓存" if got.get("cached") else f"{got.get('elapsed', 0):.1f}s"
                    _emit(on_event, "render", 78 + 8 * (i + 1) / len(segs),
                          f"第 {i + 1}/{len(segs)} 段 {flag}")

                # 分段并行：每段自己一个 ffmpeg，2 路吃满多核又不会互相抢太狠
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=min(2, len(segs))) as pool:
                    list(pool.map(_one, range(len(segs))))
                video_only = Path(seg_mod.concat_segments(done, d / "out" / "video_only.mp4"))
                used_segments = True
                _emit(on_event, "render", 88, "分段拼接完成（-c copy）")
        except Exception as e:  # noqa: BLE001 - 任何一段出错都退回整段渲染
            _emit(on_event, "render", 76, f"分段渲染失败，退回整段：{e}", "warn")
            video_only = None

    if video_only is None:
        base = render.render_base(plan.shots, cl, d / "out" / "base.mp4", w=w, h=h,
                                  fps=plan.fps, style=style,
                                  target_duration=plan.duration, on_event=ev)
        _emit(on_event, "render", 84, "底片合成完成，叠加卡片与字幕…")
        video_only = render.render_final(
            base, d / "out" / "video_only.mp4", overlays=overlays, ass=ass,
            w=w, h=h, fps=plan.fps, style=style, duration=plan.duration,
            watermark=watermark, sub_top=sub_top)
        _emit(on_event, "render", 90, "叠加完成，混流音频…")

    final = render.mux(video_only, mix, d / "out" / f"final_{platform.key}.mp4")
    render.write_srt(plan.lines, d / "out" / "subtitles.srt")
    _emit(on_event, "render", 93, f"成片完成：{final.name}")
    return {"video": str(final.relative_to(d)), "srt": "out/subtitles.srt",
            "ass": str(ass.relative_to(d)) if ass else None,
            "duration": round(render.duration_of(final), 2)}


def stage_cover(pid: str, plan: Plan, meta: dict, on_event: EventFn | None) -> list[str]:
    d = config.project_dir(pid)
    cov = _safe_import("cover")
    if cov is None or not hasattr(cov, "make_covers"):
        _emit(on_event, "cover", 95, "封面模块缺失，跳过", "warn")
        return []
    opts = meta.get("options") or {}
    brand = opts.get("brand") or "口播工坊"
    sub = (opts.get("headline_sub") or plan.lines[0].text) if plan.lines else ""
    ck = _cache.key("cover", plan.title, sub, plan.style, brand, opts.get("cover_image"), "v1")
    try:
        cached = [_cache.get("covers", f"{ck}-{k}", ".png") for k in ("9x16", "3x4", "16x9")]
        if all(cached):
            out = {"cover_9x16.png": cached[0], "cover_3x4.png": cached[1], "cover_16x9.png": cached[2]}
            paths = []
            for name, src in out.items():
                dst = d / "out" / name
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not dst.exists() or dst.stat().st_size != Path(src).stat().st_size:
                    import shutil as _sh
                    _sh.copyfile(src, dst)
                paths.append(str(dst))
            _emit(on_event, "cover", 96, "封面 3 张（缓存）")
            return [str(Path(p).relative_to(d)) for p in paths]
        paths = cov.make_covers(title=plan.title,
                                subtitle=opts.get("headline_sub") or plan.lines[0].text if plan.lines else "",
                                style_key=plan.style, out_dir=str(d / "out"),
                                image=opts.get("cover_image"),
                                brand=opts.get("brand") or "口播工坊")
        for pth in paths:
            name = Path(pth).stem.split("_")[-1]
            _cache.put("covers", f"{ck}-{name}", pth)
        _emit(on_event, "cover", 96, f"封面 {len(paths)} 张")
        return [str(Path(p).relative_to(d)) for p in paths]
    except Exception as e:  # noqa: BLE001
        _emit(on_event, "cover", 96, f"封面失败：{e}", "warn")
        return []


def stage_publish(pid: str, plan: Plan, meta: dict, outputs: dict,
                  on_event: EventFn | None) -> dict:
    d = config.project_dir(pid)
    pub = _safe_import("publish")
    if pub is None or not hasattr(pub, "build_pack"):
        _emit(on_event, "publish", 98, "发布模块缺失，跳过", "warn")
        return {}
    main = str(d / outputs["video"])
    videos = {k: main for k in config.PLATFORMS}          # 默认全平台用主片
    videos[meta.get("platform", "douyin")] = main
    for k, v in (outputs.get("extra_videos") or {}).items():
        videos[k] = str(d / v)
    try:
        pack = pub.build_pack(pid=pid, plan=plan, style_key=plan.style,
                              video_paths=videos, out_dir=str(d / "publish"))
        # 发布前校验（照着麦田的做法：填表之前先拦不合格的）
        pre = _safe_import("prepublish")
        if pre is not None and hasattr(pre, "check_project"):
            try:
                res = pre.check_project(pid)
                (d / "publish" / "发布前校验.md").write_text(pre.report_md(res), encoding="utf-8")
                if res.get("errors"):
                    _emit(on_event, "publish", 99,
                          f"发布前校验：{res['errors']} 条必须修（见 publish/发布前校验.md）", "warn")
                else:
                    _emit(on_event, "publish", 99,
                          f"发布前校验通过（{res.get('warns', 0)} 条提醒）")
            except Exception as e:  # noqa: BLE001
                _emit(on_event, "publish", 99, f"发布前校验跳过：{e}", "warn")
        _note_aspect_gap(pid, plan, meta, outputs)
        _emit(on_event, "publish", 99, "发布包已生成（标题/正文/标签/封面/清单）")
        return {"pack": "publish/publish.json", "manifest": "publish/发布清单.md"}
    except Exception as e:  # noqa: BLE001
        _emit(on_event, "publish", 99, f"发布包生成失败：{e}", "warn")
        return {}


# ---------------------------------------------------------------- 主编排

def run_project(pid: str, *, from_stage: str = "all", on_event: EventFn | None = None,
                platforms: list[str] | None = None) -> dict:
    t0 = time.time()
    meta = store.read_meta(pid)
    d = config.project_dir(pid)
    # 账号画像：meta.options.profile 指到 profiles/<名字>，开跑前合并进 options
    prof_mod = _safe_import("profile")
    _pname = (meta.get("options") or {}).get("profile")
    if prof_mod is not None and _pname and hasattr(prof_mod, "load"):
        try:
            _p = prof_mod.load(_pname)
            _res = prof_mod.apply_to_options(meta, _p)
            if _res.get("applied"):
                store.write_meta(pid, options=meta.get("options") or {})
                _emit(on_event, "profile", 1,
                      f"账号画像「{_p.get('name') or _pname}」已应用（{_res['applied']} 项）")
        except Exception as e:  # noqa: BLE001 - 画像坏了不能拖垮出片
            _emit(on_event, "profile", 1, f"账号画像加载失败：{e}", "warn")
    lock = acquire_lock(pid)
    store.write_meta(pid, status="running", error=None, pct=0, stage=None)
    events: list[dict] = []

    def relay(ev: dict) -> None:
        events.append(ev)
        store.emit(pid, ev.get("stage", "run"), ev.get("pct", 0), ev.get("msg", ""),
                   ev.get("level", "info"))
        _emit(on_event, ev.get("stage", "run"), ev.get("pct", 0), ev.get("msg", ""),
              ev.get("level", "info"))

    try:
        order = STAGES if from_stage in ("all", None, "") else STAGES[STAGES.index(from_stage):]
        plan: Plan | None = None
        pj = d / "plan.json"
        if pj.exists() and from_stage not in ("all", "script", None, ""):
            try:
                plan = Plan.load(str(pj))
            except Exception:  # noqa: BLE001 - 脏 plan 就重新生成
                plan = None

        if "script" in order or plan is None:
            plan = stage_script(pid, meta, relay)
        if "tts" in order or not plan.lines or plan.lines[0].start == plan.lines[0].end:
            plan = stage_tts(pid, plan, meta, relay)
        ass = stage_subs(pid, plan, meta, relay) if "subs" in order else (
            d / "out" / "subtitles.ass" if (d / "out" / "subtitles.ass").exists() else None)
        if "visuals" in order or not plan.shots:
            plan = stage_visuals(pid, plan, meta, relay)
        mix = (stage_audio(pid, plan, meta, relay) if "audio" in order
               else d / "out" / "mix.wav")
        outputs = (stage_render(pid, plan, meta, mix, ass, relay) if "render" in order
                   else {"video": f"out/final_{plan.platform}.mp4"})

        # 额外画幅（同一套素材，按平台重排一次）
        extra: dict[str, str] = {}
        todo = [k for k in (platforms or []) if k != plan.platform]
        if todo:
            from concurrent.futures import ThreadPoolExecutor
            _emit(relay, "render", 93, f"并行出 {len(todo)} 个额外画幅：{'/'.join(todo)}")
            with ThreadPoolExecutor(max_workers=min(2, len(todo))) as pool:
                futs = {k: pool.submit(_safe_variant, pid, plan, meta, k, mix, relay)
                        for k in todo}
                for k, fut in futs.items():
                    got = fut.result()
                    if got:
                        extra[k] = got
        if extra:
            outputs["extra_videos"] = extra

        covers = stage_cover(pid, plan, meta, relay) if "cover" in order else []
        pack = stage_publish(pid, plan, meta, outputs, relay) if "publish" in order else {}
        outputs["covers"] = covers
        outputs.update(pack)

        elapsed = round(time.time() - t0, 1)
        store.write_meta(pid, status="done", pct=100, stage="publish", outputs=outputs,
                         duration=plan.duration, elapsed=elapsed, error=None)
        cn = _cache.counters()
        if sum(cn["hits"].values()) or sum(cn["misses"].values()):
            _emit(relay, "publish", 100, f"缓存命中 {cn['hit_rate'] * 100:.0f}%"
                  f"（{sum(cn['hits'].values())} 命中 / {sum(cn['misses'].values())} 未命中）")
        store.emit(pid, "publish", 100, f"全部完成，用时 {elapsed}s")
        _emit(on_event, "publish", 100, f"全部完成，用时 {elapsed}s")
        return store.read_meta(pid)
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc(limit=4)
        store.write_meta(pid, status="failed", error=f"{e}", traceback=tb)
        store.emit(pid, "error", 0, f"{e}", "error")
        _emit(on_event, "error", 0, str(e), "error")
        raise
    finally:
        release_lock(lock)


def _note_aspect_gap(pid: str, plan: Plan, meta: dict, outputs: dict) -> None:
    """把"某个平台的画幅和成片不一致"写进发布清单，别让人拿 3:4 去发 B站。"""
    d = config.project_dir(pid)
    master = resolve_platform(meta.get("platform"))
    rendered = set((outputs.get("extra_videos") or {}).keys()) | {master.key}
    need: list[str] = []
    for k, p in config.PLATFORMS.items():
        if k in rendered:
            continue
        if abs(p.width / p.height - master.width / master.height) > 0.04:
            cmd = (f"./.venv/bin/python -m koubo.cli run {pid} "
                   f"--from render --extra-platform {k}")
            need.append(f"- **{p.name}**（{p.width}x{p.height}）：当前成片是 "
                        f"{master.width}x{master.height}，先出这个画幅再发：\n  `{cmd}`")
    if not need:
        return
    md = d / "publish" / "发布清单.md"
    if not md.exists():
        return
    text = md.read_text(encoding="utf-8")
    if "## 画幅提示" in text:
        return
    block = ("\n\n---\n\n## 画幅提示（重要）\n\n"
             "下面这些平台的画幅和本次成片不一致，直接传会被平台二次裁切（字幕可能被切掉）。\n\n"
             + "\n".join(need) + "\n")
    md.write_text(text.rstrip() + block, encoding="utf-8")



def _variant_overlays(pid: str, plan: Plan, platform_key: str) -> tuple[list[tuple], list[dict]]:
    """按变体画幅重出卡片/文字层 PNG —— 尺寸跟着画幅走，而不是把主片素材拉伸。"""
    from .models import Overlay

    d = config.project_dir(pid)
    platform = resolve_platform(platform_key)
    idx = store.load_json_tolerant(d / "cards" / "_index.json") or []
    if not idx:
        return [], []
    ratio = platform.width / max(1, plan.width)
    cdir = d / f"cards_{platform_key}"
    cdir.mkdir(exist_ok=True)
    cards_mod, text_mod = _safe_import("cards"), _safe_import("textlayer")
    out_index: list[dict] = []
    for item in idx:
        tpl = item.get("tpl") or ""
        data = {k: v for k, v in (item.get("data") or {}).items() if not k.startswith("_")}
        w = int(round(float(item.get("width") or 880) * ratio))
        out_png = cdir / f"{len(out_index):03d}_{tpl.replace(':', '_')}.png"
        frames: list[str] = []
        try:
            if tpl.startswith("txt:"):
                if text_mod is None:
                    continue
                text_mod.render_layer(tpl[4:], data, width=w, style_key=plan.style,
                                      out_path=str(out_png))
            else:
                if cards_mod is None:
                    continue
                cards_mod.render_card(tpl, data, width=w, style_key=plan.style,
                                      out_path=str(out_png))
                variants = (item.get("data") or {}).get("_variants")
                if variants and hasattr(cards_mod, "render_frames"):
                    frames = list(cards_mod.render_frames(tpl, data, width=w,
                                                          style_key=plan.style,
                                                          out_dir=str(cdir),
                                                          variants=variants,
                                                          prefix=f"{len(out_index):02d}")) or []
                    if frames:
                        out_png = Path(frames[-1])
        except Exception:  # noqa: BLE001 - 单张失败就跳过这一层
            continue
        vdata = dict(item.get("data") or {})
        if frames:
            vdata["_frames"] = frames
            out_index.append({**{k: v for k, v in item.items() if k != "data"},
                              "png": str(out_png), "width": w, "data": vdata})
            continue
        out_index.append({**{k: v for k, v in item.items() if k != "data"},
                          "png": str(out_png), "width": w, "data": item.get("data") or {}})
    (cdir / "_index.json").write_text(json.dumps(out_index, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    overlays = [(Overlay(template=i["tpl"], start=i["start"], end=i["end"],
                         data=i.get("data") or {}, animation=i.get("animation", "fade"),
                         anchor=i.get("anchor", "center"), width=i.get("width", 880)),
                 Path(i["png"])) for i in out_index]
    return overlays, out_index


def _safe_variant(pid: str, plan: Plan, meta: dict, platform_key: str, mix: Path,
                  relay: EventFn | None) -> str | None:
    """并行跑变体时单路失败不拖垮整体。"""
    try:
        return _render_variant(pid, plan, dict(meta), platform_key, mix, None)
    except Exception as e:  # noqa: BLE001
        _emit(relay, "render", 93, f"{platform_key} 画幅渲染失败：{e}", "warn")
        return None


def _render_variant(pid: str, plan: Plan, meta: dict, platform_key: str, mix: Path,
                    relay: EventFn | None) -> str:
    """按另一种画幅重排一次（字幕位置/卡片宽度/镜头裁切都会变）。"""
    from . import render

    d = config.project_dir(pid)
    platform = resolve_platform(platform_key)
    style = resolve_style(meta.get("style"))
    sub = Plan.load(str(d / "plan.json"))
    sub.platform, sub.width, sub.height = platform.key, platform.width, platform.height
    _emit(relay, "render", 93, f"额外画幅：{platform.name} {platform.width}x{platform.height}")
    sub.shots, sub.overlays, sub.cues = plan.shots, plan.overlays, plan.cues
    ass = None
    subs = _safe_import("subtitles")
    if subs is not None:
        try:
            ass = Path(subs.build_ass(sub, out_path=str(d / "out" / f"subtitles_{platform.key}.ass"),
                                      platform_key=platform_key))
        except Exception:  # noqa: BLE001
            ass = None
    base = render.render_base(sub.shots, d / "clips", d / "out" / f"base_{platform.key}.mp4",
                              w=platform.width, h=platform.height, fps=plan.fps, style=style,
                              target_duration=plan.duration)
    v_over, _v_idx = _variant_overlays(pid, plan, platform_key)
    overlays = v_over or _load_overlays(d)
    fs = style.sub_size * (platform.height / (1920 if platform.height >= platform.width else 1080))
    sub_top = platform.height - platform.safe_bottom - 2 * fs * 1.3
    vo = render.render_final(base, d / "out" / f"video_only_{platform.key}.mp4",
                             overlays=overlays, ass=ass, w=platform.width, h=platform.height,
                             fps=plan.fps, style=style, duration=plan.duration,
                             watermark=(meta.get("options") or {}).get("watermark", ""),
                             sub_top=sub_top)
    final = render.mux(vo, mix, d / "out" / f"final_{platform.key}.mp4")
    return str(final.relative_to(d))
