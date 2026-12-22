"""server/tests/test_security_hardening_20261222.py — 安全审计三步修复守卫。

覆盖（2026-12-22 安全审计修复）：
  1. CORS 默认只放行本机回环（不再 *）；/api/story 整体纳入登录门禁；
  2. 讲史目录名清洗消除 .. 穿越；
  3. _story_precheck 取 store 异常改 fail-closed（503，不再放行）；
  4. 更新入口版本单调性 + 默认 HTTPS 更新源；
  5. Speechify 本机桥接（7873）令牌鉴权 / 回环 Origin / 文本长度限制 / health 不泄凭据；
  6. 桥接令牌文件 0600 且稳定复用。

运行：cd server && python -m pytest tests/test_security_hardening_20261222.py -q
"""
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

REPO = pathlib.Path(_SERVER_DIR).parent
BRIDGE = REPO / "desktop" / "speechify_bridge.py"

import app as server_app  # noqa: E402
import user_membership as umem  # noqa: E402
from routers import commentary as commentary_router  # noqa: E402
from routers import story as story_router  # noqa: E402
from routers import system as system_router  # noqa: E402


def test_cors_default_loopback_only():
    src = (REPO / "server" / "app.py").read_text(encoding="utf-8")
    assert 'else ["*"]' not in src, "CORS 默认不得再回退 *"
    assert "allow_origin_regex=_cors_origin_regex" in src
    assert r"127\.0\.0\.1|localhost|\[::1\]" in src


def test_login_gate_covers_story():
    assert "/api/story" in server_app._LOGIN_GATED_ALL_METHOD_PREFIXES
    p = "/api/story/latest"
    assert any(p.startswith(x) for x in server_app._LOGIN_GATED_ALL_METHOD_PREFIXES)
    assert not server_app._login_exempt(p)
    src = (REPO / "server" / "app.py").read_text(encoding="utf-8")
    assert "_LOGIN_GATED_ALL_METHOD_PREFIXES = (\"/api/commentary\", \"/api/story\")" in src
    js = (REPO / "web" / "app.js").read_text(encoding="utf-8")
    assert "if (r.status === 401) return authToken() ? { __retry: true } : null;" in js


def test_story_safe_name_blocks_traversal():
    for bad in ("..", "../x", "..\\..\\evil", "a/../../b", "..."):
        safe = story_router._story_safe_name(bad)
        assert safe and safe not in (".", ".."), (bad, safe)
        assert ".." not in safe and "/" not in safe and "\\" not in safe, (bad, safe)
    assert story_router._story_safe_name("朱元璋") == "朱元璋"


def test_story_precheck_fail_closed(monkeypatch):
    def _boom(request=None):
        raise RuntimeError("store down")

    monkeypatch.setattr(umem, "current_member_store", _boom)

    class _Req:
        headers = {}
        query_params = {}

    try:
        story_router._story_precheck(_Req(), "story_write")
        raise AssertionError("store 异常时不应放行")
    except server_app.HTTPException as exc:
        assert exc.status_code == 503, exc.status_code


def test_update_version_monotonic_and_https():
    assert system_router._is_newer_version("1.2.12", "1.2.11") is True
    assert system_router._is_newer_version("1.2.11", "1.2.11") is False
    assert system_router._is_newer_version("1.2.10", "1.2.11") is False
    src = (REPO / "server" / "routers" / "system.py").read_text(encoding="utf-8")
    assert 'https://hanyuxz.top/updates' in src
    assert "VERSION_NOT_NEWER" in src


def test_bridge_token_file_permissions(monkeypatch):
    tok_path = pathlib.Path(tempfile.mkdtemp(prefix="vdl_bridge_tok_")) / "speechify_bridge_token"
    monkeypatch.delenv("VDL_SPEECHIFY_BRIDGE_TOKEN", raising=False)
    monkeypatch.setattr(commentary_router, "_SPEECHIFY_BRIDGE_TOKEN_PATH", str(tok_path))
    t1 = commentary_router._speechify_bridge_token()
    t2 = commentary_router._speechify_bridge_token()
    assert t1 and len(t1) >= 32 and t1 == t2
    assert stat.S_IMODE(os.stat(tok_path).st_mode) == 0o600
    assert commentary_router.commentary_voice_bridge_token()["token"] == t1


