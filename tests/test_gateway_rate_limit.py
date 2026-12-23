"""LLM 网关每令牌限流 + max_tokens 上限（红队 2026-12-23 第七轮）。

网关此前**没有任何限流** —— 只校验令牌有效/已吊销，从不限「用了多少」。桌面 App
把令牌明文放在本机可读文件里，一旦分发/泄露，任何人拿令牌就能以运营方真实成本
无限刷 LLM / 抠图。这里补两层：
  1. 每令牌滑动窗口限流（默认 60 次/分，per-token 可 "rpm" 覆盖）→ 超限 429；
  2. chat/completions 的 max_tokens 按上游 `max_tokens_cap` 封顶 → 超出 400。

本测试只验**纯函数逻辑**与**源码接线**，不起 fastapi TestClient（该环境未装 fastapi）。
"""
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

_here = Path(__file__).resolve().parent
_gw_src = _here.parent / "deploy" / "gateway" / "gateway.py"


class _FakeApp:
    def get(self, *a, **k):
        def deco(fn):
            return fn
        return deco

    def post(self, *a, **k):
        def deco(fn):
            return fn
        return deco


@pytest.fixture(scope="module")
def gw():
    """加载 gateway.py，用轻量 stub 挡住 fastapi/httpx；退出时恢复 sys.modules。"""
    saved = {k: sys.modules.get(k) for k in
             ("fastapi", "fastapi.responses", "httpx", "gateway_rate")}

    def _stub(name: str) -> ModuleType:
        m = ModuleType(name)
        sys.modules[name] = m
        return m

    fastapi = _stub("fastapi")
    class _HTTPException(Exception):
        def __init__(self, status_code=400, detail=""):
            self.status_code, self.detail = status_code, detail
            super().__init__(detail)
    fastapi.HTTPException = _HTTPException
    fastapi.FastAPI = lambda *a, **k: _FakeApp()
    fastapi.Header = lambda default=None, **k: default
    fastapi.Request = object
    fr = _stub("fastapi.responses")
    fr.JSONResponse = object
    fr.StreamingResponse = object

    httpx = _stub("httpx")
    httpx.Timeout = lambda *a, **k: object()
    httpx.RequestError = type("RequestError", (Exception,), {})

    spec = importlib.util.spec_from_file_location("gateway_rate", _gw_src)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["gateway_rate"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def _reset(g):
    with g._rate_lock:
        g._rate_hits.clear()


def test_rate_limit_blocks_after_threshold(gw):
    _reset(gw)
    meta = {"rpm": 3}
    assert gw._token_rate_ok("tok-a", meta) is True
    assert gw._token_rate_ok("tok-a", meta) is True
    assert gw._token_rate_ok("tok-a", meta) is True
    assert gw._token_rate_ok("tok-a", meta) is False     # 第 4 次超限


def test_rate_limit_per_token_independent(gw):
    _reset(gw)
    meta = {"rpm": 2}
    assert gw._token_rate_ok("tok-x", meta) is True
    assert gw._token_rate_ok("tok-x", meta) is True
    assert gw._token_rate_ok("tok-x", meta) is False    # tok-x 满
    assert gw._token_rate_ok("tok-y", meta) is True      # tok-y 不受 tok-x 影响


def test_rate_limit_falls_back_to_default_rpm(gw):
    _reset(gw)
    meta = {}
    for _ in range(min(gw.RATE_DEFAULT_RPM, 5)):
        assert gw._token_rate_ok("tok-d", meta) is True


def test_rate_limit_window_slides(gw):
    """过期窗口命中应被清掉，允许再次通过。"""
    _reset(gw)
    meta = {"rpm": 1}
    assert gw._token_rate_ok("tok-s", meta) is True
    assert gw._token_rate_ok("tok-s", meta) is False
    with gw._rate_lock:
        gw._rate_hits["tok-s"].clear()
        gw._rate_hits["tok-s"].append(gw.time.time() - gw.RATE_WINDOW_SECONDS - 1)
    assert gw._token_rate_ok("tok-s", meta) is True


def test_authenticate_wires_rate_limit(gw):
    """源码守卫：_authenticate 校验通过后必须调用 _token_rate_ok，超限抛 429。"""
    src = _gw_src.read_text(encoding="utf-8")
    assert "_token_rate_ok(token, meta)" in src
    assert "status_code=429" in src


def test_max_tokens_cap_source_guard(gw):
    """源码守卫：chat/completions 有默认 max_tokens 封顶，超出回 400。"""
    src = _gw_src.read_text(encoding="utf-8")
    assert "MAX_TOKENS_CAP_DEFAULT" in src
    assert "max_tokens_cap" in src
    assert "max_tokens too large" in src
    assert gw.MAX_TOKENS_CAP_DEFAULT >= 8000  # 业务实际最大 8000，不能误伤
