#!/usr/bin/env python3
"""造一个"像用户丢进来的"测试素材库（30 个文件）。

用途：给 ``koubo/stock.py`` 的自检提供真实感数据，覆盖这些情况：

  15 张图片   不同主题 / 色调 / 画幅（含 9:16、16:9、3:4、低分辨率 960x540）
  10 段视频   3~8 秒，横竖混排，带运动感（ffmpeg lavfi 合成，无外部下载）
   5 个干扰项 3 个坏文件（截断 jpg / 假 png / 0 字节 mp4）+ 2 个超小图

每份素材都配 ``<同名>.json`` 旁车文件（``{"tags": [...], "title": "..."}``），
模拟"用户自己打好的标签"。目录按主题分层，顺便测试"文件夹名当 tag"。

用法::

    ./.venv/bin/python scripts/make_test_library.py            # 默认 assets/stock/test
    ./.venv/bin/python scripts/make_test_library.py --out /tmp/x --force
"""
from __future__ import annotations

import argparse
import json
import math
import random
import shutil
import subprocess
import zlib
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
FFMPEG = "/opt/homebrew/bin/ffmpeg" if Path("/opt/homebrew/bin/ffmpeg").exists() else "ffmpeg"

# ---------------------------------------------------------------- 素材清单

# (相对路径, 尺寸, 主色, 副色, tags, title, 装饰类型)
IMAGES: list[tuple[str, tuple[int, int], tuple[int, int, int], tuple[int, int, int],
                   list[str], str, str]] = [
    ("coffee/coffee_latte_咖啡杯", (1080, 1920), (86, 54, 34), (214, 168, 116),
     ["咖啡", "咖啡杯", "热饮", "早餐", "暖色"], "早晨一杯拿铁特写", "cup"),
    ("office/office_laptop_笔记本电脑", (1920, 1080), (18, 32, 58), (96, 166, 220),
     ["电脑", "笔记本", "办公", "屏幕", "冷色", "科技"], "办公桌上的笔记本电脑", "ui"),
    ("sport/run_outdoor_跑步户外", (1080, 1920), (22, 58, 46), (176, 206, 122),
     ["跑步", "运动", "户外", "公园", "自然"], "清晨公园跑步", "path"),
    ("sleep/bed_room_卧室睡觉", (1080, 1920), (10, 14, 30), (74, 86, 132),
     ["睡觉", "睡眠", "床", "卧室", "休息", "暗", "枕头", "枕套", "被子",
      "记忆棉", "颈椎"], "夜里关灯后的卧室和枕头", "window"),
    ("money/cash_钞票现金", (1080, 1920), (44, 40, 18), (208, 172, 74),
     ["钱", "钞票", "现金", "价格", "购物"], "一沓现金特写", "fan"),
    ("phone/phone_screen_手机屏幕", (1080, 1920), (12, 12, 16), (140, 150, 170),
     ["手机", "屏幕", "扫码", "支付", "文字"], "手机屏幕上的一行行字", "ui"),
    ("office/meeting_whiteboard_会议白板", (1920, 1080), (228, 226, 218), (58, 74, 96),
     ["办公室", "会议", "白板", "讨论", "亮", "文字"], "白板上的流程图", "board"),
    ("city/city_night_城市夜景", (1920, 1080), (8, 12, 26), (240, 196, 92),
     ["城市", "夜景", "街头", "灯光", "暗"], "城市夜景灯海", "city"),
    ("work/keyboard_键盘代码", (1920, 1080), (14, 16, 22), (108, 210, 255),
     ["键盘", "打字", "代码", "电脑", "工作", "文字"], "机械键盘敲代码", "keys"),
    ("book/books_阅读笔记", (1080, 1440), (206, 190, 160), (72, 58, 44),
     ["书", "书架", "阅读", "笔记", "暖色"], "摊开的书和笔记本", "pages"),
    ("gym/dumbbell_健身房哑铃", (1080, 1920), (26, 16, 14), (232, 112, 64),
     ["健身", "健身房", "哑铃", "运动", "力量"], "健身房里的哑铃", "bar"),
    ("kitchen/cooking_做饭美食", (1920, 1080), (58, 36, 22), (232, 174, 96),
     ["厨房", "做饭", "美食", "家常菜", "暖色"], "灶台上的家常菜", "pan"),
    ("nature/sunset_sky_日落天空", (1080, 1920), (36, 22, 58), (246, 158, 92),
     ["天空", "日落", "自然", "户外", "暖色"], "傍晚的天空", "sun"),
    ("people/portrait_friend_人像朋友", (1080, 1920), (28, 26, 30), (226, 186, 158),
     ["人像", "人物", "朋友", "访谈", "有人像"], "朋友对着镜头说话", "face"),
    ("stock/warehouse_仓库库存", (1080, 1920), (40, 46, 52), (150, 158, 168),
     ["库存", "仓库", "快递", "包装", "货架", "原价", "囤货"], "仓库货架", "shelf"),
]

