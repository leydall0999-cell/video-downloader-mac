"""红队第四轮「云端侧」修复守卫（2026-12-23）。

覆盖三轮报告云端侧全部收口，任何一处被改回旧行为即红：
  1. pool-admin 读写分离：get（返回 Cookie 明文）只认 VDL_COOKIE_READ_TOKEN，
     写令牌不得读、读令牌不得写（恒定时间比较）；未配置读令牌时才回退同步令牌
     并告警（现网兼容），两者皆无一律 403；
  2. vdl_cookie_daemon：Bearer 头令牌 + hmac.compare_digest + pull-cookie 限频；
  3. license_server：登录文案统一（防账号枚举）、check 按 code 维度限频、
     注册多维配额（IP/设备指纹/全局突发）、PoW 挑战签发与校验、反代真实 IP 提取；
  4. cloud_sync.json 权限自愈收紧 0644 → 0600；
  5. 公共 Cookie 池入池验真 fail-closed（None/False 一律拒）。
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
import tempfile
import time
import types
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _license():
    # 独立模块名，避免覆盖 tests/test_license_server.py 持有的 license_server 单例
    return _load("license_server_r4", _REPO / "deploy" / "license_server.py")


# ── 1. pool-admin 读写分离 ──────────────────────────────────────────────────
def test_pool_admin_read_write_split(tmp_path, monkeypatch):
    monkeypatch.setenv("VDL_COOKIE_POOL_DIR", str(tmp_path))
    monkeypatch.setenv("VDL_COOKIE_SYNC_TOKEN", "write-secret")
    monkeypatch.setenv("VDL_COOKIE_READ_TOKEN", "read-secret")
    for m in ("cookie_pool", "atomic_io", "routers", "routers.admin",
              "routers.admin_cookies"):
        sys.modules.pop(m, None)
    sys.path.insert(0, str(_REPO / "server"))
    import routers.admin_cookies as ac

    # 写令牌不得调 get（唯一返回 Cookie 明文的动作）
    with pytest.raises(Exception) as e:
        ac.cookie_pool_admin({"action": "get", "domain": "douyin.com",
                              "token": "write-secret"})
    assert getattr(e.value, "status_code", None) == 403

    # 未配置读令牌：回退到同步令牌（兼容已发布客户端没有 read_token 的现网，
    # 直接 fail-closed 会让云端池回读全挂）。回退必须只认写令牌，乱令牌仍 403。
    monkeypatch.delenv("VDL_COOKIE_READ_TOKEN")
    with pytest.raises(Exception) as e:
        ac.cookie_pool_admin({"action": "get", "domain": "douyin.com",
                              "token": "not-a-token"})
    assert getattr(e.value, "status_code", None) == 403
    assert ac.cookie_pool_admin({"action": "get", "domain": "douyin.com",
                                 "token": "write-secret"})["ok"] is True

    # 写令牌与读令牌都未配置：绝不「没配就放行」，一律 403（fail-closed）
    monkeypatch.delenv("VDL_COOKIE_SYNC_TOKEN")
    with pytest.raises(Exception) as e:
        ac.cookie_pool_admin({"action": "get", "domain": "douyin.com",
                              "token": ""})
    assert getattr(e.value, "status_code", None) == 403

    # 读令牌不得调写动作
    monkeypatch.setenv("VDL_COOKIE_SYNC_TOKEN", "write-secret")
    monkeypatch.setenv("VDL_COOKIE_READ_TOKEN", "read-secret")
    with pytest.raises(Exception) as e:
        ac.cookie_pool_admin({"action": "overview", "token": "read-secret"})
    assert getattr(e.value, "status_code", None) == 403

    # 正确配对各自放行
    assert ac.cookie_pool_admin({"action": "get", "domain": "douyin.com",
                                 "token": "read-secret"})["ok"] is True
    assert ac.cookie_pool_admin({"action": "overview",
                                 "token": "write-secret"})["ok"] is True


# ── 2. daemon Bearer 令牌 + 限流 ────────────────────────────────────────────
def test_daemon_bearer_token_and_rate(monkeypatch):
    # 线上 resolver 模块不在本仓，离线单测用桩模块顶替以加载 daemon 本体
    stub_names = [
        "bilibili_ecs_cookie", "douyin_resolve", "douyin_direct",
        "kuaishou_resolve", "weibo_resolve", "ximalaya_album_resolve",
        "iqiyi_resolve", "douyu_resolve", "ysp_resolve", "m1905_resolve",
        "fun_resolve", "bestv_resolve", "hongguo_resolve", "inke_resolve",
        "cc_resolve", "weishi_resolve", "finder_resolve",
        "xiaohongshu_resolve", "migu_resolve",
    ]
    for n in stub_names:
        m = types.ModuleType(n)
        for attr in ("push_once", "_collect_cookies", "_push_to_cloud",
                     "resolve", "resolve_album"):
            setattr(m, attr, lambda *a, **kw: None)
        sys.modules.setdefault(n, m)
    daemon = _load("vdl_cookie_daemon_r4",
                   _REPO / "deploy" / "vdl-cookie" / "vdl_cookie_daemon.py")
    daemon.API_TOKEN = "daemon-api-secret"
    daemon.SYNC_TOKEN = "daemon-sync-secret"
    h = daemon._Handler.__new__(daemon._Handler)

    class H:
        def __init__(self, token):
            self.headers = {"Authorization": "Bearer " + token}
            self.client_address = ("203.0.113.9", 12345)

    assert h._check_token({}, H("daemon-api-secret").headers) is True
    assert h._check_token({}, H("daemon-sync-secret").headers) is True
    assert h._check_token({}, H("wrong").headers) is False
    assert h._check_token({"token": ["daemon-api-secret"]}, {}) is True
    assert h._check_token({}, {}) is False

    # pull-cookie 滑动窗口限频（limit=2 / 60s）
    daemon._rate.clear()
    r = object.__new__(daemon._Handler)
    r.client_address = ("203.0.113.10", 12345)
    assert r._rate_ok("pull-cookie", limit=2, window=60) is True
    assert r._rate_ok("pull-cookie", limit=2, window=60) is True
    assert r._rate_ok("pull-cookie", limit=2, window=60) is False
    daemon._rate.clear()


# ── 3. 授权中心：登录文案 / check 限频 / 注册配额 / PoW / 真实 IP ──────────
def test_license_login_error_message_unified():
    m = _license()
    m._reset_abuse_state()
    st = {}
    sec = "s" * 32
    m.register_impl(st, "u@x.com", "secret123", time.time(), sec,
                    {"fp": "fp-a", "name": "Mac"})
    for ident in ("u@x.com", "nobody@x.com"):
        with pytest.raises(m.ApiError) as e:
            m.login_impl(st, ident, "wrongpass", time.time(), sec,
                         {"fp": "fp-a", "name": "Mac"})
        assert e.value.msg == "账号或密码不正确"


def test_license_check_code_rate_limit():
    m = _license()
    m._reset_abuse_state()
    now = time.time()
    # 同 IP × code 4 次/60s，第 5 次 429
    assert sum(not m._check_throttled("VDL-YEAR-1234567890-abcdef12", "1.2.3.4", now)
               for _ in range(4)) == 4
    assert m._check_throttled("VDL-YEAR-1234567890-abcdef12", "1.2.3.4", now) is True
    # 换 IP 仍受 code 维度 8 次/60s 约束（已用 4 次，还可 4 次）
    assert sum(not m._check_throttled("VDL-YEAR-1234567890-abcdef12", "5.6.7.8", now)
               for _ in range(4)) == 4
    assert m._check_throttled("VDL-YEAR-1234567890-abcdef12", "9.9.9.9", now) is True


def test_license_register_quota_ip_fp_global():
    m = _license()
    m._reset_abuse_state()
    now = time.time()
    # IP 维度 3 次/小时（设备指纹各不相同）
    for i in range(3):
        assert m._register_quota_ok(now, "1.2.3.4", f"fp-{i}")[0] is True
    ok, reason = m._register_quota_ok(now, "1.2.3.4", "fp-new")
    assert ok is False and "频繁" in reason

    # 设备指纹维度 2 次/天（IP 各不相同）
    m._reset_abuse_state()
    for i in range(2):
        assert m._register_quota_ok(now, f"10.0.0.{i}", "same-fp")[0] is True
    ok, reason = m._register_quota_ok(now, "10.0.0.9", "same-fp")
    assert ok is False and "设备" in reason

    # 上游未透传真实 IP（127.0.0.1）时跳过 IP 维度，全局突发仍生效
    m._reset_abuse_state()
    for i in range(m.REGISTER_GLOBAL_10M_LIMIT):
        assert m._register_quota_ok(now, "127.0.0.1", f"fp-{i}")[0] is True
    ok, reason = m._register_quota_ok(now, "127.0.0.1", "fp-last")
    assert ok is False and "繁忙" in reason


def test_license_pow_challenge(monkeypatch):
    m = _license()
    m._reset_abuse_state()
    sec = "s" * 32
    monkeypatch.setattr(m, "REGISTER_POW_BITS", 8)
    now = time.time()
    ch = m.register_challenge_impl(now, sec)
    assert ch["ok"] and ch["bits"] == 8
    # 求解 sha256(challenge:answer) 前 2 位 hex 为 0
    ans = next(str(i) for i in range(10000)
               if hashlib.sha256(f"{ch['challenge']}:{i}".encode()).hexdigest().startswith("00"))
    assert m.verify_register_pow(ch["challenge"], ans, now, sec) is True
    assert m.verify_register_pow(ch["challenge"], "wrong", now, sec) is False
    assert m.verify_register_pow(ch["challenge"].rsplit("|", 1)[0] + "|0000000000000000",
                                 ans, now, sec) is False
    assert m.verify_register_pow(ch["challenge"], ans, now + 600, sec) is False

    # 开启 PoW 后，无挑战的注册必须被拒
    monkeypatch.setattr(m, "REGISTER_POW", True)
    with pytest.raises(m.ApiError) as e:
        m.register_impl({}, "u@x.com", "secret123", now, sec,
                        {"fp": "fp-pow", "name": "Mac"})
    assert e.value.code == "BAD_POW"
    out = m.register_impl({}, "u@x.com", "secret123", now, sec,
                          {"fp": "fp-pow", "name": "Mac"},
                          pow_challenge=ch["challenge"], pow_answer=ans)
    assert out["ok"] is True


def test_license_client_ip_from_reverse_proxy():
    m = _license()
    assert m._client_ip({"X-Real-IP": "203.0.113.7"}, "127.0.0.1") == "203.0.113.7"
    assert m._client_ip({"CF-Connecting-IP": "1.2.3.4"}, "127.0.0.1") == "1.2.3.4"
    # X-Forwarded-For 是 nginx `$proxy_add_x_forwarded_for` 追加链：最左是客户端
    # 可伪造的，最右才是 nginx 追加的真实对端。必须取最右，否则攻击者伪造头即可
    # 轮换 IP 绕过 IP 维度限流（红队 2026-12-23 第四轮收口）。
    assert m._client_ip({"X-Forwarded-For": "5.6.7.8, 203.0.113.7"},
                        "127.0.0.1") == "203.0.113.7"
    # 最右为非法值时向前回溯取到合法 IP
    assert m._client_ip({"X-Forwarded-For": "5.6.7.8, garbage"},
                        "127.0.0.1") == "5.6.7.8"
    # 伪造头不得被信任（非本机直连）
    assert m._client_ip({"X-Real-IP": "203.0.113.7"}, "10.0.0.2") == "10.0.0.2"
    # 非法头值跳过
    assert m._client_ip({"X-Real-IP": "not-an-ip"}, "127.0.0.1") == "127.0.0.1"


# ── 4. cloud_sync.json 权限自愈 ─────────────────────────────────────────────
def test_tighten_private_file(tmp_path):
    sys.path.insert(0, str(_REPO / "server"))
    import atomic_io
    p = tmp_path / "cloud_sync.json"
    p.write_text('{"token":"secret"}', encoding="utf-8")
    os.chmod(p, 0o644)
    assert atomic_io.tighten_private_file(p) is True
    assert (p.stat().st_mode & 0o777) == 0o600
    assert atomic_io.tighten_private_file(p) is False


# ── 5. 公共池入池 fail-closed ───────────────────────────────────────────────
def test_cookie_pool_add_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("VDL_COOKIE_POOL_DIR", str(tmp_path))
    for m in ("cookie_pool", "atomic_io"):
        sys.modules.pop(m, None)
    sys.path.insert(0, str(_REPO / "server"))
    import cookie_pool as cp

    monkeypatch.setattr(cp, "is_allowed", lambda d: True)
    for verdict in (None, False):
        monkeypatch.setattr(cp, "verify_cookie", lambda d, h, v=verdict: v)
        assert cp.add_cookie("douyin.com", "sessionid=x; t=y", "test") is False
    monkeypatch.setattr(cp, "verify_cookie", lambda d, h: True)
    assert cp.add_cookie("douyin.com", "sessionid=x; t=y", "test") is True


# ── 6. 支付回调「归属校验」（红队第五轮 / 2026-12-23 晚）─────────────────────
# 缺口：`alipay.verify(params, sign)` 只证明「来自某个支付宝商户」，不证明
# 「来自我方这一单」。不校验 app_id / seller_id / 实收金额时，可用自己的商户
# 付 0.01 元、把这条签名合法的通知 POST 到我方 /api/pay/alipay/notify，
# 换走该订单对应的整档权益（年卡 179 元）。下面把三道闸逐条锁死。
def _pay():
    return _load("pay_server_r5", _REPO / "deploy" / "pay_server.py")


def test_pay_to_cents_is_exact():
    m = _pay()
    assert m._to_cents("29.80") == 2980
    assert m._to_cents(29.8) == 2980
    assert m._to_cents("0.01") == 1
    assert m._to_cents("0") == 0
    # 超过两位小数 / 负数 / 非数字 / 空值 一律不可解析（不得被静默四舍五入）
    assert m._to_cents("0.005") is None
    assert m._to_cents("-1") is None
    assert m._to_cents("abc") is None
    assert m._to_cents("") is None
    assert m._to_cents(None) is None


def test_pay_notify_rejects_amount_and_identity_mismatch():
    m = _pay()
    order = {"amount": "179.00", "plan_code": "download_year"}

    ok, why = m.verify_notify_ownership(
        {"app_id": "A1", "seller_id": "S1", "total_amount": "179.00"},
        expect_app_id="A1", expect_seller_id="S1", order=order)
    assert ok is True, why

    # ① 0.01 元买年卡
    ok, why = m.verify_notify_ownership(
        {"app_id": "A1", "seller_id": "S1", "total_amount": "0.01"},
        expect_app_id="A1", expect_seller_id="S1", order=order)
    assert ok is False and why.startswith("amount_mismatch")

    # ② 用别人商户号的合法签名
    ok, why = m.verify_notify_ownership(
        {"app_id": "EVIL", "seller_id": "S1", "total_amount": "179.00"},
        expect_app_id="A1", expect_seller_id="S1", order=order)
    assert ok is False and why == "app_id_mismatch"

    # ③ appid 对但收款方被改
    ok, why = m.verify_notify_ownership(
        {"app_id": "A1", "seller_id": "EVIL", "total_amount": "179.00"},
        expect_app_id="A1", expect_seller_id="S1", order=order)
    assert ok is False and why == "seller_id_mismatch"

    # ④ 服务端没配 appid ⇒ fail-closed（绝不"配错了就当通过"）
    ok, why = m.verify_notify_ownership(
        {"app_id": "A1", "total_amount": "179.00"},
        expect_app_id="", expect_seller_id="", order=order)
    assert ok is False and why == "server_app_id_unconfigured"

    # ⑤ 订单金额缺失/脏 ⇒ fail-closed
    ok, why = m.verify_notify_ownership(
        {"app_id": "A1", "total_amount": "179.00"},
        expect_app_id="A1", expect_seller_id="", order={"amount": ""})
    assert ok is False and why == "order_amount_invalid"


def test_pay_xunhu_notify_rejects_amount_and_appid():
    m = _pay()
    order = {"amount": "29.80", "plan_code": "download_month"}
    ok, why = m.verify_xunhu_notify_ownership(
        {"appid": "X1", "total_fee": "29.80"}, expect_appid="X1", order=order)
    assert ok is True, why

    ok, why = m.verify_xunhu_notify_ownership(
        {"appid": "X1", "total_fee": "0.01"}, expect_appid="X1", order=order)
    assert ok is False and why.startswith("amount_mismatch")

    ok, why = m.verify_xunhu_notify_ownership(
        {"appid": "EVIL", "total_fee": "29.80"}, expect_appid="X1", order=order)
    assert ok is False and why == "appid_mismatch"

    ok, why = m.verify_xunhu_notify_ownership(
        {"appid": "X1", "total_fee": "29.80"}, expect_appid="", order=order)
    assert ok is False and why == "server_appid_unconfigured"


def test_pay_cors_origin_not_reflected_to_strangers():
    """CORS 不得把任意 Origin 原样反射（原实现无常量白名单）。"""
    m = _pay()
    for good in ("https://hanyuxz.top", "https://pay.hanyuxz.top",
                 "http://localhost:8321", "http://127.0.0.1:54321"):
        assert m._cors_origin_allowed(good) is True, good
    for bad in ("https://evil.com", "http://localhost.evil.com",
                "https://hanyuxz.top.evil.com", "null", "", "file://x"):
        assert m._cors_origin_allowed(bad) is False, bad


# ── 8. grant 与管理员动作分权 ───────────────────────────────────────────────
def test_grant_token_is_separate_from_admin_token(monkeypatch):
    """支付服务持发货令牌，不得因此获得 set-admin / import-account / gen 权限。

    第五轮缺口：`grant` 与其余管理员动作共用 ADMIN_TOKEN —— 公网的 pay_server
    为了自动发货必须持有它，等于「只该能发货的机器握有整个授权中心的超管权限」。
    修法：grant 认 `VDL_LICENSE_GRANT_TOKEN`（未配置回退 ADMIN_TOKEN）。
    """
    monkeypatch.setenv("VDL_LICENSE_ADMIN_TOKEN", "adm-secret")
    monkeypatch.setenv("VDL_LICENSE_GRANT_TOKEN", "grant-secret")
    monkeypatch.setenv("VDL_LICENSE_SECRET", "s" * 32)
    m = _load("license_server_r5", _REPO / "deploy" / "license_server.py")
    assert m.ADMIN_TOKEN == "adm-secret"
    assert m.GRANT_TOKEN == "grant-secret"

    class _H:
        """够跑 _check_admin_token 的最小 handler 桩。"""
        def __init__(self):
            self.calls = []

        def _json(self, status, payload):
            self.calls.append((status, payload))

    h = _H()
    h._check_admin_token = m.Handler._check_admin_token.__get__(h)
    h._require_admin = m.Handler._require_admin.__get__(h)
    h._require_grant = m.Handler._require_grant.__get__(h)

    # grant 令牌能发货
    m._reset_abuse_state() if hasattr(m, "_reset_abuse_state") else None
    h._require_grant({"token": "grant-secret"})          # 不抛即通过

    # 但 grant 令牌**不能**做管理员动作
    m._ADMIN_FAILS = 0
    m._ADMIN_LOCK_UNTIL = 0.0
    with pytest.raises(m.ApiError) as e:
        h._require_admin({"token": "grant-secret"})
    assert e.value.code == "FORBIDDEN"

    # 反向：管理员令牌不再能 grant（配了专用令牌之后）
    m._ADMIN_FAILS = 0
    m._ADMIN_LOCK_UNTIL = 0.0
    with pytest.raises(m.ApiError):
        h._require_grant({"token": "adm-secret"})

def test_update_server_save_is_atomic_and_cross_process_locked(tmp_path, monkeypatch):
    """固定名 `.tmp` + 无跨进程锁 ⇒ 与 web 侧并发写会把统计文件写坏/丢计数。"""
    monkeypatch.setenv("VDL_UPDATE_DIR", str(tmp_path / "upd"))
    monkeypatch.setenv("VDL_DL_STATS_PATH", str(tmp_path / "stats" / "downloads.json"))
    (tmp_path / "upd").mkdir()
    m = _load("update_server_r5", _REPO / "deploy" / "update_server.py")

    m.record("app_update", "macos")
    m.record("app_update", "macos")
    import json as _json
    data = _json.loads(m.STATS_PATH.read_text(encoding="utf-8"))
    assert data["app_update"]["macos"]["total"] == 2

    # 保存过程不得留下任何临时文件（唯一名 + finally 清理）
    leftovers = [p.name for p in m.STATS_PATH.parent.iterdir()
                 if p.name.endswith(".tmp")]
    assert leftovers == []

    # 跨进程锁存在且可用（flock 平台）
    assert hasattr(m, "_cross_process_lock")
    with m._cross_process_lock():
        pass

    # 并发写 40 次，计数必须精确（丢更新即证明「读改写未串行」）
    import threading
    ts = [threading.Thread(target=m.record, args=("app_update", "macos"))
          for _ in range(40)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    data = _json.loads(m.STATS_PATH.read_text(encoding="utf-8"))
    assert data["app_update"]["macos"]["total"] == 42


# ── 6. pay_server 第五轮补漏：空密钥不验签 + 请求体上限 ────────────────────
def test_pay_server_empty_secret_and_body_limit():
    spec = importlib.util.spec_from_file_location(
        "vdl_pay_server_r5", _REPO / "deploy" / "pay_server.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["vdl_pay_server_r5"] = mod
    spec.loader.exec_module(mod)

    import base64
    import hmac
    import io
    import json as _json

    # 空密钥绝不参与验签：否则 hmac.new(b"", ...) 谁都能算出合法 token ⇒ 任意账号可伪造
    payload = "victim@x.com|1900000000|2000000000"
    mac_empty = hmac.new(b"", payload.encode(), hashlib.sha256).hexdigest()[:32]
    forged = base64.urlsafe_b64encode(f"{payload}|{mac_empty}".encode()).decode().rstrip("=")
    assert mod.parse_token(forged, "") == ""
    assert mod.parse_token(forged, "   ") == ""

    # 有密钥时同样构造方式可正常解出（证明不是把所有 token 都拒了）
    mac_ok = hmac.new(b"real-secret", payload.encode(), hashlib.sha256).hexdigest()[:32]
    good = base64.urlsafe_b64encode(f"{payload}|{mac_ok}".encode()).decode().rstrip("=")
    assert mod.parse_token(good, "real-secret") == "victim@x.com"

    # 请求体上限：超限直接 None（不读 body），调用方回 413
    assert mod.MAX_BODY_BYTES <= 4 * 1024 * 1024
    assert mod.MAX_NOTIFY_BYTES <= 1024 * 1024

    h = mod.Handler.__new__(mod.Handler)
    h.headers = {"Content-Length": str(mod.MAX_BODY_BYTES + 1)}
    h.rfile = io.BytesIO(b"x" * 16)
    assert h._body() is None

    h2 = mod.Handler.__new__(mod.Handler)
    h2.headers = {"Content-Length": "2"}
    h2.rfile = io.BytesIO(b"{}")
    assert h2._body() == {}

    h3 = mod.Handler.__new__(mod.Handler)
    h3.headers = {"Content-Length": "-5"}
    h3.rfile = io.BytesIO(b"")
    assert h3._body() is None

    # 长整型超限（远超上限）也不读 body
    h4 = mod.Handler.__new__(mod.Handler)
    h4.headers = {"Content-Length": "999999999999"}
    h4.rfile = io.BytesIO(b"")
    assert h4._body() is None

    # notify 两个分支都带 MAX_NOTIFY_BYTES 闸门（源码级）
    src = (_REPO / "deploy" / "pay_server.py").read_text(encoding="utf-8")
    assert src.count("if ln < 0 or ln > MAX_NOTIFY_BYTES:") == 2
    assert "if not secret:\n        return \"\"" in src


def test_license_handler_no_undefined_self_methods():
    """Handler 内 self.<method>() 必须真实存在（_client_ip 是模块级函数，禁止 self._client_ip）。"""
    import ast

    tree = ast.parse((_REPO / "deploy" / "license_server.py").read_text(encoding="utf-8"))
    handler = next(n for n in tree.body
                   if isinstance(n, ast.ClassDef) and n.name == "Handler")
    defined = {n.name for n in handler.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    inherited = {"address_string", "log_error", "log_message", "send_response",
                 "send_header", "end_headers", "handle", "handle_one_request",
                 "parse_request", "send_error", "close_connection"}
    called = set()
    for node in ast.walk(handler):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "self"
                and node.func.attr.startswith("_")):
            called.add(node.func.attr)
    assert "_client_ip" not in called, "模块级 _client_ip 被误写成 self._client_ip"
    assert called <= defined | inherited, "Handler 调用了不存在的方法: %s" % (called - defined - inherited)
    assert "self._client_ip(" not in ast.get_source_segment(
        (_REPO / "deploy" / "license_server.py").read_text(encoding="utf-8"), handler)