def _http(opener, method, url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=4) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def test_speechify_bridge_auth_limits():
    port = 17873
    env = dict(os.environ,
               VDL_SPEECHIFY_PORT=str(port),
               VDL_SPEECHIFY_BRIDGE_TOKEN="test-bridge-token-123456",
               VDL_SPEECHIFY_MAX_TEXT="50")
    proc = subprocess.Popen([sys.executable, str(BRIDGE)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = "http://127.0.0.1:%d" % port
    try:
        ok = False
        for _ in range(40):
            try:
                code, _h, body = _http(opener, "GET", base + "/health")
                if code == 200:
                    ok = True
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        assert ok, "bridge 未启动"

        code, _h, body = _http(opener, "GET", base + "/health")
        assert code == 200 and json.loads(body) == {"ok": True}, body

        loop = {"Origin": "http://127.0.0.1:8322", "Content-Type": "application/json"}
        evil = {"Origin": "https://evil.example", "Content-Type": "application/json"}
        good = dict(loop, **{"X-VDL-Bridge-Token": "test-bridge-token-123456"})
        good["Origin"] = "http://127.0.0.1:8322"
        data0 = json.dumps({"text": "", "voice": "speechify:nanxu"}).encode()

        code, h, _b = _http(opener, "POST", base + "/tts", data0, loop)
        assert code == 401, ("无令牌应 401", code)
        acao = {k.lower(): v for k, v in h.items()}.get("access-control-allow-origin")
        assert acao == "http://127.0.0.1:8322", ("仅回显回环 Origin，不再 *", acao)

        code, _h, _b = _http(opener, "POST", base + "/tts", data0, evil)
        assert code == 403, ("外源 Origin 应 403", code)

        code, _h, _b = _http(opener, "OPTIONS", base + "/tts", None, evil)
        assert code == 403, ("外源预检应 403", code)

        code, h, _b = _http(opener, "OPTIONS", base + "/tts", None,
                            {"Origin": "http://127.0.0.1:8322",
                             "Access-Control-Request-Method": "POST",
                             "Access-Control-Request-Headers": "X-VDL-Bridge-Token"})
        assert code == 204
        assert h.get("Access-Control-Allow-Origin") == "http://127.0.0.1:8322"

        code, _h, body = _http(opener, "POST", base + "/tts", data0, good)
        assert code == 400 and "文本为空" in body.decode(), (code, body)

        big = json.dumps({"text": "字" * 51, "voice": "speechify:nanxu"}).encode()
        code, _h, body = _http(opener, "POST", base + "/tts", big, good)
        assert code == 400 and "文本过长" in body.decode(), (code, body)

        badv = json.dumps({"text": "你好", "voice": "speechify:../x"}).encode()
        code, _h, body = _http(opener, "POST", base + "/tts", badv, good)
        assert code == 400 and "音色" in body.decode(), (code, body)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            proc.kill()


def test_bridge_fails_closed_when_token_missing():
    """令牌文件未初始化时必须 401，绝不留匿名兼容口（2026-12-22 P2）。"""
    port = 17874
    env = dict(os.environ,
               VDL_SPEECHIFY_PORT=str(port),
               VDL_SPEECHIFY_BRIDGE_TOKEN="",
               VDL_SPEECHIFY_TOKEN_PATH="/tmp/vdl_no_such_bridge_token_file")
    # 桥接读固定 TOKEN_PATH；把进程 HOME 指向空目录模拟「令牌未落盘」
    env["HOME"] = tempfile.mkdtemp(prefix="vdl_bridge_empty_home_")
    proc = subprocess.Popen([sys.executable, str(BRIDGE)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = "http://127.0.0.1:%d" % port
    try:
        for _ in range(40):
            try:
                code, _, _ = _http(opener, "GET", base + "/health")
                if code == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        loop = {"Origin": "http://127.0.0.1:8322", "Content-Type": "application/json"}
        data = json.dumps({"text": "", "voice": "speechify:nanxu"}).encode()
        code, _h, _b = _http(opener, "POST", base + "/tts", data, loop)
        assert code == 401, ("令牌未就绪时不得匿名放行", code)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            proc.kill()


def test_local_secret_permissions_hardening(monkeypatch):
    """桌面启动收紧顶层凭据文件到 0600（只紧不放，不动子目录）。"""
    tmp_path = pathlib.Path(tempfile.mkdtemp(prefix="vdl_secret_perm_"))
    secret = tmp_path / "llm_config.json.bak-old"
    secret.write_text('{"api_key": "sk-test-123456"}', encoding="utf-8")
    os.chmod(secret, 0o644)
    ro = tmp_path / "readonly.json"
    ro.write_text("{}", encoding="utf-8")
    os.chmod(ro, 0o400)
    sub = tmp_path / "sub"
    sub.mkdir()
    inner = sub / "keep.json"
    inner.write_text("{}", encoding="utf-8")
    os.chmod(inner, 0o644)
    server_app._harden_local_secret_permissions(str(tmp_path))
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    assert stat.S_IMODE(ro.stat().st_mode) == 0o400
    assert stat.S_IMODE(inner.stat().st_mode) == 0o644


def test_p3_read_endpoints_login_gated():
    """P3：本机信息泄漏型 GET 端点纳入全方法登录门禁。"""
    src = (REPO / "server" / "app.py").read_text(encoding="utf-8")
    for p in ("/api/userdata/status", "/api/share/history", "/api/llm/config"):
        assert '"%s"' % p in src, p
    assert "_p in _LOGIN_GATED_ALL_METHOD_EXACT" in src


def test_p3_upload_convert_list_escaped():
    """P3：上传转换列表文件名/下载属性/状态文本全部走 escHtml。"""
    js = (REPO / "web" / "app.js").read_text(encoding="utf-8")
    assert 'download="${it.outputName' not in js
    assert 'const displayName = it.name' not in js
    assert 'const name = it.name || it.outputName' not in js
    assert '<div class="uc-item-status">${statusText}</div>' not in js
