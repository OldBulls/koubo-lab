"""口播工坊 —— 全局配置：目录、画幅、风格预设、平台规格。

所有模块只从这里读"长什么样"，不要在业务代码里写死颜色/字号/边距。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
FONTS = ASSETS / "fonts"   # 随包分发：霞鹜文楷(OFL)；MiSans 因许可禁止再分发，需自备
BGM_DIR = ASSETS / "bgm"
SFX_DIR = ASSETS / "sfx"
TEMPLATES = ASSETS / "cards"
WORKSPACE = Path(os.environ.get("KOUBO_WORKSPACE", ROOT / "projects"))
WORKSPACE.mkdir(parents=True, exist_ok=True)


def which_chrome() -> str | None:
    cands = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
    ]
    for c in cands:
        if os.path.exists(c):
            return c
    return None


CHROME = which_chrome()


# ---------------------------------------------------------------- 平台规格

@dataclass
class Platform:
    key: str
    name: str
    width: int
    height: int
    # 字幕安全区（距画面底部像素），避开平台 UI 遮挡
    safe_bottom: int
    safe_side: int
    # 平台上架要求
    max_seconds: int | None
    title_limit: int
    desc_limit: int
    tag_count: int
    upload_url: str
    aspect_hint: str = ""
    notes: str = ""


PLATFORMS: dict[str, Platform] = {
    p.key: p for p in [
        Platform("douyin", "抖音", 1080, 1920, 470, 72, 180, 30, 1000, 5,
                 "https://creator.douyin.com/creator-micro/content/upload",
                 "9:16", "封面竖版 1080x1440；标题带 2-3 个话题"),
        Platform("shipinhao", "微信视频号", 1080, 1920, 440, 72, 180, 22, 1000, 4,
                 "https://channels.weixin.qq.com/platform/post/create",
                 "9:16", "视频号偏熟龄，开头 3 秒别太快"),
        Platform("xiaohongshu", "小红书", 1080, 1440, 380, 72, 180, 20, 1000, 8,
                 "https://creator.xiaohongshu.com/publish/publish?target=video",
                 "3:4", "封面 3:4 1080x1440 最重要；正文可带 emoji"),
        Platform("bilibili", "B站", 1920, 1080, 110, 96, 1800, 80, 2000, 8,
                 "https://member.bilibili.com/platform/upload/video/frame",
                 "16:9", "分区投稿；简介可放时间线"),
        Platform("kuaishou", "快手", 1080, 1920, 470, 72, 180, 30, 1000, 4,
                 "https://cp.kuaishou.com/article/publish/video",
                 "9:16", "老铁语气，标题口语化"),
        Platform("youtube", "YouTube Shorts", 1080, 1920, 300, 72, 60, 100, 5000, 3,
                 "https://studio.youtube.com/channel/upload",
                 "9:16", "标题英文更吃香，标签放描述里"),
    ]
}


# ---------------------------------------------------------------- 风格预设

@dataclass
class Style:
    key: str
    name: str
    # 背景
    bg_from: str
    bg_to: str
    bg_kind: str = "gradient"          # gradient | mesh | grid | paper | noise
    # 主色 / 强调色（十六进制）
    accent: str = "#FFD166"
    text: str = "#FFFFFF"
    # 字幕
    # 默认用可随仓库分发的霞鹜文楷（OFL）；想要 MiSans 黑体效果，自行下载放到 assets/fonts/ 即自动启用
    sub_font: str = "LXGW WenKai"
    sub_size: int = 86
    sub_bold: bool = True
    sub_outline: int = 7
    sub_shadow: int = 3
    sub_highlight: str = "accent"      # accent | white | custom
    sub_highlight_color: str = ""
    sub_max_chars: int = 12            # 单行最多字
    sub_style: str = "pop"             # pop | karaoke | plain | box
    # 卡片
    card_theme: str = "glass"          # glass | paper | neon | bold
    card_radius: int = 40
    # 节奏
    shot_seconds: tuple[float, float] = (2.6, 4.2)   # B-roll 单镜时长区间
    transition: str = "fade"           # fade | slide | whip | zoom | cut
    transition_seconds: float = 0.28
    sfx: bool = True
    sfx_gain_db: float = -12.0
    bgm_mood: str = "calm"             # calm | upbeat | tech | emotional
    bgm_gain_db: float = -22.0
    # 其它
    logo_text: str = ""
    progress_bar: bool = True


STYLES: dict[str, Style] = {
    s.key: s for s in [
        Style("knowledge", "知识科普", "#0B1120", "#243B6B", bg_kind="mesh",
              accent="#64D2FF", sub_style="pop", shot_seconds=(2.8, 4.4),
              transition="fade", bgm_mood="tech"),
        Style("story", "情绪故事", "#1A0B06", "#5A2A15", bg_kind="gradient",
              accent="#FFB86B", sub_style="karaoke", shot_seconds=(3.2, 5.0),
              transition="fade", bgm_mood="emotional", sub_size=92),
        Style("sales", "带货种草", "#170012", "#5B0033", bg_kind="mesh",
              accent="#FF5C8A", sub_style="pop", shot_seconds=(2.0, 3.0),
              transition="whip", sfx_gain_db=-9.0, bgm_mood="upbeat", sub_size=94),
        Style("news", "财经资讯", "#04120E", "#0E3B2E", bg_kind="grid",
              accent="#FFD166", sub_style="plain", shot_seconds=(3.0, 4.6),
              transition="slide", bgm_mood="calm"),
        Style("minimal", "极简白", "#F5F3EE", "#E4DED2", bg_kind="paper",
              accent="#0F172A", text="#141414", sub_style="box", sub_outline=0,
              sub_highlight_color="#F5A524", card_theme="paper",
              transition="cut", bgm_mood="calm"),
    ]
}



# ---------------------------------------------------------------- BGM 自动挑选

BGM_MOOD_ALIASES: dict[str, list[str]] = {
    "calm": ["calm", "quiet", "ambient", "chill", "soft", "lofi", "温柔", "安静", "舒缓", "轻音乐"],
    "tech": ["tech", "electronic", "digital", "future", "synth", "科技", "电子", "未来"],
    "upbeat": ["upbeat", "happy", "energ", "pop", "drive", "欢快", "轻快", "活力", "节奏"],
    "emotional": ["emotional", "piano", "sad", "cinematic", "warm", "情绪", "治愈", "温暖", "钢琴"],
}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac"}


def pick_bgm(mood: str, extra_dirs: list[str] | None = None,
             pinned: str | None = None) -> str | None:
    """按风格情绪挑 BGM：钉死的优先，其次按文件名关键词，最后退回任意一首。

    用户把自己的曲子丢进 assets/bgm/（或 options.bgm_dirs 指的目录）就会被自动收进来：
    文件名带 calm/tech/upbeat/emotional 或中文关键词即可自动归类。
    """
    if pinned:
        return pinned if os.path.exists(pinned) else None
    dirs = [BGM_DIR] + [Path(d) for d in (extra_dirs or [])]
    files: list[Path] = []
    for d in dirs:
        try:
            if not Path(d).exists():
                continue
            files += [f for f in sorted(Path(d).iterdir())
                      if f.is_file() and f.suffix.lower() in AUDIO_EXT]
        except OSError:
            continue
    if not files:
        return None
    aliases = BGM_MOOD_ALIASES.get(mood, [])

    def score(f: Path) -> int:
        name = f.stem.lower()
        s = 0
        if mood.lower() in name:
            s += 10
        s += sum(3 for a in aliases if a in name)
        if f.suffix.lower() == ".wav":
            s += 1
        return s

    best = max(files, key=score)
    # 一首都不沾情绪词时，退回第一首（至少别静音）
    return str(best) if score(best) > 0 else str(files[0])


def resolve_style(key: str | None) -> Style:
    return STYLES.get(key or "knowledge", STYLES["knowledge"])


def resolve_platform(key: str | None) -> Platform:
    return PLATFORMS.get(key or "douyin", PLATFORMS["douyin"])


def project_dir(pid: str) -> Path:
    d = WORKSPACE / pid
    d.mkdir(parents=True, exist_ok=True)
    for sub in ("audio", "clips", "cards", "out", "publish"):
        (d / sub).mkdir(exist_ok=True)
    return d
