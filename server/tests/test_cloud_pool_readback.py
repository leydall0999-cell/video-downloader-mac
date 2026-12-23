"""桌面端回读云端共享池 守卫（2026-10-25）。

覆盖的真实故障：
  桌面 App 的本机池目录（~/.videodownloader/cookie_pool）在从未喂过池的机器上
  **不存在** ⇒ 本机池恒 miss ⇒ 桌面用户没在浏览器登录的站一律解析失败（实测
  小红书短链必败），而 VPS/Railway 云端池其实是满的。本用例守住新回的「云端
  回读」链路，任何一步坏掉都意味着桌面端重新变成「有池也用不上」：

  1. 本机池 miss → 回读云端 get：命中 / 未命中 / 旧版云端（无 get 动作，400）/
     云端不可达，四种情况都不许抛异常，只许返回空；
  2. 命中 5 分钟 TTL 缓存——不重复打云端；未命中负缓存 1 分钟；
  3. 云端不可达全局冷却 60s：之后换域也不再去吃连接超时（否则拖垮解析超时预算）；
  4. _pooled_cookie 本机优先：本地命中绝不调云端；
  5. 显式禁用环境代理（云端是国内 IP，桌面进程常继承 clash/系统代理，走代理必 407）；
  6. 配置优先级 env > ~/.videodownloader/cloud_sync.json；
  7. 服务端 _do_get：白名单放行 / 子域回落根域文件 / ckey 仅优酷返回 / 空域报错；
  8. 读写分离：get 只认 VDL_COOKIE_READ_TOKEN / cloud_sync.json 的 read_token，
     写令牌不得回读 Cookie 明文（红队 2026-12-23 收口）。

全程离线：云端用本地桩 HTTP 服务器模拟，不碰任何外部网络。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest.mock
from email.parser import Parser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_SERVER = Path(__file__).resolve().parents[1]
_FAILED: list[str] = []


def check(name: str, cond: bool) -> None:
    print(("  ✓ " if cond else "  ❌ ") + name)
    if not cond:
        _FAILED.append(name)


# ── 桩云端：模拟 /api/cookie/pool-admin ────────────────────────────────────
class _StubCloud:
    """本地桩服务器。seeded: domain -> (header, ckey)；mode: new / old(400)。"""

    def __init__(self) -> None:
        srv = self
        self.hits: list[dict] = []
        self.seeded: dict[str, tuple[str, str]] = {}
        self.mode = "new"
        self.token = "stub-token-123"          # 写令牌（overview/verify/inject/delete）
        self.read_token = "stub-read-token-456"  # 读令牌（get：返回 Cookie 明文）

        class _H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # 静音
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except Exception:
                    body = {}
                srv.hits.append(body)
                if srv.mode == "old":
                    # 旧版云端：没有 get 动作（2026-10-25 之前的部署）
                    self._reply(400, {"detail": "未知动作：get"})
                    return
                if body.get("action") != "get":
                    self._reply(400, {"detail": f"未知动作：{body.get('action')}"})
                    return
                # 红队 2026-12-23：get 只认独立读令牌，写令牌不能读明文 Cookie
                if body.get("token") != srv.read_token:
                    self._reply(403, {"detail": "无效读令牌"})
                    return
                header, ckey = srv.seeded.get((body.get("domain") or "").lower(), ("", ""))
                self._reply(200, {"ok": True, "domain": body.get("domain") or "",
                                  "header": header, "ckey": ckey})

            def _reply(self, code: int, obj: dict) -> None:
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def shutdown(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass


def _load_downloader():
    """按文件路径加载 downloader（避免与既有 import 互相污染）。"""
    sys.path.insert(0, str(_SERVER))
    spec = importlib.util.spec_from_file_location(
        "downloader_cloud_pool_under_test", _SERVER / "downloader.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _reset_cache(dl) -> None:
    dl._cloud_pool_mem.clear()
    dl._cloud_pool_down_until = 0.0


def _use_stub_env(stub: _StubCloud) -> None:
    os.environ["VDL_COOKIE_SYNC_URL"] = stub.url
    os.environ["VDL_COOKIE_SYNC_TOKEN"] = stub.token
    os.environ["VDL_COOKIE_READ_TOKEN"] = stub.read_token


def _clear_stub_env() -> None:
    os.environ.pop("VDL_COOKIE_SYNC_URL", None)
    os.environ.pop("VDL_COOKIE_SYNC_TOKEN", None)
    os.environ.pop("VDL_COOKIE_READ_TOKEN", None)


# ── 桌面侧：_cloud_pool_cookie / _pooled_cookie / _pooled_ckey ─────────────
def _test_desktop_side() -> None:
    # 2026-12-19：downloader.py 里旧版重复定义 `_cloud_pool_cookie` 覆盖了新实现
    # （旧版判 `data.get("found")`，服务端实际只回 `ok`/`header` ⇒ 云端回读恒空），
    # 已删除旧版重复定义；本守卫现在在离线 Mac 构建里也真实执行，不再跳过。
    print("[桌面侧] 云端回读助手")
    dl = _load_downloader()
    stub = _StubCloud()
    # 隔离真实家目录的 ~/.videodownloader/cloud_sync.json（本机可能已配置线上云端）：
    # 「无云端配置」等断言必须在空 HOME 下才确定，与开发机环境无关。
    _old_home = os.environ.get("HOME")
    _tmp_home = tempfile.mkdtemp(prefix="vdl_cloud_pool_home_")
    os.environ["HOME"] = _tmp_home
    try:
        _use_stub_env(stub)
        _reset_cache(dl)
        stub.seeded["douyin.com"] = ("sessionid=abc; sid_tt=def", "")
        stub.seeded["youku.com"] = ("P__yk__uck=u1; cna=c1", "CK-123")

        # ① 命中 + TTL 缓存（第二次不再打云端）
        h = dl._cloud_pool_cookie("douyin.com")
        check("命中：返回云端 Cookie", h == "sessionid=abc; sid_tt=def")
        check("命中：确实打了一次云端", len(stub.hits) == 1)
        h2 = dl._cloud_pool_cookie("douyin.com")
        check("TTL 缓存：5 分钟内不再打云端", h2 == h and len(stub.hits) == 1)

        # ② 未命中域：返回空，且记一次负缓存
        before = len(stub.hits)
        check("未命中域：返回空", dl._cloud_pool_cookie("tiktok.com") == "")
        check("未命中域：仍打了一次云端", len(stub.hits) == before + 1)
        dl._cloud_pool_cookie("tiktok.com")
        check("未命中负缓存：1 分钟内不重复打", len(stub.hits) == before + 1)

        # ③ 旧版云端（无 get 动作，400）：不抛，返回空
        stub.mode = "old"
        _reset_cache(dl)
        try:
            r = dl._cloud_pool_cookie("kuaishou.com")
            check("旧版云端 400：优雅降级返回空", r == "")
        except Exception as e:  # noqa: BLE001
            check(f"旧版云端 400：不许抛异常（抛了 {type(e).__name__}）", False)
        stub.mode = "new"

        # ④ 云端不可达：返回空 + 全局冷却（之后换域也不打）
        _reset_cache(dl)
        _clear_stub_env()
        os.environ["VDL_COOKIE_SYNC_URL"] = "http://127.0.0.1:1"  # 必拒
        os.environ["VDL_COOKIE_SYNC_TOKEN"] = stub.token
        os.environ["VDL_COOKIE_READ_TOKEN"] = stub.read_token
        before = len(stub.hits)
        check("不可达：返回空不抛", dl._cloud_pool_cookie("qq.com") == "")
        check("不可达：置全局冷却", dl._cloud_pool_down_until > time.time())
        _use_stub_env(stub)
        dl._cloud_pool_cookie("bilibili.com")  # 冷却期内，不该再打云端
        check("冷却期内换域也不打云端", len(stub.hits) == before)
        _reset_cache(dl)

        # ⑤ 空域 / 无配置
        check("空域：返回空", dl._cloud_pool_cookie("") == "")
        _clear_stub_env()
        check("无云端配置：返回空", dl._cloud_pool_cookie("douyin.com") == "")

        # ⑥ 配置优先级：env > ~/.videodownloader/cloud_sync.json
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".videodownloader").mkdir(parents=True)
            (home / ".videodownloader" / "cloud_sync.json").write_text(json.dumps(
                {"url": "http://file-side:9999", "token": "file-token",
                 "read_token": "file-read-token"}), encoding="utf-8")
            with unittest.mock.patch.object(Path, "home", return_value=home):
                _clear_stub_env()
                u, t = dl._cloud_pool_cfg()
                check("无 env 时回落 cloud_sync.json", (u, t) == ("http://file-side:9999", "file-token"))
                check("读令牌回落 cloud_sync.json 的 read_token",
                      dl._cloud_pool_read_token() == "file-read-token")
                os.environ["VDL_COOKIE_SYNC_URL"] = "http://env-side:8888"
                os.environ["VDL_COOKIE_SYNC_TOKEN"] = "env-token"
                os.environ["VDL_COOKIE_READ_TOKEN"] = "env-read-token"
                u2, t2 = dl._cloud_pool_cfg()
                check("env 优先于 cloud_sync.json", (u2, t2) == ("http://env-side:8888", "env-token"))
                check("读令牌 env 优先于 cloud_sync.json",
                      dl._cloud_pool_read_token() == "env-read-token")
            _clear_stub_env()
            _reset_cache(dl)
            _use_stub_env(stub)

        # ⑦ 请求形状：禁代理 / 6s 超时 / 带浏览器 UA / 三键 payload
        sent: dict = {}

        class _FakeResp:
            status_code = 200

            def json(self):
                return {"ok": True, "header": "x=1", "ckey": ""}

        class _FakeRequests:
            def post(self, url, **kw):
                sent["url"] = url
                sent.update(kw)
                return _FakeResp()

        real = dl._requests
        dl._requests = _FakeRequests()
        try:
            _reset_cache(dl)
            dl._cloud_pool_cookie("douyin.com")
        finally:
            dl._requests = real
        check("禁环境代理（防 407）", sent.get("proxies") == {"http": None, "https": None})
        check("超时 6s", sent.get("timeout") == 6)
        check("带浏览器 UA（过 Cloudflare）", "Chrome/120" in (sent.get("headers") or {}).get("User-Agent", ""))
        body = sent.get("json") or {}
        check("payload 三键 action/domain/token",
              set(body) == {"action", "domain", "token"} and body["action"] == "get")
        check("get 用独立读令牌（非写令牌）", body.get("token") == stub.read_token)
        check("打到 /api/cookie/pool-admin", sent.get("url", "").endswith("/api/cookie/pool-admin"))
        _reset_cache(dl)

        # ⑦.5 读写分离 fail-closed：只有写令牌时回读必须拒绝，不返回明文
        os.environ.pop("VDL_COOKIE_READ_TOKEN", None)
        _reset_cache(dl)
        check("仅有写令牌：回读 fail-closed 返回空", dl._cloud_pool_cookie("douyin.com") == "")
        _use_stub_env(stub)
        _reset_cache(dl)

        # ⑧ _pooled_cookie 本机优先：本地命中绝不调云端
        import cookie_pool
        real_get = cookie_pool.get_cookie
        cookie_pool.get_cookie = lambda d: "local=1"
        try:
            before = len(stub.hits)
            check("本机池命中：直接用本地", dl._pooled_cookie("douyin.com") == "local=1")
            check("本机池命中：不调云端", len(stub.hits) == before)
        finally:
            cookie_pool.get_cookie = real_get
        _reset_cache(dl)

        # ⑨ _pooled_cookie 本机 miss → 回读云端
        cookie_pool.get_cookie = lambda d: ""
        try:
            before = len(stub.hits)
            check("本机 miss：回读云端命中", dl._pooled_cookie("douyin.com") == "sessionid=abc; sid_tt=def")
            check("本机 miss：确实调了云端", len(stub.hits) == before + 1)
        finally:
            cookie_pool.get_cookie = real_get
        _reset_cache(dl)

        # ⑩ ckey：本机 miss → 云端；且与 Cookie 同一次回读（共享缓存）
        real_ck = cookie_pool.get_ckey
        cookie_pool.get_ckey = lambda d: ""
        try:
            before = len(stub.hits)
            dl._pooled_cookie("youku.com")
            ck = dl._pooled_ckey("youku.com")
            check("ckey 云端回读", ck == "CK-123")
            check("Cookie 与 ckey 只打一次云端", len(stub.hits) == before + 1)
        finally:
            cookie_pool.get_ckey = real_ck
        _reset_cache(dl)
    finally:
        stub.shutdown()
        _clear_stub_env()
        if _old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = _old_home


# ── 服务端：_do_get ────────────────────────────────────────────────────────
def _load_admin_cookies(pool_dir: str):
    """带临时池目录全新加载 routers.admin_cookies（_POOL_DIR 是模块级常量）。"""
    os.environ["VDL_COOKIE_POOL_DIR"] = pool_dir
    os.environ.pop("VDL_COOKIE_ENC_KEY", None)
    for name in ("cookie_pool", "atomic_io", "routers", "routers.admin",
                 "routers.admin_cookies"):
        sys.modules.pop(name, None)
    sys.path.insert(0, str(_SERVER))
    import routers.admin_cookies as ac  # noqa: PLC0415
    return ac


def _seed_pool(pool_dir: str, domain: str, header: str = "", ckey: str = "") -> None:
    f = Path(pool_dir) / f"{domain}.json"
    doc: dict = {}
    if header:
        doc["cookies"] = [{"header": header, "ts": int(time.time()), "source": "test"}]
    if ckey:
        doc["ckey"] = {"ckey": ckey, "ts": int(time.time()), "source": "test"}
    f.write_text(json.dumps(doc), encoding="utf-8")


def _test_server_side() -> None:
    print("[服务端] pool-admin get 动作（_do_get）")
    with tempfile.TemporaryDirectory() as td:
        ac = _load_admin_cookies(td)
        _seed_pool(td, "xiaohongshu.com", header="web_session=abc; a1=xyz")
        _seed_pool(td, "youku.com", header="P__yk__uck=u1", ckey="CK-YK")

        d = ac._do_get("xiaohongshu.com")
        check("白名单域：返回 ok + 明文", d.get("ok") and d.get("header") == "web_session=abc; a1=xyz")
        check("返回根域标识", d.get("domain") == "xiaohongshu.com")

        d2 = ac._do_get("www.xiaohongshu.com")
        check("子域回落根域文件", d2.get("header") == "web_session=abc; a1=xyz")

        d3 = ac._do_get("example.com")
        check("非白名单域：ok 但空", d3.get("ok") is True and d3.get("header") == "")

        d4 = ac._do_get("")
        check("空域：ok=False", d4.get("ok") is False)

        d5 = ac._do_get("youku.com")
        check("优酷：Cookie + ckey 一起回",
              d5.get("header") == "P__yk__uck=u1" and d5.get("ckey") == "CK-YK")

        d6 = ac._do_get("xiaohongshu.com")
        check("非优酷域：ckey 为空", d6.get("ckey") == "")


def main() -> int:
    _test_desktop_side()
    _test_server_side()
    if _FAILED:
        print("\n失败 %d 项：%s" % (len(_FAILED), "; ".join(_FAILED)))
        return 1
    print("\n全部通过")
    return 0


def test_cloud_pool_readback() -> None:
    """pytest 入口：整套 case 必须全绿（run_pytest_root 收集的就是它）。"""
    assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
