"""云端服务 /healthz 运行时级联自检（红队 2026-12-23 深挖）。

锁定三道防线：
  · license_server._self_check   —— 授权中心（已在 test_healthz_selfcheck.py 覆盖）
  · pay_server._self_check       —— 支付服务（碰钱，失明后果最重）
  · update_server._self_check    —— 更新分发（客户端升级唯一入口）
  · gateway /gw/health 的 checks —— LLM 网关（保持 ok 语义兼容 + 补明细）

三个服务都用**独立模块名**加载，避免与既有测试共享 sys.modules 单例污染。
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

_here = Path(__file__).resolve().parent
_deploy = _here.parent / "deploy"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ── pay_server ────────────────────────────────────────────────────────────── #
_pay = _load("pay_server_hz", _deploy / "pay_server.py")


def _pay_check(name: str) -> dict:
    for c in _pay._self_check()["checks"]:
        if c["name"] == name:
            return c
    raise AssertionError(f"missing pay check: {name}")


def test_pay_secret_missing_is_error(monkeypatch):
    monkeypatch.setattr(_pay, "SECRET", "")
    c = _pay_check("secret")
    assert c["level"] == "error" and not c["ok"]


def test_pay_grant_token_missing_is_error(monkeypatch):
    monkeypatch.setattr(_pay, "GRANT_TOKEN", "")
    c = _pay_check("grant_token")
    assert c["level"] == "error" and not c["ok"]


def test_pay_orders_writable_probe(monkeypatch, tmp_path):
    monkeypatch.setattr(_pay, "ORDERS_PATH", tmp_path / "sub" / "pay_orders.json")
    c = _pay_check("orders_writable")
    assert c["level"] == "ok" and c["ok"], c


def test_pay_grant_upstream_unreachable_is_error(monkeypatch):
    monkeypatch.setattr(_pay, "GRANT_URL", "http://127.0.0.1:1/api/license/grant")
    c = _pay_check("grant_upstream")
    assert c["level"] == "error" and not c["ok"], c


def test_pay_overall_degraded_on_error(monkeypatch, tmp_path):
    monkeypatch.setattr(_pay, "SECRET", "")
    r = _pay._self_check()
    assert r["status"] == "degraded" and r["error_count"] >= 1


# ── update_server ─────────────────────────────────────────────────────────── #
_upd = _load("update_server_hz", _deploy / "update_server.py")


def test_update_latest_missing_is_error(monkeypatch, tmp_path):
    monkeypatch.setattr(_upd, "UPDATE_DIR", tmp_path)
    r = _upd._self_check()
    assert r["status"] == "degraded"
    names = {c["name"] for c in r["checks"]}
    assert "latest_json" in names
    c = [x for x in r["checks"] if x["name"] == "latest_json"][0]
    assert c["level"] == "error"


def test_update_dir_missing_is_error(monkeypatch, tmp_path):
    monkeypatch.setattr(_upd, "UPDATE_DIR", tmp_path / "nope")
    r = _upd._self_check()
    assert r["status"] == "degraded"
    assert r["checks"][0]["name"] == "update_dir"
    assert r["checks"][0]["level"] == "error"


def test_update_all_ready_is_ok(monkeypatch, tmp_path):
    (tmp_path / "latest.json").write_text('{"version":"1.2.18"}', encoding="utf-8")
    (tmp_path / "app.zip").write_text("x", encoding="utf-8")
    monkeypatch.setattr(_upd, "UPDATE_DIR", tmp_path)
    monkeypatch.setattr(_upd, "STATS_PATH", tmp_path / "s" / "d.json")
    r = _upd._self_check()
    assert r["status"] == "ok", r


def test_update_healthz_intercepted_before_serve():
    """源码守卫：/healthz 必须在 _serve 之前拦截，否则被当文件解析成 404。"""
    src = (_deploy / "update_server.py").read_text(encoding="utf-8")
    assert '("/healthz", "/api/healthz")' in src
    assert 'self._serve(with_body=True)' in src
    assert 'def _self_check()' in src


# ── gateway /gw/health ────────────────────────────────────────────────────── #
_gw = _load("gateway_hz", _deploy / "gateway" / "gateway.py")


def test_gateway_health_keeps_ok_semantics():
    """`ok` 字段语义必须保持 = key && base_url（客户端依赖，不得破坏兼容）。"""
    src = (_deploy / "gateway" / "gateway.py").read_text(encoding="utf-8")
    assert '"ok": bool(key and up.get("base_url"))' in src
    assert '"checks": checks' in src


def test_gateway_health_upstream_missing_reports_error(monkeypatch, tmp_path):
    monkeypatch.setattr(_gw, "UPSTREAM_FILE", tmp_path / "upstream.json")
    monkeypatch.setattr(_gw, "TOKENS_FILE", tmp_path / "tokens.json")
    monkeypatch.setattr(_gw, "USAGE_FILE", tmp_path / "usage.jsonl")
    monkeypatch.setattr(_gw, "MATTING_FILE", tmp_path / "matting.json")
    from fastapi.testclient import TestClient
    c = TestClient(_gw.app)
    r = c.get("/gw/health")
    assert r.status_code == 200          # gateway health 恒 200（客户端连通探测）
    body = r.json()
    assert body["ok"] is False           # 无上游 key → ok 仍为 false
    ups = [x for x in body["checks"] if x["name"] == "upstream"][0]
    assert ups["level"] == "error"


def test_gateway_health_full_ready(monkeypatch, tmp_path):
    (tmp_path / "upstream.json").write_text(
        json.dumps({"api_key": "sk-x", "base_url": "https://api.deepseek.com",
                    "models": ["m"]}), encoding="utf-8")
    (tmp_path / "tokens.json").write_text(
        json.dumps({"tokens": {"t1": {"name": "a", "enabled": True}}}), encoding="utf-8")
    (tmp_path / "matting.json").write_text(json.dumps({"ak": "x"}), encoding="utf-8")
    monkeypatch.setattr(_gw, "UPSTREAM_FILE", tmp_path / "upstream.json")
    monkeypatch.setattr(_gw, "TOKENS_FILE", tmp_path / "tokens.json")
    monkeypatch.setattr(_gw, "USAGE_FILE", tmp_path / "usage.jsonl")
    monkeypatch.setattr(_gw, "MATTING_FILE", tmp_path / "matting.json")
    from fastapi.testclient import TestClient
    c = TestClient(_gw.app)
    r = c.get("/gw/health")
    body = r.json()
    assert body["ok"] is True
    assert body["error_count"] == 0


def test_gateway_health_deep_probe_off_by_default():
    """深挖：默认（不传 deep）不得真调上游 /models（避免每次 healthz 计费/限流）。"""
    src = (_deploy / "gateway" / "gateway.py").read_text(encoding="utf-8")
    assert 'def health(deep: str | None = None)' in src
    assert 'deep or ""' in src or 'deep).strip().lower()' in src
    assert '"upstream_live"' in src


# ── vdl-cookie daemon（源码级守卫：本地无 Playwright/resolver 依赖，不 import）── #
def test_cookie_healthz_has_selfcheck():
    src = (_deploy / "vdl-cookie" / "vdl_cookie_daemon.py").read_text(encoding="utf-8")
    assert "def _self_check()" in src
    assert "VDL_BILI_SESSDATA" in src and '"sessdata"' in src
    assert "report = _self_check()" in src
    assert '200 if report["status"] == "ok" else 503' in src


# ── 深挖：cookie daemon 监听地址收敛（原 0.0.0.0 把 B 站 Cookie/SSRF 面暴露公网）── #
def test_cookie_binds_loopback_by_default():
    src = (_deploy / "vdl-cookie" / "vdl_cookie_daemon.py").read_text(encoding="utf-8")
    # 默认监听地址必须来自 VDL_COOKIE_BIND_HOST，且回落到 127.0.0.1，而非硬编码 0.0.0.0。
    assert 'VDL_COOKIE_BIND_HOST' in src
    assert 'os.environ.get("VDL_COOKIE_BIND_HOST", "127.0.0.1")' in src
    assert 'ThreadingHTTPServer((host, API_PORT), _Handler)' in src
    # 不得再出现裸 0.0.0.0 作为监听地址。
    assert 'ThreadingHTTPServer(("0.0.0.0"' not in src


# ── 深挖：/v1/resolve SSRF 防护（url 会被 Playwright goto 打开）── #
def test_cookie_resolve_blocks_private_urls():
    src = (_deploy / "vdl-cookie" / "vdl_cookie_daemon.py").read_text(encoding="utf-8")
    assert "def _url_is_safe" in src
    assert '169.254.169.254' in src
    assert 'metadata.google.internal' in src
    # do_resolve 必须在进入 resolver 前调用校验
    assert '_url_is_safe(url)' in src
    assert '非法的链接' in src


def test_update_host_still_configurable():
    src = (_deploy / "update_server.py").read_text(encoding="utf-8")
    # update_server 仍是 App 直链 8765，默认保持 0.0.0.0（可经 VDL_UPDATE_HOST 覆盖），
    # 但须保留该显式覆盖开关，供将来切 nginx 反代后收紧。
    assert 'VDL_UPDATE_HOST' in src
    assert '"--host"' in src


# ── pay_server 空 sign/hash 显式拒绝（深挖：不依赖 SDK/compare_digest 空值行为）── #
def test_pay_notify_empty_sign_rejected():
    src = (_deploy / "pay_server.py").read_text(encoding="utf-8")
    assert 'if not sign:' in src and '缺 sign' in src
    assert 'if not recv_hash:' in src and '缺 hash' in src


# ── 深挖：/api/pay/query 订单归属鉴权（原无鉴权，凭 order_id 读他人订单）── #
def test_pay_query_requires_token_and_ownership():
    src = (_deploy / "pay_server.py").read_text(encoding="utf-8")
    # _query 必须校验 token，且 email 归属匹配；不存在/非本人统一 404 防存在性泄露。
    assert 'token = str(data.get("token") or "")' in src
    assert 'parse_token(token, SECRET)' in src
    assert 'str(ordr.get("email") or "") != email' in src
    assert '登录态失效，请重新登录' in src


def test_pay_query_forward_passes_token():
    # license_client.pay_query_remote 须透传云端令牌；payment 转发层须带 _cloud_token_of。
    _root = _here.parent
    lc = (_root / "server" / "license_client.py").read_text(encoding="utf-8")
    assert 'def pay_query_remote(order_id: str, token: str = ""' in lc
    assert 'payload["token"] = token' in lc
    pay = (_root / "server" / "routers" / "payment.py").read_text(encoding="utf-8")
    assert 'pay_query_remote(order_id, token=token' in pay