# (相对路径, 尺寸, 时长, 主色, 副色, tags, title)
VIDEOS: list[tuple[str, tuple[int, int], float, int, int,
                  list[str], str]] = [
    ("city/city_walk_城市街头.mp4", (1280, 720), 5.0, 0x0B1120, 0x2C4A6B,
     ["城市", "街头", "通勤", "走路", "夜景"], "街头走路 handheld"),
    ("coffee/coffee_pour_倒咖啡.mp4", (720, 1280), 4.0, 0x2A1A10, 0xD6A870,
     ["咖啡", "倒水", "咖啡杯", "早餐", "暖色"], "手冲咖啡"),
    ("sport/run_morning_晨跑.mp4", (720, 1280), 6.0, 0x16301F, 0xB0CE7A,
     ["跑步", "运动", "户外", "晨跑", "自然"], "晨跑的脚步"),
    ("work/typing_code_打字.mp4", (1280, 720), 3.5, 0x0A0C14, 0x6BD2FF,
     ["键盘", "打字", "代码", "电脑", "工作"], "代码滚动"),
    ("money/pay_scan_扫码支付.mp4", (640, 360), 3.0, 0x241E0A, 0xE4C878,
     ["手机", "支付", "扫码", "钱", "购物"], "扫码支付"),
    ("office/meeting_会议室.mp4", (1920, 1080), 7.0, 0x1A2436, 0x94A8C0,
     ["办公室", "会议", "讨论", "工作", "文字"], "会议室里人来人往"),
    ("nature/forest_森林.mp4", (1280, 720), 8.0, 0x102A1E, 0x88B87C,
     ["自然", "森林", "户外", "树", "绿色"], "森林透光"),
    ("phone/phone_scroll_刷手机.mp4", (720, 1280), 5.0, 0x101016, 0x9AA4B8,
     ["手机", "屏幕", "刷视频", "文字", "暗"], "深夜刷手机"),
    ("sleep/alarm_闹钟.mp4", (720, 1280), 6.0, 0x0A0E1C, 0x6E82B4,
     ["睡觉", "闹钟", "早起", "卧室", "时间"], "闹钟亮起"),
    ("gym/workout_训练.mp4", (1280, 720), 4.5, 0x1E1210, 0xE07040,
     ["健身", "运动", "训练", "健身房", "力量"], "器械训练"),
]

BAD_FILES = ["broken/truncated_照片.jpg", "broken/fake_截图.png",
             "broken/empty_录像.mp4"]
TINY_IMAGES = [("tiny/4x4_thumbnail.png", (4, 4)),
               ("tiny/320x240_小样.png", (320, 240))]


# ---------------------------------------------------------------- 画图小工具

def _gradient(w: int, h: int, c0: tuple[int, int, int], c1: tuple[int, int, int],
              *, radial: bool = True, angle: float = 0.0) -> Image.Image:
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    if radial:
        cx, cy = w * 0.5, h * 0.45
        d = np.sqrt((xx - cx) ** 2 / (w * 0.75) ** 2 + (yy - cy) ** 2 / (h * 0.72) ** 2)
        t = np.clip(d, 0, 1)
    else:
        t = (xx * math.cos(angle) + yy * math.sin(angle))
        t = (t - t.min()) / max(1e-6, t.max() - t.min())
    t = t[..., None]
    a = np.array(c0, dtype=np.float32)
    b = np.array(c1, dtype=np.float32)
    arr = a * (1 - t) + b * t
    return Image.fromarray(arr.clip(0, 255).astype(np.uint8), "RGB")


