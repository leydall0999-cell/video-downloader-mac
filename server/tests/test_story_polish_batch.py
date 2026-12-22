"""全文润色回归（2026-12-14）：段数守恒 + 坏 JSON 兜底。

用户点「✨ 全文润色」时整篇 500 段一起发来：一批给太多会超 max_tokens 被截断，
旧的单段接口根本接不住。这里钉住「无论模型怎么吐，段数都不能少」。
"""
import json
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())

import app  # noqa: F401  先完整加载，避免 routers.story 循环导入
import routers.story as st  # noqa: E402
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _stub_cloud_prompt(monkeypatch):
    """离线桩：润色配方边界不走真实云端（2026-12-22 起需登录云端账号 token）。"""
    def fake(action, **kw):
        if action == "_polish_prompt_batch":
            batch = kw.get("batch") or []
            lines = "\n".join("%d. %s" % (i + 1, t) for i, t in enumerate(batch))
            return ("必须原样返回 %d 段\n原文：\n%s" % (len(batch), lines))
        return "原文：\n1. %s" % (kw.get("text") or "")
    monkeypatch.setattr(st, "_story_cloud_prompt", fake)


def test_batch_polish_preserves_all_paragraphs(monkeypatch):
    texts = ["第%d段：这是一句正史解说词。" % i for i in range(1, 24)]
    calls = []

    def fake_chat(prompt, max_tokens=3000, temperature=0.7, timeout=240):
        calls.append(prompt)
        orig = re.findall(r"^\d+\. (.*)$", prompt.split("原文：")[-1], re.M)
        return json.dumps({"texts": ["润色：" + x for x in orig]},
                          ensure_ascii=False), {"prompt_tokens": 10,
                                                "completion_tokens": 10}

    monkeypatch.setattr(st, "_chat", fake_chat)
    out = st.story_polish(st.StoryPolishRequest(name="朱元璋", texts=texts))
    assert out["paragraphs"] == 23
    assert len(out["texts"]) == 23
    assert all(x.startswith("润色：") for x in out["texts"])
    assert len(calls) == 3          # 10 + 10 + 3 三段，绝不一次塞 23 段
    assert out["usage"]["calls"] == 3
    assert "必须原样返回 10 段" in calls[0]


def test_batch_polish_survives_plain_lines(monkeypatch):
    """模型不出 JSON、只按行吐文字时按行抢救，段数仍守恒。"""
    texts = ["原%d" % i for i in range(6)]

    def fake_chat(prompt, **kw):
        return "\n".join("%d. 改写%d" % (i + 1, i + 1) for i in range(6)), {}

    monkeypatch.setattr(st, "_chat", fake_chat)
    out = st.story_polish(st.StoryPolishRequest(texts=texts))
    assert out["texts"] == ["改写%d" % i for i in range(1, 7)]


def test_batch_polish_never_drops_paragraphs(monkeypatch):
    """输出被截断只剩一段时，整批保留原文，宁可不润色也不丢正文。"""
    texts = ["原文%d" % i for i in range(12)]

    def fake_chat(prompt, **kw):
        return "只返回了一段", {}

    monkeypatch.setattr(st, "_chat", fake_chat)
    out = st.story_polish(st.StoryPolishRequest(texts=texts))
    assert out["texts"] == texts


def test_single_paragraph_api_unchanged(monkeypatch):
    monkeypatch.setattr(st, "_chat", lambda p, **kw: ("新的一段", {}))
    out = st.story_polish(st.StoryPolishRequest(text="旧的一段"))
    assert out["text"] == "新的一段"
