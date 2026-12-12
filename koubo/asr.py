"""口播工坊 · ASR：把「用户自己的录音」变成精确的句/词级时间轴。

背景：edge-tts 自带 WordBoundary 词级时间戳；但用户自己的录音（真人 / 数字人原声）
没有。以前只能按字数比例估时间轴（`tts._attach_recorded`），字幕和画面卡点都是歪的。
本模块把录音变成一等公民：

    transcribe()  → 独立 venv 里的 faster-whisper 出词级时间（子进程隔离）
    align()       → 用已知稿件做字符级对齐，把稿件每句话映射到录音时间轴

设计约束（很重要，改之前先读）：
  * 主环境是 Python 3.15，**装不了** faster-whisper（`av` 无 3.15 wheel）。
    所以重依赖全部关在 `./.venv-asr`（Python 3.11）里，本模块只用标准库
    （+ 自检时用主环境已有的 numpy），通过 subprocess 调 `scripts/asr_worker.py`。
  * 缺 venv / 超时 / 模型下载失败 → 返回结构化错误字典，**不抛栈**，让上层能降级。
  * 模型缓存在仓库内 `models/`（不写用户 home）；已缓存时零网络请求。

对外接口（pipeline 就按这个接线）：
    available() -> dict
    transcribe(audio, *, model="small", language="zh", cache_dir=None) -> dict
    align(script, words, *, duration=None) -> list[dict]
    to_lines(script_lines, asr_words, duration) -> list[dict]

命令行：
    ./.venv/bin/python -m koubo.asr --init                 # 建 .venv-asr + 装依赖
    ./.venv/bin/python -m koubo.asr --status               # 环境/模型状态
    ./.venv/bin/python -m koubo.asr --fetch-model small    # 提前下模型
    ./.venv/bin/python -m koubo.asr --compare-models base,small  # 多模型对照
    ./.venv/bin/python -m koubo.asr --selftest             # 端到端自检 + 误差表
"""
from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import shutil
import string
import socket
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

# ---------------------------------------------------------------- 常量

REPO = Path(__file__).resolve().parent.parent
VENV_DIR = REPO / ".venv-asr"
VENV_PY = VENV_DIR / "bin" / "python"
WORKER = REPO / "scripts" / "asr_worker.py"
MODELS = Path(os.environ.get("KOUBO_MODELS") or (REPO / "models"))
DEFAULT_CACHE = REPO / "projects" / "_asr_cache"
DEFAULT_MODEL = os.environ.get("KOUBO_ASR_MODEL", "small")
DEFAULT_TIMEOUT = float(os.environ.get("KOUBO_ASR_TIMEOUT", "1800"))
CACHE_VERSION = "1"          # 对齐/识别逻辑变了就 +1，旧缓存自动失效

SETUP_HINT = (
    "ASR 需要独立的 Python 3.11 环境（主环境 3.15 装不了 faster-whisper）。\n"
    "一条命令开张：  ./.venv/bin/python -m koubo.asr --init\n"
    "手动等价于：\n"
    "  /opt/homebrew/bin/python3.11 -m venv .venv-asr\n"
    "  ./.venv-asr/bin/pip install faster-whisper\n"
)
MIRROR_HINT = (
    "下载慢 / 连不上 HuggingFace 时用镜像（国内实测可用）：\n"
    "  HF_ENDPOINT=https://hf-mirror.com ./.venv/bin/python -m koubo.asr --fetch-model small\n"
    "或在 pipeline 侧设同名的 HF_ENDPOINT 环境变量后重跑。\n"
    "模型已在本机时不会再联网（worker 直接吃 models/ 下的本地快照目录）。"
)


def _log(msg: str) -> None:
    if os.environ.get("KOUBO_ASR_DEBUG"):
        print(f"[koubo.asr] {msg}", file=sys.stderr, flush=True)


def _err(kind: str, message: str, hint: str = "") -> dict:
    """统一的失败返回（永远不抛栈给上层）。"""
    return {"kind": kind, "message": message, "hint": hint}


# ---------------------------------------------------------------- 环境探测

_AVAIL_CACHE: dict | None = None
_AVAIL_DISK = MODELS / ".avail.json"        # 跨进程复用探测结果（import 要 ~20s）
_AVAIL_TTL = 6 * 3600


def _avail_token() -> dict:
    """探测结果的失效依据：venv python / worker / 模型目录的 mtime。"""
    def mt(p: Path) -> int:
        try:
            return p.stat().st_mtime_ns
        except OSError:
            return 0
    return {"venv": mt(VENV_PY), "worker": mt(WORKER), "models": mt(MODELS / "hf")}


