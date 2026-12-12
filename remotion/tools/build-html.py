#!/usr/bin/env python3
"""口播工坊 · Remotion 桥：把「模板 + 数据 + 风格」变成一段 HTML 片段 + CSS 变量。

只读调用 ``koubo/cards.py`` 的排版层（``_ctx`` / ``_render_tpl`` / ``style_tokens``），
**不修改、不重写** 任何视觉：字号自适应、中文断词、四种材质、配色派生全部还是原来那一套。
Remotion 那边只负责"时间轴"（每帧把状态插值成 inline style），不负责"画得对不对"。

输入（stdin，JSON）
--------------------
{"template": "steps", "style": "knowledge", "width": 880, "data": {...}}

输出（stdout，JSON）
--------------------
{"template","theme","style","width","canvas_w","vars": {--x: v},
 "body": "<div class="card …>…</div>", "font_css": "@font-face{…}",
 "info": {...}, "warnings": [...]}

失败：stderr 打原因，退出码非 0（上游据此退回现有渲染路径）。
"""
from __future__ import annotations

import json
import os
import sys
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def fail(msg: str, code: int = 1) -> "NoReturn":  # type: ignore[name-defined]
    sys.stderr.write(f"build-html: {msg}\n")
    raise SystemExit(code)


def main() -> None:
    raw = sys.stdin.read()
    try:
        req = json.loads(raw or "{}")
    except ValueError as exc:
        fail(f"stdin 不是合法 JSON: {exc}")
        return

    template = str(req.get("template") or "").strip()
    style_key = str(req.get("style") or "knowledge").strip()
    data = req.get("data") or {}
    if not isinstance(data, dict):
        fail(f"data 必须是对象，拿到 {type(data).__name__}")
        return
    if not template:
        fail("缺少 template")
        return

    try:
        from koubo import cards as C          # noqa: N812  (延迟导入：把 ImportError 也变成可读错误)
    except Exception:                          # noqa: BLE001
        traceback.print_exc()
        fail("无法 import koubo.cards（venv / 依赖缺失？）")
        return

    if template not in C.TEMPLATES:
        fail(f"未知模板 {template!r}，可用：{', '.join(C.list_templates())}")
        return

    width = int(req.get("width") or C.DEFAULT_WIDTH)
    width = max(C.WIDTH_MIN, min(C.WIDTH_MAX, width))

    try:
        style, theme = C.resolve_style(style_key)
        tokens, info = C.style_tokens(style, theme, width)
        ctx = C._ctx(template, data, width=width)
        body = C._render_tpl(C._asset(f"templates/{template}.html"), ctx)
        font_css = C._font_css()
    except KeyError as exc:
        fail(f"{template}: 数据缺字段 {exc}（看 koubo/cards.py 的 TEMPLATES['{template}']）")
        return
    except Exception as exc:                   # noqa: BLE001
        traceback.print_exc()
        fail(f"{template}: 排版失败 {exc}")
        return

    flags = C.animation_flags(template, style_key, data)
    out = {
        "template": template,
        "style": style.key,
        "theme": theme,
        "width": width,
        "canvas_w": width + 2 * int(round(C.BLEED * width / C.BASE_WIDTH)),
        "bleed": int(round(C.BLEED * width / C.BASE_WIDTH)),
        "vars": tokens,
        "body": body,
        "font_css": font_css,
        "info": {
            "theme": theme,
            "style": style.key,
            "anim_safe": flags["anim_safe"],
            "full_bleed": flags["full_bleed"],
            "scale_safe": flags["scale_safe"],
            "recommended": flags["recommended"],
            "card_theme": getattr(style, "card_theme", ""),
            "sub_font": getattr(style, "sub_font", ""),
        },
        "warnings": C.warnings(),
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
