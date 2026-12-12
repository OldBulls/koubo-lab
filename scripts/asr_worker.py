#!/usr/bin/env python
"""口播工坊 · ASR 子进程 worker（**必须跑在 .venv-asr / Python 3.11 里**）。

主环境是 Python 3.15，装不了 faster-whisper（`av` 没有 3.15 wheel），
所以 ASR 走独立 venv + 子进程隔离：`koubo/asr.py` 用 subprocess 调本脚本，
只从 stdout / --json-out 拿结构化 JSON，主环境零重依赖。

用法：
  ./.venv-asr/bin/python scripts/asr_worker.py --probe
  ./.venv-asr/bin/python scripts/asr_worker.py --audio in.wav --model small \\
      --language zh --json-out /tmp/out.json [--no-vad] [--compute-type int8]

约定：
  * stdout **只有一个 JSON**（结果）；所有日志走 stderr。
  * 任何失败都输出 {"ok": false, "error": {...}} 并以退出码 1 结束，不抛栈。
  * 模型缓存目录默认 <repo>/models（可用 --download-root / 环境变量 KOUBO_MODELS 覆盖），
    不写用户 home。模型已在本地时走"直接传本地目录"的路径 —— 零网络请求。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import resource
import sys
import time
import traceback
from pathlib import Path

WORKER_VERSION = "1.0.0"
REPO = Path(__file__).resolve().parent.parent
DEFAULT_MODELS = Path(os.environ.get("KOUBO_MODELS") or (REPO / "models"))

# 默认模型（中文口播够用且下载快）
DEFAULT_MODEL = os.environ.get("KOUBO_ASR_MODEL", "small")
# HuggingFace 官方 repo 前缀
HF_REPO_PREFIX = "Systran/faster-whisper-"

MODEL_SIZE_HINT = {
    "tiny": "~75MB", "base": "~145MB", "small": "~484MB",
    "medium": "~1.5GB", "large-v3": "~3.1GB", "distil-medium.en": "~790MB",
}


# ---------------------------------------------------------------- 小工具

def log(msg: str) -> None:
    print(f"[asr-worker] {msg}", file=sys.stderr, flush=True)


def peak_rss_mb() -> float:
    v = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS: bytes; Linux: KB
    return round(v / (1024 * 1024) if sys.platform == "darwin" else v / 1024, 1)


def dir_size_mb(path: Path) -> float:
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
            elif p.is_symlink():
                total += p.stat().st_size
        except OSError:
            pass
    return round(total / (1024 * 1024), 1)


def is_ct2_dir(d: Path) -> bool:
    """是不是一个能直接喂给 faster-whisper 的 CT2 模型目录。"""
    return d.is_dir() and (d / "model.bin").is_file() and (d / "config.json").is_file()


def search_dirs() -> list[Path]:
    """额外找模型的地方（机上一份、仓库外共用一份）。"""
    out: list[Path] = []
    env = os.environ.get("KOUBO_MODEL_SEARCH")
    if env:
        out.extend(Path(p).expanduser() for p in env.split(":") if p.strip())
    out.append(Path.home() / "models")
    out.append(Path.home() / ".cache" / "whisper-models")
    return [p for p in out if p.is_dir()]


def snapshot_dir(download_root: Path, model: str) -> Path | None:
    """HF hub 缓存结构里的模型快照（models--Systran--faster-whisper-<name>/snapshots/<rev>）。"""
    base = download_root / f"models--{HF_REPO_PREFIX.replace('/', '--')}{model}" / "snapshots"
    if not base.is_dir():
        return None
    hits = sorted(base.glob("*/model.bin"), key=lambda p: p.stat().st_mtime, reverse=True)
    return hits[0].parent if hits else None


def find_local_model(model: str, download_root: Path) -> tuple[Path | None, str]:
    """按优先级找一个本地可用的 CT2 模型目录，返回 (路径, 来源)。

    优先级：显式路径 > 仓库 models/ 下的 <前缀><名> 目录 > HF 缓存快照 > 机器上的共享模型目录。
    找到就完全不碰网络。
    """
    p = Path(model).expanduser()
    if (os.sep in model or model.startswith(".")) and is_ct2_dir(p):
        return p.resolve(), "path"
    names = [f"faster-whisper-{model}", model, f"whisper-{model}"]
    for n in names:
        cand = download_root / n
        if is_ct2_dir(cand):
            return cand.resolve(), "models_dir"
    snap = snapshot_dir(download_root, model)
    if snap:
        return snap.resolve(), "hf_cache"
    for sd in search_dirs():
        for n in names:
            cand = sd / n
            if is_ct2_dir(cand):
                return cand.resolve(), "external"
    return None, ""


def _short_name(d: Path) -> str:
    n = d.name
    for pre in ("models--Systran--faster-whisper-", "faster-whisper-", "whisper-"):
        if n.startswith(pre):
            return n[len(pre):]
    return n


def discover_models(download_root: Path) -> dict[str, dict]:
    """扫出所有本地可用的模型（仓库 models/ + HF 缓存 + 机器共享目录）。"""
    out: dict[str, dict] = {}
    if download_root.is_dir():
        for d in sorted(download_root.iterdir()):
            if d.name.startswith("models--"):
                name = d.name.split("models--" + HF_REPO_PREFIX.replace("/", "--"), 1)[-1]
                snap = snapshot_dir(download_root, name)
                if snap:
                    out[name] = {"path": str(snap), "size_mb": dir_size_mb(snap),
                                 "source": "hf_cache"}
            elif is_ct2_dir(d):
                out[_short_name(d)] = {"path": str(d.resolve()),
                                       "size_mb": dir_size_mb(d), "source": "models_dir"}
    for sd in search_dirs():
        for d in sorted(sd.iterdir()):
            if is_ct2_dir(d):
                name = _short_name(d)
                out.setdefault(name, {"path": str(d.resolve()),
                                      "size_mb": dir_size_mb(d), "source": "external"})
    return out


def env_for_hf(download_root: Path, hf_endpoint: str | None) -> None:
    """把 HF 缓存钉死在仓库内 models/，并关掉遥测/进度条。"""
    root = download_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    os.environ["HF_HOME"] = str(root / "hf")
    os.environ["HF_HUB_CACHE"] = str(root / "hf" / "hub")
    os.environ["HUGGINGFACE_HUB_CACHE"] = str(root / "hf" / "hub")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    if hf_endpoint:
        os.environ["HF_ENDPOINT"] = hf_endpoint


def classify_error(exc: BaseException, model: str) -> dict:
    """把异常翻译成前端/日志能直接用的结构化错误。"""
    msg = f"{type(exc).__name__}: {exc}"
    low = msg.lower()
    hint_dl = (
        "模型没下载成功。检查网络后重试，或改用国内镜像：\n"
        "  HF_ENDPOINT=https://hf-mirror.com ./.venv-asr/bin/python scripts/asr_worker.py "
        f"--audio <音频> --model {model}\n"
        "也可以手动把模型放到 models/（目录名形如 "
        f"models/models--Systran--faster-whisper-{model}）后用 --offline 跑。"
    )
    kind = "unknown"
    hint = ""
    if isinstance(exc, MemoryError) or "out of memory" in low or "alloc" in low:
        kind, hint = "oom", "内存不够：换更小的模型（base/small）或关掉界面重试。"
    elif any(k in low for k in ("offline", "localentrynotfound", "couldn't reach",
                                "connection", "timed out", "timeout", "max retries",
                                "resolve", "ssl", "proxy", "network", "429", "403")):
        kind, hint = "model_download", hint_dl
    elif "model.bin" in low or "no such file" in low or "not a directory" in low:
        kind, hint = "model_missing", hint_dl
    elif "av" in low and ("decode" in low or "invalid" in low or "failed" in low):
        kind, hint = "decode", "音频解码失败：确认文件是 wav/mp3/m4a/flac 且未损坏。"
    return {"kind": kind, "message": msg, "hint": hint}


# ---------------------------------------------------------------- 探测模式

def do_probe(args: argparse.Namespace) -> dict:
    t0 = time.time()
    info: dict = {
        "ok": False, "worker": WORKER_VERSION, "engine": "faster-whisper",
        "python": sys.version.split()[0], "executable": sys.executable,
        "platform": f"{platform.system()}-{platform.machine()}",
        "download_root": str(Path(args.download_root).resolve()),
        "models": discover_models(Path(args.download_root)),
        "search_dirs": [str(p) for p in search_dirs()],
        "default_model": DEFAULT_MODEL,
    }
    try:
        import ctranslate2
        import faster_whisper
        info["engine_version"] = getattr(faster_whisper, "__version__", "?")
        info["ctranslate2_version"] = getattr(ctranslate2, "__version__", "?")
        info["cpu_threads"] = ctranslate2.get_cuda_device_count() and 0 or os.cpu_count()
        info["compute_types"] = ["int8", "float32"]
        info["ok"] = True
        info["reason"] = ""
    except Exception as e:  # noqa: BLE001 - 探测绝不抛栈
        info["reason"] = f"{type(e).__name__}: {e}"
        info["error"] = classify_error(e, args.model)
    info["probe_sec"] = round(time.time() - t0, 3)
    return info


# ---------------------------------------------------------------- 主流程

def do_prefetch(args: argparse.Namespace) -> dict:
    """只把模型下到本地（不转录音频），用于 --fetch-model / 预热。"""
    download_root = Path(args.download_root)
    env_for_hf(download_root, args.hf_endpoint)
    local, where = find_local_model(args.model, download_root)
    cached_before = local is not None
    t0 = time.time()
    try:
        from faster_whisper import WhisperModel
        target = str(local) if cached_before else args.model
        model = WhisperModel(target, device=args.device, compute_type="int8",
                             cpu_threads=args.cpu_threads,
                             download_root=str(download_root),
                             local_files_only=cached_before or args.offline)
        del model
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "engine": "faster-whisper", "model": args.model,
                "error": classify_error(e, args.model)}
    load_sec = round(time.time() - t0, 2)
    snap = local or snapshot_dir(download_root, args.model)
    return {"ok": True, "model": args.model, "model_cached_before": cached_before,
            "model_path": str(snap) if snap else None,
            "model_size_mb": dir_size_mb(snap) if snap else None,
            "model_source": where or "download",
            "load_sec": load_sec,
            "download_sec": load_sec if not cached_before else 0.0,
            "peak_rss_mb": peak_rss_mb()}


def run(args: argparse.Namespace) -> dict:
    download_root = Path(args.download_root)
    env_for_hf(download_root, args.hf_endpoint)

    t_all = time.time()
    audio = Path(args.audio)
    if not audio.is_file():
        return {"ok": False, "engine": "faster-whisper",
                "error": {"kind": "audio_missing", "message": f"音频不存在：{audio}",
                          "hint": "检查路径，或先确认录音文件已生成。"}}

    snap, model_source = find_local_model(args.model, download_root)
    model_cached = snap is not None
    if args.offline and not model_cached:
        return {"ok": False, "engine": "faster-whisper",
                "error": {"kind": "model_missing",
                          "message": f"--offline 但模型 {args.model} 不在 {download_root}",
                          "hint": "先联网跑一次下载模型，或改用 --model base/small。"}}

    log(f"模型 {args.model}（本地：{model_cached} {model_source}），音频 {audio.name}")
    t0 = time.time()
    try:
        from faster_whisper import WhisperModel  # 延迟导入：probe 失败也能给出清晰错误
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "engine": "faster-whisper",
                "error": classify_error(e, args.model)}

    # 模型：本地有就直接吃目录（彻底不走 hub / 不联网）；没有才下载到 models/
    compute_types = [args.compute_type] if args.compute_type else ["int8", "float32"]
    model = None
    used_compute = compute_types[0]
    last_err: Exception | None = None
    for ct in compute_types:
        target = str(snap) if model_cached else args.model
        try:
            model = WhisperModel(
                target,
                device=args.device,
                compute_type=ct,
                cpu_threads=args.cpu_threads,
                num_workers=1,
                download_root=str(download_root),
                local_files_only=model_cached or args.offline,
            )
            used_compute = ct
            last_err = None
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
            log(f"compute_type={ct} 加载失败：{type(e).__name__}: {e}")
    if model is None:
        err = classify_error(last_err or RuntimeError("模型加载失败"), args.model)
        return {"ok": False, "engine": "faster-whisper", "model": args.model,
                "model_cached": model_cached,
        "model_source": model_source, "error": err}

    load_sec = round(time.time() - t0, 2)
    if not model_cached:                       # 首次 = 下载 + 加载
        snap = snapshot_dir(download_root, args.model)
        model_source = "download"
    log(f"模型就绪（{load_sec}s，compute={used_compute}）")

    lang = None if args.language in ("", "auto", "None") else args.language
    vad_params = ({"min_silence_duration_ms": args.vad_min_silence,
                   "speech_pad_ms": args.vad_pad,
                   "threshold": args.vad_threshold}
                  if not args.no_vad else None)

    t1 = time.time()
    seg_iter, info = model.transcribe(
        str(audio),
        language=lang,
        task="transcribe",
        beam_size=args.beam_size,
        word_timestamps=True,
        condition_on_previous_text=False,   # 口播长句：防"复读"幻觉
        temperature=[0.0, 0.2, 0.4],
        vad_filter=not args.no_vad,
        vad_parameters=vad_params,
        initial_prompt=args.prompt or None,
        without_timestamps=False,
        hallucination_silence_threshold=args.hallucination_silence or None,
    )
    segments = []
    words = []
    for seg in seg_iter:                       # generator：真正干活在这里
        segments.append({"id": seg.id, "start": round(seg.start, 3),
                         "end": round(seg.end, 3), "text": seg.text.strip(),
                         "no_speech_prob": round(float(getattr(seg, "no_speech_prob", 0.0)), 4)})
        for w in (seg.words or []):
            txt = (w.word or "").strip()
            if not txt:
                continue
            words.append({"text": txt,
                          "start": round(float(w.start), 3),
                          "end": round(float(w.end), 3),
                          "probability": round(float(getattr(w, "probability", 0.0)), 4)})
    run_sec = time.time() - t1

    snap_info: dict = {"ok": False, "reason": "disabled"}
    if words and not args.no_snap:
        t2 = time.time()
        words, snap_info = snap_word_times(words, audio)
        snap_info["sec"] = round(time.time() - t2, 2)

    duration = float(getattr(info, "duration", 0.0) or 0.0)
    if duration <= 0 and words:
        duration = max(w["end"] for w in words)
    rtf = round(duration / run_sec, 2) if run_sec > 0 and duration > 0 else 0.0

    text = "".join(w["text"] for w in words)
    result = {
        "ok": True,
        "worker": WORKER_VERSION,
        "engine": "faster-whisper",
        "engine_version": _mod_version("faster_whisper"),
        "model": args.model,
        "model_path": str(snap) if snap else None,
        "model_cached": model_cached,
        "model_source": model_source,
        "model_size_mb": dir_size_mb(snap) if snap else None,
        "device": args.device,
        "compute_type": used_compute,
        "language": getattr(info, "language", None),
        "language_probability": round(float(getattr(info, "language_probability", 0.0) or 0.0), 4),
        "duration": round(duration, 3),
        "duration_after_vad": round(float(getattr(info, "duration_after_vad", 0.0) or 0.0), 3),
        "text": text,
        "words": words,
        "segments": segments,
        "stats": {
            "load_sec": load_sec,
            "download_sec": load_sec if not model_cached else 0.0,
            "transcribe_sec": round(run_sec, 2),
            "total_sec": round(time.time() - t_all, 2),
            "realtime_factor": rtf,           # 倍数实时（audio_sec / compute_sec）
            "peak_rss_mb": peak_rss_mb(),
            "cpu_threads": args.cpu_threads,
            "vad": not args.no_vad,
            "snap": snap_info,
            "n_words": len(words),
            "n_segments": len(segments),
        },
    }
    return result


# ---------------------------------------------------------------- 词边界精修
#
# 为什么要这一步：whisper 的 word timestamps 在"长静音之后的第一个词"上会带上静音
# —— 实测 large-v3 在这条 31s 样带上，句首词最多早了 1.32s（整词落在静音里），
# 次句首词也被"按比例铺开"带偏 0.3~0.5s。这会直接毁掉句子时间轴（字幕早出、卡点歪）。
# 修法很朴素：拿音频能量包络，把每个词的起点吸附到"该词附近第一帧有声"、
# 终点吸附到"最后一帧有声"。只往前吸（不往后拉），并且绝不越过相邻词。

def snap_word_times(words: list[dict], audio_path: Path, *,
                    sr: int = 16000, win_ms: int = 10,
                    max_shift: float = 0.9, min_shift_gate: float = 0.025) -> tuple[list[dict], dict]:
    import numpy as np
    try:
        from faster_whisper.audio import decode_audio
        pcm = decode_audio(str(audio_path), sampling_rate=sr)
    except Exception as e:  # noqa: BLE001 - 精修失败不影响主结果
        return words, {"ok": False, "reason": f"{type(e).__name__}: {e}", "moved": 0}
    win = max(1, int(sr * win_ms / 1000))
    nf = len(pcm) // win
    if nf < 10 or not words:
        return words, {"ok": False, "reason": "音频太短", "moved": 0}
    frame = pcm[: nf * win].astype(np.float32).reshape(nf, win)
    env = np.sqrt(np.mean(frame * frame, axis=1))
    floor = float(np.percentile(env, 10))
    mid = float(np.percentile(env, 50))
    thr = max(floor * 3.0, mid * 0.06, 1e-4)
    voiced = env > thr
    step = win / sr

    def first_voiced(t0: float, t1: float) -> float | None:
        f0 = max(0, int(t0 / step))
        f1 = min(nf, int(t1 / step) + 1)
        if f1 <= f0:
            return None
        idx = np.flatnonzero(voiced[f0:f1])
        return None if idx.size == 0 else (f0 + int(idx[0])) * step

    def last_voiced(t0: float, t1: float) -> float | None:
        f0 = max(0, int(t0 / step))
        f1 = min(nf, int(t1 / step) + 1)
        if f1 <= f0:
            return None
        idx = np.flatnonzero(voiced[f0:f1])
        return None if idx.size == 0 else (f0 + int(idx[-1]) + 1) * step

    def _silent_runs(t0: float, t1: float) -> list[tuple[float, float]]:
        """[t0,t1] 里的静音段（帧级）。"""
        f0 = max(0, int(t0 / step))
        f1 = min(nf, int(t1 / step) + 1)
        runs: list[tuple[float, float]] = []
        cur = None
        for f in range(f0, f1):
            if not voiced[f]:
                cur = f if cur is None else cur
            elif cur is not None:
                runs.append((cur * step, f * step))
                cur = None
        if cur is not None:
            runs.append((cur * step, f1 * step))
        return runs

    def _voiced_frac(t0: float, t1: float) -> float:
        f0 = max(0, int(t0 / step))
        f1 = min(nf, int(t1 / step) + 1)
        if f1 <= f0:
            return 0.0
        return float(np.count_nonzero(voiced[f0:f1])) / (f1 - f0)

    out: list[dict] = []
    moved_start = moved_end = dropped = relocated = 0
    prev_end = 0.0
    for i, w in enumerate(words):
        ost = float(w["start"])
        oen = float(w["end"])
        nxt = float(words[i + 1]["start"]) if i + 1 < len(words) else None
        st, en = ost, oen
        # A) 词尾落在静音里（whisper 长静音后的首词常见：整词顶着静音、甚至落在静音中间）
        #    → 挪到它后面第一个发声起点；找不到就退到词尾（=下一个词的开口附近）
        ve = last_voiced(max(0.0, ost), oen)
        frac = _voiced_frac(ost, oen)
        if (ve is None and oen - ost > 0.05) or (ve is not None and oen - ve > 0.10 and frac < 0.85):
            t_hi = min(nxt, oen + 3.0) if nxt is not None else (oen + max_shift)
            search_from = max(0.0, min(oen, ve)) if ve is not None else ost
            land = first_voiced(search_from, t_hi)
            if land is not None and land > ost + min_shift_gate:
                st = max(prev_end, land - 0.02)
                en = max(st + 0.01, min(nxt if nxt is not None else st + 0.15, st + 1.2))
                relocated += 1
            else:
                st, en = max(prev_end, oen), max(prev_end, oen) + 0.01
                dropped += 1
        elif (_holes := [h for h in _silent_runs(ost, oen) if h[1] - h[0] >= 0.12]) \
                and oen - _holes[-1][1] < 0.30 and _holes[-1][1] > ost + 0.02:
            # B) 词内部有大静音洞、语音只在后半段 → 起点后移到洞之后
            #    （典型：whisper 把前一句的静音尾巴 + 本词开头塞进同一个词）
            st = max(prev_end, _holes[-1][1])
            moved_start += 1
        else:
            # B) 起点：只往前吸（吸到该词附近第一帧有声），不越过下一个词的开口
            hi = st + max_shift
            if nxt is not None:
                hi = min(hi, max(nxt, st + 0.05))
            onset = first_voiced(st, hi)
            if onset is not None and onset > st + min_shift_gate and onset < en:
                st = max(prev_end, min(onset - 0.02, en - 0.02))
                moved_start += 1
            st = max(st, prev_end)
            # C) 终点：吸回最后一帧有声
            off = last_voiced(max(st, en - max_shift), en + 0.2)
            if off is not None:
                off2 = min(off, en + 0.2)
                if off2 < en - min_shift_gate:
                    moved_end += 1
                en = max(st + 0.01, off2)
        en = max(en, st + 0.01)
        if nxt is not None:
            en = min(en, max(st + 0.01, nxt))
        out.append({**w, "start": round(st, 3), "end": round(en, 3)})
        prev_end = en
    return out, {"ok": True, "moved_start": moved_start, "moved_end": moved_end,
                 "silent_words": dropped, "relocated": relocated, "threshold": round(thr, 5),
                 "noise_floor": round(floor, 5)}


def _mod_version(name: str) -> str | None:
    try:
        mod = __import__(name)
        return getattr(mod, "__version__", None)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- CLI

def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="口播工坊 ASR worker（.venv-asr / py3.11）")
    p.add_argument("--audio", help="音频文件（wav/mp3/m4a/flac，任意采样率）")
    p.add_argument("--model", default=DEFAULT_MODEL,
                   help="模型：tiny/base/small/medium/large-v3（默认 small）")
    p.add_argument("--language", default="zh", help="语言，zh/en/auto（默认 zh）")
    p.add_argument("--json-out", default=None, help="结果 JSON 写到哪（缺省只走 stdout）")
    p.add_argument("--download-root", default=str(DEFAULT_MODELS),
                   help="模型缓存目录（默认 <repo>/models）")
    p.add_argument("--device", default="cpu", help="cpu/cuda/auto（默认 cpu）")
    p.add_argument("--compute-type", default=None, help="int8/float32/int8_float32…（默认自动）")
    p.add_argument("--cpu-threads", type=int, default=min(8, os.cpu_count() or 4))
    p.add_argument("--beam-size", type=int, default=5)
    p.add_argument("--no-vad", action="store_true", help="关掉 VAD 过滤")
    p.add_argument("--no-snap", action="store_true",
                   help="关掉「按能量把词边界吸到发声点」的精修")
    # 默认值经过实测：speech_pad 200ms 会把词首塞进上一段静音（句首误差 +300ms 级）；
    # 调到 0 / 300ms 后句级 P90 从 263ms 降到 139ms，同时口癖还能被单独识别出来。
    p.add_argument("--vad-min-silence", type=int, default=300)
    p.add_argument("--vad-pad", type=int, default=0)
    p.add_argument("--vad-threshold", type=float, default=0.5)
    p.add_argument("--hallucination-silence", type=float, default=2.0,
                   help="长静音后丢弃重复幻觉（秒，0 关闭）")
    p.add_argument("--prompt", default="", help="initial_prompt（可给专有名词提升识别）")
    p.add_argument("--hf-endpoint", default=os.environ.get("HF_ENDPOINT") or None,
                   help="HF 镜像，如 https://hf-mirror.com")
    p.add_argument("--offline", action="store_true",
                   help="只用本地缓存模型，缓存缺失直接报错（保证零网络）")
    p.add_argument("--probe", action="store_true", help="只探测环境，输出 JSON")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_argparser().parse_args(argv)
    try:
        result = do_probe(args) if args.probe else run(args)
    except KeyboardInterrupt:
        result = {"ok": False, "error": {"kind": "interrupted", "message": "被中断", "hint": ""}}
    except Exception as e:  # noqa: BLE001 - 绝不把栈丢给主环境
        traceback.print_exc(file=sys.stderr)
        result = {"ok": False, "engine": "faster-whisper",
                  "error": classify_error(e, args.model)}
    payload = json.dumps(result, ensure_ascii=False)
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload, encoding="utf-8")
    print(payload, flush=True)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