def _blobs(im: Image.Image, rng: random.Random, n: int, color: tuple[int, int, int],
           *, alpha: int = 40, rmin: float = 0.06, rmax: float = 0.4) -> Image.Image:
    w, h = im.size
    layer = Image.new("RGBA", im.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for _ in range(n):
        r = rng.uniform(rmin, rmax) * min(w, h) * 0.5
        cx = rng.uniform(0, w)
        cy = rng.uniform(0, h)
        a = int(alpha * rng.uniform(0.5, 1.0))
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=color + (a,))
    layer = layer.filter(ImageFilter.GaussianBlur(radius=min(w, h) * 0.05))
    return Image.alpha_composite(im.convert("RGBA"), layer).convert("RGB")


def _grain(im: Image.Image, rng: random.Random, amount: float = 6.0) -> Image.Image:
    arr = np.asarray(im).astype(np.float32)
    noise = np.random.default_rng(rng.randrange(1 << 31)).normal(0, amount, (im.size[1], im.size[0]))
    arr = arr + noise[..., None].astype(np.float32)
    return Image.fromarray(arr.clip(0, 255).astype(np.uint8), "RGB")


def _deco(im: Image.Image, kind: str) -> Image.Image:
    """给素材加点"像不像那个东西"的笔画。"""
    w, h = im.size
    layer = Image.new("RGBA", im.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    if kind == "cup":
        cx, cy, r = w * 0.5, h * 0.52, min(w, h) * 0.22
        d.ellipse([cx - r, cy - r * 0.75, cx + r, cy + r * 0.75],
                  fill=(240, 226, 210, 235))
        d.ellipse([cx - r * 0.78, cy - r * 0.58, cx + r * 0.78, cy + r * 0.58],
                  fill=(150, 96, 58, 255))
        d.ellipse([cx - r * 0.3, cy - r * 0.24, cx + r * 0.3, cy + r * 0.24],
                  fill=(232, 214, 194, 255))
    elif kind == "ui":                        # 屏幕/文字感
        for i in range(9):
            y = h * (0.22 + i * 0.06)
            ww = w * (0.2 + 0.08 * ((i * 7) % 5))
            d.rounded_rectangle([w * 0.2, y, w * 0.2 + ww, y + h * 0.022],
                                radius=4, fill=(230, 238, 250, 150))
    elif kind == "path":
        d.polygon([(w * 0.5, h * 0.75), (w * 0.86, h * 0.80), (w * 0.14, h * 0.80)],
                  fill=(196, 184, 150, 190))
    elif kind == "window":
        d.rectangle([w * 0.12, h * 0.18, w * 0.44, h * 0.55], fill=(120, 140, 200, 90))
    elif kind == "fan":
        for i in range(6):
            y = h * (0.35 + i * 0.03)
            d.rounded_rectangle([w * 0.28, y, w * 0.72, y + h * 0.018],
                                radius=6, fill=(226, 208, 150, 210))
    elif kind == "board":
        d.rectangle([w * 0.08, h * 0.12, w * 0.72, h * 0.8], fill=(250, 250, 246, 230))
        for i in range(4):
            y = h * (0.22 + i * 0.14)
            d.rectangle([w * 0.14, y, w * 0.14 + w * 0.3, y + h * 0.03],
                        fill=(60, 76, 96, 200))
    elif kind == "city":
        for i in range(26):
            x = w * (0.03 + i * 0.036)
            hh = h * (0.18 + 0.1 * ((i * 5) % 4))
            d.rectangle([x, h - hh, x + w * 0.022, h], fill=(26, 34, 52, 230))
            for j in range(int(hh / (h * 0.05))):
                if (i + j) % 3:
                    continue
                d.rectangle([x + w * 0.004, h - hh + j * h * 0.05,
                             x + w * 0.014, h - hh + j * h * 0.05 + h * 0.012],
                            fill=(250, 214, 140, 190))
    elif kind == "keys":
        for r in range(4):
            for c in range(12):
                x = w * (0.12 + c * 0.062)
                y = h * (0.5 + r * 0.1)
                d.rounded_rectangle([x, y, x + w * 0.05, y + h * 0.07],
                                    radius=6, fill=(38, 42, 52, 235))
            if r % 2 == 0:
                d.rectangle([w * 0.12, h * 0.5 + r * h * 0.1 + h * 0.02,
                             w * 0.86, h * 0.5 + r * h * 0.1 + h * 0.03],
                            fill=(108, 210, 255, 120))
    elif kind == "pages":
        d.polygon([(w * 0.1, h * 0.5), (w * 0.5, h * 0.42),
                   (w * 0.92, h * 0.5), (w * 0.5, h * 0.9)],
                  fill=(246, 242, 232, 230))
        for i in range(6):
            y = h * (0.52 + i * 0.03)
            d.rectangle([w * 0.22, y, w * 0.22 + w * 0.34, y + h * 0.008],
                        fill=(120, 110, 100, 150))
    elif kind == "bar":
        d.rounded_rectangle([w * 0.18, h * 0.48, w * 0.82, h * 0.54],
                            radius=10, fill=(58, 62, 68, 240))
        for x in (0.22, 0.72):
            d.ellipse([w * x, h * 0.42, w * (x + 0.07), h * 0.60],
                      fill=(26, 28, 32, 250))
    elif kind == "pan":
        d.ellipse([w * 0.3, h * 0.45, w * 0.72, h * 0.9], fill=(46, 44, 42, 240))
        d.ellipse([w * 0.36, h * 0.52, w * 0.66, h * 0.84], fill=(214, 150, 70, 250))
    elif kind == "sun":
        d.ellipse([w * 0.34, h * 0.42, w * 0.66, h * 0.62], fill=(255, 214, 150, 200))
    elif kind == "face":
        cx, cy, r = w * 0.5, h * 0.44, min(w, h) * 0.19
        d.ellipse([cx - r, cy - r * 1.15, cx + r, cy + r * 1.15],
                  fill=(228, 186, 158, 255))       # 肤色
        d.ellipse([cx - r * 0.36, cy - r * 0.22, cx - r * 0.16, cy - r * 0.02],
                  fill=(40, 34, 32, 255))
        d.ellipse([cx + r * 0.16, cy - r * 0.22, cx + r * 0.36, cy - r * 0.02],
                  fill=(40, 34, 32, 255))
        d.arc([cx - r * 0.3, cy + r * 0.05, cx + r * 0.3, cy + r * 0.55],
              start=20, end=160, fill=(120, 70, 62, 255), width=max(2, int(r * 0.07)))
        d.rounded_rectangle([cx - r * 1.6, cy + r * 1.1, cx + r * 1.6, h],
                            radius=int(r * 0.4), fill=(60, 66, 84, 255))
    elif kind == "shelf":
        for i in range(3):
            y = h * (0.3 + i * 0.22)
            d.rectangle([w * 0.06, y, w * 0.94, y + h * 0.02], fill=(80, 86, 96, 240))
            for j in range(6):
                x = w * (0.1 + j * 0.14)
                d.rectangle([x, y - h * 0.14, x + w * 0.1, y],
                            fill=(150, 140, 120, 240))
    layer = layer.filter(ImageFilter.GaussianBlur(radius=max(1.0, min(w, h) * 0.0015)))
    return Image.alpha_composite(im.convert("RGBA"), layer).convert("RGB")


def _vignette(im: Image.Image, strength: float = 0.45) -> Image.Image:
    w, h = im.size
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    d = np.sqrt(((xx - w / 2) / (w / 2)) ** 2 + ((yy - h / 2) / (h / 2)) ** 2)
    mask = np.clip(1.0 - strength * np.clip(d - 0.55, 0, 2) ** 1.4, 0.35, 1.0)
    arr = np.asarray(im).astype(np.float32) * mask[..., None]
    return Image.fromarray(arr.clip(0, 255).astype(np.uint8), "RGB")


def make_image(path: Path, size: tuple[int, int], c0: tuple[int, int, int],
               c1: tuple[int, int, int], deco: str, rng: random.Random) -> None:
    w, h = size
    im = _gradient(w, h, c0, c1, radial=True)
    im = _blobs(im, rng, 7, tuple(min(255, c + 24) for c in c1), alpha=38)
    if deco:
        im = _deco(im, deco)
    im = im.filter(ImageFilter.GaussianBlur(radius=max(0.4, min(w, h) * 0.0012)))
    im = _grain(im, rng, 4.0)
    im = _vignette(im, 0.4)
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, quality=88)


