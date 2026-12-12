"""口播工坊 —— 核心数据模型（所有模块共享的词汇表）。

设计原则：数据即时间轴。任何一步产物都能序列化成 JSON 落到 projects/<id>/ 下，
可以单独重跑、单独审看，不依赖内存状态。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any


# ---------------------------------------------------------------- 口播文本

@dataclass
class Word:
    """一个词（中文 TTS 边界回调通常按字/词给出）。"""
    text: str
    start: float          # 相对整片起始，秒
    end: float

    def to_dict(self) -> dict:
        return {"text": self.text, "start": round(self.start, 3), "end": round(self.end, 3)}


@dataclass
class Line:
    """一条字幕（通常 = 一句话）。"""
    text: str
    start: float
    end: float
    words: list[Word] = field(default_factory=list)
    kind: str = "body"                      # hook | body | cta
    emph: list[str] = field(default_factory=list)   # 需要高亮的词/短语
    pause_after: float = 0.18               # 句尾停顿
    # 文案分析出的画面提示（数值/步骤/对比/疑问/引用…），visuals 用它挑模板
    hints: dict[str, Any] = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["words"] = [w.to_dict() for w in self.words]
        return d


# ---------------------------------------------------------------- 画面

@dataclass
class Shot:
    """底层画面单元（轨 V1）：一段有确定时长的底片。

    kind:
      bg        代码生成的动态背景（渐变/粒子/网格/纸纹）
      image     静帧素材，Ken Burns 推拉
      video     视频素材，裁切填充 + 变速对齐
      talking   口播 A-roll（真人录像或数字人成片）
      title     开篇大字
      chapter   章节页
      solid     纯色过场
    """
    kind: str
    start: float
    end: float
    src: str | None = None
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Overlay:
    """叠加层单元（轨 V2）：卡片 / 数据 / 贴纸 / 关键词强调。

    template 由 koubo/cards.py 提供（title / keypoint / stat / quote /
    steps / compare / terminal / lower-third ...）。
    animation: rise | fade | slide-left | slide-right | pop | wipe | none
    """
    template: str
    start: float
    end: float
    data: dict[str, Any] = field(default_factory=dict)
    animation: str = "rise"
    anchor: str = "center"          # center | top | bottom | lower-third
    width: int = 880                # 卡片出图宽度（像素，最终按画幅缩放）

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Cue:
    """音效/音乐提示点。"""
    kind: str                      # sfx | music
    name: str                      # whoosh | pop | ding | riser | cut ...
    at: float
    gain_db: float = -6.0
    duration: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------- 蓝图

@dataclass
class Plan:
    """一条视频的完整蓝图：引擎只吃 Plan，吐 mp4。"""
    title: str
    lines: list[Line] = field(default_factory=list)
    shots: list[Shot] = field(default_factory=list)
    overlays: list[Overlay] = field(default_factory=list)
    cues: list[Cue] = field(default_factory=list)
    duration: float = 0.0
    style: str = "knowledge"
    platform: str = "douyin"
    width: int = 1080
    height: int = 1920
    fps: int = 30
    narration: str | None = None            # narration.wav 相对路径
    bgm: dict[str, Any] = field(default_factory=dict)   # {"track":..., "gain_db":...}

    def to_dict(self) -> dict:
        d = asdict(self)
        d["lines"] = [l.to_dict() for l in self.lines]
        d["shots"] = [s.to_dict() for s in self.shots]
        d["overlays"] = [o.to_dict() for o in self.overlays]
        d["cues"] = [c.to_dict() for c in self.cues]
        return d

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)

    @classmethod
    def load(cls, path: str) -> "Plan":
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        lines = []
        for l in raw.pop("lines", []):
            ws = [Word(**w) for w in l.pop("words", [])]
            lines.append(Line(words=ws, **l))
        shots = [Shot(**s) for s in raw.pop("shots", [])]
        overlays = [Overlay(**o) for o in raw.pop("overlays", [])]
        cues = [Cue(**c) for c in raw.pop("cues", [])]
        return cls(lines=lines, shots=shots, overlays=overlays, cues=cues, **raw)