def _avail_disk_get() -> dict | None:
    try:
        raw = json.loads(_AVAIL_DISK.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if time.time() - float(raw.get("at") or 0) > _AVAIL_TTL:
        return None
    if raw.get("token") != _avail_token():
        return None
    data = raw.get("data")
    return data if isinstance(data, dict) else None


def _avail_disk_put(data: dict) -> None:
    try:
        _AVAIL_DISK.parent.mkdir(parents=True, exist_ok=True)
        _AVAIL_DISK.write_text(json.dumps(
            {"at": time.time(), "token": _avail_token(), "data": data},
            ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _find_py311() -> str | None:
    for c in (os.environ.get("KOUBO_PY311"), "/opt/homebrew/bin/python3.11",
              "/usr/local/bin/python3.11", "/usr/bin/python3.11"):
        if c and Path(c).is_file():
            return c
    for name in ("python3.11", "python3.12", "python3.13"):
        p = shutil.which(name)
        if p:
            return p
    return None


def available(*, refresh: bool = False, probe_timeout: float = 120.0) -> dict:
    """ASR 能不能用？返回 {ok, engine, model, reason, venv, ...}，永不抛异常。

    结果在进程内缓存（探测要 ~20s，因为要 import ctranslate2/onnxruntime）。
    """
    global _AVAIL_CACHE
    if _AVAIL_CACHE is not None and not refresh:
        return dict(_AVAIL_CACHE)
    if not refresh:
        disk = _avail_disk_get()
        if disk is not None:
            _AVAIL_CACHE = disk
            return dict(disk)

    info: dict = {
        "ok": False, "engine": "faster-whisper", "model": DEFAULT_MODEL,
        "reason": "", "venv": str(VENV_PY), "venv_dir": str(VENV_DIR),
        "worker": str(WORKER), "models": {}, "model_ready": False,
        "version": None, "hint": "",
    }
    if not VENV_PY.is_file():
        info["reason"] = "没有 .venv-asr（Python 3.11 独立环境）"
        info["hint"] = SETUP_HINT
        _AVAIL_CACHE = info
        _avail_disk_put(info)
        return dict(info)
    if not WORKER.is_file():
        info["reason"] = f"缺少 worker 脚本：{WORKER}"
        info["hint"] = "确认 scripts/asr_worker.py 存在（它必须和 koubo/asr.py 一起部署）。"
        _AVAIL_CACHE = info
        _avail_disk_put(info)
        return dict(info)

    try:
        cp = subprocess.run(
            [str(VENV_PY), str(WORKER), "--probe", "--download-root", str(MODELS)],
            capture_output=True, text=True, timeout=probe_timeout, check=False)
        out = _extract_json(cp.stdout) or {}
    except subprocess.TimeoutExpired:
        info["reason"] = f"探测超时（>{probe_timeout:.0f}s）"
        info["hint"] = "首次 import 会慢一点；再试一次或看 .venv-asr 是否被 Rosetta 拖慢。"
        _AVAIL_CACHE = info
        _avail_disk_put(info)
        return dict(info)
    except Exception as e:  # noqa: BLE001
        info["reason"] = f"探测失败：{type(e).__name__}: {e}"
        info["hint"] = SETUP_HINT
        _AVAIL_CACHE = info
        _avail_disk_put(info)
        return dict(info)

    if not out.get("ok"):
        info["reason"] = out.get("reason") or "worker 探测失败"
        info["hint"] = ((out.get("error") or {}).get("hint") or "") + SETUP_HINT
        _AVAIL_CACHE = info
        _avail_disk_put(info)
        return dict(info)

    info.update({
        "ok": True,
        "version": out.get("engine_version"),
        "ctranslate2": out.get("ctranslate2_version"),
        "python": out.get("python"),
        "platform": out.get("platform"),
        "models": out.get("models") or {},
        "model_ready": DEFAULT_MODEL in (out.get("models") or {}),
    })
    if not info["model_ready"]:
        info["hint"] = (f"模型 {DEFAULT_MODEL} 还没下载：首次 transcribe() 会自动下到 {MODELS}。\n"
                        + MIRROR_HINT)
    _AVAIL_CACHE = info
    _avail_disk_put(info)
    return dict(info)


def _extract_json(text: str) -> dict | None:
    """从 stdout 里取最后一个 JSON 对象（容忍前面的噪声行）。"""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except Exception:  # noqa: BLE001
                continue
    return None


# ---------------------------------------------------------------- 环境安装

def init_env(python: str | None = None, *, force: bool = False,
             on_log=None) -> dict:
    """建 .venv-asr 并装 faster-whisper（幂等；已有就只补依赖）。"""
    def say(msg: str) -> None:
        print(msg, flush=True)
        if on_log:
            on_log(msg)

    if VENV_PY.is_file() and not force:
        say(f"· .venv-asr 已存在：{VENV_PY}")
    else:
        py = python or _find_py311()
        if not py:
            return {"ok": False, "error": _err(
                "no_python311",
                "本机找不到 Python 3.11+（主环境 3.15 装不了 faster-whisper）",
                "brew install python@3.11 之后再跑 ./.venv/bin/python -m koubo.asr --init")}
        say(f"· 用 {py} 创建 {VENV_DIR}")
        cp = subprocess.run([py, "-m", "venv", str(VENV_DIR)], capture_output=True, text=True)
        if cp.returncode != 0:
            return {"ok": False, "error": _err("venv_failed", cp.stderr[-800:],
                                               "检查磁盘权限；或手动创建后重试。")}
    say("· 安装 faster-whisper（约 60MB 依赖，首次 1~3 分钟）")
    cp = subprocess.run([str(VENV_PY), "-m", "pip", "install", "-q", "--upgrade", "pip"],
                        capture_output=True, text=True)
    cp = subprocess.run([str(VENV_PY), "-m", "pip", "install", "-q", "faster-whisper"],
                        capture_output=True, text=True)
    if cp.returncode != 0:
        return {"ok": False, "error": _err("pip_failed", (cp.stderr or cp.stdout)[-1200:],
                                           "可能是网络问题；换 pip 源或用 HF 镜像。")}
    say("· 完成")
    return {"ok": True, "venv": str(VENV_PY), "python": str(VENV_PY)}


def fetch_model(model: str = DEFAULT_MODEL, *, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """提前把模型下到 models/（powered by worker --prefetch）。"""
    if not VENV_PY.is_file():
        return {"ok": False, "error": _err("no_venv", "没有 .venv-asr", SETUP_HINT)}
    cmd = [str(VENV_PY), str(WORKER), "--prefetch", "--model", model,
           "--download-root", str(MODELS)]
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": _err("timeout", f"下载超时（>{timeout:.0f}s）", MIRROR_HINT)}
    out = _extract_json(cp.stdout) or {}
    if not out.get("ok"):
        err = out.get("error") or _err("unknown", (cp.stderr or "")[-600:], MIRROR_HINT)
        return {"ok": False, "error": err}
    return {"ok": True, **{k: out.get(k) for k in
                           ("model", "model_path", "model_size_mb", "download_sec", "load_sec")}}


# ---------------------------------------------------------------- 识别（子进程）

def _sha256(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _worker_fingerprint() -> str:
    """worker 脚本改了就自动换缓存（词边界精修策略变了，时间轴也跟着变）。"""
    try:
        return str(int(WORKER.stat().st_mtime))
    except OSError:
        return "0"


def _cache_path(audio: Path, model: str, language: str, cache_dir: Path) -> Path:
    key = (f"{_sha256(audio)[:24]}_{audio.stat().st_mtime_ns}_{model}_{language}"
           f"_v{CACHE_VERSION}_w{_worker_fingerprint()}")
    return cache_dir / "asr" / f"asr_{key}.json"


def _hf_host() -> str:
    return "hf-mirror.com" if "hf-mirror" in (os.environ.get("HF_ENDPOINT") or "") else "huggingface.co"


def _hf_reachable(timeout: float = 4.0) -> bool:
    """模型缺失时先花几秒确认能不能下载 —— 断网时立刻报错，别让上层干等半小时。"""
    try:
        with socket.create_connection((_hf_host(), 443), timeout=timeout):
            return True
    except OSError:
        return False


def transcribe(audio: str, *, model: str = "small", language: str = "zh",
               cache_dir: str | None = None, force: bool = False,
               timeout: float | None = None) -> dict:
    """录音 → 词级时间轴。同一个音频（sha256+mtime+model）命中缓存直接返回。

    成功：{"ok":True, "words":[{text,start,end}...], "text":str, "duration":float,
           "engine":"faster-whisper", "model":..., "cached":bool, "stats":{...}}
    失败：{"ok":False, "words":[], "text":"", "duration":0.0, "error":{kind,message,hint}}
    """
    empty = {"ok": False, "words": [], "text": "", "duration": 0.0,
             "engine": "faster-whisper", "model": model}
    src = Path(audio)
    if not src.is_file():
        return {**empty, "error": _err("audio_missing", f"音频不存在：{audio}",
                                       "确认录音文件路径；wav/mp3/m4a/flac 都支持。")}
    if not VENV_PY.is_file():
        return {**empty, "error": _err("no_venv", "没有 .venv-asr（Python 3.11 环境）", SETUP_HINT)}

    cdir = Path(cache_dir) if cache_dir else DEFAULT_CACHE
    cpath = _cache_path(src, model, language or "auto", cdir)
    if cpath.is_file() and not force:
        try:
            cached = json.loads(cpath.read_text(encoding="utf-8"))
            if cached.get("ok"):
                cached["cached"] = True
                cached["stats"] = {**(cached.get("stats") or {}), "cache_hit": True}
                _log(f"缓存命中 {cpath.name}")
                return cached
        except Exception:  # noqa: BLE001 - 缓存坏了就重跑
            _log(f"缓存损坏，忽略：{cpath}")

    # 模型不在本地 + 网络不通 → 立刻结构化报错（否则 subprocess 会干等到超时）
    # 只用已有的探测结果（内存/磁盘缓存），不为了这个检查去跑 20s 的 --probe
    probe = _AVAIL_CACHE or _avail_disk_get() or {}
    local_models = probe.get("models") or {}
    if local_models and model not in local_models and not os.environ.get("KOUBO_ASR_OFFLINE"):
        if not _hf_reachable():
            return {**empty, "error": _err(
                "model_download",
                f"模型 {model} 不在本地，且连不上 {_hf_host()}（无法下载）",
                f"联网后先跑一次：./.venv/bin/python -m koubo.asr --fetch-model {model}\n"
                f"本机已有模型：{', '.join(local_models) or '（无）'}，"
                f"也可把 opts.asr_model 设成其中之一先用。" + "\n" + MIRROR_HINT)}

    out_json = cdir / "asr" / f".tmp_{os.getpid()}_{int(time.time())}.json"
    out_json.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(VENV_PY), str(WORKER), "--audio", str(src.resolve()),
           "--model", model, "--language", language or "auto",
           "--download-root", str(MODELS), "--json-out", str(out_json)]
    if os.environ.get("KOUBO_ASR_OFFLINE") in ("1", "true", "yes"):
        cmd.append("--offline")
    env = dict(os.environ)
    env.pop("KOUBO_ASR_DEBUG", None)
    t0 = time.time()
    _log(f"跑 worker：{model} / {src.name}")
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True,
                            timeout=timeout or DEFAULT_TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        try:
            out_json.unlink()
        except OSError:
            pass
        return {**empty, "error": _err(
            "timeout", f"识别超时（>{float(timeout or DEFAULT_TIMEOUT):.1f}s）",
            "长录音可以调大 KOUBO_ASR_TIMEOUT；或用更小的模型（base/small）。")}
    except Exception as e:  # noqa: BLE001
        return {**empty, "error": _err("spawn_failed", f"启动 worker 失败：{e}", SETUP_HINT)}
    elapsed = round(time.time() - t0, 2)

    raw = _extract_json(out_json.read_text(encoding="utf-8")) if out_json.is_file() else None
    if raw is None:
        raw = _extract_json(cp.stdout)
    try:
        out_json.unlink()
    except OSError:
        pass
    if raw is None:
        tail = (cp.stderr or cp.stdout or "")[-700:]
        return {**empty, "error": _err(
            "worker_crash", f"worker 没有吐出 JSON（退出码 {cp.returncode}）", tail)}

    if not raw.get("ok"):
        err = raw.get("error") or {}
        msg = err.get("message") or f"worker 失败（退出码 {cp.returncode}）"
        hint = err.get("hint") or ""
        if err.get("kind") in ("model_download", "model_missing", "unknown"):
            hint = (hint + "\n" + MIRROR_HINT).strip()
        return {**empty, "error": _err(err.get("kind") or "worker_error", msg, hint)}

    result = {
        "ok": True,
        "words": [{"text": w.get("text", ""), "start": float(w.get("start") or 0.0),
                   "end": float(w.get("end") or 0.0)}
                  for w in (raw.get("words") or []) if (w.get("text") or "").strip()],
        "text": raw.get("text") or "",
        "duration": float(raw.get("duration") or 0.0),
        "engine": raw.get("engine") or "faster-whisper",
        "model": raw.get("model") or model,
        "language": raw.get("language"),
        "language_probability": raw.get("language_probability"),
        "cached": False,
        "stats": {**(raw.get("stats") or {}), "subprocess_wall_sec": elapsed,
                  "cache_hit": False},
        "segments": raw.get("segments") or [],
        "model_path": raw.get("model_path"),
        "model_size_mb": raw.get("model_size_mb"),
    }
    try:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        cpath.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as e:  # 缓存写不了不影响主流程
        _log(f"写缓存失败：{e}")
    return result


# ================================================================ 对齐
#
# 思路（forced alignment，纯规则、可解释、零依赖）：
#   1. 归一化：只保留"发音上有意义"的字符，并把容易互错的东西折叠到同一符号
#      （全角→半角 NFKC、英文小写、阿拉伯数字→中文数字、她/它→他、得/地→的、两→二）。
#      归一化是逐字符 1:1 映射（极少数 NFKC 展开除外），所以能反查回原字符。
#   2. 字符级对齐：difflib.SequenceMatcher 在"稿件字符流"和"ASR 字符流"上跑。
#      equal 块逐字配对；replace 块（同音错字）按位置 zip 也当锚点。
#   3. 锚点 → 时间：锚点落在 ASR 的哪个词上，就用那个词的 [start,end]，词内多字按比例分。
#   4. 漏字/错字：没有锚点的稿件字符在左右锚点之间线性插值（单调）。
#   5. 句子时间 = 该句首/末词的词边界；整段再走一遍单调化，
#      保证 lines[i].end <= lines[i+1].start，并且首尾尽量贴住音频边界。
#
# 为什么不用 DTW/强制对齐库：中文口播的"错字/漏字/多字"是离散的，
# 字符级 LCS（SequenceMatcher 基于最长匹配块）正好吃这类噪声；
# 真·强制对齐（torchaudio MMS/whisperX）要多装 1.5GB 依赖，收益不成正比。

_DROP = set(string.punctuation) | set(
    "，。！？；：、·…—－～《》〈〉「」『』【】〔〕（）［］｛｝“”‘’　 "
    "－–‒―‐‑⁄")
_FOLD = {"她": "他", "它": "他", "祂": "他", "牠": "他",
         "得": "的", "地": "的", "您": "你",
         "两": "二", "〇": "零"}
_DIGITS = "0123456789"
_CN_DIGITS = "零一二三四五六七八九"
_SENT_END = set("。！？!?；;…\n")


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return (0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF
            or 0xF900 <= o <= 0xFAFF or 0x3040 <= o <= 0x30FF
            or 0x20000 <= o <= 0x2FA1F)


def canon_char(ch: str) -> str:
    """单字符 → 归一化后的字符串（""=丢弃；极少数会展开成多个字符）。"""
    out = []
    for c in unicodedata.normalize("NFKC", ch):
        if c in _DROP or c.isspace():
            continue
        if _is_cjk(c):
            out.append(_FOLD.get(c, c))
        elif c in _DIGITS:
            out.append(_CN_DIGITS[_DIGITS.index(c)])
        elif c.isalnum():
            out.append(c.lower())
        elif 0xFF10 <= ord(c) <= 0xFF19:      # 兜底：全角数字
            out.append(_CN_DIGITS[ord(c) - 0xFF10])
    return "".join(out)


def canon_text(text: str) -> str:
    """整段文本的归一化形式（CER 计算 / 调试用）。"""
    return "".join(canon_char(c) for c in (text or ""))


def split_script(text: str) -> list[str]:
    """把一整段稿子切成句子（换行 + 中英文句末标点）。"""
    out: list[str] = []
    for raw in (text or "").replace("\r\n", "\n").split("\n"):
        buf = ""
        for ch in raw:
            buf += ch
            if ch in _SENT_END:
                if buf.strip():
                    out.append(buf.strip())
                buf = ""
        if buf.strip():
            out.append(buf.strip())
    return out


def _round(x: float) -> float:
    return round(float(x), 3)


class _LineChars:
    """一句话里"保住"的字符（去掉标点/空白后的原字符）。"""
    __slots__ = ("line", "chars")

    def __init__(self, line: int, chars: list[str]):
        self.line = line
        self.chars = chars


def _prepare(script_lines: list[str], words: list[dict]):
    """构建两侧归一化字符流 + 反查表。"""
    # ---- 稿件侧：flat 顺序 = (line, kept_idx)
    s_norm: list[str] = []
    s_key: list[tuple[int, int]] = []          # canon idx → (line, kept idx)
    line_chars: list[list[str]] = []
    for li, text in enumerate(script_lines):
        kept: list[str] = []
        for ch in text:
            cc = canon_char(ch)
            if not cc:
                continue
            k = len(kept)
            kept.append(ch)
            for c in cc:
                s_norm.append(c)
                s_key.append((li, k))
        line_chars.append(kept)

    # ---- ASR 侧：flat 顺序 = (word idx, rank in word)
    a_norm: list[str] = []
    a_key: list[tuple[int, int]] = []
    word_canon: list[str] = []
    for wi, w in enumerate(words):
        cc = canon_text(str(w.get("text") or ""))
        word_canon.append(cc)
        for r, c in enumerate(cc):
            a_norm.append(c)
            a_key.append((wi, r))
    return "".join(s_norm), s_key, line_chars, "".join(a_norm), a_key, word_canon


def _match_pairs(a: str, b: str) -> list[tuple[int, int]]:
    """字符级 LCS 配对（a=稿件, b=ASR），返回 [(i,j)] 单调递增。"""
    if not a or not b:
        return []
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    pairs: list[tuple[int, int]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            pairs.extend((i1 + k, j1 + k) for k in range(i2 - i1))
        elif tag == "replace":
            # 同音/形近错字：按位置硬配，能给"整块都错了但仍在该处"的段落拿到锚点
            n = min(i2 - i1, j2 - j1)
            pairs.extend((i1 + k, j1 + k) for k in range(n))
    return pairs


def align(script: str | list[str], words: list[dict], *, duration: float | None = None,
          tail_pad: float = 0.10, lead_in: float = 0.0,
          min_line_dur: float = 0.28) -> list[dict]:
    """稿件 × ASR 词序列 → 句级时间轴。

    参数：
      script    稿件（str 会按换行/句末标点切句；list 视为已切好的句子）
      words     transcribe() 的 words：[{"text","start","end"}, ...]（可含错字/口癖）
      duration  音频总长（秒）；None 时用最后一个词的时间
      tail_pad  句尾给字幕留的一点余量（会保证 lines[i].end <= lines[i+1].start）
      lead_in   首句向前留的余量
      min_line_dur 句子的最短时长（防退化）

    返回：[{"text","start","end","approx":bool,"match":float,
            "words":[{"text","start","end","src_index"}]}]
      src_index 指向入参 words 的下标；插值补出来的词为 None。
    """
    lines = split_script(script) if isinstance(script, str) else [str(s) for s in script]
    if not lines:
        return []
    words = [w for w in (words or []) if str(w.get("text") or "").strip()]
    if duration is None:
        duration = max([float(w.get("end") or 0.0) for w in words] or [0.0])
    duration = max(float(duration or 0.0), 0.0)

    s_norm, s_key, line_chars, a_norm, a_key, word_canon = _prepare(lines, words)

    # ---- 1) 字符配对 → 稿件字符的锚点（ASR 词下标）
    pairs = _match_pairs(s_norm, a_norm)
    char_anchor: dict[tuple[int, int], tuple[int, int]] = {}
    for si, aj in pairs:
        li, ki = s_key[si]
        wi, rank = a_key[aj]
        prev = char_anchor.get((li, ki))
        if prev is None:              # 同一字符可能对应多个 canon 字符，取第一个锚点
            char_anchor[(li, ki)] = (wi, rank)

    # ---- 2) 每个"保住的字符"的时间区间
    flat: list[tuple[int, int]] = [(li, k) for li, cs in enumerate(line_chars)
                                   for k in range(len(cs))]
    times: list[tuple[float, float] | None] = [None] * len(flat)
    for idx, (li, k) in enumerate(flat):
        hit = char_anchor.get((li, k))
        if hit is None:
            continue
        wi, rank = hit
        w = words[wi]
        ws, we = float(w.get("start") or 0.0), float(w.get("end") or 0.0)
        n = max(len(word_canon[wi]) or 1, rank + 1)
        d = max(0.0, we - ws)
        c0 = ws + d * rank / n
        c1 = ws + d * (rank + 1) / n
        times[idx] = (c0, c1)

    # ---- 2b) 没锚点的字符怎么摆？（决定误差上限的关键一步）
    # 朴素做法"在两个锚点之间均分"有个坑：一句末尾漏了 3 个字、后面跟着 1.5s 静音，
    # 均分会把这 3 个字摊到整段静音上，句尾时间被拉长到下一句开口前（实测 +1.2s）。
    # 真实录音里一个漏字最长也就 0.4s 左右，所以：
    #   * 句尾的漏字：贴住左锚点，单字最多 CAP 秒；剩下的静音空着；
    #   * 句首的漏字：贴住右锚点（下一句开口）；
    #   * 整句都没有锚点：才按字数比例铺满（这才是 spec 说的"按比例插值"）。
    CAP = 0.40
    line_anchor_n = [0] * len(line_chars)
    for (li0, _k0) in char_anchor:
        line_anchor_n[li0] += 1
    line_flat_lo: list[int] = []
    line_flat_hi: list[int] = []
    _p = 0
    for cs in line_chars:
        line_flat_lo.append(_p)
        _p += len(cs)
        line_flat_hi.append(_p)
    flat_line = [li0 for li0 in range(len(line_chars)) for _ in line_chars[li0]]

    def _spread(indices: list[int], t_lo: float, t_hi: float, *, hug: str) -> None:
        if not indices:
            return
        if t_hi < t_lo:
            t_lo, t_hi = t_hi, t_lo
        W = max(0.0, t_hi - t_lo)
        groups: list[tuple[int, list[int]]] = []
        for idx in indices:
            li0 = flat_line[idx]
            if groups and groups[-1][0] == li0:
                groups[-1][1].append(idx)
            else:
                groups.append((li0, [idx]))
        plans: list[list] = []
        for li0, idxs in groups:
            if hug != "auto":
                pol = hug
            elif line_anchor_n[li0] == 0:
                pol = "fill"
            elif idxs[0] == line_flat_lo[li0]:
                pol = "right"
            elif idxs[-1] == line_flat_hi[li0] - 1:
                pol = "left"
            else:
                pol = "fill"
            plans.append([idxs, pol, 0.0])
        fixed = 0.0
        fill_k = 0
        for pl in plans:
            if pl[1] == "fill":
                fill_k += len(pl[0])
            else:
                pl[2] = min(CAP * len(pl[0]), W)
                fixed += pl[2]
        remaining = max(0.0, W - fixed)
        for pl in plans:
            if pl[1] == "fill":
                pl[2] = remaining * len(pl[0]) / max(1, fill_k)
        cursor = t_lo
        for idxs, pol, width in plans:
            width = max(0.0, min(width, W))
            start = max(cursor, t_hi - width) if pol == "right" else cursor
            step = width / max(1, len(idxs))
            for j, idx in enumerate(idxs):
                times[idx] = (start + step * j, start + step * (j + 1))
            cursor = max(cursor, start + width)

    known = [i for i, t in enumerate(times) if t is not None]
    if not known:
        # 整段都没有锚点（识别全错/空音频）：每个字均分 → 也就是按句字数比例铺满整段
        if flat:
            step = duration / len(flat)
            for i in range(len(flat)):
                times[i] = (i * step, (i + 1) * step)
    else:
        first, last = known[0], known[-1]
        if first > 0:                       # 句首漏字：贴住第一个锚点
            t_hi = max(0.0, times[first][0])
            _spread(list(range(0, first)), max(0.0, t_hi - CAP * first), t_hi, hug="right")
        for a_i, b_i in zip(known, known[1:]):   # 中间空洞
            _spread(list(range(a_i + 1, b_i)), times[a_i][1], times[b_i][0], hug="auto")
        if last < len(flat) - 1:            # 句尾漏字：贴住最后一个锚点
            t_lo = times[last][1]
            t_hi = t_lo + CAP * (len(flat) - 1 - last)
            if duration:
                t_hi = min(t_hi, max(t_lo, duration))
            _spread(list(range(last + 1, len(flat))), t_lo, t_hi, hug="left")

    # 收尾：强制单调（锚点本身万一倒挂也压平），并夹进 [0, duration]
    times = [(float(a), max(float(a), float(b))) for a, b in times]  # type: ignore[misc]
    _prev = 0.0
    for i, (c0, c1) in enumerate(times):
        c0 = max(c0, _prev)
        c1 = max(c1, c0)
        if duration:
            c0 = min(c0, duration)
            c1 = min(max(c1, c0), duration)
        times[i] = (c0, c1)
        _prev = c1

    # ---- 3) 每行切出字符区间 → 生成词 token（同一 ASR 词的连续字符合成一个 token）
    out: list[dict] = []
    flat_pos = 0
    for li, cs in enumerate(line_chars):
        span: list[tuple[int, int]] = []             # (flat idx 内的位置)
        for k in range(len(cs)):
            span.append((flat_pos + k, k))
        flat_pos += len(cs)

        toks: list[dict] = []
        cur: dict | None = None
        for fi, k in span:
            ch = cs[k]
            c0, c1 = times[fi]
            hit = char_anchor.get((li, k))
            wi = hit[0] if hit else None
            # 合并规则：同一 ASR 词内的连续字符 → 一个 token；未锚定的英文/数字连写也合并
            joinable = False
            if cur is not None:
                if wi is not None and cur["src_index"] == wi:
                    joinable = True
                elif wi is None and cur["src_index"] is None and (ch.isascii() and ch.isalnum()):
                    joinable = True
            if joinable and cur is not None:
                cur["text"] += ch
                cur["end"] = c1
            else:
                if cur is not None:
                    toks.append(cur)
                cur = {"text": ch, "start": c0, "end": c1, "src_index": wi}
        if cur is not None:
            toks.append(cur)

        # 词内单调化 + 收进句内
        for t in toks:
            if t["end"] < t["start"]:
                t["end"] = t["start"]
        n_anchor = sum(1 for (li2, k2), _ in char_anchor.items() if li2 == li)
        approx = n_anchor == 0
        match = round(n_anchor / max(1, len(cs)), 3)
        start = toks[0]["start"] if toks else (times[span[0][0]][0] if span else 0.0)
        end = toks[-1]["end"] if toks else (times[span[-1][0]][1] if span else 0.0)
        out.append({"text": lines[li], "start": start, "end": end,
                    "approx": approx, "match": match, "words": toks})

    # ---- 3b) 句首"退化词"修位置
    # whisper 在 VAD chunk 边界常给句首词一个极短的错时间戳（词尾紧贴 chunk 边界，
    # 后面隔着一大段静音才到下一个词）。worker 的能量吸附分不清"这就是句末的真词"
    # 和"chunk 边界的碎片"，但**对齐之后**我们知道它是句首：那就按第二个词的开口推。
    for ln in out:
        ws = ln["words"]
        if len(ws) < 2 or ws[0]["src_index"] is None:
            continue
        w0, w1 = ws[0], ws[1]
        if (w1["start"] - w0["end"] > 0.30) and (w0["end"] - w0["start"] < 0.25):
            new_start = max(0.0, w1["start"] - 0.15)
            if new_start > w0["start"] + 0.02:
                w0["start"] = new_start
                w0["end"] = max(new_start + 0.02, min(w1["start"], w0["end"]))
                ln["start"] = w0["start"]

    # ---- 4) 整段单调化（句子之间不重叠、不倒退）+ 句尾句首余量
    prev_end = 0.0
    for i, ln in enumerate(out):
        if not ln["words"]:
            ln["start"] = max(prev_end, 0.0)
            ln["end"] = max(ln["start"] + min_line_dur, ln["end"])
            prev_end = ln["end"]
            continue
        shift = prev_end - ln["start"]
        if shift > 1e-6:                              # 上一句压过来 → 整句后移
            ln["start"] += shift
            ln["end"] += shift
            for w in ln["words"]:
                w["start"] += shift
                w["end"] += shift
        ln["start"] = max(0.0, ln["start"])
        if ln["end"] - ln["start"] < min_line_dur:     # 太短 → 拉长尾部
            grow = min_line_dur - (ln["end"] - ln["start"])
            ln["end"] += grow
            if ln["words"]:
                ln["words"][-1]["end"] += grow
        prev_end = ln["end"]

    # ---- 5) 首尾余量 / 不越界 / 最终一致性
    n = len(out)
    for i, ln in enumerate(out):
        if not ln["words"]:
            continue
        if i == 0 and lead_in > 0:
            ln["words"][0]["start"] = max(0.0, ln["words"][0]["start"] - lead_in)
        if tail_pad > 0:
            limit = out[i + 1]["start"] if i + 1 < n else (duration or 1e9)
            want = ln["words"][-1]["end"] + tail_pad
            ln["words"][-1]["end"] = min(want, limit)
        if duration > 0:
            for w in ln["words"]:
                w["start"] = min(max(0.0, w["start"]), duration)
                w["end"] = min(max(w["start"], w["end"]), duration)
        ln["start"] = ln["words"][0]["start"]
        ln["end"] = ln["words"][-1]["end"]

    # 收尾：词级、句级都保证单调（预留 1e-3 精度）
    prev_line_end = 0.0
    for ln in out:
        if not ln["words"]:
            ln["start"] = max(prev_line_end, ln["start"])
            ln["end"] = max(ln["start"], ln["end"])
            prev_line_end = ln["end"]
            continue
        for w in ln["words"]:
            w["start"] = max(w["start"], prev_line_end)
            w["end"] = max(w["end"], w["start"])
        ln["start"] = ln["words"][0]["start"]
        ln["end"] = ln["words"][-1]["end"]
        prev_line_end = ln["end"]

    # 输出（数值统一 3 位小数；src_index 保留 or None）
    result: list[dict] = []
    for ln in out:
        ws = [{"text": w["text"], "start": _round(w["start"]), "end": _round(w["end"]),
               "src_index": w["src_index"]} for w in ln["words"]]
        # 三舍五入后再保险一次单调（3 位小数可能把两个边界压成相等/轻微倒挂）
        prev = 0.0
        for w in ws:
            if w["start"] < prev:
                w["start"] = prev
            if w["end"] < w["start"]:
                w["end"] = w["start"]
            prev = w["end"]
        result.append({
            "text": ln["text"],
            "start": ws[0]["start"] if ws else _round(ln["start"]),
            "end": ws[-1]["end"] if ws else _round(ln["end"]),
            "approx": bool(ln["approx"]),
            "match": float(ln["match"]),
            "words": ws,
        })
    prev_end = 0.0
    for ln in result:
        if ln["start"] < prev_end:
            ln["start"] = prev_end
        if ln["end"] < ln["start"]:
            ln["end"] = ln["start"]
        prev_end = ln["end"]
    return result


def to_lines(script_lines: str | list[str], asr_words, duration: float | None = None,
             **kw) -> list[dict]:
    """pipeline 用的薄封装：也接受 transcribe() 的整个返回字典。"""
    words = asr_words
    dur = duration
    if isinstance(asr_words, dict):
        words = asr_words.get("words") or []
        if dur is None:
            dur = asr_words.get("duration")
    return align(script_lines, list(words or []), duration=dur, **kw)


# ================================================================ 自检
#
# 真值来源：edge-tts 的 WordBoundary 词级时间戳（ts.build_narration 产出）。
# 然后**故意制造录音感**：句子之间插 0.8~1.5s 静音、插 2~3 个口癖（嗯/那个 的 TTS 音频）、
# 叠一点房间底噪，用 numpy 逐段拼出"一条录音"。每一步的插入偏移都记下来，
# 于是"真值时间轴"可以精确平移到录音时间轴上 —— 这是后面所有误差数字的分母。

SELFTEST_TEXTS = [
    "今天这条视频，我把口播的全流程都写成了代码。",
    "先说结论，字幕真的不用再一条一条抠了。",
    "录音丢进去，语音识别会把每个字的时间标出来。",
    "然后再跟稿子做一次字符对齐，误差能压到两百毫秒以内。",
    "中间那些嗯、那个，剪掉就行。",
    "最后加封面、出成片，一条龙跑完。",
    "想看具体怎么做，评论区扣个一。",
]
# 每个句间空隙：(静音秒数, 口癖文本 or None)
SELFTEST_GAPS = [
    (0.95, "嗯"),
    (1.40, None),
    (0.85, "那个"),
    (1.25, None),
    (0.80, "嗯嗯"),
    (1.50, None),
]
VOICE = "zh-CN-YunxiNeural"


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    k = (len(s) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return s[lo] if lo == hi else s[lo] + (s[hi] - s[lo]) * (k - lo)


def _lev(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
        prev = cur
    return prev[-1]


def _proportional_baseline(texts: list[str], duration: float) -> list[dict]:
    """对齐前的老办法（tts._attach_recorded 同款）：按字数比例估。"""
    body = max(0.1, duration)
    gap = 0.16
    weights = [max(1, len(t)) for t in texts]
    total_w = sum(weights)
    t = 0.0
    out = []
    for text, w in zip(texts, weights):
        seg = (body - gap * (len(texts) - 1)) * w / total_w
        out.append({"text": text, "start": round(t, 3), "end": round(t + seg, 3),
                    "approx": True, "words": []})
        t += seg + gap
    return out


def _err_table(truth: list[dict], got: list[dict]) -> dict:
    rows = []
    for i, (tr, gt) in enumerate(zip(truth, got)):
        ds = (gt["start"] - tr["start"]) * 1000
        de = (gt["end"] - tr["end"]) * 1000
        rows.append({"i": i, "text": tr["text"],
                     "truth": [round(tr["start"], 3), round(tr["end"], 3)],
                     "got": [round(gt["start"], 3), round(gt["end"], 3)],
                     "d_start_ms": round(ds, 1), "d_end_ms": round(de, 1),
                     "approx": bool(gt.get("approx")),
                     "match": gt.get("match")})
    ds_abs = [abs(r["d_start_ms"]) for r in rows]
    de_abs = [abs(r["d_end_ms"]) for r in rows]
    both = ds_abs + de_abs
    return {
        "rows": rows,
        "start_ms": {"median": round(_pct(ds_abs, 50), 1), "p90": round(_pct(ds_abs, 90), 1),
                     "max": round(max(ds_abs or [0]), 1),
                     "mean": round(sum(ds_abs) / max(1, len(ds_abs)), 1)},
        "end_ms": {"median": round(_pct(de_abs, 50), 1), "p90": round(_pct(de_abs, 90), 1),
                   "max": round(max(de_abs or [0]), 1),
                   "mean": round(sum(de_abs) / max(1, len(de_abs)), 1)},
        "both_ms": {"median": round(_pct(both, 50), 1), "p90": round(_pct(both, 90), 1),
                    "max": round(max(both or [0]), 1),
                    "mean": round(sum(both) / max(1, len(both)), 1)},
        "approx_lines": sum(1 for r in rows if r["approx"]),
        "n_lines": len(rows),
    }


def selftest(model: str = DEFAULT_MODEL, *, keep: bool = False,
             reuse: bool = False, out_dir: str | None = None) -> dict:
    """端到端自检：造真值 → 造"录音样带" → ASR → 对齐 → 误差量化 → report.json。"""
    import numpy as np                      # 主环境有 numpy，只用于造样带
    from . import tts as tts_mod
    from .models import Line

    work = Path(out_dir) if out_dir else (REPO / "projects" / "_selftest" / "asr")
    work.mkdir(parents=True, exist_ok=True)
    for sub in ("segments", "filler"):
        (work / sub).mkdir(exist_ok=True)
    t_start = time.time()
    report: dict = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "model": model, "voice": VOICE, "work_dir": str(work),
                    "texts": SELFTEST_TEXTS, "gaps": SELFTEST_GAPS}

    print("=" * 78)
    print("口播工坊 · ASR 自检（真值 = edge-tts 词级时间戳）")
    print("=" * 78)

    # ---------------- 1. 环境
    av = available(refresh=True)
    report["available"] = av
    print(f"\n[1/6] 环境  engine={av.get('engine')} version={av.get('version')} "
          f"ok={av.get('ok')}")
    print(f"      venv={av.get('venv')}")
    print(f"      已缓存模型={list((av.get('models') or {}).keys()) or '（无）'}")
    if not av.get("ok"):
        print(f"      ! {av.get('reason')}\n{av.get('hint')}")
        report["fatal"] = "asr_unavailable"
        (work / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
        return report

    # ---------------- 2. 真值：TTS 合成 + 词级时间
    tts_dir = work / "tts"
    truth_path = work / "truth.json"
    if reuse and truth_path.is_file() and (tts_dir / "audio" / "narration.wav").is_file():
        truth = json.loads(truth_path.read_text(encoding="utf-8"))
        print(f"\n[2/6] 复用已有真值（{truth_path}）")
    else:
        print(f"\n[2/6] TTS 合成真值（{len(SELFTEST_TEXTS)} 句，voice={VOICE}）…")
        lines = [Line(text=t, start=0.0, end=0.0) for t in SELFTEST_TEXTS]
        t0 = time.time()
        info = tts_mod.build_narration(tts_dir, lines, voice=VOICE)
        truth = {"duration": info["duration"], "engine": info["engine"],
                 "wav": info["wav"], "lines": [
                     {"i": i, "text": ln.text, "start": ln.start, "end": ln.end,
                      "words": [w.to_dict() for w in ln.words]}
                     for i, ln in enumerate(lines)]}
        truth["tts_sec"] = round(time.time() - t0, 2)
        truth_path.write_text(json.dumps(truth, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"      合成完成：{info['duration']:.2f}s（{info['engine']}，"
              f"{truth['tts_sec']}s 墙钟）")

    # ---------------- 3. 造"录音样带"（插静音 + 口癖 + 底噪）
    rec_path = work / "recording.wav"
    truth_rec_path = work / "truth_recording.json"
    if reuse and rec_path.is_file() and truth_rec_path.is_file():
        rec_truth = json.loads(truth_rec_path.read_text(encoding="utf-8"))
        print(f"\n[3/6] 复用已有录音样带：{rec_path.name}")
    else:
        print("\n[3/6] 拼\"录音样带\"（插 0.8~1.5s 静音 + 口癖 + 房间底噪）…")
        SR = 48000
        nar = tts_mod.read_wav(tts_dir / "audio" / "narration.wav").astype(np.float32) / 32768.0
        # 口癖音频（TTS 合成，单独抠出来）
        fillers: dict[str, np.ndarray] = {}
        for text in {g[1] for g in SELFTEST_GAPS if g[1]}:
            cut = tts_mod.trim_silence(
                tts_mod.read_wav(tts_mod.to_wav(
                    _synth_filler(text, work / "filler", tts_mod), 
                    work / "filler" / f"{text}.wav")))[0]
            fillers[text] = cut.astype(np.float32) / 32768.0

        rng = np.random.default_rng(20251127)
        parts: list[np.ndarray] = []
        rec_lines: list[dict] = []
        rec_words: list[dict] = []
        t = 0.0
        lead = 0.55                                  # 开口前的一点空
        parts.append(np.zeros(int(lead * SR), dtype=np.float32))
        t += lead
        offsets: list[dict] = []
        for i, ln in enumerate(truth["lines"]):
            seg_wav = nar[int(ln["start"] * SR):int(ln["end"] * SR)]
            parts.append(seg_wav)
            rec_lines.append({"i": i, "text": ln["text"], "start": round(t, 3),
                              "end": round(t + len(seg_wav) / SR, 3)})
            shift = t - ln["start"]
            for w in ln["words"]:
                rec_words.append({"text": w["text"], "start": round(w["start"] + shift, 3),
                                  "end": round(w["end"] + shift, 3), "line": i})
            t += len(seg_wav) / SR
            offsets.append({"line": i, "shift": round(shift, 3),
                            "end": round(rec_lines[-1]["end"], 3)})
            if i < len(SELFTEST_GAPS):
                gap, filler = SELFTEST_GAPS[i]
                g = gap
                if filler and filler in fillers:
                    fa = fillers[filler]
                    fdur = len(fa) / SR
                    # 口癖放空隙前段，前后各留一点静音
                    pre = min(0.22, max(0.0, (g - fdur) / 2))
                    parts.append(np.zeros(int(pre * SR), dtype=np.float32)); t += pre
                    parts.append(fa); t += fdur
                    g = max(0.0, g - fdur - pre)
                    rec_words.append({"text": filler, "start": round(t - fdur, 3),
                                      "end": round(t, 3), "line": None,
                                      "filler": True})
                parts.append(np.zeros(int(g * SR), dtype=np.float32))
                t += g
        tail = 0.45
        parts.append(np.zeros(int(tail * SR), dtype=np.float32))
        t += tail

        rec = np.concatenate(parts) if parts else np.zeros(SR, dtype=np.float32)
        # 房间底噪（约 -52 dBFS）+ 轻微整体衰减，模拟"真录的"
        rec = rec * 0.92 + rng.normal(0.0, 0.0025, rec.shape).astype(np.float32)
        rec = np.clip(rec, -1.0, 1.0)
        tts_mod.write_wav(rec_path, (rec * 32767).astype(np.int16), SR)
        rec_truth = {"duration": round(rec.size / SR, 3), "lead_in": lead,
                     "offset_list": offsets, "lines": rec_lines, "words": rec_words,
                     "gaps": [{"after_line": i, "silence": g[0], "filler": g[1]}
                              for i, g in enumerate(SELFTEST_GAPS)]}
        truth_rec_path.write_text(json.dumps(rec_truth, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        print(f"      样带：{rec_path.name}  {rec_truth['duration']:.2f}s "
              f"（静音 {len(SELFTEST_GAPS)} 段 + 口癖 {sum(1 for g in SELFTEST_GAPS if g[1])} 个）")

    # ---------------- 4. ASR
    print(f"\n[4/6] ASR 识别（faster-whisper / {model}）…")
    got = transcribe(str(rec_path), model=model, language="zh",
                     cache_dir=str(work / "cache"))
    report["asr"] = {k: v for k, v in got.items() if k not in ("words", "segments")}
    report["asr_words"] = got.get("words") or []
    if not got.get("ok"):
        print(f"      ! 识别失败：{got['error']['message']}\n{got['error'].get('hint', '')}")
        report["fatal"] = "transcribe_failed"
        (work / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
        return report
    asr_words = got["words"]
    stats = got.get("stats") or {}
    print(f"      词数={len(asr_words)} 时长={got['duration']:.2f}s "
          f"耗时={stats.get('transcribe_sec')}s → {stats.get('realtime_factor')}x 实时 "
          f"（load {stats.get('load_sec')}s / RSS {stats.get('peak_rss_mb')}MB）")

    # 缓存/离线验证
    t0 = time.time()
    got2 = transcribe(str(rec_path), model=model, language="zh", cache_dir=str(work / "cache"))
    cache_ok = bool(got2.get("cached")) and round(time.time() - t0, 3) < 2.0
    report["cache_check"] = {"cached": bool(got2.get("cached")),
                             "seconds": round(time.time() - t0, 3)}
    old = dict(os.environ)
    try:
        os.environ["HTTPS_PROXY"] = os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
        os.environ["ALL_PROXY"] = "http://127.0.0.1:9"
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["KOUBO_ASR_OFFLINE"] = "1"
        t0 = time.time()
        got3 = transcribe(str(rec_path), model=model, language="zh",
                          cache_dir=str(work / "cache_offline"), force=True)
    finally:
        os.environ.clear()
        os.environ.update(old)
    offline_ok = bool(got3.get("ok")) and got3.get("words") == asr_words
    report["offline_check"] = {"ok": offline_ok,
                               "seconds": round(time.time() - t0, 2),
                               "words": len(got3.get("words") or []),
                               "note": "HTTPS_PROXY 指向死端口 + HF_HUB_OFFLINE=1，"
                                       "模型走本地快照，证明零网络"}
    print(f"      缓存命中={cache_ok}（{report['cache_check']['seconds']}s）· "
          f"离线复跑={offline_ok}")

    # ---------------- 5. 对齐 + 误差
    print("\n[5/6] 与稿件字符对齐…")
    t0 = time.time()
    aligned = align(SELFTEST_TEXTS, asr_words, duration=got["duration"])
    align_ms = round((time.time() - t0) * 1000, 1)
    strict = align(SELFTEST_TEXTS, asr_words, duration=got["duration"], tail_pad=0.0)
    before = _proportional_baseline(SELFTEST_TEXTS, got["duration"])
    truth_lines = rec_truth["lines"]
    m_after = _err_table(truth_lines, aligned)
    m_strict = _err_table(truth_lines, strict)
    m_before = _err_table(truth_lines, before)

    # CER（字符级编辑距离 / 稿件字数）
    script_raw = "".join(SELFTEST_TEXTS)
    asr_raw = "".join(w["text"] for w in asr_words)
    s_c, a_c = canon_text(script_raw), canon_text(asr_raw)
    dist = _lev(s_c, a_c)
    cer = round(dist / max(1, len(s_c)), 4)
    # 口癖统计（给 cutter 用）
    filler_hits = [w for w in asr_words if w["text"] in ("嗯", "呃", "啊", "呃嗯", "那个", "嗯嗯")]
    fill_ip = sum(1 for w in filler_hits)

    report.update({
        "alignment": {"ms": align_ms, "params": {"tail_pad": 0.10, "lead_in": 0.0}},
        "metrics_default": m_after, "metrics_strict": m_strict, "metrics_before": m_before,
        "cer": {"dist": dist, "ref_chars": len(s_c), "cer": cer,
                "asr_chars": len(a_c),
                "note": "归一化后字符级编辑距离/稿件字数；口癖和错字都算"},
        "fillers": {"n_hits": fill_ip, "text": [w["text"] for w in filler_hits]},
        "coverage": {"lines": len(aligned),
                     "approx": sum(1 for l in aligned if l.get("approx")),
                     "matched_lines": sum(1 for l in aligned if not l.get("approx")),
                     "words": sum(len(l["words"]) for l in aligned),
                     "src_index_words": sum(1 for l in aligned for w in l["words"]
                                            if w.get("src_index") is not None)},
        "checks": {
            "monotonic": all(aligned[i]["end"] <= aligned[i + 1]["start"] + 1e-6
                             for i in range(len(aligned) - 1)),
            "words_monotonic": all(
                all(ws[j]["end"] <= ws[j + 1]["start"] + 1e-6 for j in range(len(ws) - 1))
                for ws in (l["words"] for l in aligned)),
            "start_at_zero": aligned[0]["start"] <= 0.75 if aligned else False,
            "end_covers_audio": (got["duration"] - aligned[-1]["end"]) <= 0.75 if aligned else False,
            "cache": cache_ok, "offline": offline_ok,
        },
        "timing": {"selftest_sec": round(time.time() - t_start, 1)},
    })

    # ---- 打印：句级真值 vs 对齐 vs 对齐前
    def _row(tag: str, tr: dict, got_d: dict) -> str:
        return (f"  {tag:>2} {tr['text'][:18]:<20} 真值 {tr['start']:6.2f}~{tr['end']:6.2f} | "
                f"对齐 {got_d['start']:6.2f}~{got_d['end']:6.2f} | "
                f"Δ {((got_d['start'] - tr['start']) * 1000):+6.0f}/"
                f"{((got_d['end'] - tr['end']) * 1000):+6.0f}ms"
                f"{'  approx' if got_d.get('approx') else ''}")

    print(f"\n      句级时间轴对照（真值 = 录音样带里的实际位置）：")
    for i, tr in enumerate(truth_lines):
        print(_row(str(i + 1), tr, aligned[i]))
    print("\n      对齐前（按字数比例估，老办法）：")
    for i, tr in enumerate(truth_lines):
        print(_row(str(i + 1), tr, before[i]))

    def fmt(m: dict, tag: str) -> str:
        return (f"  {tag:<10} start 中位 {m['start_ms']['median']:6.1f} P90 "
                f"{m['start_ms']['p90']:6.1f} | end 中位 {m['end_ms']['median']:6.1f} "
                f"P90 {m['end_ms']['p90']:6.1f} | 合计 P90 {m['both_ms']['p90']:6.1f}ms"
                f" | approx {m['approx_lines']}/{m['n_lines']}")

    print("\n      误差统计（毫秒）：")
    print(fmt(m_before, "对齐前"))
    print(fmt(m_after, "对齐后"))
    print(fmt(m_strict, "对齐后(严)"))
    print(f"\n      CER={cer:.2%}（{dist}/{len(s_c)} 字）· 口癖命中 {fill_ip} 个 "
          f"· 对齐耗时 {align_ms}ms")
    print(f"      覆盖：{len(aligned)} 句，approx {report['coverage']['approx']} 句，"
          f"带 src_index 的词 {report['coverage']['src_index_words']}/{report['coverage']['words']}")
    print(f"      检查：单调={report['checks']['monotonic']} "
          f"词单调={report['checks']['words_monotonic']} "
          f"从0开始={report['checks']['start_at_zero']} "
          f"覆盖到末尾={report['checks']['end_covers_audio']}")

    # ---------------- 6. 落盘
    report["aligned"] = aligned
    report["before"] = before
    report["truth_recording"] = rec_truth
    if not keep:
        (work / "segments").mkdir(exist_ok=True)
    (work / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    (work / "aligned.json").write_text(json.dumps(aligned, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    print(f"\n[6/6] 产物：\n      {rec_path}\n      {truth_rec_path}\n"
          f"      {work / 'aligned.json'}\n      {work / 'report.json'}"
          f"\n      总耗时 {report['timing']['selftest_sec']}s")
    print("=" * 78)
    return report


def compare_models(models: list[str], *, work: str | None = None) -> dict:
    """同一段录音跑多个模型，出"大小 / 速度 / 误差"对照表（报告用）。"""
    wd = Path(work) if work else (REPO / "projects" / "_selftest" / "asr")
    rec = wd / "recording.wav"
    tr_path = wd / "truth_recording.json"
    if not rec.is_file() or not tr_path.is_file():
        print(f"! 先跑 --selftest 生成录音样带：{rec}")
        return {"ok": False, "error": "no_recording"}
    truth = json.loads(tr_path.read_text(encoding="utf-8"))
    rows: list[dict] = []
    print(f"录音样带 {rec.name}  {truth['duration']:.2f}s → 模型对照")
    print(f"  {'模型':<10} {'大小MB':>7} {'加载s':>6} {'转录s':>7} {'实时倍':>7} "
          f"{'RSSMB':>7} {'词数':>4} {'CER':>7} {'起始P90':>8} {'结束P90':>8}")
    for m in models:
        got = transcribe(str(rec), model=m, language="zh",
                         cache_dir=str(wd / "cache_models" / m))
        if not got.get("ok"):
            print(f"  {m:<10} 失败：{got['error']['message'][:60]}")
            rows.append({"model": m, "ok": False, "error": got["error"]})
            continue
        al = align(SELFTEST_TEXTS, got["words"], duration=got["duration"])
        met = _err_table(truth["lines"], al)
        s_c = canon_text("".join(SELFTEST_TEXTS))
        a_c = canon_text("".join(x["text"] for x in got["words"]))
        cer = round(_lev(s_c, a_c) / max(1, len(s_c)), 4)
        st = got.get("stats") or {}
        row = {"model": m, "ok": True, "model_size_mb": got.get("model_size_mb"),
               "load_sec": st.get("load_sec"), "transcribe_sec": st.get("transcribe_sec"),
               "realtime_factor": st.get("realtime_factor"),
               "peak_rss_mb": st.get("peak_rss_mb"), "n_words": len(got["words"]),
               "cer": cer, "metrics": met, "model_source": got.get("model_path")}
        rows.append(row)
        print(f"  {m:<10} {str(got.get('model_size_mb')):>7} {str(st.get('load_sec')):>6} "
              f"{str(st.get('transcribe_sec')):>7} {str(st.get('realtime_factor')):>7} "
              f"{str(st.get('peak_rss_mb')):>7} {len(got['words']):>4} {cer:>7.2%} "
              f"{met['start_ms']['p90']:>7.1f}ms {met['end_ms']['p90']:>7.1f}ms")
    out = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "recording": str(rec), "duration": truth["duration"], "rows": rows}
    (wd / "models_compare.json").write_text(json.dumps(out, ensure_ascii=False, indent=2),
                                            encoding="utf-8")
    print(f"  → {wd / 'models_compare.json'}")
    return out


def _synth_filler(text: str, out_dir: Path, tts_mod) -> Path:
    """合成一个口癖词的 mp3（走 edge-tts；失败退回 say）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    mp3 = out_dir / f"{text}.mp3"
    if mp3.is_file():
        return mp3
    try:
        tts_mod.synth_edge(text, VOICE, mp3)
        return mp3
    except Exception:  # noqa: BLE001
        aiff = out_dir / f"{text}.aiff"
        import subprocess as _sp
        _sp.run(["say", "-v", "Tingting", "-o", str(aiff), text], check=True)
        return aiff


# ---------------------------------------------------------------- CLI

def _status() -> None:
    av = available(refresh=True)
    print(json.dumps(av, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--init" in argv:
        res = init_env()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if "--status" in argv:
        _status()
        return 0
    if "--fetch-model" in argv:
        i = argv.index("--fetch-model")
        model = argv[i + 1] if i + 1 < len(argv) else DEFAULT_MODEL
        res = fetch_model(model)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if "--selftest" in argv:
        model = DEFAULT_MODEL
        if "--model" in argv:
            model = argv[argv.index("--model") + 1]
        rep = selftest(model, reuse="--reuse" in argv, keep="--keep" in argv)
        return 0 if not rep.get("fatal") else 1
    if "--compare-models" in argv:
        i = argv.index("--compare-models")
        models = (argv[i + 1] if i + 1 < len(argv) else "base,small").split(",")
        res = compare_models([m.strip() for m in models if m.strip()])
        return 0 if res.get("rows") else 1
    print(__doc__)
    print("常用：\n"
          "  ./.venv/bin/python -m koubo.asr --status\n"
          "  ./.venv/bin/python -m koubo.asr --selftest [--model small] [--reuse]\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
