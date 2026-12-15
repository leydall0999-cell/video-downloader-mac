"""模型内容过滤自动重试回归（2026-12-14）。

用户「完整一生」创作中途报 502 / contentFilter code 1301：智谱 glm-5.3-flashx
偶发把讲史输出判为敏感（role=assistant，输出侧拦截）。24 章攒在内存里，
任一章被拦就整本作废。这里钉住 _chat 的中性化重试行为。
"""
import io
import json
import os
import sys
import tempfile
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_isolated_home = tempfile.mkdtemp()
os.environ["HOME"] = _isolated_home  # 隔离真实 ~/.video-downloader/llm_story_profiles.json，防止本机多备用配置污染断言
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())

import app  # noqa: F401
import routers.story as st  # noqa: E402

FILTER_BODY = json.dumps({
    "contentFilter": {"level": 1, "role": "assistant"},
    "error": {"code": "1301", "message": "系统检测到输入或生成内容可能包含不安全或敏感内容"},
}, ensure_ascii=False)


class _Resp:
    def __init__(self, content):
        self._raw = json.dumps({
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 7},
        }).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._raw


def _http_error(code, body):
    return urllib.error.HTTPError("http://test", code, "err", {},
                                  io.BytesIO(body.encode("utf-8")))


def _install(monkeypatch, outcomes):
    """outcomes: 每次调用返回 _Resp 或抛 HTTPError。返回记录 payload 的列表。"""
    monkeypatch.setattr(st, "_llm_config",
                        lambda: ("https://open.bigmodel.cn/api/paas/v4", "k", "glm-5.3-flashx"))
    monkeypatch.setattr(st.time, "sleep", lambda _n: None)
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(json.loads(req.data.decode("utf-8")))
        out = outcomes[len(calls) - 1] if len(calls) <= len(outcomes) else outcomes[-1]
        if isinstance(out, urllib.error.HTTPError):
            # 同一个异常对象复用多次：重置缓冲，否则 _chat 第二次读拿到空 body
            try:
                out.fp.seek(0)
            except Exception:  # noqa: BLE001
                pass
            raise out
        return out

    monkeypatch.setattr(st.urllib.request, "urlopen", fake_urlopen)
    return calls


def test_is_filter_error():
    assert st._is_filter_error(400, FILTER_BODY)
    assert st._is_filter_error(400, '{"error":{"code":"1301"}}')
    assert st._is_filter_error(400, "内容可能包含敏感内容")
    assert not st._is_filter_error(400, '{"error":{"code":"1210"}}')
    assert not st._is_filter_error(429, FILTER_BODY)
    assert not st._is_filter_error(500, FILTER_BODY)


def test_filter_error_retries_then_succeeds(monkeypatch):
    calls = _install(monkeypatch, [_http_error(400, FILTER_BODY), _Resp("正文")])
    content, usage = st._chat("原始提示词", temperature=0.8)
    assert content == "正文"
    assert usage["prompt_tokens"] == 5
    assert len(calls) == 2, calls
    assert "中性" in calls[1]["messages"][0]["content"]
    assert calls[1]["temperature"] < calls[0]["temperature"]
    assert calls[0]["messages"][0]["content"] == "原始提示词"
    assert calls[0]["reasoning_effort"] == "low"


def test_filter_error_all_retries_fail(monkeypatch):
    calls = _install(monkeypatch, [_http_error(400, FILTER_BODY)])
    try:
        st._chat("提示词", temperature=0.7)
        assert False, "应当抛出 HTTPException"
    except app.HTTPException as exc:
        assert exc.status_code == 502
        assert "1301" in str(exc.detail)
    assert len(calls) == 3
    assert calls[0]["temperature"] == 0.7
    assert round(calls[1]["temperature"], 2) == 0.45
    assert calls[2]["temperature"] == 0.2
    assert "再次强调" in calls[2]["messages"][0]["content"]


def test_non_filter_error_no_retry(monkeypatch):
    calls = _install(monkeypatch, [_http_error(429, '{"error":{"code":"429"}}')])
    try:
        st._chat("提示词")
        assert False, "应当抛出 HTTPException"
    except app.HTTPException as exc:
        assert "429" in str(exc.detail)
    assert len(calls) == 1, "非过滤错误不该重试"


def test_http_1210_no_retry(monkeypatch):
    """thinking 参数错误（1210）不是过滤，重试没有意义。"""
    calls = _install(monkeypatch, [_http_error(400, '{"error":{"code":"1210"}}')])
    try:
        st._chat("提示词")
        assert False, "应当抛出 HTTPException"
    except app.HTTPException:
        pass
    assert len(calls) == 1
