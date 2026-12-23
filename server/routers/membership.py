"""server/routers/membership.py — VDL 会员（/api/member/*，B2 per-user）。

三轨会员引擎的 HTTP 层：套餐列表 / 状态查询 / 激活 / 积分花费 / 日配额使用。
会员状态按 user_id 分文件存储（见 user_membership.current_member_store）：
  - 已登录 → 该用户的 memberships/{user_id}.json；
  - 未登录 → 全局匿名 store（免费档配额共享，用于门禁降级）。
V1 只提供状态与账本能力，不接支付；激活仍为测试期通道（via=ui_test）。
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Body, Request

router = APIRouter()


def _store(request: Request):
    """解析当前请求的会员 store（按 token 用户；匿名回退全局）。"""
    import app
    return app.current_member_store(request)


def _require_user(request: Request) -> Optional[str]:
    import app
    return app.get_current_user_id(request)


@router.get("/api/member/plans")
def member_plans() -> dict[str, Any]:
    """套餐与权益表（供购买中心展示）。"""
    import app
    return app.member_store.plans()


@router.get("/api/member/status")
def member_status(request: Request) -> dict[str, Any]:
    """当前会员状态：下载/AI 双轨、积分余额、今日配额用量。兼容匿名（返回免费态）。

    红队 2026-12-23 收口：匿名请求不吐账号快照（email/设备指纹/设备名/设备列表），
    避免本机无鉴权接口把登录邮箱、真实主机名、第二台设备等信息泄露给任意本机进程
    或 CORS 放行的恶意本地网页。
    """
    _maybe_sync(_store(request))
    s = _store(request).status()
    uid = _require_user(request)
    s["anonymous"] = uid is None
    if uid is None:
        s["account"] = {
            "logged_in": False, "email": "", "device_fp": "", "device_name": "",
            "devices": [], "max_devices": 2, "evicted": False, "last_sync": 0.0,
        }
    return s


# 账号制：由 cloud_account 决定是否该再去云端核一次（内部按 last_sync 节流，
# 默认 30 分钟一次），断网不改本地权益（fail-open）。
def _maybe_sync(store) -> None:
    try:
        from routers.cloud_account import maybe_sync_account
        maybe_sync_account(store)
    except Exception:
        pass


@router.post("/api/member/activate")
def member_activate(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """激活/续费。payload: {"code": "download_year"|"ai_15000"|"credits_5000"}。需登录。

    🔒 2026-09-25 防破解收口（原 P2 后门彻底关闭）：套餐 code 直激活此前只限
    回环请求——但用户自己的机器就是回环，一条 curl 即可白嫖任意套餐/永久积分，
    且 via=ui_test 不记 license_code，授权中心 revoke 也管不到。现在要求
    **当前登录账号必须是超级管理员（is_admin）**，普通用户一律走
    /api/member/redeem（卡密，云端验真）或 /api/cloud/redeem。
    """
    uid = _require_user(request)
    if not uid:
        return {"ok": False, "error": "请先登录账号", "code": "NO_AUTH"}
    from auth_store import user_is_admin
    if not user_is_admin(uid):
        return {"ok": False,
                "error": "套餐直激活仅限超级管理员；请输入 VDL- 卡密兑换，或通过会员中心购买",
                "code": "USE_REDEEM"}
    code = str(payload.get("code") or "").strip()
    if not code:
        return {"ok": False, "error": "缺少 code"}
    return _store(request).activate(code, via="admin_direct")


@router.post("/api/member/redeem")
def member_redeem(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """卡密充值（兼容入口，实际走 /api/cloud/redeem）。

    账号制改动：卡密不再绑机器，而是充到当前登录的云端账号；换机重装只要重新登录，
    不需要人工解绑。参数兼容旧的 license_code 字段。
    """
    from routers.cloud_account import cloud_redeem
    code = str(payload.get("code") or payload.get("license_code") or "").strip()
    return cloud_redeem({"code": code})


@router.post("/api/member/credits/spend")
def credits_spend(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """AI 积分花费。payload: {"amount": 100, "reason": "asr"}。需登录。"""
    if not _require_user(request):
        return {"ok": False, "error": "请先登录账号", "code": "NO_AUTH"}
    try:
        amount = int(payload.get("amount", 0))
    except (TypeError, ValueError):
        return {"ok": False, "error": "amount 必须为整数"}
    reason = str(payload.get("reason") or "ai_usage")
    return _store(request).spend_credits(amount, reason=reason)


@router.get("/api/member/credits/balance")
def credits_balance(request: Request) -> dict[str, Any]:
    if not _require_user(request):
        return {"ok": False, "error": "请先登录账号", "code": "NO_AUTH"}
    return _store(request).credits_balance()


@router.get("/api/member/quota/{resource}")
def quota_state(resource: str, request: Request) -> dict[str, Any]:
    if not _require_user(request):
        return {"ok": False, "error": "请先登录账号", "code": "NO_AUTH"}
    return _store(request).quota_state(resource)


@router.post("/api/member/quota/use")
def quota_use(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """消耗下载类配额。payload: {"resource": "download", "n": 1}。需登录。"""
    if not _require_user(request):
        return {"ok": False, "error": "请先登录账号", "code": "NO_AUTH"}
    resource = str(payload.get("resource") or "").strip()
    if not resource:
        return {"ok": False, "error": "缺少 resource"}
    try:
        n = int(payload.get("n", 1))
    except (TypeError, ValueError):
        return {"ok": False, "error": "n 必须为整数"}
    return _store(request).use_daily(resource, n=n)
