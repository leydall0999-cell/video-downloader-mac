"""server/tests/test_gateway_user_token.py — 网关按用户 token 鉴权（2026-12-22 安全加固）。

背景
----
此前全端共用一把受管 `vdlt_` 网关 key，任何拿到 App 配置的人都能撇开账号积分
直连公网 `/gw/` 刷上游模型。现改为：
  * 桌面端在登录态下把网关请求令牌换成**当前用户的云端账号 token**；
  * ECS 网关侧走 license /whoami 按用户校验 + 按账号限流，公网拒收共享 key。

本测试锁定客户端侧语义，防止后续改动又把共享 key 发去网关或写回受管文件。
"""
import json
import os
import sys
import tempfile

_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

import app as server_app  # noqa: E402,F401  先完成 app 初始化，避免 routers 循环导入
import gateway_config  # noqa: E402

_SHARED = "vdlt_IC9vV_shared_key_for_all_clients"
_USER = "dXNlcl9hY2NvdW50X3Rva2Vu_1234567890"


def _setup(tmp: str) -> None:
    os.environ["VDL_HOME"] = tmp
    with open(os.path.join(tmp, "gateway_managed.json"), "w", encoding="utf-8") as f:
        json.dump({"url": "https://hanyuxz.top/gw", "token": _SHARED, "enabled": True}, f)
    os.environ.pop("VDL_GATEWAY_URL", None)
    os.environ.pop("VDL_GATEWAY_TOKEN", None)
    gateway_config._MODELS_CACHE.update({"ts": 0.0, "models": []})


def test_logged_in_uses_user_cloud_token():
    """登录态：网关令牌必须是用户账号 token，不能是共享 vdlt_ key。"""
    saved = os.environ.get("VDL_HOME")
    orig = gateway_config._cloud_user_token
    try:
        with tempfile.TemporaryDirectory(prefix="vdl_gw_user_") as tmp:
            _setup(tmp)
            gateway_config._cloud_user_token = lambda: _USER
            cfg = gateway_config.get_gateway_config()
            assert cfg["enabled"] is True
            assert cfg["token"] == _USER, "登录态不得把共享 key 发去网关"
            assert cfg["auth"] == "user"
            assert gateway_config.gateway_token() == _USER
            assert gateway_config.cloud_env()["api_key"] == _USER
    finally:
        gateway_config._cloud_user_token = orig
        if saved is None:
            os.environ.pop("VDL_HOME", None)
        else:
            os.environ["VDL_HOME"] = saved


def test_managed_write_path_keeps_original_shared_key():
    """受管写入路径必须读原始下发令牌，防止把个人账号 token 写进全局受管文件。"""
    saved = os.environ.get("VDL_HOME")
    orig = gateway_config._cloud_user_token
    try:
        with tempfile.TemporaryDirectory(prefix="vdl_gw_raw_") as tmp:
            _setup(tmp)
            gateway_config._cloud_user_token = lambda: _USER
            raw = gateway_config.get_gateway_config(prefer_user_token=False)
            assert raw["token"] == _SHARED
            data = json.load(open(os.path.join(tmp, "gateway_managed.json"), encoding="utf-8"))
            assert data["token"] == _SHARED
    finally:
        gateway_config._cloud_user_token = orig
        if saved is None:
            os.environ.pop("VDL_HOME", None)
        else:
            os.environ["VDL_HOME"] = saved


def test_no_login_keeps_offline_compatibility():
    """未登录时保留原受管值（离线测试不回归）；公网网关会 401 拒绝共享 key。"""
    saved = os.environ.get("VDL_HOME")
    orig = gateway_config._cloud_user_token
    try:
        with tempfile.TemporaryDirectory(prefix="vdl_gw_off_") as tmp:
            _setup(tmp)
            gateway_config._cloud_user_token = lambda: ""
            cfg = gateway_config.get_gateway_config()
            assert cfg["token"] == _SHARED
            assert cfg["auth"] == "shared"
    finally:
        gateway_config._cloud_user_token = orig
        if saved is None:
            os.environ.pop("VDL_HOME", None)
        else:
            os.environ["VDL_HOME"] = saved


def test_replace_shared_token_in_managed_configs():
    """视觉/讲史等受管配置里的共享 key 也必须换成用户 token。"""
    orig = gateway_config._cloud_user_token
    try:
        gateway_config._cloud_user_token = lambda: _USER
        assert gateway_config.replace_shared_token(_SHARED) == _USER
        assert gateway_config.replace_shared_token("sk-real-upstream-key") == "sk-real-upstream-key"
        assert gateway_config.replace_shared_token("tok-test-stub") == "tok-test-stub"
        gateway_config._cloud_user_token = lambda: ""
        assert gateway_config.replace_shared_token(_SHARED) == _SHARED
    finally:
        gateway_config._cloud_user_token = orig


if __name__ == "__main__":
    test_logged_in_uses_user_cloud_token()
    test_managed_write_path_keeps_original_shared_key()
    test_no_login_keeps_offline_compatibility()
    test_replace_shared_token_in_managed_configs()
    print("✅ 4/4 通过")
