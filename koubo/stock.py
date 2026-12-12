"""素材库（stock library）：索引 + 匹配 + 多样性分配 + 可选远程抓取。

背景
----
v1 的"配素材"只是 ``visuals.scan_materials`` + 文件名 2-gram 重叠：没有索引、没有
多样性约束、同一段素材被反复用、匹配不到就整片走代码背景。本模块把这件事做成一
条可复用、可缓存、确定性的链路：

    目录 ──scan()──> 索引 dict ──match()/pick_for_lines()──> 每句用哪段素材
                                     ▲
                 fetch()（可选，需要 key）──> out_dir ──scan()──┘

索引条目结构（``index["items"][i]``）：:

    {
      "id":        "a1b2c3d4e5f6",      # mtime+size+指纹的稳定短 ID
      "path":      "/abs/path/clip.mp4",
      "rel":       "office/clip.mp4",   # 相对扫描根，便于展示
      "kind":      "video" | "image",
      "width": 1080, "height": 1920, "duration": 4.2,
      "aspect":    "9:16",              # 归一化画幅（9:16 / 16:9 / 3:4 ...）
      "tags":      ["电脑","屏幕","冷色"],   # 从小到大排序过的 tag 列表
      "tags_weight": {"电脑": 1.25, "屏幕": 0.45, "冷色": 0.9},  # tag → 权重
      "mtime": 1764000000.0,
      "sha1": "…",                      # 内容指纹（前 256KB + 文件长度，见 _fingerprint）
      # 以下为画面自身特征（PIL 采样，不做人脸检测）
      "mean_rgb": [r,g,b], "brightness": 0.0~1.0, "saturation": 0.0~1.0,
      "tone": "warm|neutral|cool", "contrast": 0.0~1.0,
      "texty": true/false,              # 疑似有字幕/文字/UI
      "portrait": true/false,           # 疑似有人（肤色像素占比）
      "quality": 0.0~1.0,               # 分辨率/短边打分，<720p 会掉
      "size": 字节数, "source": "file"|"generated"|"remote"
    }

打分（``match`` / ``pick_for_lines`` 共用 ``_score_item``）::

    score = Σ 命中加权（词面）                       # 内容词 ×1.0~1.25 > 2-gram ×0.45
          ⊕ 语义分（可选，koubo.semantic）           # 概念 implies ×0.75 / related ×0.35
            final = max(词面, 语义) + 0.25 × min(词面, 语义)   # 融合，不替换
          + 画幅加成（同画幅 +0.6 / 同朝向 +0.25 / 朝向相反 -0.8）
          + 分辨率加成（≥1080p +0.15，<720p -0.7）
          + 视频时长够盖住这句 +0.3（只给视频）
          + 罕见 tag 微加成（idf 式，避免"视频""素材"这种万金油 tag 刷分）
          + 稳定抖动 0~0.02（同 seed 同结果，只用于打破并列）

语义层（``koubo.semantic``）：``match`` / ``pick_for_lines`` 会把台词词表扩成
"概念 → 素材 tag"（失眠→睡眠→床/枕头/卧室，钱包→钱→钞票…），再与词面分融合。
**可关闭**：``KOUBO_SEMANTIC=0`` 或 ``match(..., semantic=False)``，关闭后与接线前
逐位一致（``koubo.semantic --selftest`` 里跟 git HEAD 版本逐条比对）。
扫描 / 缓存 / 多样性约束一行没动。

确定性：所有随机只来自 ``random.Random(f"{seed}:{line_index}:{item_id}")``，
与字典/集合遍历顺序无关；同一份输入 + 同一 seed 必然输出同一结果。

性能：1000 个文件首次扫描走线程池（图片 PIL 缩略采样、视频 ffprobe+一帧采样）；
带 ``cache_path`` 时按 (mtime, size) 复用旧条目，二次扫描只 stat + 读缓存。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import script as script_mod

try:                                    # 语义检索层（KOUBO_SEMANTIC=0 可关闭）
    from . import semantic as _semantic
except Exception:                       # pragma: no cover - 语义层缺失时退回纯词面匹配
    _semantic = None                    # type: ignore[assignment]

# ------------------------------------------------------------------ 常量

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".bmp", ".tif", ".tiff", ".gif"}
VID_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}

INDEX_VERSION = 3
SIDECAR_SUFFIX = ".json"

ASPECTS = [("9:16", 9 / 16), ("16:9", 16 / 9), ("4:5", 4 / 5), ("3:4", 3 / 4),
           ("4:3", 4 / 3), ("1:1", 1.0), ("2:3", 2 / 3), ("3:2", 3 / 2),
           ("21:9", 21 / 9), ("5:4", 5 / 4)]

# 素材侧内容词表：口播里出现这些词，就去素材库找对应画面。
CONTENT_LEXICON = [
    # 生活/吃喝
    "咖啡", "咖啡杯", "早餐", "美食", "吃饭", "厨房", "做饭", "水杯", "饮料",
    # 办公/科技
    "电脑", "笔记本", "键盘", "打字", "代码", "编程", "屏幕", "工作", "办公",
    "办公室", "会议", "文件", "打印机", "台灯", "书桌", "桌面",
    # 运动/户外
    "跑步", "运动", "健身", "健身房", "哑铃", "瑜伽", "户外", "公园", "爬山",
    "山", "海", "海边", "森林", "自然", "天空", "日落", "日出", "城市", "夜景",
    "街头", "通勤", "地铁", "马路", "车", "雨", "雪",
    # 睡眠/居家
    "睡觉", "睡眠", "床", "枕头", "被子", "卧室", "休息", "疲惫", "困", "早起",
    "闹钟", "时钟", "时间", "家", "沙发", "客厅", "窗",
    # 钱/消费
    "钱", "钞票", "钱包", "价格", "购物", "支付", "扫码", "账单", "工资", "库存",
    "快递", "包装", "仓库", "链接", "手机", "电话", "相机", "拍摄", "镜头", "视频",
    # 人/内容
    "人像", "人物", "人脸", "手", "孩子", "宠物", "猫", "狗", "朋友",
    "书", "书架", "阅读", "笔记", "写字", "白板", "数据", "图表", "报表",
    "增长", "曲线", "统计", "流程", "清单", "衣服", "鞋", "化妆品", "护肤",
    # 具体品类/身体部位（带货口播高频）
    "枕头", "枕套", "颈椎", "脖子", "记忆棉", "床垫", "被子", "被子",
    "早起", "早上", "熬夜", "失眠", "腰", "肩膀", "皮肤", "脸",
    "原价", "打折", "便宜", "贵", "性价比", "回购", "囤货", "样品",
    "小孩", "宝宝", "老人", "宠物毛", "灰尘", "头发",
]

# 只匹配画面特征、不太会出现在台词里的词（查询侧也会用到，例如"暗一点"）
VISUAL_WORDS = {"暖色": ["暖", "温馨"], "冷色": ["冷", "科技", "蓝"], "暗": ["暗"],
                "亮": ["亮", "明亮"], "有人像": ["人", "脸"], "文字": ["文字", "字幕", "字"],
                "低饱和": ["素", "灰"], "高饱和": ["艳", "鲜艳"]}

STOP_BIGRAMS = {
    "这个", "那个", "一个", "我们", "你们", "他们", "就是", "然后", "什么", "怎么",
    "因为", "所以", "但是", "其实", "可以", "如果", "还有", "已经", "现在", "这样",
    "那样", "不是", "没有", "这么", "那么", "自己", "时候", "东西", "一点", "一下",
    "的话", "真的", "非常", "特别", "而且", "或者", "只是", "不过", "怎么", "知道",
    "觉得", "看到", "起来", "出来", "过去", "下来", "上来", "一模一样", "值不值得",
}

EN_STOP = {"the", "and", "for", "with", "img", "dsc", "vid", "clip", "final", "copy",
           "new", "old", "untitled", "default", "movie", "video", "photo", "image",
           "screen", "shot", "take", "export", "pixabay", "pexels", "unsplash",
           "stock", "free", "download", "h264", "mp4"}

DEFAULT_MATCH_MIN_SCORE = 1.0
DEFAULT_MAX_RATIO = 0.45
DEFAULT_MIN_GAP = 6.0
MAX_USES_PER_ITEM = 2

FFMPEG = (os.environ.get("KOUBO_FFMPEG") or shutil.which("ffmpeg")
          or ("/opt/homebrew/bin/ffmpeg" if os.path.exists("/opt/homebrew/bin/ffmpeg") else "ffmpeg"))
FFPROBE = (os.environ.get("KOUBO_FFPROBE") or shutil.which("ffprobe")
           or (FFMPEG.replace("ffmpeg", "ffprobe")))

LOWRES_SHORT_SIDE = 720           # 小于这个短边算"低分辨率"
GOOD_LONG_SIDE = 1080
_FRAME_SAMPLE = 96                # 采样缩略图边长（够算色调/纹理，又便宜）

_MEMO: dict[str, dict] = {}       # 无 cache_path 时的进程内缓存


# ------------------------------------------------------------------ 小工具

def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _short_id(*parts: Any) -> str:
    h = hashlib.sha1()
    for p in parts:
        h.update(str(p).encode("utf-8", "ignore"))
        h.update(b"\x00")
    return h.hexdigest()[:12]


def _fingerprint(path: Path, limit: int = 262144) -> str:
    """内容指纹：前 256KB + 文件长度。

    真正的全量 sha1 对几百 MB 的视频太慢（1000 个素材会超过 10s 预算），
    对"同一段素材"的判定而言前缀 + 长度已经足够（同一文件必然同值）。
    """
    h = hashlib.sha1()
    try:
        with open(path, "rb") as f:
            h.update(f.read(limit))
        h.update(b"|%d" % path.stat().st_size)
    except OSError:
        return ""
    return h.hexdigest()


def aspect_of(w: int, h: int) -> str:
    """像素尺寸 → 最接近的归一化画幅字符串。"""
    if not w or not h:
        return ""
    r = w / h
    best = min(ASPECTS, key=lambda kv: abs(math.log(max(1e-6, r / kv[1]))))
    return best[0]


def _orientation(w: int, h: int) -> str:
    if not w or not h:
        return ""
    if w / h > 1.15:
        return "landscape"
    if h / w > 1.15:
        return "portrait"
    return "square"


def _cn_bigrams(seg: str) -> list[str]:
    return [seg[i:i + 2] for i in range(len(seg) - 1)]


def _clean_text(name: str) -> tuple[list[str], list[str]]:
    """文件名/标题 → (中文段列表, 英文词列表)。"""
    name = re.sub(r"[_\-—–\s\.\(\)\[\]【】（）,，]+", " ", name.lower())
    cn = re.findall(r"[\u4e00-\u9fa5]+", name)
    # 含数字的词多半是哈希/编号（pixabay_7342e33e2130 → 别当成 tag）
    en = [w for w in re.findall(r"[a-z][a-z0-9]{2,}", name)
          if w not in EN_STOP and not re.search(r"\d", w)]
    return cn, en


def _text_tags(text: str, *, weight: float, out: dict[str, float]) -> None:
    """把一段文本（文件名 / 文件夹 / 旁车标题 / 台词）展开成加权 tag。"""
    if not text:
        return
    cn, en = _clean_text(text)
    for seg in cn:
        # 整段（短词）优先，明显是内容词的给满权重
        if len(seg) <= 4:
            w = weight * (1.0 if any(c in seg for c in CONTENT_LEXICON) else 0.8)
            out[seg] = max(out.get(seg, 0.0), round(w, 3))
        for w in CONTENT_LEXICON:
            if len(w) >= 2 and w in seg:
                out[w] = max(out.get(w, 0.0), round(weight * 1.0, 3))
        for bg in _cn_bigrams(seg):
            if bg in STOP_BIGRAMS or bg in out:
                continue
            out[bg] = max(out.get(bg, 0.0), round(weight * 0.45, 3))
    for w in en:
        out[w] = max(out.get(w, 0.0), round(weight * 0.8, 3))


def _query_terms(query: str, *, line: Any | None = None) -> dict[str, float]:
    """台词 → 查询词及权重（内容词 1.0 / 强调词 1.2 / 英文 0.9 / 2-gram 0.5）。"""
    text = query or ""
    terms: dict[str, float] = {}
    # 内容词命中（含视觉词的口语别名）
    for w in CONTENT_LEXICON:
        if w in text:
            terms[w] = max(terms.get(w, 0.0), 1.0)
    for tag, aliases in VISUAL_WORDS.items():
        if any(a in text for a in aliases):
            terms[tag] = max(terms.get(tag, 0.0), 0.9)
    # 强调词（script.parse 已经抽好的、或调用方直接传的 line.emph）
    emph: list[str] = []
    if line is not None and getattr(line, "emph", None):
        emph = [str(e) for e in line.emph]
    for w in script_mod.EMPH_LEXICON:
        if w in text and w not in terms:
            emph.append(w)
    for w in emph:
        if len(w) >= 2:
            terms[w] = max(terms.get(w, 0.0), 1.2)
    cn, en = _clean_text(text)
    for w in en:
        terms.setdefault(w, 0.9)
    for seg in cn:
        for bg in _cn_bigrams(seg):
            if bg in STOP_BIGRAMS or bg in terms:
                continue
            # 已被更长的内容词覆盖的 2-gram 不再计分（避免重复加分）
            if any(bg in w for w in terms if len(w) > 2):
                continue
            terms[bg] = 0.5
    return terms


# ------------------------------------------------------------------ 画面特征

def _rgb_to_hsv_ish(arr: Any) -> tuple[Any, Any]:
    import numpy as np
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    mx = arr.max(axis=-1)
    mn = arr.min(axis=-1)
    sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1e-6), 0.0)
    return sat, mx


def _visual_stats(arr: Any) -> dict:
    """24~96px 的 RGB 数组 → 偏色/亮度/纹理/人像/文字等粗特征。"""
    import numpy as np

    a = arr.astype(np.float32) / 255.0
    h, w = a.shape[:2]
    sat, mx = _rgb_to_hsv_ish(a)
    gray = a @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    mean_rgb = [int(round(v * 255)) for v in a.reshape(-1, 3).mean(axis=0)]
    brightness = float(gray.mean())
    saturation = float(sat.mean())

    # 纹理：灰度梯度的平均幅度（文字/UI/复杂画面高，纯色渐变低）
    gy, gx = np.gradient(gray)
    edge = float(np.abs(gx).mean() + np.abs(gy).mean())
    contrast = float(gray.std())

    # 文字/UI 猜测：高频边缘多（字/线/图标）+ 有明显明暗结构 + 不是纯风景大色块
    texty = bool(edge > 0.020 and contrast > 0.09 and saturation < 0.42)

    # 人像猜测：中心区域的"肤色"像素占比（不做人脸检测，只看色调 + 位置）。
    # 收紧条件，避免奶油色杯子/暖色渐变被误判：肤色要中等饱和、偏红黄，
    # 且集中在画面中部（四周边缘不该也是"皮肤"）。
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    skin = ((r > 0.45) & (r < 0.99) & (g > 0.18) & (b > 0.08) &
            ((r - g) > 0.075) & ((r - g) < 0.30) &
            ((r - b) > 0.13) & ((r - b) < 0.48))
    cy0, cy1 = int(h * 0.12), int(h * 0.80)
    cx0, cx1 = int(w * 0.20), int(w * 0.80)
    center = skin[cy0:cy1, cx0:cx1]
    skin_ratio = float(center.mean()) if center.size else 0.0
    total_ratio = float(skin.mean())
    band = max(1, int(min(h, w) * 0.12))
    border = np.concatenate([skin[:band].ravel(), skin[-band:].ravel(),
                             skin[:, :band].ravel(), skin[:, -band:].ravel()])
    border_ratio = float(border.mean()) if border.size else 0.0
    # 中心肤色多、但整帧不是一片暖色（ratio ≈ 1 说明整张图都是"暖色大色块"，
    # 多半是奶油色杯子/暖色渐变，不是人）
    ratio = skin_ratio / max(border_ratio, 1e-6)
    portrait = bool(skin_ratio > 0.15 and total_ratio < 0.60 and ratio < 0.45)

    diff = float((r - b).mean())
    tone = "warm" if diff > 0.045 else ("cool" if diff < -0.02 else "neutral")

    # 主色调：按亮度加权后的均值（背景色更容易被感知）
    wts = 0.25 + gray.reshape(-1)
    px = a.reshape(-1, 3)
    dom = (px * wts[:, None]).sum(axis=0) / max(wts.sum(), 1e-6)
    dominant = "#%02X%02X%02X" % tuple(int(round(min(1.0, max(0.0, v)) * 255)) for v in dom)

    return {
        "mean_rgb": mean_rgb,
        "brightness": round(brightness, 3),
        "saturation": round(saturation, 3),
        "contrast": round(contrast, 3),
        "tone": tone,
        "dominant": dominant,
        "texty": texty,
        "portrait": portrait,
        "skin_ratio": round(skin_ratio, 3),
        "edge": round(edge, 4),
    }


def _image_features(path: Path) -> dict | None:
    """图片：PIL 采样到 48px 出特征。坏图返回 None。"""
    try:
        from PIL import Image, ImageOps
    except Exception:                       # pragma: no cover - PIL 一定有
        return None
    try:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            w, h = im.size
            im.draft("RGB", (_FRAME_SAMPLE * 4, _FRAME_SAMPLE * 4))
            small = im.convert("RGB").resize((_FRAME_SAMPLE, _FRAME_SAMPLE))
            arr = __import__("numpy").asarray(small)
    except Exception:
        return None
    if w <= 0 or h <= 0:
        return None
    stats = _visual_stats(arr)
    stats.update({"width": int(w), "height": int(h), "duration": 0.0})
    return stats


def _ffprobe(path: Path) -> dict:
    cmd = [FFPROBE, "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", str(path)]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or "ffprobe failed").strip().splitlines()[-1:][0]
                           if out.stderr.strip() else "ffprobe failed")
    return json.loads(out.stdout or "{}")


def _video_frame(path: Path, at: float) -> Any | None:
    """抽一帧缩略图（原始 rgb24 管道），失败返回 None。"""
    import numpy as np
    cmd = [FFMPEG, "-v", "error", "-nostdin", "-ss", f"{max(0.05, at):.3f}",
           "-i", str(path), "-frames:v", "1",
           "-vf", f"scale={_FRAME_SAMPLE}:{_FRAME_SAMPLE}:force_original_aspect_ratio=increase,"
                  f"crop={_FRAME_SAMPLE}:{_FRAME_SAMPLE}",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=25)
    except subprocess.TimeoutExpired:
        return None
    if out.returncode != 0 or len(out.stdout) < _FRAME_SAMPLE * _FRAME_SAMPLE * 3:
        return None
    return np.frombuffer(out.stdout, dtype=np.uint8).reshape(_FRAME_SAMPLE, _FRAME_SAMPLE, 3)


def _video_features(path: Path) -> dict | None:
    try:
        meta = _ffprobe(path)
    except Exception:
        return None
    streams = [s for s in meta.get("streams", []) if s.get("codec_type") == "video"]
    if not streams:
        return None
    st = streams[0]
    w = int(st.get("width") or 0)
    h = int(st.get("height") or 0)
    dur = 0.0
    try:
        dur = float(meta.get("format", {}).get("duration") or st.get("duration") or 0.0)
    except (TypeError, ValueError):
        dur = 0.0
    if w <= 0 or h <= 0 or dur <= 0.05:
        return None
    arr = _video_frame(path, dur * 0.35)
    stats = _visual_stats(arr) if arr is not None else {}
    stats.update({"width": w, "height": h, "duration": round(dur, 3)})
    return stats


def _quality(w: int, h: int) -> float:
    short = min(w, h) or 0
    long_ = max(w, h) or 0
    if short >= 1080:
        return 1.0
    if short >= 720:
        return 0.85
    if short >= 480:
        return 0.55
    if short >= 240:
        return 0.3
    return 0.1


# ------------------------------------------------------------------ 索引

def _sidecar_file(path: Path) -> Path | None:
    """找旁车文件：优先 ``clip.mp4.json``，也认手写的 ``clip.json``。"""
    for cand in (path.parent / (path.name + SIDECAR_SUFFIX),
                 path.with_suffix(SIDECAR_SUFFIX),
                 path.parent / (path.stem + SIDECAR_SUFFIX)):
        if cand.is_file():
            return cand
    return None


def _sidecar_mtime(path: Path) -> float:
    sc = _sidecar_file(path)
    try:
        return round(sc.stat().st_mtime, 3) if sc else 0.0
    except OSError:
        return 0.0


def _sidecar(path: Path) -> dict:
    """同名旁车：优先 ``clip.mp4.json``，也认手写的 ``clip.json``。"""
    for cand in (path.parent / (path.name + SIDECAR_SUFFIX),
                 path.with_suffix(SIDECAR_SUFFIX),
                 path.parent / (path.stem + SIDECAR_SUFFIX)):
        if cand.is_file():
            try:
                raw = json.loads(cand.read_text(encoding="utf-8"))
                return raw if isinstance(raw, dict) else {}
            except (OSError, ValueError):
                return {}
    return {}


def _visual_tags(stats: dict) -> dict[str, float]:
    tags: dict[str, float] = {}
    if not stats:
        return tags
    tone = stats.get("tone")
    if tone == "warm":
        tags["暖色"] = 0.9
    elif tone == "cool":
        tags["冷色"] = 0.9
    b = stats.get("brightness", 0.5)
    if b < 0.32:
        tags["暗"] = 0.9
    elif b > 0.68:
        tags["亮"] = 0.9
    if stats.get("portrait"):
        tags["有人像"] = 0.9
    if stats.get("texty"):
        tags["文字"] = 0.9
    if stats.get("saturation", 0.5) < 0.18:
        tags["低饱和"] = 0.8
    elif stats.get("saturation", 0.5) > 0.55:
        tags["高饱和"] = 0.8
    return tags


def _tags_for(path: Path, root: Path, sidecar: dict, stats: dict) -> dict[str, float]:
    """文件名 + 文件夹名 + 旁车 json + 画面特征 → tag 权重表。"""
    tw: dict[str, float] = {}
    # 1) 文件名（最主要）
    _text_tags(path.stem, weight=1.0, out=tw)
    # 2) 文件夹名（越靠上一层权重越低）
    try:
        rel_parts = path.relative_to(root).parts[:-1]
    except ValueError:
        rel_parts = path.parent.parts[-2:]
    for depth, part in enumerate(reversed(rel_parts)):
        _text_tags(part, weight=0.7 if depth == 0 else 0.5, out=tw)
    # 3) 同名 .json 旁车（人工写的 tag 最可信）
    for t in sidecar.get("tags") or []:
        if isinstance(t, str) and t.strip():
            tw[t.strip()] = max(tw.get(t.strip(), 0.0), 1.25)
    title = sidecar.get("title") or sidecar.get("description")
    if isinstance(title, str):
        _text_tags(title, weight=1.1, out=tw)
    # 4) 画面自身特征
    for t, w in _visual_tags(stats).items():
        tw[t] = max(tw.get(t, 0.0), w)
    return tw


def _scan_one(path: Path, root: Path) -> tuple[dict | None, str | None]:
    """单文件 → (索引条目, 警告)。坏文件返回 (None, 原因)。"""
    suffix = path.suffix.lower()
    if suffix in IMG_EXT:
        kind = "image"
    elif suffix in VID_EXT:
        kind = "video"
    else:
        return None, None
    try:
        st = path.stat()
        if st.st_size == 0:
            return None, "0 字节（坏文件）"
        feats = _image_features(path) if kind == "image" else _video_features(path)
        if not feats:
            return None, "无法解码（坏文件）"
        sidecar = _sidecar(path)
        tags_w = _tags_for(path, root, sidecar, feats)
        w, h = int(feats["width"]), int(feats["height"])
        try:
            rel = str(path.relative_to(root))
        except ValueError:
            rel = path.name
        source = "generated" if "generated" in path.parts else (
            "remote" if sidecar.get("source") else "file")
        item = {
            "id": _short_id(rel, st.st_size, f"{st.st_mtime:.3f}"),
            "path": str(path),
            "rel": rel,
            "kind": kind,
            "width": w,
            "height": h,
            "duration": round(float(feats.get("duration") or 0.0), 3),
            "aspect": aspect_of(w, h),
            "orientation": _orientation(w, h),
            "tags": sorted(tags_w),
            "tags_weight": {k: round(v, 3) for k, v in sorted(tags_w.items())},
            "mtime": round(st.st_mtime, 3),
            "sha1": _fingerprint(path),
            "size": st.st_size,
            "mean_rgb": feats.get("mean_rgb", [128, 128, 128]),
            "brightness": feats.get("brightness", 0.5),
            "saturation": feats.get("saturation", 0.4),
            "contrast": feats.get("contrast", 0.2),
            "tone": feats.get("tone", "neutral"),
            "dominant": feats.get("dominant", "#808080"),
            "texty": bool(feats.get("texty")),
            "portrait": bool(feats.get("portrait")),
            "quality": round(_quality(w, h), 3),
            "source": source,
            "sidecar": {k: sidecar[k] for k in ("tags", "title") if k in sidecar},
            "sidecar_mtime": _sidecar_mtime(path),
        }
        return item, None
    except (OSError, RuntimeError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _walk(dirs: Iterable[str | Path]) -> tuple[list[Path], list[str], dict[Path, Path]]:
    """展开目录 → (文件列表, 警告, 每个文件所属的扫描根)。"""
    files: list[Path] = []
    warnings: list[str] = []
    root_of: dict[Path, Path] = {}
    for d in dirs:
        p = Path(d).expanduser()
        if not p.exists():
            warnings.append(f"目录不存在，跳过：{p}")
            continue
        if p.is_file():
            if p.suffix.lower() in (IMG_EXT | VID_EXT):
                files.append(p)
                root_of[p] = p.parent
            continue
        for f in sorted(p.rglob("*")):
            if f.is_file() and f.suffix.lower() in (IMG_EXT | VID_EXT):
                files.append(f)
                root_of[f] = p
    return files, warnings, root_of


def _cache_key(path: Path) -> str:
    return str(path.resolve())


def scan(dirs: list[str], *, cache_path: str | None = None, refresh: bool = False,
         jobs: int | None = None) -> dict:
    """扫描素材目录建索引。

    - ``cache_path``：索引缓存文件。命中时按 (mtime, size) 复用旧条目，只补新文件。
    - ``refresh=True``：忽略缓存，全部重新提取特征。
    - 返回 ``{"items": [...], "built_at": iso, "dirs": [...], "warnings": [...],
      "stats": {"files": n, "images": n, "videos": n, "skipped": n, "cache_hits": n,
                "elapsed_ms": ms}}``
    """
    t0 = time.perf_counter()
    roots = [Path(d).expanduser() for d in dirs]
    files, warnings, root_of = _walk(roots)

    old: dict[str, dict] = {}
    cache_file = Path(cache_path) if cache_path else None
    if not refresh:
        src = None
        if cache_file and cache_file.is_file():
            try:
                raw = json.loads(cache_file.read_text(encoding="utf-8"))
                if raw.get("version") == INDEX_VERSION:
                    src = raw
            except (OSError, ValueError):
                src = None
        elif cache_file is None:
            src = _MEMO.get("|".join(sorted(str(r) for r in roots)))
        if src:
            for it in src.get("items", []):
                old[it.get("path", "")] = it

    todo: list[Path] = []
    items: list[dict] = []
    cache_hits = 0
    for f in files:
        key = str(f)
        prev = old.get(key)
        try:
            st = f.stat()
        except OSError as exc:
            warnings.append(f"{f}: {exc}")
            continue
        if (prev and not refresh and prev.get("size") == st.st_size
                and abs(float(prev.get("mtime", 0)) - st.st_mtime) < 1e-3
                and abs(float(prev.get("sidecar_mtime", 0)) - _sidecar_mtime(f)) < 1e-3):
            items.append(prev)
            cache_hits += 1
        else:
            todo.append(f)

    jobs = jobs or min(16, max(4, (os.cpu_count() or 8)))
    if todo:
        with ThreadPoolExecutor(max_workers=jobs) as ex:
            def work(f: Path):
                return f, _scan_one(f, root_of.get(f, f.parent))
            for f, (item, warn) in ex.map(work, todo):
                if item:
                    items.append(item)
                elif warn:
                    warnings.append(f"{f}: {warn}")

    items.sort(key=lambda it: it["path"])
    images = sum(1 for it in items if it["kind"] == "image")
    videos = sum(1 for it in items if it["kind"] == "video")
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    index = {
        "version": INDEX_VERSION,
        "built_at": _now_iso(),
        "dirs": [str(r) for r in roots],
        "items": items,
        "warnings": warnings,
        "stats": {
            "files": len(files), "images": images, "videos": videos,
            "skipped": len(files) - len(items),
            "cache_hits": cache_hits, "fresh": len(todo),
            "elapsed_ms": elapsed_ms,
        },
    }
    if cache_file:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: index[k] for k in ("version", "built_at", "dirs", "items", "warnings")}
        cache_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    else:
        _MEMO["|".join(sorted(str(r) for r in roots))] = index
    return index


def load(cache_path: str) -> dict:
    """读缓存索引；文件不存在或版本不符时返回空索引（不抛异常）。"""
    p = Path(cache_path)
    if not p.is_file():
        return {"version": INDEX_VERSION, "built_at": "", "dirs": [], "items": [],
                "warnings": [f"缓存不存在：{p}"], "stats": {}}
    raw = json.loads(p.read_text(encoding="utf-8"))
    if raw.get("version") != INDEX_VERSION:
        return {"version": INDEX_VERSION, "built_at": "", "dirs": [], "items": [],
                "warnings": [f"缓存版本过旧（{raw.get('version')} != {INDEX_VERSION}）"],
                "stats": {}}
    raw.setdefault("items", [])
    raw.setdefault("warnings", [])
    raw.setdefault("stats", {})
    return raw


def save(index: dict, cache_path: str) -> str:
    p = Path(cache_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {k: index[k] for k in ("version", "built_at", "dirs", "items", "warnings")
               if k in index}
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(p)


# ------------------------------------------------------------------ 匹配

def _idf(index: dict) -> dict[str, float]:
    """tag 的罕见度权重：万金油 tag（出现在 > 30% 素材里）不加分。"""
    n = max(1, len(index.get("items") or []))
    counts: dict[str, int] = {}
    for it in index.get("items") or []:
        for t in it.get("tags") or []:
            counts[t] = counts.get(t, 0) + 1
    return {t: round(0.55 + 0.45 * (math.log(1 + n / c) / math.log(1 + n)), 3)
            for t, c in counts.items()}


def _score_item(item: dict, terms: dict[str, float], *, aspect: str | None,
                idf: dict[str, float] | None = None,
                want_seconds: float | None = None,
                jitter: float = 0.0,
                sem: Any | None = None,
                detail: bool = True) -> tuple[float, list[str]]:
    """核心打分。返回 (score, 命中说明列表)。

    ``sem`` 是 ``semantic.Expansion``（查询的语义扩展）：给了就在词面分之外再算一份
    语义分，并 **融合**（``max + 0.25 × min``）而不是替换——词面强命中不会被语义稀释。
    ``sem=None``（默认 / ``KOUBO_SEMANTIC=0``）时走的是接线前完全相同的代码路径。
    ``detail=False`` 只算分、不拼理由串（``pick_for_lines`` 海选时用，快 ~1/4）。
    """
    tw = item.get("tags_weight") or {}
    hits: list[tuple[str, float]] = []
    total = 0.0
    for term in sorted(terms):
        w = tw.get(term)
        if not w:
            continue
        contrib = terms[term] * w
        iff = 1.0 if idf is None else max(0.5, idf.get(term, 1.0))
        total += contrib * iff
        if detail:                      # 海选不建命中列表，省分配
            hits.append((term, round(contrib * iff, 3)))
    # 语义扩展：概念命中（implies 0.75）/ 弱关联（related 0.35）/ 多跳衰减，再与词面分融合
    sem_sum = 0.0
    sem_hits: list[tuple[str, float, str]] = []
    lexical = total
    fused = total
    if sem is not None:
        sem_sum, sem_hits = sem.score(tw, idf, detail=detail)
        if sem_sum > 0:
            fused = (_semantic.fuse(lexical, sem_sum) if _semantic is not None
                     else max(lexical, sem_sum) + 0.25 * min(lexical, sem_sum))
            total = fused
    # 画幅：横屏素材配 16:9、竖屏素材配 9:16 加分；朝向相反扣分
    reasons: list[str] = []
    if aspect:
        want_or = _orientation(*_parse_aspect(aspect)) if ":" in aspect else aspect
        if item.get("aspect") == aspect:
            total += 0.6
            reasons.append(f"画幅 {aspect} 匹配 +0.6")
        elif item.get("orientation") == want_or:
            total += 0.25
            reasons.append("画幅同朝向 +0.25")
        elif want_or and item.get("orientation") and item.get("orientation") != want_or:
            total -= 0.8
            reasons.append("画幅朝向相反 -0.8")
    # 分辨率
    q = float(item.get("quality") or 0.5)
    if q >= 0.99:
        total += 0.15
    elif q <= 0.35:
        total -= 0.7
        reasons.append(f"低分辨率 {item.get('width')}x{item.get('height')} -0.7")
    # 视频时长要够盖住这一句（图片可以无限延伸，不加分不减分）
    if want_seconds and item.get("kind") == "video":
        if float(item.get("duration") or 0) >= want_seconds:
            total += 0.3
        else:
            total -= 0.2
            reasons.append(f"视频只有 {item.get('duration')}s，短于 {want_seconds:.1f}s -0.2")
    total += jitter
    if not detail:
        return round(total, 4), []
    if sem_hits:
        chains = "、".join(f"{chain}={c:.2f}" for _t, c, chain in sem_hits[:3])
        if lexical > 0:
            reasons.insert(0, f"语义融合 词面 {lexical:.2f} + 语义 {sem_sum:.2f}"
                               f" → {fused:.2f}：{chains}")
        else:
            reasons.insert(0, f"语义：{chains} = {sem_sum:.2f}")
    if hits:
        reasons.insert(0, "命中 " + "、".join(f"{t}({w:g})" for t, w in sorted(
            hits, key=lambda kv: -kv[1])[:4]) + f" = {sum(w for _, w in hits):.2f}")
    return round(total, 4), reasons


def _parse_aspect(aspect: str) -> tuple[int, int]:
    try:
        a, b = aspect.split(":")
        return int(a), int(b)
    except (ValueError, AttributeError):
        return (9, 16)


def _jitter(seed: Any, *parts: Any) -> float:
    """稳定抖动：同 seed 同输入 → 同值，且与遍历顺序无关。"""
    h = hashlib.sha1(("%s|" % seed + "|".join(str(p) for p in parts)).encode()).hexdigest()
    return (int(h[:8], 16) % 1000) / 1000.0 * 0.02


def _semantic_expansion(terms: dict[str, float], text: str,
                        semantic: bool | None) -> Any | None:
    """查询的语义扩展（关闭时返回 None，调用方于是走原来的纯词面路径）。

    ``semantic=None`` 跟随环境变量 ``KOUBO_SEMANTIC``（默认开，``=0`` 关）。
    """
    if _semantic is None or not terms:
        return None
    if not (_semantic.enabled() if semantic is None else bool(semantic)):
        return None
    try:
        exp = _semantic.expand(terms, text=text)
    except Exception:                    # 语义层出问题不能拖垮配镜
        return None
    return exp if exp else None


def match(query: Any, index: dict, *, kind: str | None = None,
          exclude: set[str] = frozenset(), aspect: str | None = None,
          min_score: float = DEFAULT_MATCH_MIN_SCORE,
          seed: Any = 7, want_seconds: float | None = None,
          semantic: bool | None = None) -> dict | None:
    """给一句台词找一段素材。找不到（或最高分 < min_score）返回 None。

    ``query`` 可以是字符串，也可以是 ``Line``（会额外用它的 ``emph``）。
    返回匹配条目 + ``score`` / ``reason`` / ``matched`` 三个说明字段。

    ``semantic``：查询是否做语义扩展（概念图谱）。``None`` 跟随 ``KOUBO_SEMANTIC``；
    ``False`` 强制关闭 —— 与接线前的纯词面匹配逐位一致（自检里跟 git HEAD 版本比对）。
    """
    line = query if not isinstance(query, str) else None
    text = query if isinstance(query, str) else getattr(query, "text", "") or ""
    if not text.strip():
        return None
    terms = _query_terms(text, line=line)
    if not terms:
        return None
    exp = _semantic_expansion(terms, text, semantic)
    idf = _idf(index)
    best: tuple[float, dict, list[str]] | None = None
    for it in index.get("items") or []:
        if it.get("id") in exclude or it.get("path") in exclude:
            continue
        if kind and it.get("kind") != kind:
            continue
        score, reasons = _score_item(it, terms, aspect=aspect, idf=idf,
                                    want_seconds=want_seconds,
                                    jitter=_jitter(seed, text[:12], it.get("id")),
                                    sem=exp)
        if best is None or score > best[0] or (score == best[0] and it["id"] < best[1]["id"]):
            best = (score, it, reasons)
    if best is None or best[0] < min_score:
        return None
    out = dict(best[1])
    out["score"] = round(best[0], 3)
    out["reason"] = " ｜ ".join(best[2]) if best[2] else "弱匹配"
    out["matched"] = sorted(_query_terms(text, line=line).items(), key=lambda kv: -kv[1])
    if exp is not None:                  # 只在使用语义时才多这个字段（关闭时输出形状不变）
        out["semantic"] = exp.as_dict()
    return out


def pick_for_lines(lines: list[dict], index: dict, *, aspect: str,
                   max_ratio: float = DEFAULT_MAX_RATIO,
                   min_gap: float = DEFAULT_MIN_GAP,
                   seed: int = 7,
                   min_score: float = DEFAULT_MATCH_MIN_SCORE,
                   max_uses: int = MAX_USES_PER_ITEM,
                   max_run: int = 2,
                   semantic: bool | None = None) -> list[dict]:
    """给整条片子分配 B-roll：每句一条结果，保证不重复、不扎堆、占比可控。

    规则（全部硬约束）：
      1. 同一素材 ≤ ``max_uses`` 次（默认 2）；
      2. 同一素材两次之间间隔 ≥ ``min_gap`` 秒（按句子 start 计）；
      3. 相邻两句不能是同一素材；
      4. 素材镜总数 ≤ ``max_ratio`` × 句数（默认 45%，其余留给卡片/代码背景）；
      5. 连续素材镜不超过 ``max_run`` 个（避免整段没有信息层）；
      6. 同 seed 同输入 → 同结果。

    ``lines`` 可以是 ``Line`` 对象列表或 dict 列表（需要 ``text``、``start``、
    ``end``、可选 ``emph``）。

    ``semantic``：查询是否做语义扩展（概念图谱，见 ``koubo.semantic``）。
    ``None`` 跟随 ``KOUBO_SEMANTIC``；``False`` 强制关闭 → 与接线前逐位一致。

    返回 ``[{"line_index", "item_id"|None, "score", "reason"}]``，长度 = len(lines)。
    """
    n = len(lines)
    if n == 0:
        return []

    def get(ln: Any, key: str, default: Any = None) -> Any:
        if isinstance(ln, dict):
            return ln.get(key, default)
        return getattr(ln, key, default)

    meta = []
    for i, ln in enumerate(lines):
        start = float(get(ln, "start", 0.0) or 0.0)
        end = float(get(ln, "end", start + 3.0) or start + 3.0)
        meta.append({"i": i, "start": start, "end": end,
                     "want": max(1.5, min(6.0, end - start + 0.4))})

    # 1) 给每句算候选（取前 10 名，带得分与理由）
    idf = _idf(index)
    items_by_id: dict[str, dict] | None = None
    cands: list[list[dict]] = []
    for ln, m in zip(lines, meta):
        text = get(ln, "text", "") or ""
        terms = _query_terms(text, line=None if isinstance(ln, dict) else ln)
        exp = _semantic_expansion(terms, text, semantic)
        want_s = (float(get(ln, "end", 0) or 0) - float(get(ln, "start", 0) or 0)
                  if float(get(ln, "end", 0) or 0) > float(get(ln, "start", 0) or 0) else None)
        ranked: list[dict] = []
        if terms and text.strip():
            # 海选只算分不拼理由（1000 条素材 × 每句都拼理由是纯浪费）
            for it in index.get("items") or []:
                score, _why = _score_item(
                    it, terms, aspect=aspect, idf=idf, want_seconds=want_s,
                    jitter=_jitter(seed, m["i"], it.get("id")), sem=exp, detail=False)
                if score >= min_score:
                    ranked.append({"id": it["id"], "path": it["path"],
                                   "score": round(score, 3), "reasons": [],
                                   "kind": it["kind"]})
            ranked.sort(key=lambda c: (-c["score"], c["id"]))
            ranked = ranked[:10]
            if ranked:
                if items_by_id is None:
                    items_by_id = {it["id"]: it for it in index.get("items") or []}
                for c in ranked:                       # 只给前 10 名补理由串
                    _s, why = _score_item(
                        items_by_id[c["id"]], terms, aspect=aspect, idf=idf,
                        want_seconds=want_s,
                        jitter=_jitter(seed, m["i"], c["id"]), sem=exp)
                    c["reasons"] = why
        cands.append(ranked)

    # 2) 全局贪心：分高的先占，占的时候检查多样性约束
    cap = max(1, int(n * max_ratio + 1e-9)) if n else 0
    cap = min(n, cap) if max_ratio < 1 else n
    pairs: list[tuple[float, int, str]] = []
    for i, ranked in enumerate(cands):
        for c in ranked:
            pairs.append((c["score"], i, c["id"]))
    pairs.sort(key=lambda p: (-p[0], p[1], p[2]))

    chosen: dict[int, dict] = {}
    uses: dict[str, list[int]] = {}
    cand_lookup = {(i, c["id"]): c for i, ranked in enumerate(cands) for c in ranked}

    def conflicts(item_id: str, i: int) -> str | None:
        if len(chosen) >= cap:
            return f"占比已达上限（{len(chosen)}/{cap} = {max_ratio:.0%}）"
        prev = uses.get(item_id, [])
        if len(prev) >= max_uses:
            return f"同一素材已用 {len(prev)} 次（上限 {max_uses}）"
        if prev and abs(meta[i]["start"] - meta[prev[-1]]["start"]) < min_gap:
            return (f"与上次使用间隔 {abs(meta[i]['start'] - meta[prev[-1]]['start']):.1f}s"
                    f" < {min_gap:g}s")
        if (i - 1) in chosen and chosen[i - 1]["item_id"] == item_id:
            return "与相邻镜重复"
        if (i + 1) in chosen and chosen[i + 1]["item_id"] == item_id:
            return "与相邻镜重复"
        # 连续素材镜不超过 max_run
        run = 0
        j = i - 1
        while j >= 0 and j in chosen:
            run += 1
            j -= 1
        if run >= max_run:
            return f"连续 {run} 个素材镜已到上限"
        return None

    blocked: dict[int, str] = {}
    for score, i, item_id in pairs:
        if i in chosen:
            continue
        why = conflicts(item_id, i)
        if why:
            blocked.setdefault(i, why)
            continue
        c = cand_lookup[(i, item_id)]
        chosen[i] = {"item_id": item_id, "path": c["path"], "score": score,
                     "reason": " ｜ ".join(c["reasons"] + [f"第 {len(uses.get(item_id, [])) + 1} 次使用"])}
        uses.setdefault(item_id, []).append(i)

    # 3) 修连续段：> max_run 的连段丢掉分最低的那几个
    def runs() -> list[list[int]]:
        out, cur = [], []
        for i in range(n):
            if i in chosen:
                cur.append(i)
            else:
                if len(cur) > 1:
                    out.append(cur)
                cur = []
        if len(cur) > 1:
            out.append(cur)
        return out

    changed = True
    while changed:
        changed = False
        for run in runs():
            if len(run) <= max_run:
                continue
            drop = min(run, key=lambda i: (chosen[i]["score"], i))
            c = chosen.pop(drop)
            uses[c["item_id"]] = [x for x in uses.get(c["item_id"], []) if x != drop]
            blocked[drop] = f"连续素材镜过多（>{max_run}），本句让给卡片/背景"
            changed = True
            break

    # 4) 输出（每句一条，None 也要有理由）
    out: list[dict] = []
    for i in range(n):
        c = chosen.get(i)
        if c:
            out.append({"line_index": i, "item_id": c["item_id"],
                        "score": round(c["score"], 3), "reason": c["reason"],
                        "path": c["path"]})
        else:
            if not cands[i]:
                reason = "无匹配素材（台词没有命中任何内容词）"
            else:
                reason = blocked.get(i) or "未选中：同类候选已被更靠前的句子占用"
            best = cands[i][0] if cands[i] else None
            out.append({"line_index": i, "item_id": None,
                        "score": round(best["score"], 3) if best else 0.0,
                        "reason": reason})
    return out


def coverage(picks: list[dict], lines: list[dict]) -> dict:
    """自检用：统计选中的占比、同一素材次数、最小间隔、连续段。"""
    def get(ln, k, d=None):
        return ln.get(k, d) if isinstance(ln, dict) else getattr(ln, k, d)

    picked = [p for p in picks if p["item_id"]]
    n = len(picks)
    uses: dict[str, list[int]] = {}
    for p in picked:
        uses.setdefault(p["item_id"], []).append(p["line_index"])
    gaps = []
    for ids in uses.values():
        for a, b in zip(ids, ids[1:]):
            gaps.append(abs(float(get(lines[b], "start", 0)) - float(get(lines[a], "start", 0))))
    run, best_run = 0, 0
    for p in picks:
        run = run + 1 if p["item_id"] else 0
        best_run = max(best_run, run)
    return {
        "lines": n, "material_shots": len(picked),
        "ratio": round(len(picked) / n, 3) if n else 0.0,
        "max_uses": max((len(v) for v in uses.values()), default=0),
        "min_gap_s": round(min(gaps), 2) if gaps else None,
        "max_run": best_run,
        "distinct_items": len(uses),
    }


# ------------------------------------------------------------------ 远程素材（可选）

PIXABAY_BASE = "https://pixabay.com/api"
PEXELS_BASE = "https://api.pexels.com"


class FetchResult(list):
    """``list[str]`` 的返回值，额外带 ``ok`` / ``reason`` / ``provider``。"""

    def __init__(self, paths: Iterable[str] = (), *, ok: bool = True, reason: str = "",
                 provider: str = "", query: str = "", index: dict | None = None):
        super().__init__(paths)
        self.ok = ok
        self.reason = reason
        self.provider = provider
        self.query = query
        self.index = index

    def __repr__(self) -> str:  # pragma: no cover
        return (f"FetchResult({list(self)!r}, ok={self.ok}, provider={self.provider!r}, "
                f"reason={self.reason!r})")


def stock_key() -> str:
    """读 ``KOUBO_STOCK_KEY``（Pixabay 或 Pexels 的 key 都行）。"""
    return (os.environ.get("KOUBO_STOCK_KEY") or "").strip()


def _api_base(provider: str) -> str:
    override = (os.environ.get("KOUBO_STOCK_API_BASE") or "").strip()
    if override:
        return override.rstrip("/")
    return PEXELS_BASE if provider == "pexels" else PIXABAY_BASE


def _http_json(url: str, *, headers: dict | None = None, timeout: float = 8.0) -> dict:
    req = urllib.request.Request(url, headers={
        "User-Agent": "koubo-stock/1.0 (+local offline studio)", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:   # noqa: S310 - 用户显式配置
        return json.loads(resp.read().decode("utf-8", "replace") or "{}")


def _download(url: str, dest: Path, *, timeout: float = 20.0, max_bytes: int = 60 << 20) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": "koubo-stock/1.0"})
    tmp = dest.with_suffix(dest.suffix + ".part")
    got = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as f:  # noqa: S310
        while True:
            chunk = resp.read(1 << 16)
            if not chunk:
                break
            got += len(chunk)
            if got > max_bytes:
                tmp.unlink(missing_ok=True)
                raise RuntimeError(f"文件超过 {max_bytes >> 20}MB，放弃")
            f.write(chunk)
    tmp.replace(dest)
    return got


def _write_sidecar(media: Path, query: str, provider: str, extra: dict | None = None) -> None:
    terms = _query_terms(query)
    tags = [t for t, _ in sorted(terms.items(), key=lambda kv: -kv[1])][:8] or [query[:12]]
    data = {"tags": tags, "title": query[:40], "source": provider, "fetched_at": _now_iso()}
    data.update(extra or {})
    (media.parent / (media.name + ".json")).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def fetch(query: str, *, n: int = 4, out_dir: str, provider: str = "pixabay") -> FetchResult:
    """按台词关键词抓几段素材到 ``out_dir``（写旁车 json，便于下次 scan 收进来）。

    - **没有 key 时立即返回空列表 + reason，不发任何网络请求、不报错。**
    - 只下载成功落到磁盘的路径才会出现在返回值里；失败逐条记进 ``reason``。
    - 环境变量：``KOUBO_STOCK_KEY``（必填才联网）、``KOUBO_STOCK_API_BASE``
      （自检时指向本地 mock server）、``KOUBO_STOCK_CACHE``（下载后自动并入该索引缓存）。
    """
    q = (query or "").strip()
    provider = (provider or "pixabay").strip().lower()
    if not q:
        return FetchResult(ok=False, reason="query 为空", provider=provider, query=q)
    key = stock_key()
    if not key:
        return FetchResult(ok=False, provider=provider, query=q,
                           reason="未设置 KOUBO_STOCK_KEY，跳过联网抓取（离线模式：只用本地素材 + 代码生成兜底）")
    if provider not in ("pixabay", "pexels"):
        return FetchResult(ok=False, provider=provider, query=q,
                           reason=f"不认识的 provider：{provider}（支持 pixabay / pexels）")
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    base = _api_base(provider)
    qq = urllib.parse.quote(q)
    headers = {}
    try:
        if provider == "pixabay":
            urls = [
                (f"{base}/videos/?key={key}&q={qq}&per_page={max(3, n)}&safesearch=true",
                 "pixabay-video"),
                (f"{base}/?key={key}&q={qq}&per_page={max(3, n)}&safesearch=true",
                 "pixabay-image"),
            ]
        else:
            headers = {"Authorization": key}
            urls = [
                (f"{base}/videos/search?query={qq}&per_page={max(3, n)}&orientation=all",
                 "pexels-video"),
                (f"{base}/v1/search?query={qq}&per_page={max(3, n)}", "pexels-image"),
            ]
        candidates: list[tuple[str, str]] = []   # (url, hint)
        used_kind = ""
        for url, hint in urls:
            try:
                data = _http_json(url, headers=headers)
            except Exception as exc:            # 网络问题不影响离线链路
                continue
            for u, h in _extract_urls(data, provider):
                candidates.append((u, hint))
                used_kind = h.split("-")[-1]
            if candidates:
                break
        if not candidates:
            return FetchResult(ok=False, provider=provider, query=q,
                               reason="远程搜索没有结果（或接口不可用），保持离线兜底")
        paths: list[str] = []
        errors: list[str] = []
        for idx, (u, hint) in enumerate(candidates[:max(1, n)]):
            ext = ".mp4" if ".mp4" in u.lower() else (".jpg" if ".jpg" in u.lower() else ".mp4")
            dest = out / f"{provider}_{_short_id(q, u, idx)}{ext}"
            side_extra = {"url": u, "query": q}
            try:
                if not dest.exists() or dest.stat().st_size == 0:
                    _download(u, dest)
                _write_sidecar(dest, q, provider, side_extra)
                paths.append(str(dest))
            except Exception as exc:
                errors.append(f"{Path(u).name or u}: {exc}")
        if not paths:
            return FetchResult(ok=False, provider=provider, query=q,
                               reason="下载失败：" + "；".join(errors[:3]))
        idx = None
        cache = (os.environ.get("KOUBO_STOCK_CACHE") or "").strip()
        if cache:
            try:                                  # 下完立刻并进索引缓存
                idx = scan([str(out)], cache_path=cache)
            except Exception:
                idx = None
        reason = f"从 {provider} 抓了 {len(paths)} 个{'视频' if used_kind == 'video' else '图片'}"
        if errors:
            reason += f"（{len(errors)} 个失败）"
        return FetchResult(paths, ok=True, reason=reason, provider=provider,
                           query=q, index=idx)
    except Exception as exc:                      # 兜底：任何异常都不冒泡给流水线
        return FetchResult(ok=False, provider=provider, query=q,
                           reason=f"抓取失败（不阻断出片）：{type(exc).__name__}: {exc}")


def _extract_urls(data: dict, provider: str) -> list[tuple[str, str]]:
    """从 Pixabay / Pexels 的响应里抽可下载地址（兼容 mock）。"""
    out: list[tuple[str, str]] = []
    if provider == "pixabay":
        for hit in data.get("hits") or []:
            if not isinstance(hit, dict):
                continue
            vids = hit.get("videos") or {}
            for key in ("medium", "small", "large", "tiny"):
                v = vids.get(key) or {}
                if isinstance(v, dict) and v.get("url"):
                    out.append((v["url"], "pixabay-video"))
                    break
            for key in ("largeImageURL", "webformatURL", "previewURL"):
                if hit.get(key):
                    out.append((hit[key], "pixabay-image"))
                    break
    else:
        for v in data.get("videos") or []:
            files = v.get("video_files") or []
            files = sorted(files, key=lambda f: abs((f.get("width") or 0) - 1080))
            for f in files:
                if f.get("link"):
                    out.append((f["link"], "pexels-video"))
                    break
        for ph in data.get("photos") or []:
            src = ph.get("src") or {}
            u = src.get("large2x") or src.get("large") or src.get("original")
            if u:
                out.append((u, "pexels-image"))
    seen, uniq = set(), []
    for u, h in out:
        if u not in seen:
            seen.add(u)
            uniq.append((u, h))
    return uniq


# ------------------------------------------------------------------ 自检

def _mock_server(media: dict[str, bytes], *, provider: str = "pixabay") -> tuple[Any, str]:
    """起一个本地假 Pixabay/Pexels，只在本机回环上，绝不碰外网。"""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    state = {"provider": provider}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):      # 静音
            pass

        def do_GET(self):                # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            here = f"http://127.0.0.1:{srv.server_address[1]}"
            if parsed.path.startswith("/media/"):
                name = parsed.path.rsplit("/", 1)[-1]
                body = media.get(name)
                if body is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path in ("/api/videos/", "/api/", "/videos/search", "/v1/search"):
                if self.headers.get("Authorization") in (None, "") and state["provider"] == "pexels":
                    self.send_error(401)
                    return
                q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0] or \
                    urllib.parse.parse_qs(parsed.query).get("query", [""])[0]
                payload: dict[str, Any] = {}
                if state["provider"] == "pixabay":
                    if parsed.path == "/api/videos/":
                        payload = {"hits": [{
                            "id": 1 + i, "tags": q, "duration": 8, "pageURL": here,
                            "videos": {"medium": {"url": f"{here}/media/mock{i}.mp4",
                                                  "width": 1080, "height": 1920,
                                                  "size": len(media.get(f"mock{i}.mp4", b""))}}
                        } for i in range(3)]}
                    else:
                        payload = {"hits": [{"id": 9 + i, "tags": q,
                                             "largeImageURL": f"{here}/media/mock{i}.mp4"}
                                            for i in range(2)]}
                else:
                    if parsed.path == "/videos/search":
                        payload = {"videos": [{"id": 1 + i, "video_files": [
                            {"link": f"{here}/media/mock{i}.mp4", "width": 1080, "height": 1920}
                        ]} for i in range(3)]}
                    else:
                        payload = {"photos": [{"id": 9 + i, "src": {
                            "original": f"{here}/media/mock{i}.mp4"}} for i in range(2)]}
                body = json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _make_mock_media(tmp: Path, n: int = 3) -> dict[str, bytes]:
    """造几段小 mp4 当 mock 素材（本机 ffmpeg，2 秒 1280x720）。"""
    tmp.mkdir(parents=True, exist_ok=True)
    out: dict[str, bytes] = {}
    for i in range(n):
        p = tmp / f"mock{i}.mp4"
        if not p.exists():
            subprocess.run([FFMPEG, "-y", "-v", "error", "-f", "lavfi",
                            "-i", f"testsrc2=size=1280x720:rate=24:duration=2",
                            "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
                            str(p)], check=False, timeout=60)
        if p.exists():
            out[f"mock{i}.mp4"] = p.read_bytes()
    return out


def _print(msg: str = "") -> None:
    print(msg, flush=True)


def _run_selftest(*, regen: bool = False) -> int:
    root = Path(__file__).resolve().parent.parent
    out_dir = root / "projects" / "_selftest" / "stock"
    out_dir.mkdir(parents=True, exist_ok=True)
    lib_dir = root / "assets" / "stock" / "test"
    cache = out_dir / "index.json"
    report: dict[str, Any] = {"started_at": _now_iso(), "steps": {}}
    fail: list[str] = []

    _print("=" * 72)
    _print("koubo.stock 自检")
    _print("=" * 72)

    # ---------- 0) 测试素材库 ----------
    _print("\n[0] 造测试素材库（scripts/make_test_library.py）")
    t0 = time.perf_counter()
    rc = subprocess.run([sys.executable, str(root / "scripts" / "make_test_library.py"),
                         "--out", str(lib_dir)], cwd=str(root)).returncode
    lib_ms = round((time.perf_counter() - t0) * 1000, 1)
    if rc != 0:
        fail.append(f"make_test_library 退出码 {rc}")
    n_files = sum(1 for f in lib_dir.rglob("*")
                  if f.is_file() and not f.name.endswith(".json")) if lib_dir.exists() else 0
    _print(f"    素材文件 {n_files} 个，耗时 {lib_ms} ms → {lib_dir}")
    report["steps"]["test_library"] = {"files": n_files, "ms": lib_ms}

    # ---------- 1) 首次扫描 ----------
    _print("\n[1] scan() 首次建索引")
    t0 = time.perf_counter()
    index = scan([str(lib_dir), str(root / "assets" / "stock" / "generated")],
                 cache_path=str(cache), refresh=True)
    first_ms = round((time.perf_counter() - t0) * 1000, 1)
    st = index["stats"]
    _print(f"    素材 {len(index['items'])} 条（图 {st['images']} / 视频 {st['videos']}）"
           f"，跳过 {st['skipped']}，耗时 {first_ms} ms")
    for w in index["warnings"]:
        _print(f"    warn: {w}")
    report["steps"]["scan_first"] = {"items": len(index["items"]), "ms": first_ms,
                                     "warnings": index["warnings"], **st}

    # ---------- 2) 缓存命中 ----------
    _print("\n[2] scan() 命中缓存")
    t0 = time.perf_counter()
    index2 = scan([str(lib_dir), str(root / "assets" / "stock" / "generated")],
                  cache_path=str(cache))
    cached_ms = round((time.perf_counter() - t0) * 1000, 1)
    hits = index2["stats"]["cache_hits"]
    _print(f"    复用 {hits}/{len(index2['items'])} 条，耗时 {cached_ms} ms"
           f"（缓存文件 {cache.stat().st_size / 1024:.0f} KB）")
    if len(index2["items"]) != len(index["items"]):
        fail.append("缓存命中后条目数不一致")
    if cached_ms > 200:
        fail.append(f"缓存命中耗时 {cached_ms}ms > 200ms")
    report["steps"]["scan_cached"] = {"ms": cached_ms, "cache_hits": hits}
    index = index2

    # ---------- 2b) 性能基准：1000 个素材 ----------
    _print("\n[2b] 性能基准：1000 个素材（首次 / 缓存）")
    perf_dir = out_dir / "perf"
    perf_cache = out_dir / "perf-index.json"
    try:
        import numpy as _np
        from PIL import Image as _Image
        perf_dir.mkdir(parents=True, exist_ok=True)
        have = len(list(perf_dir.glob("*.jpg")))
        if have < 1000:
            t0 = time.perf_counter()
            rng = _np.random.default_rng(7)
            for i in range(have, 1000):
                arr = rng.integers(20, 230, (135, 240, 3), dtype=_np.uint8)
                _Image.fromarray(arr, "RGB").save(perf_dir / f"perf_{i:04d}_素材.jpg", quality=80)
            _print(f"    造 {1000 - have} 张 240x135 小图，耗时 {time.perf_counter() - t0:.1f}s")
        t0 = time.perf_counter()
        perf_index = scan([str(perf_dir)], cache_path=str(perf_cache), refresh=True)
        perf_first = round((time.perf_counter() - t0) * 1000, 1)
        t0 = time.perf_counter()
        perf_index2 = scan([str(perf_dir)], cache_path=str(perf_cache))
        perf_hit = round((time.perf_counter() - t0) * 1000, 1)
        _print(f"    首次扫描 {len(perf_index['items'])} 条：{perf_first} ms"
               f"（预算 <10000）｜命中缓存：{perf_hit} ms（预算 <200）")
        report["steps"]["perf_1000"] = {"first_ms": perf_first, "cached_ms": perf_hit,
                                        "items": len(perf_index["items"])}
        if perf_first > 10000:
            fail.append(f"1000 个素材首次扫描 {perf_first}ms > 10s")
        if perf_hit > 200:
            fail.append(f"1000 个素材缓存命中 {perf_hit}ms > 0.2s")
    except Exception as exc:
        fail.append(f"性能基准失败：{exc}")

    # ---------- 3) 真实剧本配 B-roll ----------
    _print("\n[3] pick_for_lines() 真实剧本")
    plan_path = root / "projects" / "261126-这个枕头我劝你先别买-0806" / "plan.json"
    script_path = root / "examples" / "03-sales.txt"
    lines: list[dict] = []
    if plan_path.exists():
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        lines = [{"text": l["text"], "start": l["start"], "end": l["end"],
                  "kind": l.get("kind", "body"), "emph": l.get("emph") or []}
                 for l in plan.get("lines", [])]
    script_lines: list[str] = []
    if script_path.exists():
        script_lines = [ln.strip() for ln in script_path.read_text(encoding="utf-8").splitlines()
                        if ln.strip()]
    _print(f"    plan lines {len(lines)} 句，{script_path.name} {len(script_lines)} 行")
    aspect = "9:16"
    if plan_path.exists():
        p = json.loads(plan_path.read_text(encoding="utf-8"))
        aspect = aspect_of(p.get("width", 1080), p.get("height", 1920))
    picks = pick_for_lines(lines, index, aspect=aspect, seed=7)
    cov = coverage(picks, lines)
    _print(f"    画幅 {aspect}：{cov['material_shots']}/{cov['lines']} 句配到素材"
           f"（占比 {cov['ratio']:.0%}，上限 45%），用了 {cov['distinct_items']} 段不同素材")
    for p, ln in zip(picks, lines):
        tag = p["item_id"] or "—"
        name = Path(index and next((it["path"] for it in index["items"]
                                    if it["id"] == p["item_id"]), "")).name or ""
        _print(f"    [{ln['start']:5.1f}s] {ln['text'][:22]:<24} → {tag:<14} "
               f"{p['score']:5.2f}  {name:<26} {p['reason'][:70]}")
    _print(f"    约束检查：同素材最多 {cov['max_uses']} 次（≤2）｜最短同素材间隔 "
           f"{cov['min_gap_s'] if cov['min_gap_s'] is not None else 'n/a'}s（≥6）"
           f"｜连续素材镜 {cov['max_run']} 个（≤2）")
    if cov["max_uses"] > 2:
        fail.append("同一素材用了 >2 次")
    if cov["min_gap_s"] is not None and cov["min_gap_s"] < 6.0:
        fail.append("同一素材间隔 <6s")
    if cov["ratio"] > 0.45 + 1e-9:
        fail.append("素材占比 >45%")
    if cov["max_run"] > 2:
        fail.append("连续素材镜 >2")
    # 确定性
    picks_b = pick_for_lines(lines, index, aspect=aspect, seed=7)
    if [p["item_id"] for p in picks] != [p["item_id"] for p in picks_b]:
        fail.append("同 seed 结果不确定")
    (out_dir / "picks.json").write_text(json.dumps(
        {"aspect": aspect, "lines": lines, "picks": picks, "coverage": cov},
        ensure_ascii=False, indent=2), encoding="utf-8")
    report["steps"]["pick"] = {"coverage": cov, "aspect": aspect,
                               "picks": [{k: v for k, v in p.items() if k != "path"}
                                         for p in picks]}

    # 不同 seed 会有不同结果（说明抖动生效但不是随机崩坏）
    picks_c = pick_for_lines(lines, index, aspect=aspect, seed=11)
    diff = sum(1 for a, b in zip(picks, picks_c) if a["item_id"] != b["item_id"])
    _print(f"    seed 7 vs 11：{diff} 句选择不同（确定性 + 可换 seed 换口味）")
    report["steps"]["pick"]["seed_diff"] = diff

    # ---------- 4) 生成素材 ----------
    _print("\n[4] brollgen.generate() 6 主题 × 2 画幅")
    from . import brollgen
    gen_dir = root / "assets" / "stock" / "generated"
    t0 = time.perf_counter()
    made = brollgen.generate(out_dir=str(gen_dir), seconds=10.0, force=regen)
    gen_ms = round((time.perf_counter() - t0) * 1000, 1)
    skipped = sum(1 for v in (getattr(brollgen.generate, "last_timings", {}) or {}).values() if v == 0)
    if skipped:
        _print(f"    {skipped} 段已存在，跳过重编码（耗时沿用上次实测；加 --regen 或删文件可重建）")
    _print(f"    生成 {len(made)} 段，本次耗时 {gen_ms / 1000:.1f}s")
    timings = getattr(brollgen.generate, "last_timings", {})
    for k, v in (timings or {}).items():
        _print(f"    {k:<28} {v:.1f}s")
    sheet = out_dir / "_generated-sheet.png"
    try:
        brollgen.contact_sheet(made, out_path=str(sheet),
                               timings=getattr(brollgen.generate, "last_timings", {}))
        _print(f"    联系表 → {sheet}")
    except Exception as exc:
        fail.append(f"联系表生成失败：{exc}")
    if len(made) < 12:
        fail.append(f"生成素材只有 {len(made)} 段（期望 12）")
    report["steps"]["brollgen"] = {"files": len(made), "ms": gen_ms,
                                   "timings": timings, "sheet": str(sheet)}

    # ---------- 5) 远程 fetch：无 key ----------
    _print("\n[5a] fetch() 无 key 路径")
    saved_key = os.environ.pop("KOUBO_STOCK_KEY", None)
    try:
        r = fetch("咖啡 电脑 跑步", n=2, out_dir=str(out_dir / "remote"))
        _print(f"    ok={r.ok} 条数={len(r)} reason={r.reason}")
        if r.ok or r:
            fail.append("无 key 时应返回空列表")
    finally:
        if saved_key is not None:
            os.environ["KOUBO_STOCK_KEY"] = saved_key
    report["steps"]["fetch_nokey"] = {"ok": bool(r.ok), "reason": r.reason}

    # ---------- 6) 远程 fetch：本地 mock server ----------
    _print("\n[5b] fetch() 本地 mock server 路径（127.0.0.1，绝不发外网请求）")
    remote_dir = out_dir / "remote"
    if remote_dir.exists():                 # 每轮从干净的下载目录开始（计数可复现）
        shutil.rmtree(remote_dir, ignore_errors=True)
    media = _make_mock_media(out_dir / "mock")
    srv, base = _mock_server(media, provider="pixabay")
    old_env = {k: os.environ.get(k) for k in ("KOUBO_STOCK_KEY", "KOUBO_STOCK_API_BASE",
                                              "KOUBO_STOCK_CACHE")}
    mock_cache = out_dir / "remote-index.json"
    try:
        os.environ["KOUBO_STOCK_KEY"] = "mock-key"
        os.environ["KOUBO_STOCK_API_BASE"] = base + "/api"   # pixabay 的根是 .../api
        os.environ["KOUBO_STOCK_CACHE"] = str(mock_cache)
        got = fetch("咖啡 办公 电脑", n=3, out_dir=str(out_dir / "remote"))
        _print(f"    pixabay(mock)：ok={got.ok} 下载 {len(got)} 个 → {[Path(p).name for p in got]}")
        _print(f"    reason：{got.reason}")
        if not got.ok or len(got) < 3:
            fail.append(f"mock pixabay 下载失败：{got.reason}")
        if got.index:
            _print(f"    自动进索引：{len(got.index['items'])} 条 → {mock_cache.name}")
        # 已下载素材参与匹配
        if got.index:
            hit = match("咖啡", got.index, min_score=0.5)
            _print(f"    新素材已进索引且可被台词匹配：{'是' if hit else '否'}"
                   f"{'（' + Path(hit['path']).name + f'，score {hit[chr(115)+chr(99)+chr(111)+chr(114)+chr(101)]}' + '）' if hit else ''}")
        # pexels 形状
        srv2, base2 = _mock_server(media, provider="pexels")
        os.environ["KOUBO_STOCK_API_BASE"] = base2
        got2 = fetch("数据 图表", n=2, out_dir=str(out_dir / "remote"), provider="pexels")
        _print(f"    pexels(mock)：ok={got2.ok} 下载 {len(got2)} 个 reason={got2.reason}")
        if not got2.ok or not got2:
            fail.append(f"mock pexels 下载失败：{got2.reason}")
        srv2.shutdown()
    finally:
        srv.shutdown()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    report["steps"]["fetch_mock"] = {"ok": bool(got.ok), "count": len(got),
                                     "reason": got.reason,
                                     "pexels_ok": bool(got2.ok), "pexels_count": len(got2)}

    # ---------- 汇总 ----------
    report["finished_at"] = _now_iso()
    report["failures"] = fail
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
    _print("\n" + "=" * 72)
    if fail:
        _print(f"自检失败 {len(fail)} 项：")
        for f in fail:
            _print("  ✗ " + f)
        _print(f"明细：{out_dir / 'report.json'}")
        return 1
    _print(f"自检全部通过 ✓   产物目录：{out_dir}")
    _print("=" * 72)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="koubo.stock", description="素材库索引 / 匹配 / 抓取")
    ap.add_argument("--selftest", action="store_true", help="跑完整自检")
    ap.add_argument("--regen", action="store_true", help="自检时强制重编码生成素材")
    ap.add_argument("--scan", nargs="*", default=None, help="扫描这些目录并打印摘要")
    ap.add_argument("--cache", default=None, help="索引缓存路径")
    ap.add_argument("--refresh", action="store_true", help="忽略缓存重建")
    ap.add_argument("--match", default=None, help="按这句话试匹配")
    ap.add_argument("--aspect", default="9:16")
    args = ap.parse_args(argv)
    if args.selftest:
        return _run_selftest(regen=args.regen)
    if args.scan is not None:
        index = scan(args.scan or ["assets/stock"], cache_path=args.cache, refresh=args.refresh)
        st = index["stats"]
        _print(f"素材 {len(index['items'])} 条（图 {st.get('images')} / 视频 {st.get('videos')}），"
               f"耗时 {st.get('elapsed_ms')} ms")
        for w in index["warnings"]:
            _print("warn: " + w)
        if args.match:
            hit = match(args.match, index, aspect=args.aspect)
            _print(json.dumps(hit, ensure_ascii=False, indent=2) if hit else "没匹配到")
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":                        # pragma: no cover
    raise SystemExit(main())
