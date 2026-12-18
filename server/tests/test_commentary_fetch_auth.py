# -*- coding: utf-8 -*-
"""守卫：解说相关端点 /api/commentary/* 的前端 fetch 必须带鉴权头。

2026-12-18 事故：三处试听（voice-preview）用裸 fetch，未带 Authorization，
被自家 _login_gate（_LOGIN_GATED_ALL_METHOD_PREFIXES = ("/api/commentary",)）
回 401「解说功能需要登录后使用」——已登录用户点试听照样失败。
渲染走 request() 封装带头所以正常，表象是「渲染能跑、试听报未登录」。

同时 voice-library / voice-sample / file / preview 等解说端点都在同一门禁下，
一并纳入守卫，避免只修试听、别的按钮继续踩。

合法鉴权封装：authBearerHeaders() / storyHeaders()（讲史模块自带鉴权头）。
"""
import re
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[2] / "web" / "app.js"
AUTH_MARKERS = ("authBearerHeaders()", "storyHeaders()")


def _fetch_blocks(src: str):
    """取出每个 fetch('/api/commentary...'...) 起的调用块（约 260 字符）。"""
    out = []
    for m in re.finditer(r"fetch\(\s*[`'\"](?:/api/commentary|`/api/commentary)", src):
        out.append(src[m.start():m.start() + 260])
    return out


def test_all_commentary_fetches_carry_auth():
    src = APP_JS.read_text(encoding="utf-8")
    blocks = _fetch_blocks(src)
    assert blocks, "没有找到任何 /api/commentary fetch，守卫疑似失效或路径变了"
    missing = [b[:90] for b in blocks
               if not any(mk in b for mk in AUTH_MARKERS)]
    assert not missing, (
        "以下 /api/commentary fetch 未带鉴权头，已登录用户会被门禁 401 拦截：\n"
        + "\n".join(missing)
    )


def test_voice_preview_calls_carry_auth():
    src = APP_JS.read_text(encoding="utf-8")
    hits = [m for m in re.finditer(r"fetch\('/api/commentary/voice-preview'", src)]
    # 桌面版 3 处、网页版 1 处；只钉「存在且全部带鉴权」，不钉死数量。
    assert len(hits) >= 1, "未找到 voice-preview 试听调用点"
    for m in hits:
        block = src[m.start():m.start() + 220]
        assert any(mk in block for mk in AUTH_MARKERS), (
            "voice-preview 裸 fetch 未带鉴权：\n" + block[:120]
        )


if __name__ == "__main__":
    pytest.main([__file__, "-q"])
