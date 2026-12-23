"""授权中心 ADMIN_TOKEN 校验收敛（红队 2026-12-23 第六轮）。

锁定一处旁路：`password_impl` 的 `admin_token` 分支原为裸
`hmac.compare_digest(admin_token, ADMIN_TOKEN)`，发生在**用户面** `/api/license/password`
端点（不走 `_require_admin`），R-07「10 次失败锁定 5 分钟」完全不生效 ——
攻击者可绕开锁定的管理员接口，改从这个用户面端点对 ADMIN_TOKEN 慢速爆破。

修复：抽模块级 `_verify_admin_token`（带失败锁定），`_check_admin_token` 与
`password_impl` 共用同一把失败计数器。本测试验证：
  1. 连续猜错 ADMIN_TOKEN 达到阈值后，用户面 password 端点同样被锁（共享计数器）；
  2. 正确令牌能立即解除锁定、正常重置密码。
"""
import importlib.util
import sys
from pathlib import Path

import pytest

_here = Path(__file__).resolve().parent
# 独立模块名，避免与 test_license_server / test_cloud_hardening_r4 的
# "license_server" 单例互相污染（同上轮自检测试的做法）。
_spec = importlib.util.spec_from_file_location(
    "license_server_admin_lockout", _here.parent / "deploy" / "license_server.py")
ls = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ls)


@pytest.fixture(autouse=True)
def _fresh_guard(monkeypatch):
    """每个用例前重置模块级失败计数与锁定时钟。"""
    monkeypatch.setattr(ls, "ADMIN_TOKEN", "correct-admin-token")
    monkeypatch.setattr(ls, "SECRET", "unit-secret")
    ls._reset_abuse_state()
    yield


def _account_state():
    return {"users": {
        "victim@example.com": {
            "user_id": "victim@example.com", "email": "victim@example.com",
            "salt": "", "pw_hash": "", "devices": [], "purchases": [],
        }
    }}


def test_admin_verify_locks_after_threshold():
    """连续猜错 ADMIN_TOKEN 达 _ADMIN_MAX_FAILS 次后，第 N+1 次返回 RATE_LIMITED。"""
    for i in range(ls._ADMIN_MAX_FAILS):
        with pytest.raises(ls.ApiError) as ei:
            ls._verify_admin_token("bad", ls.ADMIN_TOKEN)
        assert ei.value.code == "FORBIDDEN"
    with pytest.raises(ls.ApiError) as ei:
        ls._verify_admin_token("bad", ls.ADMIN_TOKEN)
    assert ei.value.code == "RATE_LIMITED"


def test_password_admin_token_path_shares_lockout():
    """用户面 password 端点猜错 admin_token 同样累计失败计数 → 达到阈值后锁定。

    这是本轮要堵的旁路：修复前 password_impl 的 admin_token 分支不计数、永不锁定；
    修复后与 _check_admin_token 共享计数器，猜错同样触发全局锁定。
    """
    st = _account_state()
    now = 1700000000.0
    for i in range(ls._ADMIN_MAX_FAILS):
        with pytest.raises(ls.ApiError) as ei:
            ls.password_impl(st, "victim@example.com", "newpass123", now,
                             ls.SECRET, admin_token=f"wrong-{i}")
        # 锁定期内即使内部 _verify_admin_token 已锁定，password_impl 仍统一回 401
        # （不外泄锁定状态），但计数器已累计 —— 关键是后续 _check_admin_token 也被锁。
        assert ei.value.code == "BAD_CREDENTIALS"
    # 现在管理员接口侧也应处于锁定状态（共享计数器生效）——
    # _check_admin_token 已委托给 _verify_admin_token，直接验证共享计数器。
    with pytest.raises(ls.ApiError) as ei:
        ls._verify_admin_token("correct-admin-token", ls.ADMIN_TOKEN)
    assert ei.value.code == "RATE_LIMITED"


def test_correct_token_resets_lock_and_resets_password():
    """正确令牌解除锁定，且 admin_token 通道能正常重置密码。"""
    st = _account_state()
    now = 1700000000.0
    for _ in range(ls._ADMIN_MAX_FAILS - 1):  # 累积失败但未到阈值
        with pytest.raises(ls.ApiError):
            ls.password_impl(st, "victim@example.com", "x" * 8, now,
                             ls.SECRET, admin_token="wrong")
    # 正确 admin_token → 解锁 + 重置成功
    out = ls.password_impl(st, "victim@example.com", "newpassword1", now,
                           ls.SECRET, admin_token=ls.ADMIN_TOKEN)
    assert out["ok"] and out["synced"]
    # 计数器被清零：紧接着再次校验正确令牌不报锁定
    ls._verify_admin_token(ls.ADMIN_TOKEN, ls.ADMIN_TOKEN)
