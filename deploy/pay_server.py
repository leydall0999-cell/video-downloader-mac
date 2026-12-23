#!/usr/bin/env python3
"""VDL 支付服务（支付宝 · 独立进程，与授权中心解耦）。

定位：处理「用户真付款 -> 自动开通对应套餐」的闭环。
  - 支付宝异步回调需公网可达 => 本服务部署在内地 ECS（pay.hanyuxz.top），nginx 反代 /api/pay/。
  - 下单需云端登录 token（证明是谁买的）；回调验签确认真付款后，内部调授权中心的
    /api/license/grant 把档位写到该账号（state 单写者原则：本服务不直接写授权中心 state）。
  - 金额以本服务 PRICE_MAP 为准（服务端真源），前端只传 plan_code，防改价。

端点：
  GET  /healthz
  GET  /api/pay/return                        网页支付同步回跳落地页（提示返回 App）
  POST /api/pay/create          {token, plan_code, client?} ->
                                {order_id, mode, qr_png(base64), qr, pay_url, amount, plan_code}
                                mode: face2face | page | wap
  POST /api/pay/alipay/notify                 支付宝异步通知，返回 success/failure（纯文本）
  POST /api/pay/query           {order_id}     -> {status: PENDING|PAID|GRANT_FAILED|LIMIT_REJECTED}

依赖：python-alipay-sdk, qrcode, Pillow（ECS venv 安装）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import logging
import os
import secrets
import string
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs
import urllib.parse
# 🔴 必须显式导入子模块：`import urllib.parse` 只绑定包名，不会把 urllib.request
#    挂上去。虎皮椒下单 `_place_xunhu()` 用 urllib.request.Request/urlopen，
#    若依赖 `_grant()` 里那处函数级 import 的副作用，则「本进程尚未发过货」时
#    必报 `module 'urllib' has no attribute 'request'`（2026-10-09 实测踩中）。
import urllib.error
import urllib.request

logger = logging.getLogger("vdl-pay")

# CORS 白名单（红队 2026-12-23）：官方站点 + 本机桌面壳。用 env 可追加，
# 便于换域名 / 灰度时不用改代码。
_PAY_ALLOWED_ORIGINS: set[str] = {
    "https://hanyuxz.top",
    "https://www.hanyuxz.top",
    "https://pay.hanyuxz.top",
    "https://download.hanyuxz.top",
} | {
    _o.strip().rstrip("/")
    for _o in (os.environ.get("VDL_PAY_ALLOWED_ORIGINS") or "").split(",")
    if _o.strip()
}


def _cors_origin_allowed(origin: str) -> bool:
    """该 Origin 是否允许拿到 ACAO（决定浏览器能否跨源读响应）。

    · 官方站点 → 放行；
    · 本机（http://localhost:PORT / http://127.0.0.1:PORT）→ 放行给桌面壳。
      桌面壳端口每次启动随机，无法静态枚举；支付接口**不靠 cookie 鉴权**
      （都读 body 里的 token），所以反射 localhost 不构成「带凭据跨源读取」；
    · 其它一律不放行（不回 ACAO，浏览器端跨源读被拦）。
    """
    o = (origin or "").strip().rstrip("/")
    if not o:
        return False
    if o in _PAY_ALLOWED_ORIGINS:
        return True
    try:
        u = urllib.parse.urlparse(o)
    except Exception:  # noqa: BLE001
        return False
    if u.scheme not in ("http", "https"):
        return False
    host = (u.hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")

# ── 配置 ──────────────────────────────────────────────────────────────────── #
PORT = int(os.environ.get("VDL_PAY_PORT") or "8903")
DATA_DIR = Path(os.environ.get("VDL_LICENSE_DATA") or os.path.expanduser("~/.vdl-license"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
ORDERS_PATH = DATA_DIR / "pay_orders.json"
# 与授权中心共享同一 secret，用于解登录 token 取邮箱（user_id）
SECRET = (os.environ.get("VDL_LICENSE_SECRET") or "").strip()
# 请求体上限（红队 2026-12-23 第五轮）：原实现直接 int(Content-Length) 后
# rfile.read(ln) 全读进内存、无任何上限 —— 一个声称 Content-Length: 10GB 的请求
# 就能把 8903 进程内存吃光（ThreadingHTTPServer 每连接一线程，更易打爆）。
# 超限直接拒绝、不读 body。
MAX_BODY_BYTES = 1 * 1024 * 1024          # /api/pay/create、/api/pay/query（JSON）
MAX_NOTIFY_BYTES = 256 * 1024             # 支付宝 / 虎皮椒 notify（表单 < 64KB）
ADMIN_TOKEN = (os.environ.get("VDL_LICENSE_ADMIN_TOKEN") or "").strip()
# 发货专用令牌（红队 2026-12-23）：优先用它，回退 ADMIN_TOKEN 保持现网不断。
# 部署侧设了 VDL_LICENSE_GRANT_TOKEN 之后，本服务就算被拿下也只有「发货」权限，
# 拿不到 set-admin / import-account / gen。见 license_server 的 _require_grant。
GRANT_TOKEN = ((os.environ.get("VDL_LICENSE_GRANT_TOKEN") or "").strip()
               or ADMIN_TOKEN)
# 发货内部调用：授权中心与本服务同机（license 监听 127.0.0.1:8902），直连本机。
# 🔴 不要再走 https://hanyuxz.top 公网回环 —— 多一跳 CF，CF 抖动/证书问题会让
#    「已收款」的订单卡在 GRANT_FAILED，需人工对账补发。同机直连排除该故障面。
GRANT_URL = (os.environ.get("VDL_GRANT_URL")
             or "http://127.0.0.1:8902/api/license/grant")
# 活动价「每人限购」取数：收款前查该账号对某档的已购次数与限购上限。
# 与授权中心同机（127.0.0.1:8902），直连 —— 与 GRANT_URL 同一条链路，
# 不走公网回环（CF 抖动会让查限购失败、进而影响能否下单）。
PLAN_USAGE_URL = (os.environ.get("VDL_PLAN_USAGE_URL")
                  or "http://127.0.0.1:8902/api/license/plan_usage")
ALIPAY_CFG = Path(os.environ.get("VDL_ALIPAY_CFG") or "/opt/vdl-license/alipay.json")
TOKEN_TTL = float(os.environ.get("VDL_LICENSE_TOKEN_TTL_DAYS") or "30") * 86400.0

# 支付渠道选择（2026-10-08 新增「虎皮椒」第三方聚合，个人免执照可用）
# ------------
#   alipay   = 官方支付宝（当面付/电脑网站/手机网站，按 PAY_MODE 自动选；需商户资质+密钥）
#   xunhupay = 虎皮椒聚合（个人实名即用，无需营业执照/ICP 备案；支付宝+微信都支持，
#              异步回调验签后自动发货，与支付宝同款 UX：返回收银台 URL 或扫码）
#   默认 alipay（保持既有行为不变）；拿到虎皮椒密钥后设 VDL_PAY_CHANNEL=xunhupay 即切换。
PAY_CHANNEL = (os.environ.get("VDL_PAY_CHANNEL") or "alipay").strip().lower()

# 支付产品选择
# ------------
# 2026-10-08 实测：本应用（appid 2021007104663693）**没有当面付资质** ——
# precreate / trade.query 均返回 isv.insufficient-isv-permissions；而应用归属
# 「网页/移动应用」，可用的是**电脑网站支付(page.pay) / 手机网站支付(wap.pay)**。
#   face2face = 当面付 precreate，直接出 qr_code（UX 最好，需资质）
#   page      = 电脑网站支付，返回收银台 URL（桌面端默认）
#   wap       = 手机网站支付，返回收银台 URL（移动端默认）
#   auto      = 先试当面付，遇权限不足**自动回退**网页支付（默认值：
#               将来一旦拿到当面付资质，无需改任何配置即自动切回二维码 UX）
PAY_MODE = (os.environ.get("VDL_PAY_MODE") or "auto").strip().lower()
ALIPAY_GATEWAY_DEFAULT = "https://openapi.alipay.com/gateway.do"
# return_url：支付宝收银台付完后的同步跳转落地页。由 get_alipay() 依据 notify_base
# 推导为 <notify_base>/api/pay/return（nginx 已把 /api/pay/ 前缀转到本服务）。
_RETURN_URL = ""

# 金额真源（与 App membership.DOWNLOAD_PLANS / AI_PLANS / CREDIT_PACKS 对齐，单位元）
PRICE_MAP: dict[str, dict[str, Any]] = {
    # 🔴 2026-10-10：商品名「下载会员」→「VIP会员」，与 App 内 membership.DOWNLOAD_PLANS
    #    的 label 对齐（7fe74c4 改名时漏了本文件，导致付款账单与 App 内展示不一致）。
    #    顾客在微信账单里看到的商品名必须 = 他点下单时看到的那一项，否则会以为买错。
    # 🔴 2026-10-16：3 天档当天一度下架又按用户要求重新上架，条目恢复（与云端
    #    on_sale 状态联动；真下架时两端都必须删，别给买不到的档位留收款入口）。
    "download_1day":      {"price": "1.90",   "subject": "视频工坊·VIP会员1天卡"},
    "download_3day":      {"price": "4.90",   "subject": "视频工坊·VIP会员3天卡"},
    "download_7day":      {"price": "9.90",   "subject": "视频工坊·VIP会员7天卡"},
    "download_month":     {"price": "29.80",  "subject": "视频工坊·VIP会员月卡"},
    "download_half_year": {"price": "99.90",  "subject": "视频工坊·VIP会员半年卡"},
    "download_year":      {"price": "179.00", "subject": "视频工坊·VIP会员年卡"},
    "ai_5500":            {"price": "49.90",  "subject": "视频工坊·AI积分月会员"},
    "ai_15000":           {"price": "99.90",  "subject": "视频工坊·AI月会员"},
    "credits_5000":       {"price": "50.00",  "subject": "视频工坊·5000积分包"},
    "credits_15000":      {"price": "99.00",  "subject": "视频工坊·15000积分包"},
}

# ── 金额与可购性「单一真源」＝授权中心，本地 PRICE_MAP 仅作兜底 ────────────── #
# 🔴 2026-10-09 修复「前端展示价 ≠ 实收价」：本服务原以硬编码 PRICE_MAP 收款，而
#    前端/后台改价后展示的是授权中心下发的价，两边会分叉（实测 3 天档展示 ¥2.99、
#    实际按 ¥4.90 收款 —— 属**多收**，会引发投诉与退款）。
#    现在改为：下单时向授权中心取该档**当前有效价**，取不到才回落本地 PRICE_MAP。
# 🔴 同日补修：此前只取 price_cny（常态价），**不解析限时秒杀** —— 若某档处于秒杀
#    窗口内，前端展示 flash_price（更低）而本服务仍按 price_cny 收，属**多收**。
#    现将「有效价」与「可购性」按 App 侧同一份规则重算（见 _sales_state，镜像
#    server/membership.py::plan_sales_state）；两侧一致性由
#    server/tests/test_pay_price_source.py 交叉断言兜住，防止规则分叉。
PLAN_SOURCE_URL = os.environ.get(
    "VDL_PLAN_SOURCE_URL", "http://127.0.0.1:8902/api/license/plans")
PLAN_CACHE_TTL = 300.0
# 拉取失败时的退避（<< TTL）：授权中心一次抖动不应把旧价锁死整整 5 分钟。
# 改价后正是「页面已显示新价、收款仍按旧价」的高发窗口，必须快速重试。
PLAN_CACHE_RETRY_TTL = 15.0
_PLAN_CACHE: dict[str, Any] = {"at": 0.0, "map": {}}
# 与 server/membership.py::PLAN_MODES 保持一致
PLAN_MODES = ("normal", "flash_sale", "limited", "event")


def _ts(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _sales_state(plan: dict[str, Any], now: float) -> dict[str, Any]:
    """一档的当前有效价与可购性（镜像 server/membership.py::plan_sales_state）。

    只取本服务用得到的字段：有效价 price、可购性 buyable、不可购原因 reason。
    规则必须与 App 侧逐条一致，否则「展示价/实收价」会再次分叉。
    """
    p = dict(plan or {})
    mode = str(p.get("mode") or "normal")
    if mode not in PLAN_MODES:
        mode = "normal"
    on_sale = p.get("on_sale", True)
    on_sale = True if on_sale is None else bool(on_sale)
    base_price = _ts(p.get("price_cny"))
    start_at = _ts(p.get("start_at"))
    end_at = _ts(p.get("end_at"))
    fs = _ts(p.get("flash_start"))
    fe = _ts(p.get("flash_end"))
    flash_price = _ts(p.get("flash_price"))
    in_flash = bool(flash_price > 0 and fs and fe and fs <= now <= fe)
    stock = int(p.get("stock") or 0)
    sold = int(p.get("sold") or 0)
    reason = ""
    if not on_sale:
        reason = "已下架"
    elif start_at and now < start_at:
        reason = "活动未开始"
    elif end_at and now > end_at:
        reason = "活动已结束"
    elif stock > 0 and sold >= stock:
        reason = "已售罄"
    # 「活动档」判定（供「每人限购 1 次」）—— 与 is_flash 分开：
    #   is_flash 管**价格**（窗口内才按秒杀价卖）；
    #   is_activity 管**限购**：窗口内一定算活动；**窗口外若秒杀价没有回升到
    #   常态价之上**（即管理员并未把价格恢复成正价，用户看到的仍是活动价），
    #   也按活动处理。
    # 🔴 2026-10-09 实测漏洞：download_1day（price_cny=flash_price=0.10，窗口
    #    00:27–02:35）窗口过后仍按 ¥0.10 卖，却因 is_flash=False 判定「非活动」
    #    ⇒ 不再限购 ⇒ 已购账号可无限次重复下单（用户报「活动每人限购一份没生效」）。
    is_activity = bool(flash_price > 0 and (in_flash or flash_price >= base_price))
    return {
        "price": (flash_price if in_flash else base_price),
        "buyable": (reason == ""),
        "reason": reason,
        "is_flash": in_flash,
        "is_activity": is_activity,
    }


def _cloud_plans(force: bool = False) -> dict[str, dict]:
    """拉授权中心档位覆盖表 → {plan_code: {price_cny, mode, flash_price, ...}}。

    授权中心返回是**两层**结构：{"plans": {"download_plans": {code: {...}}, ...}}，
    code 分布在各子表下，因此这里遍历所有子表收集。失败保留上次缓存。

    🔴 `force=True` 跳过 TTL 直连授权中心 —— **下单金额必须走这条路**（2026-10-09）。
       展示侧（worker）的 `_CLOUD_PLANS_TTL=15s`，本服务原为 300s ⇒ 改价后页面 ≤15s
       就显示新价、收款却仍按旧价，最长 285s「展示价 ≠ 实收价」（真实客诉场景）。
       下单是低频动作，强制取一次新鲜价的代价可忽略。
    """
    now = time.time()
    if not force and now - float(_PLAN_CACHE.get("at") or 0.0) <= PLAN_CACHE_TTL:
        return dict(_PLAN_CACHE.get("map") or {})
    try:
        req = urllib.request.Request(
            PLAN_SOURCE_URL, data=b"{}",
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=6) as r:
            payload = json.loads(r.read().decode("utf-8"))
        out: dict[str, dict] = {}
        for table in (payload.get("plans") or {}).values():
            if not isinstance(table, dict):
                continue
            for code, meta in table.items():
                if isinstance(meta, dict):
                    out[str(code)] = dict(meta)
        if out:
            _PLAN_CACHE["map"] = out
        _PLAN_CACHE["at"] = now
    except Exception:
        # 授权中心暂不可达：保留上次缓存，兜底走 PRICE_MAP。
        # ⚠️ 只退避 PLAN_CACHE_RETRY_TTL（不是整个 TTL）—— 否则一次抖动会把旧价
        #    锁死 5 分钟，恰好制造「页面新价 / 收款旧价」。
        _PLAN_CACHE["at"] = now - PLAN_CACHE_TTL + PLAN_CACHE_RETRY_TTL
    return dict(_PLAN_CACHE.get("map") or {})


def plan_quote(plan_code: str, force: bool = False) -> dict[str, Any]:
    """下单报价：{price, buyable, reason, source, is_activity}。

    - 授权中心可达 → 按其覆盖表用 _sales_state 算有效价与可购性（source=cloud）；
    - 不可达/该档无覆盖 → 回落本地 PRICE_MAP（source=local，视为可购）。

    `force=True` 直连授权中心取新鲜价（**下单路径必须用**；见 _cloud_plans 的说明）。

    `is_activity`：该档**此刻是否算「活动档」** —— 供「活动价每人限购一次」判定。
    取 `_sales_state.is_activity`：窗口内算活动；窗口外但秒杀价未回升到常态价之上
    （价格没恢复，用户看到的仍是活动价）也算。**刻意不认 `mode`**：`mode=limited`
    在窗口结束后仍会残留（如 download_1day），单看 mode 会把常态档误判成活动档。
    """
    meta = _cloud_plans(force=force).get(str(plan_code or ""))
    if isinstance(meta, dict) and meta:
        st = _sales_state(meta, time.time())
        return {"price": f"{float(st['price']):.2f}", "buyable": st["buyable"],
                "reason": st["reason"], "source": "cloud",
                "is_activity": bool(st.get("is_activity"))}
    local = PRICE_MAP.get(plan_code) or {}
    return {"price": str(local.get("price") or "0.00"), "buyable": True,
            "reason": "", "source": "local", "is_activity": False}


def plan_price(plan_code: str) -> str:
    """该档应收金额（元，两位小数字符串）。保留给探针/自检，下单请用 plan_quote。"""
    return str(plan_quote(plan_code)["price"])

# ── 登录 token 解析（与授权中心同算法，共享 secret）─────────────────────────── #
def _b64u_decode(s: str) -> str:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii")).decode("utf-8")


def parse_token(token: str, secret: str, now: Optional[float] = None) -> str:
    # 红队第五轮：空密钥绝不参与验签 —— hmac.new(b"", ...) 任何人都能算出合法 mac，
    # 等于「没配 VDL_LICENSE_SECRET 时谁都能伪造任意账号的登录令牌」。
    if not secret:
        return ""
    now = now or time.time()
    try:
        raw = _b64u_decode(token)
        user_id, iat_s, exp_s, mac = raw.split("|")
        iat, exp = float(iat_s), float(exp_s)
    except Exception:
        return ""
    if now > exp:
        return ""
    msg = f"{user_id}|{iat_s}|{exp_s}".encode("utf-8")
    expect = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(expect, mac):
        return ""
    return user_id


# ── 支付宝客户端（懒加载，凭据缺失时下单报错）───────────────────────────────── #
_alipay = None
_alipay_err = ""


def get_alipay():
    global _alipay, _alipay_err, _RETURN_URL
    if _alipay is not None or _alipay_err:
        return _alipay, _alipay_err
    try:
        from alipay import AliPay
    except Exception as e:  # SDK 未装
        _alipay_err = f"alipay SDK 未安装: {e}"
        return None, _alipay_err
    if not ALIPAY_CFG.exists():
        _alipay_err = f"支付宝配置缺失: {ALIPAY_CFG}"
        return None, _alipay_err
    try:
        cfg = json.loads(ALIPAY_CFG.read_text(encoding="utf-8"))
    except Exception as e:
        _alipay_err = f"支付宝配置解析失败: {e}"
        return None, _alipay_err
    appid = (cfg.get("appid") or "").strip()
    priv = _ensure_pem(cfg.get("app_private_key", ""), "PRIVATE")
    pub = _ensure_pem(cfg.get("alipay_public_key", ""), "PUBLIC")
    if not appid or not priv or not pub:
        _alipay_err = "支付宝配置不完整(需 appid + app_private_key + alipay_public_key)"
        return None, _alipay_err
    notify_base = (cfg.get("notify_base") or "https://pay.hanyuxz.top").rstrip("/")
    # 同步 return_url 与异步 notify 同源，指向本服务自己的落地页（nginx 已转 /api/pay/）。
    _RETURN_URL = notify_base + "/api/pay/return"
    debug = bool(cfg.get("debug", False))
    try:
        _alipay = AliPay(
            appid=appid,
            app_notify_url=f"{notify_base}/api/pay/alipay/notify",
            app_private_key_string=priv,
            alipay_public_key_string=pub,
            sign_type="RSA2",
            debug=debug,
        )
    except Exception as e:
        _alipay_err = f"支付宝初始化失败: {e}"
        return None, _alipay_err
    return _alipay, ""


def _ensure_pem(key: str, kind: str) -> str:
    if not key:
        return ""
    if "BEGIN" in key:
        return key
    lines = [key[i:i + 64] for i in range(0, len(key), 64)]
    if kind == "PRIVATE":
        return ("-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(lines)
                + "\n-----END RSA PRIVATE KEY-----\n")
    return "-----BEGIN PUBLIC KEY-----\n" + "\n".join(lines) + "\n-----END PUBLIC KEY-----\n"


def _alipay_identity() -> tuple[str, str]:
    """从支付宝配置读 (appid, seller_id)。配置缺失时返回 ("", "")。

    seller_id 是可选的：老配置文件里可能没有，此时回调校验只比 appid + 金额。
    读不到就返回空串 —— 调用方（verify_notify_ownership）对空 appid 一律 fail-closed。
    """
    try:
        cfg = json.loads(ALIPAY_CFG.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return "", ""
    if not isinstance(cfg, dict):
        return "", ""
    return (str(cfg.get("appid") or "").strip(),
            str(cfg.get("seller_id") or "").strip())


# ── 回调「归属校验」（纯函数，可离线测试）────────────────────────────────────── #
# 红队 2026-12-23：原 `_notify` 只做 `alipay.verify(params, sign)` 就发货 ——
# **验签只证明「这条通知来自某个支付宝商户」，不证明「来自我们这一单」**。
# 攻击链（无需任何凭据即可复现）：
#   1. 攻击者自己也注册一个支付宝商户（或任一能收款的 app），下一笔 0.01 元的单；
#   2. 让支付宝把**真实签名**的异步通知发到自己服务器（或自己抓包留档）；
#   3. 把通知体原样 POST 到本服务的 /api/pay/alipay/notify（公网可达），
#      只把 out_trade_no 改成一个**待付款**的他人订单号……
#      —— 改 out_trade_no 会让签名失效，所以真正的利用是：**不改任何字段**，
#         把「0.01 元」的那张单直接对上一个真实存在的订单号（下单接口会把
#         out_trade_no 回给前端，而它是可预测的 `VDLP+时间戳+10 位十六进制`，
#         且 /api/pay/query 原先无鉴权可探测存在性）。
#   4. 只要金额不校验，我们就按 order 里存的 plan_code 发出**整档权益**（如年卡 179 元）。
# 所以必须补三道闸（任一不过即拒）：
#   a) `app_id` 必须等于我方商户 appid —— 挡住「用别人商户号的合法签名」；
#   b) `seller_id`（若渠道给）必须等于我方 seller_id —— 挡住 appid 相同但收款方被改；
#   c) `total_amount` 必须**逐分等于**下单时落库的金额 —— 挡住 0.01 元买年卡。
# 同时把「收款金额与订单金额不符」这一类单独标记，便于对账时区分「攻击尝试」与「正常单」。

def _to_cents(v: Any) -> int | None:
    """金额（元，字符串或数字）→ 分。无法解析返回 None。

    用 Decimal 而不是 float：`0.01` 用 float 累加/比较会出 `0.010000000000000002`
    这类误差，金额校验必须是**精确**的（分位整数比较）。
    """
    try:
        from decimal import Decimal, InvalidOperation
        d = Decimal(str(v).strip())
        if not d.is_finite() or d < 0:
            return None
        cents = (d * 100).to_integral_value()
        # 只接受「最多两位小数」：0.005 这种不能被 silently 四舍五入成 0 或 1
        if (d * 100) != cents:
            return None
        return int(cents)
    except (InvalidOperation, ValueError, TypeError, AttributeError):
        return None


def verify_notify_ownership(params: dict[str, Any], *, expect_app_id: str,
                            expect_seller_id: str, order: dict[str, Any]) -> tuple[bool, str]:
    """校验支付宝异步通知「确实是我方这一单的足额付款」。

    返回 (ok, reason)。reason 供日志/对账（不外泄给回调方，只回 failure）。
    任何一项拿不到可比对的值都按**不通过**处理（fail-closed）——
    宁可让一笔真单进 GRANT_FAILED 走人工补发，也不能放一笔伪造单自动发货。
    """
    app_id = str(params.get("app_id") or "").strip()
    if not expect_app_id:
        return False, "server_app_id_unconfigured"
    if app_id != expect_app_id:
        return False, "app_id_mismatch"

    seller_id = str(params.get("seller_id") or "").strip()
    if expect_seller_id:
        if seller_id != expect_seller_id:
            return False, "seller_id_mismatch"
    elif seller_id:
        # 未配置期望 seller_id 时，只要渠道给了就记一笔（不因此拒单，但留痕）
        pass

    ord_amt = _to_cents(order.get("amount"))
    paid_amt = _to_cents(params.get("total_amount"))
    if ord_amt is None:
        return False, "order_amount_invalid"
    if paid_amt is None:
        return False, "notify_amount_invalid"
    if paid_amt != ord_amt:
        return False, f"amount_mismatch(paid={paid_amt}cents expect={ord_amt}cents)"

    return True, ""


def verify_xunhu_notify_ownership(params: dict[str, Any], *, expect_appid: str,
                                  order: dict[str, Any]) -> tuple[bool, str]:
    """虎皮椒通知的归属校验（同上思路，但虎皮椒没有 seller_id）。

    🔴 虎皮椒的 `total_fee` 官方是**元**的字符串（"29.80"），不是分。
    """
    appid = str(params.get("appid") or "").strip()
    if not expect_appid:
        return False, "server_appid_unconfigured"
    if appid != expect_appid:
        return False, "appid_mismatch"

    ord_amt = _to_cents(order.get("amount"))
    paid_amt = _to_cents(params.get("total_fee"))
    if ord_amt is None:
        return False, "order_amount_invalid"
    if paid_amt is None:
        return False, "notify_amount_invalid"
    if paid_amt != ord_amt:
        return False, f"amount_mismatch(paid={paid_amt}cents expect={ord_amt}cents)"
    return True, ""


# ── 虎皮椒（xunhupay）聚合支付：个人免执照通道 ─────────────────────────────── #
# 文档：https://www.xunhupay.com/  接入：POST https://api.xunhupay.com/payment/do.html
# 签名：所有参与参数按 key 升序拼接为 key=value&...（值做 urlencode，与 PHP
#       http_build_query 一致），末尾拼接 appsecret 后取 md5。验签同理（移除 hash）。
_xunhu_cfg = None
_xunhu_err = ""


def _xunhu_sign(params: dict[str, Any], appsecret: str) -> str:
    """虎皮椒签名（等价官方 PHP generate_xh_hash）：
    ksort(键 ASCII 升序) → 逐项拼 `key=value` 用 `&` 连接 → 末尾**直接**拼 appsecret → md5(32 位小写)。

    🔴 两处必须照抄官方，2026-10-09 实测踩中：
      1. **值不做 urlencode**：官方是 `$arg .= "$key=$val"` 取原值。早期实现用
         quote_plus 编码值 —— 本服务标题含中文（"视频工坊·VIP会员1天卡"）、
         notify_url 含 `:` `/`，编码后 hash 与服务端算出的不一致。
      2. **空值不参与签名**（官方 `is_null($val) || $val === ''` 跳过），`hash` 自身不参与。
    """
    items = [(k, params[k]) for k in sorted(params.keys())
             if k != "hash" and params[k] is not None and str(params[k]) != ""]
    qs = "&".join(f"{k}={v}" for k, v in items)
    return hashlib.md5((qs + appsecret).encode("utf-8")).hexdigest()


def _xunhu_native_code(url_qrcode: str) -> str:
    """把 `url_qrcode` 还原成微信原生支付链接 `weixin://wxpay/bizpayurl?pr=…`。

    官方口径：返回值里 `url` 是手机端专用跳转，`url_qrcode` 是 PC 端二维码。
    实测（2026-10-09）`url_qrcode` 会 **302** 到
    `…/qrcode/<appid>.html?data=<base64(weixin://wxpay/bizpayurl?pr=…)>&…`，
    把 `data` 做 base64 解码即得原生支付链接 —— 扫这个码可直接调起微信支付，
    比让用户扫码后跳网页收银台更稳。取不到时返回空串，调用方回落到收银台 URL。
    """
    def _from_query(u: str) -> str:
        try:
            data = urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get("data", [""])[0]
        except Exception:
            return ""
        if not data:
            return ""
        try:
            s = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "ignore")
        except Exception:
            return ""
        return s if s.startswith("weixin://") else ""

    direct = _from_query(url_qrcode)
    if direct:
        return direct

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):  # noqa: D102
            return None

    try:
        urllib.request.build_opener(_NoRedirect).open(
            urllib.request.Request(url_qrcode, method="GET"), timeout=10)
    except urllib.error.HTTPError as he:
        return _from_query(he.headers.get("Location") or "")
    except Exception:
        return ""
    return ""


def get_xunhu() -> Any:
    """返回 (appid, appsecret, gateway, notify_base) 或错误字符串。

    配置默认读 /opt/vdl-license/xunhupay.json：{appid, appsecret,
    gateway?(默认 https://api.xunhupay.com/payment/do.html),
    notify_base?(默认 https://pay.hanyuxz.top)}。
    """
    global _xunhu_cfg, _xunhu_err
    if _xunhu_cfg is not None or _xunhu_err:
        return _xunhu_cfg or _xunhu_err
    p = Path(os.environ.get("VDL_XUNHU_CFG") or "/opt/vdl-license/xunhupay.json")
    if not p.exists():
        _xunhu_err = f"虎皮椒配置缺失: {p}"
        return _xunhu_err
    try:
        c = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        _xunhu_err = f"虎皮椒配置解析失败: {e}"
        return _xunhu_err
    appid = (c.get("appid") or "").strip()
    appsecret = (c.get("appsecret") or "").strip()
    if not appid or not appsecret:
        _xunhu_err = "虎皮椒配置不完整(需 appid + appsecret)"
        return _xunhu_err
    gateway = (c.get("gateway") or "https://api.xunhupay.com/payment/do.html").strip()
    notify_base = (c.get("notify_base") or "https://pay.hanyuxz.top").rstrip("/")
    _xunhu_cfg = (appid, appsecret, gateway, notify_base)
    return _xunhu_cfg


def _place_xunhu(subject: str, order_id: str, price: str, client: str) -> dict[str, Any]:
    """虎皮椒下单：返回 {mode, qr_code, pay_url}。

    - **不传 `payment`**：本账号渠道为「微信支付四」，网关按渠道自动返回微信收银台。
      实测（2026-10-09）传 `payment=alipay` / `wechat` / 不传，返回 `url` 一律为
      `payments/wechat/…`，该参数对结果无影响且会污染签名集合。
    - `time`（秒级时间戳）与 `nonce_str`（随机串）是**官方必填项**，缺任一项网关直接报
      「缺少参数appid,time,hash或他们的值不合法」（2026-10-09 实测踩中）。
    - `url_qrcode` 还原为 `weixin://wxpay/bizpayurl?pr=…` 原生码，交上层 `_qr_png()`
      生成二维码 —— 桌面端扫码即可直接调起微信支付（主路径）；
      `url`（收银台）作为 `pay_url` 供「在浏览器中打开收银台」兜底。
    """
    cfg = get_xunhu()
    if isinstance(cfg, str):
        raise RuntimeError(cfg)
    appid, appsecret, gateway, notify_base = cfg
    params: dict[str, Any] = {
        "version": "1.1",
        "appid": appid,
        "trade_order_id": order_id,
        "total_fee": price,
        "title": subject,
        "time": str(int(time.time())),
        "nonce_str": secrets.token_hex(16),
        "notify_url": notify_base + "/api/pay/xunhupay/notify",
        "return_url": notify_base + "/api/pay/return",
    }
    params["hash"] = _xunhu_sign(params, appsecret)
    data = urllib.parse.urlencode(params).encode("utf-8")
    req = urllib.request.Request(
        gateway, data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        resp = json.loads(r.read().decode("utf-8"))
    if resp.get("errcode") != 0:
        raise RuntimeError("虎皮椒下单失败: %s" % (resp.get("errmsg") or "未知错误"))
    pay_url = resp.get("url") or ""
    qr_code = _xunhu_native_code(resp.get("url_qrcode") or "")
    if not qr_code and not pay_url:
        raise RuntimeError("虎皮椒未返回收银台/二维码地址")
    return {"mode": "xunhupay", "qr_code": qr_code, "pay_url": pay_url}


# ── 订单存储 ──────────────────────────────────────────────────────────────── #
_LOCK = threading.Lock()


def _load_orders() -> dict[str, Any]:
    try:
        return json.loads(ORDERS_PATH.read_text(encoding="utf-8") or "{}")
    except Exception:
        return {}


def _save_orders(o: dict[str, Any]) -> None:
    tmp = ORDERS_PATH.with_name(ORDERS_PATH.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(o, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, ORDERS_PATH)


def _gen_order_id() -> str:
    # 安全审计 2026-10-11（R-09）：随机部分由 4 位扩到 10 位十六进制（16→40 bit）。
    # 原 4 位熵太低，配合无鉴权的 /api/pay/query 可被枚举订单号、读取他人订单状态与金额。
    return "VDLP" + time.strftime("%Y%m%d%H%M%S") + "".join(
        secrets.choice(string.hexdigits[:16]) for _ in range(10))


def _qr_png(text: str) -> str:
    import qrcode
    img = qrcode.make(text, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _pay_return_html() -> str:
    """网页支付（page.pay/wap.pay）付完后的同步跳转落地页。

    同步 return 只负责「告诉用户成了、可以回 App」；真正的开通由**异步 notify**
    完成（更可靠）。所以这里绝不做开通动作、也不依赖 return 参数。
    """
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>支付完成 · 视频工坊</title></head>"
        "<body style=\"margin:0;font-family:-apple-system,system-ui,'PingFang SC',sans-serif;"
        "background:#f6f7f9;color:#1a1a1a\">"
        "<div style=\"max-width:420px;margin:18vh auto;padding:32px 24px;background:#fff;"
        "border-radius:16px;text-align:center;box-shadow:0 2px 16px rgba(0,0,0,.06)\">"
        "<div style=\"font-size:38px;line-height:1;color:#12B76A\">&#10003;</div>"
        "<h1 style=\"font-size:18px;font-weight:600;margin:12px 0 8px\">支付已完成</h1>"
        "<p style=\"font-size:14px;color:#666;margin:0 0 6px\">请返回「视频工坊」，会员将自动开通。</p>"
        "<p style=\"font-size:13px;color:#999;margin:0\">若未自动开通，请稍候片刻，或在 App 内重新查看会员状态。</p>"
        "</div></body></html>"
    )


# ── grant 内部调用（写档位到账号，state 单写者原则）──────────────────────────── #
def _grant(email: str, plan_code: str, note: str = "alipay-auto") -> dict[str, Any]:
    # note 带 order_id（alipay-auto:<order_id>）时，授权中心每日对账可把这笔发货
    # 精确对应到已收款订单；不带则只能按 (账号,套餐) 就近兜底匹配。
    import urllib.request
    body = json.dumps({"email": email, "plan": plan_code, "note": note[:120],
                       "token": GRANT_TOKEN}).encode("utf-8")
    req = urllib.request.Request(GRANT_URL, data=body,
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        out = json.loads(r.read().decode("utf-8"))
    # 🔴 必须校验业务层 ok：授权中心若返回 HTTP 200 但 ok:false（软失败/未来改版），
    #    不校验会让 _notify 把订单误标成 PAID —— 「已收款、订单显示已发货、用户没到账」。
    if not (isinstance(out, dict) and out.get("ok")):
        raise RuntimeError(f"grant rejected: {str(out)[:200]}")
    return out


# 发货在途窗口（秒）：GRANTING 且未超此窗口视为「另一次通知正在发货」。
_GRANTING_INFLIGHT = 300.0


def _claim_grant(ordr: dict, now: float) -> bool:
    """把订单从「未发货」CAS 到 GRANTING；已发货 / 正在发货返回 False。

    安全审计 2026-10-11（P1-1「回调重复发权益」）：原先两处 notify 只判
    `status == "PAID"`，而真正的 `_grant` 调用在锁**外** —— 两笔并发通知（渠道重试、
    或支付宝与虎皮椒同时到达）会双双通过检查，各发一次权益。现在改成带时间戳的
    在途标记：
      · PAID                → False（已发货，幂等返回 success）
      · GRANTING 且未超 5 分钟 → False（另一次通知正在发货）
      · GRANTING 且已超 5 分钟 → True（疑似卡死，允许重试；
        授权中心侧还有按「渠道:订单号」的订单级幂等兜底，重试不会重复发放）
      · 其它                 → True（首次发货）

    调用方必须已在 `_LOCK` 内，并在本函数返回 True 后调用 `_save_orders(o)`。
    """
    st = str(ordr.get("status") or "")
    if st == "PAID":
        return False
    if st == "GRANTING":
        started = float(ordr.get("granting_at") or 0)
        if started and (now - started) < _GRANTING_INFLIGHT:
            return False
    ordr["status"] = "GRANTING"
    ordr["granting_at"] = float(now)
    return True


def _grant_failure_status(err: object) -> str:
    """发货失败时的订单状态：**限购拒绝**与其他发货故障要分开。

    - `LIMIT_REJECTED`：授权中心硬闸以 409 LIMIT_REACHED 拒绝（活动价超限重复购买）
      —— 钱已收但**不该发货**，对账要提示**退款**；
    - `GRANT_FAILED`：其余故障（授权中心抖动 / 网络）—— 已收款未发货，对账提示**补发**。

    🔴 2026-10-09：不区分会让对账把「超限重复购买」当「待补发」去补，等于给已经
       超过限购的账号又发一次权益。修「活动限购生效」后，漏洞期遗留的 PENDING 单
       一旦被支付就会走到这条路径。
    """
    return "LIMIT_REJECTED" if "LIMIT_REACHED" in str(err) else "GRANT_FAILED"


def _check_purchase_limit(token: str, plan_code: str,
                          is_activity: bool = False) -> tuple[Optional[bool], str]:
    """下单前查该账号对该档的已购次数与限购上限（活动价「每人限购」）。

    返回 (allowed, reason)：
      True  → 允许（含「该档未设限购」）
      False → 明确超限，必须拦（reason 是给用户看的文案）
      None  → **查询失败**（授权中心不可达 / 契约不符）→ 调用方放行

    有效上限 `eff`：**显式配置优先**（`limit_per_user>0`）；未配置但该档此刻正按
    活动价卖（`is_activity`）→ **默认限购 1 次** —— 直接满足「活动价格每个用户
    仅限购一次」，无需管理员逐档配置；两者皆无 → 不限（0）。

    为什么失败要放行（fail-open）：本函数是「体验优化」，让用户在下单前就知道
    买不了，避免付了钱才被拒。**正确性保证在授权中心 grant 侧的硬闸**
    （`limit_per_user` 超限即 409 + critical 告警）+ 每日对账兜底；
    反过来若这里 fail-closed，授权中心一次抖动就会让所有正常购买都下不了单，
    代价更大。两侧属「一软一硬」，硬闸才是不可绕过的那个。
    """
    try:
        body = json.dumps({"token": token, "plan_code": plan_code}).encode("utf-8")
        req = urllib.request.Request(PLAN_USAGE_URL, data=body,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=6) as r:
            out = json.loads(r.read().decode("utf-8"))
        if not (isinstance(out, dict) and out.get("ok")):
            return None, ""
        limit = int(out.get("limit") or 0)
        count = int(out.get("count") or 0)
        eff = limit if limit > 0 else (1 if is_activity else 0)
        if eff > 0 and count >= eff:
            if limit > 0:
                return False, f"该套餐每个账号限购 {limit} 次，你已购买 {count} 次"
            return False, "该活动价每个账号限购 1 次，你已购买过了"
        return True, ""
    except Exception:
        return None, ""


# ── 下单：按可用支付产品自动选择（当面付 / 电脑网站支付 / 手机网站支付）────────── #
def _place_order(alipay, subject: str, order_id: str, price: str, client: str) -> dict[str, Any]:
    """按可用支付产品下单，返回 {mode, qr_code, pay_url}。

    - face2face：当面付，直接返回 qr_code（二维码）
    - page/wap ：电脑/手机网站支付，返回收银台 pay_url

    AUTO 模式下先试当面付，遇权限不足（isv.insufficient-isv-permissions）自动回退网页支付。
    ⚠️ page/wap 是**纯本地签名**，本地永远能拿到 URL（拿到 ≠ 一定可支付），
       真实是否可付只有在用户打开收银台时才暴露 —— 所以不能拿「签名成功」当可用判据。
    全部候选失败时抛 RuntimeError（附各候选错误摘要），由调用方转 400。
    """
    gateway = getattr(alipay, "_gateway", ALIPAY_GATEWAY_DEFAULT)
    web_mode = "wap" if client == "mobile" else "page"
    if PAY_MODE in ("face2face", "page", "wap"):
        order = [PAY_MODE]
    else:  # auto（含未知值）：先当面付，再回退网页支付
        order = ["face2face", web_mode]

    errors: list[str] = []
    for m in order:
        try:
            if m == "face2face":
                r = alipay.api_alipay_trade_precreate(subject, order_id, price)
                if r.get("code") == "10000" and r.get("qr_code"):
                    return {"mode": "face2face", "qr_code": r.get("qr_code", ""), "pay_url": ""}
                errors.append("当面付:%s" % (
                    r.get("sub_code") or r.get("sub_msg") or r.get("msg") or "失败"))
                continue
            fn = (alipay.api_alipay_trade_wap_pay if m == "wap"
                  else alipay.api_alipay_trade_page_pay)
            qs = fn(subject, order_id, price, return_url=(_RETURN_URL or None))
            if not qs:
                errors.append("%s:空支付串" % m)
                continue
            return {"mode": m, "qr_code": "", "pay_url": gateway + "?" + qs}
        except Exception as e:  # 该产品不可用 → 继续试下一个候选
            errors.append("%s:%s" % (m, str(e)[:80]))
    raise RuntimeError("; ".join(errors) or "无可用支付产品")


# ── HTTP Handler ──────────────────────────────────────────────────────────── #
# ── 运行时自检（红队 2026-12-23：支付服务 /healthz 级联自检）────────────────── #
# 背景：旧 /healthz 只回 ok:true + 渠道名 —— 只要进程活着就永远 ok，掩盖
# 「付了钱却发不了货」这类最痛的状态。本服务公网可达、直接碰钱，失明后果最重。
# 逐项探测依赖链，任一 error 级即 503，监控探针据此告警。
def _self_check() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def _add(name: str, level: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "level": level, "ok": ok, "detail": detail})

    # 1) 共享 secret：空 = 登录 token 验签失效，且可伪造任意账号 token 下单。
    if SECRET:
        _add("secret", "ok", True, "configured")
    else:
        _add("secret", "error", False, "VDL_LICENSE_SECRET 未配置（token 验签失效/可伪造）")

    # 2) 支付渠道密钥就绪：复用懒加载，渠道缺失/密钥不完整 = 下单直接失败。
    if PAY_CHANNEL == "xunhupay":
        try:
            cfg = get_xunhu()
            if isinstance(cfg, tuple):
                _add("pay_channel", "ok", True, "xunhupay 就绪")
            else:
                _add("pay_channel", "error", False, str(cfg))
        except Exception as e:  # noqa: BLE001
            _add("pay_channel", "error", False, f"xunhupay 初始化失败: {e}")
    else:
        try:
            cli, err = get_alipay()
            if cli is not None:
                _add("pay_channel", "ok", True, "alipay 就绪")
            else:
                _add("pay_channel", "error", False, err or "alipay 未就绪")
        except Exception as e:  # noqa: BLE001
            _add("pay_channel", "error", False, f"alipay 初始化失败: {e}")

    # 3) 发货令牌：空 = 付款后 grant 必失败，用户花钱拿不到权益。
    if GRANT_TOKEN:
        _add("grant_token", "ok", True, "configured")
    else:
        _add("grant_token", "error", False, "发货令牌为空（付款后无法发货）")

    # 4) 订单文件目录可写：下单落盘失败 = 订单凭空消失，付了钱查无此单。
    try:
        ORDERS_PATH.parent.mkdir(parents=True, exist_ok=True)
        probe = ORDERS_PATH.with_name(f".healthz-write{os.getpid()}")
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        _add("orders_writable", "ok", True, "atomic write ok")
    except Exception as e:  # noqa: BLE001
        _add("orders_writable", "error", False, f"订单目录不可写: {e}")

    # 5) 授权中心可达（同机 8902）：发货/取价/限购全走这条链，断了 = 全站失明。
    try:
        import urllib.request
        with urllib.request.urlopen(GRANT_URL.rsplit("/api/", 1)[0] + "/healthz",
                                     timeout=3) as r:
            ok = r.status == 200
        _add("grant_upstream", "ok" if ok else "error", ok,
             f"{GRANT_URL.rsplit('/api/', 1)[0]} 可达" if ok else "授权中心 healthz 非 200")
    except Exception as e:  # noqa: BLE001
        _add("grant_upstream", "error", False, f"授权中心不可达: {e}")

    errors = [c for c in checks if c["level"] == "error"]
    return {
        "status": "degraded" if errors else "ok",
        "service": "vdl-pay",
        "channel": PAY_CHANNEL,
        "mode": PAY_MODE,
        "checks": checks,
        "error_count": len(errors),
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a) -> None:  # 静默
        pass

    def _cors(self) -> None:
        # 前端支付从 web(hanyuxz.top) / 桌面(localhost) 跨域打到本服务，
        # 且带 Authorization 等头，必须放行 CORS + 预检。
        #
        # 🔴 红队 2026-12-23：原实现把**请求里的任意 Origin 原样反射回来** +
        #    `Allow-Credentials: true` —— 这等于对全世界开放带凭据的跨源读取：
        #    任意恶意站点都能 `fetch('https://pay.hanyuxz.top/api/pay/query',
        #    {credentials:'include'})` 读到响应，把「用户访问了哪个恶意页」
        #    直接变成「这个站可以代用户打支付接口」。虽然本服务的接口都靠
        #    body 里的 token 鉴权（不是 cookie），反射 Origin 仍是零成本扩大
        #    攻击面的写法，且会把预检放行给任何第三方页面。
        # 改为白名单：只有官方站点与桌面壳自身 origin 才回 ACAO。
        # 桌面壳端口随机 → 同 _origin_is_self 思路，靠 `VDL_PAY_ALLOWED_ORIGINS`
        # 显式声明 + localhost 任意端口（仅桌面场景，且支付接口无 cookie 鉴权，
        # 反射 localhost 不构成跨站凭据泄露）。
        origin = (self.headers.get("Origin") or "").strip()
        if origin and _cors_origin_allowed(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, Authorization, X-Api-Key, "
                         "X-Subscription-Key, X-Device-Id, X-Requested-With")
        self.send_header("Access-Control-Max-Age", "600")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._cors()
        self.end_headers()
        self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _text(self, status: int, text: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self._cors()
        self.end_headers()
        self.wfile.write(text.encode("utf-8"))

    def _html(self, status: int, html: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))

    def _body(self) -> dict[str, Any] | None:
        """读 JSON 请求体。超限返回 None（调用方回 413），非法 JSON 返回 {}。"""
        try:
            ln = int(self.headers.get("Content-Length", "0"))
        except Exception:
            return {}
        if ln < 0 or ln > MAX_BODY_BYTES:
            return None
        try:
            return json.loads(self.rfile.read(ln) or b"{}") if ln else {}
        except Exception:
            return {}

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/healthz", "/api/pay/healthz"):
            report = _self_check()
            code = 200 if report["status"] == "ok" else 503
            self._json(code, report)
        elif p == "/api/pay/return":
            # 网页支付同步回跳落地页（付完回 App 的提示）
            self._html(200, _pay_return_html())
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        p = self.path.split("?")[0]
        if p == "/api/pay/create":
            self._create()
        elif p == "/api/pay/alipay/notify":
            self._notify()
        elif p == "/api/pay/xunhupay/notify":
            self._xunhu_notify()
        elif p == "/api/pay/query":
            self._query()
        else:
            self._json(404, {"error": "not found"})

    def _create(self):
        data = self._body()
        if data is None:
            return self._json(413, {"ok": False, "error": "请求体过大", "code": "BODY_TOO_LARGE"})
        token = str(data.get("token") or "")
        plan_code = str(data.get("plan_code") or "")
        client = str(data.get("client") or "").strip().lower()
        if plan_code not in PRICE_MAP:
            return self._json(400, {"ok": False, "error": "未知套餐", "code": "BAD_PLAN"})
        email = parse_token(token, SECRET)
        if not email:
            return self._json(401, {"ok": False, "error": "登录态失效，请重新登录",
                                    "code": "BAD_TOKEN"})
        # 桌面/移动判定：前端传 client 优先，否则按 UA 兜底（决定用 page 还是 wap）
        if client not in ("mobile", "desktop"):
            ua = (self.headers.get("User-Agent") or "").lower()
            client = ("mobile" if any(k in ua for k in ("iphone", "ipad", "android", "mobile"))
                      else "desktop")
        # 金额与可购性取授权中心真源（与前端展示同源）：含秒杀有效价 + 下架/活动窗口/售罄。
        # 🔴 force=True：下单**必须取新鲜价**，不能吃 300s 缓存 —— 展示侧（worker）是 15s TTL，
        #    吃缓存会在改价后制造「页面已显示新价 / 收款仍按旧价」（2026-10-09 客诉）。
        quote = plan_quote(plan_code, force=True)
        if not quote["buyable"]:
            return self._json(400, {"ok": False,
                                    "error": quote["reason"] or "该套餐当前不可购买",
                                    "code": "PLAN_UNAVAILABLE"})
        # 🔴 活动价「每人限购」（2026-10-09）：收款前拦截，避免用户付了钱才被拒
        #    （那时钱已进账、只能走退款）。仅在**明确超限**时拦；查不到（授权中心抖动）
        #    放行，由 grant 侧硬闸 + 对账告警兜底 —— 详见 _check_purchase_limit。
        #    传 is_activity：该档此刻正按活动价卖时，未显式配置也默认限购 1 次。
        _allowed, _reason = _check_purchase_limit(
            token, plan_code, is_activity=bool(quote.get("is_activity")))
        if _allowed is False:
            return self._json(409, {"ok": False,
                                    "error": _reason or "该活动已达限购次数",
                                    "code": "LIMIT_REACHED"})
        price = quote["price"]
        subject = PRICE_MAP[plan_code]["subject"]
        order_id = _gen_order_id()
        if PAY_CHANNEL == "xunhupay":
            try:
                res = _place_xunhu(subject, order_id, price, client)
            except Exception as e:
                return self._json(400, {"ok": False, "error": f"虎皮椒下单失败: {e}",
                                        "code": "XUNHU_REJECT"})
        else:
            alipay, err = get_alipay()
            if err:
                return self._json(500, {"ok": False, "error": err, "code": "ALIPAY_CFG"})
            try:
                # notify_url 由 SDK 从 app_notify_url 自动注入（AliPay._app_notify_url），
                # 不要显式传 alipay.app_notify_url —— SDK 未暴露该公有属性，会 AttributeError。
                res = _place_order(alipay, subject, order_id, price, client)
            except Exception as e:
                return self._json(400, {"ok": False, "error": f"支付宝下单失败: {e}",
                                        "code": "ALIPAY_REJECT"})
        mode = res["mode"]
        qr_code = res.get("qr_code") or ""
        pay_url = res.get("pay_url") or ""
        with _LOCK:
            o = _load_orders()
            o[order_id] = {"email": email, "plan_code": plan_code, "amount": price,
                           "mode": mode, "status": "PENDING", "created_at": time.time()}
            _save_orders(o)
        # 二维码来源：当面付用 qr_code；网页支付用收银台 URL（两者都能被支付宝 App
        # 扫码打开）—— 这样桌面端仍保留「扫码支付」主 UX；网页支付另有「在浏览器
        # 打开收银台」按钮兜底（见前端 openPayModal）。
        src = qr_code or pay_url
        try:
            qr_png = _qr_png(src) if src else ""
        except Exception:
            qr_png = ""
        self._json(200, {"ok": True, "order_id": order_id, "mode": mode,
                         "qr_png": qr_png, "qr": qr_code, "pay_url": pay_url,
                         "amount": price, "plan_code": plan_code})

    def _notify(self):
        # 支付宝异步通知：form-urlencoded POST
        try:
            ln = int(self.headers.get("Content-Length", "0"))
            if ln < 0 or ln > MAX_NOTIFY_BYTES:
                return self._text(413, "failure")
            raw = self.rfile.read(ln).decode("utf-8")
        except Exception:
            return self._text(500, "failure")
        params = {k: v[0] for k, v in parse_qs(raw).items()}
        alipay, err = get_alipay()
        if err:
            return self._text(500, "failure")
        sign = params.pop("sign", "")
        params.pop("sign_type", None)
        # 🔴 深挖 2026-12-23：sign 为空必须**显式**拒绝，不依赖 alipay SDK 的 verify
        #    对空签名的行为。若 SDK 对空 sign 返回 True（部分版本会），等于「不带签名
        #    的伪造回调也能通过验签」，配合可预测的 out_trade_no 即可白嫖整档权益。
        #    空 sign 直接 fail-closed，SDK 行为如何都无所谓。
        if not sign:
            logger.warning("[pay] 支付宝通知缺 sign 拒收")
            return self._text(400, "failure")
        try:
            ok = alipay.verify(params, sign)
        except Exception:
            ok = False
        if not ok:
            return self._text(400, "failure")
        trade_status = params.get("trade_status", "")
        order_id = params.get("out_trade_no", "")
        trade_no = params.get("trade_no", "")
        # 非终态（如 WAIT_BUYER_PAY）也回 success，避免支付宝无谓重试
        if trade_status not in ("TRADE_SUCCESS", "TRADE_FINISHED"):
            return self._text(200, "success")
        with _LOCK:
            o = _load_orders()
            ordr = o.get(order_id)
            if not ordr:
                return self._text(200, "success")
            # 🔴 红队 2026-12-23：验签只证明「这条通知来自某个支付宝商户」，不证明
            #    「来自我方这一单」。必须再校验 app_id / seller_id / 实收金额，
            #    否则可用 0.01 元的他人合法通知换走整档权益（详见
            #    verify_notify_ownership 的注释）。校验不过一律不发货。
            _appid, _seller = _alipay_identity()
            _own_ok, _why = verify_notify_ownership(
                params, expect_app_id=_appid, expect_seller_id=_seller, order=ordr)
            if not _own_ok:
                if str(ordr.get("status") or "") != "PAID":
                    ordr["status"] = "REJECTED"
                ordr["reject_reason"] = _why
                ordr["reject_at"] = time.time()
                _save_orders(o)
                logger.warning("[pay] 支付宝通知拒收 order=%s reason=%s paid=%s expect=%s",
                               order_id, _why, params.get("total_amount"),
                               ordr.get("amount"))
                return self._text(400, "failure")
            # 安全审计 2026-10-11（P1-1）：CAS 到 GRANTING —— 已发货或正在发货
            # 一律幂等返回 success，杜绝并发/重试通知的重复发货。
            if not _claim_grant(ordr, time.time()):
                return self._text(200, "success")  # 幂等
            email = ordr["email"]
            plan_code = ordr["plan_code"]
            _save_orders(o)
        try:
            _grant(email, plan_code, note=f"alipay-auto:{order_id}")
            with _LOCK:
                o = _load_orders()
                o[order_id]["status"] = "PAID"
                o[order_id]["paid_at"] = time.time()   # 对账用：入账时间（授权中心 recon 读取）
                if trade_no:
                    o[order_id]["trade_no"] = trade_no
                _save_orders(o)
            return self._text(200, "success")
        except Exception as e:
            with _LOCK:
                o = _load_orders()
                o[order_id]["status"] = _grant_failure_status(e)
                o[order_id]["err"] = str(e)[:200]
                # GRANT_FAILED = 已收款未发货（告警补发）；LIMIT_REJECTED = 超限重复购买（告警退款）
                o[order_id]["paid_at"] = time.time()
                if trade_no:
                    o[order_id]["trade_no"] = trade_no
                _save_orders(o)
            # 仍回 success 避免支付宝无限重试；后台可查 GRANT_FAILED 补单
            return self._text(200, "success")

    def _xunhu_notify(self):
        # 虎皮椒异步通知：form-urlencoded POST。验签（md5）确认真付款后调授权中心发货。
        # 字段：trade_order_id / transaction_id / total_fee / type / status(OD=已付) / hash
        try:
            ln = int(self.headers.get("Content-Length", "0"))
            if ln < 0 or ln > MAX_NOTIFY_BYTES:
                return self._text(413, "failure")
            raw = self.rfile.read(ln).decode("utf-8")
        except Exception:
            return self._text(500, "failure")
        params = {k: v[0] for k, v in parse_qs(raw).items()}
        cfg = get_xunhu()
        if isinstance(cfg, str):
            return self._text(500, "failure")
        appid, appsecret, gateway, notify_base = cfg
        recv_hash = params.pop("hash", "")
        params.pop("sign", None)  # 兼容字段
        # 🔴 深挖 2026-12-23：与支付宝同款 —— hash 为空显式拒绝，不依赖后续 compare_digest
        #    （空 hash 与空 calc 的 compare_digest 结果取决于 appsecret 是否为空，若
        #    appsecret 也空则 md5("")==md5("") 恒等，直接放行伪造通知）。空 hash 先拒。
        if not recv_hash:
            logger.warning("[pay] 虎皮椒通知缺 hash 拒收")
            return self._text(400, "failure")
        calc = _xunhu_sign(params, appsecret)
        if not hmac.compare_digest(calc, recv_hash):
            return self._text(400, "failure")
        order_id = (params.get("trade_order_id")
                    or params.get("out_trade_order_id") or "")
        status = params.get("status", "")
        # 非终态（WP 等）也回 success，避免虎皮椒无谓重试；不发货
        if status not in ("OD", "TRADE_SUCCESS", "PAID"):
            return self._text(200, "success")
        with _LOCK:
            o = _load_orders()
            ordr = o.get(order_id)
            if not ordr:
                return self._text(200, "success")
            # 🔴 红队 2026-12-23：与支付宝同款缺口 —— 验签只证明「某个虎皮椒商户发的」。
            #    补 appid + 实收金额（total_fee 单位是**元**）双重校验。
            _own_ok, _why = verify_xunhu_notify_ownership(
                params, expect_appid=appid, order=ordr)
            if not _own_ok:
                if str(ordr.get("status") or "") != "PAID":
                    ordr["status"] = "REJECTED"
                ordr["reject_reason"] = _why
                ordr["reject_at"] = time.time()
                _save_orders(o)
                logger.warning("[pay] 虎皮椒通知拒收 order=%s reason=%s paid=%s expect=%s",
                               order_id, _why, params.get("total_fee"),
                               ordr.get("amount"))
                return self._text(400, "failure")
            # 安全审计 2026-10-11（P1-1）：CAS 到 GRANTING —— 已发货或正在发货
            # 一律幂等返回 success，杜绝并发/重试通知的重复发货。
            if not _claim_grant(ordr, time.time()):
                return self._text(200, "success")  # 幂等
            email = ordr["email"]
            plan_code = ordr["plan_code"]
            _save_orders(o)
        try:
            _grant(email, plan_code, note=f"xunhupay-auto:{order_id}")
            with _LOCK:
                o = _load_orders()
                o[order_id]["status"] = "PAID"
                o[order_id]["paid_at"] = time.time()
                if params.get("transaction_id"):
                    o[order_id]["trade_no"] = params["transaction_id"]
                _save_orders(o)
            return self._text(200, "success")
        except Exception as e:
            with _LOCK:
                o = _load_orders()
                o[order_id]["status"] = _grant_failure_status(e)
                o[order_id]["err"] = str(e)[:200]
                o[order_id]["paid_at"] = time.time()
                if params.get("transaction_id"):
                    o[order_id]["trade_no"] = params["transaction_id"]
                _save_orders(o)
            # GRANT_FAILED = 已收款未发货（告警补发）；LIMIT_REJECTED = 超限重复购买（告警退款）
            return self._text(200, "success")

    def _query(self):
        data = self._body()
        if data is None:
            return self._json(413, {"ok": False, "error": "请求体过大", "code": "BODY_TOO_LARGE"})
        order_id = str(data.get("order_id") or "")
        # 🔴 红队 2026-12-23：原 /api/pay/query 无鉴权，凭 order_id 即可读他人订单的
        # status / plan_code / amount（用户隐私 + 可被社会工程）。order_id 熵已从
        # 4 位提到 10 位十六进制（40bit）降低枚举面，但「靠熵硬扛」不如直接鉴权。
        # 这里补：必须带 token，且 token 解析出的 email 必须等于订单落库 email。
        token = str(data.get("token") or "")
        email = parse_token(token, SECRET)
        if not email:
            return self._json(401, {"ok": False, "error": "登录态失效，请重新登录",
                                    "code": "BAD_TOKEN"})
        with _LOCK:
            o = _load_orders()
            ordr = o.get(order_id)
        if not ordr:
            # 订单不存在与「非本人订单」统一回 404，避免用 403 差异暴露订单存在性。
            return self._json(404, {"ok": False, "error": "订单不存在", "code": "NO_ORDER"})
        if str(ordr.get("email") or "") != email:
            return self._json(404, {"ok": False, "error": "订单不存在", "code": "NO_ORDER"})
        self._json(200, {"ok": True, "order_id": order_id, "status": ordr.get("status"),
                         "plan_code": ordr.get("plan_code"), "amount": ordr.get("amount")})


def main() -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"[pay] listening 127.0.0.1:{PORT} data={ORDERS_PATH} "
          f"alipay_cfg={ALIPAY_CFG} secret={'set' if SECRET else 'MISSING'}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