def make_video(path: Path, size: tuple[int, int], seconds: float, c0: int, c1: int) -> bool:
    """用 lavfi gradients + noise + vignette 合成一段"有运动感"的素材。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    w, h = size
    rate = 30
    vf = ("noise=alls=6:allf=t+u,"
          f"vignette=angle=PI/5,"
          f"eq=saturation=1.06:contrast=1.02,format=yuv420p")
    cmd = [FFMPEG, "-y", "-v", "error",
           "-f", "lavfi",
           "-i", (f"gradients=s={w}x{h}:c0=0x{c0:06X}:c1=0x{c1:06X}"
                  f":speed=0.015:duration={seconds}:rate={rate}:x0=0:y0=0"
                  f":x1={w}:y1={h}"),
           "-vf", vf, "-t", f"{seconds}",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "27",
           "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print(f"    ! {path.name} 生成失败：{r.stderr.strip().splitlines()[-1:]}", flush=True)
        return False
    return True


def write_sidecar(media: Path, tags: list[str], title: str, **extra) -> None:
    data = {"tags": tags, "title": title}
    data.update(extra)
    media.with_suffix(media.suffix + ".json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def build(out_dir: str | Path, *, force: bool = False) -> dict:
    out = Path(out_dir)
    if force and out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(20261126)
    made: dict[str, int] = {"images": 0, "videos": 0, "bad": 0, "skipped": 0}

    for rel, size, c0, c1, tags, title, deco in IMAGES:
        p = out / f"{rel}.jpg"
        if p.exists() and p.stat().st_size > 0 and not force:
            made["skipped"] += 1
        else:
            make_image(p, size, c0, c1, deco, random.Random(zlib.crc32(rel.encode())))
            made["images"] += 1
        write_sidecar(p, tags, title, width=size[0], height=size[1])

    for rel, size, seconds, c0, c1, tags, title in VIDEOS:
        p = out / rel
        if p.exists() and p.stat().st_size > 0 and not force:
            made["skipped"] += 1
        elif make_video(p, size, seconds, c0, c1):
            made["videos"] += 1
        write_sidecar(p, tags, title, width=size[0], height=size[1], duration=seconds)

    # 干扰项 1：截断的 jpg（前 4KB 有效头 + 垃圾）
    p = out / BAD_FILES[0]
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists() or force:
        head = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
        p.write_bytes(head + bytes(rng.randrange(256) for _ in range(4000)))
        made["bad"] += 1
    # 干扰项 2：假 png（PNG magic + 垃圾字节）
    p = out / BAD_FILES[1]
    if not p.exists() or force:
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(rng.randrange(256) for _ in range(6000)))
        made["bad"] += 1
    # 干扰项 3：0 字节 mp4
    p = out / BAD_FILES[2]
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists() or force:
        p.write_bytes(b"")
        made["bad"] += 1
    # 干扰项 4/5：4x4 缩略图 + 320x240 小样（能读，但分辨率极低）
    for rel, size in TINY_IMAGES:
        p = out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and not force:
            made["skipped"] += 1
            continue
        im = _gradient(size[0], size[1], (60, 60, 70), (170, 170, 180), radial=True)
        im.save(p)
        made["bad"] += 1
        write_sidecar(p, ["缩略图", "小样"], "极小尺寸干扰项", width=size[0], height=size[1])

    total = sum(1 for f in out.rglob("*") if f.is_file() and not f.name.endswith(".json"))
    return {"dir": str(out), "total": total, **made}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="造测试素材库（30 个文件）")
    ap.add_argument("--out", default=str(ROOT / "assets" / "stock" / "test"))
    ap.add_argument("--force", action="store_true", help="清空重建")
    args = ap.parse_args(argv)
    import time
    t0 = time.perf_counter()
    info = build(args.out, force=args.force)
    ms = (time.perf_counter() - t0) * 1000
    print(f"测试素材库：{info['total']} 个媒体文件"
          f"（新图 {info['images']} / 新视频 {info['videos']} / 干扰 {info['bad']}"
          f" / 复用 {info['skipped']}），耗时 {ms:.0f} ms")
    print(f"目录：{info['dir']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
