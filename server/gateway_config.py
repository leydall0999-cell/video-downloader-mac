"""云端网关配置 —— 让真实 API Key 只留在服务端，本机只持有可吊销的令牌。

背景
----
桌面版解说需要云端 LLM。原先把管理员 Key 写进 `~/.video-downloader/llm_managed.json`，
自用尚可，但**分发给他人 = 把 Key 一起发出去**（0600 挡不住，App 自己就能读）。

改为服务端代理后：本机只有 `url + token`，token 可单独吊销、不含任何上游凭据；
真正的 Key 只在网关服务的 `upstream.json` 里。

优先级：**环境变量 > 管理员受管文件 > 用户文件**（与 llm_config 同构）。
环境变量供容器/运维下发；受管文件（0600）供桌面版管理员下发；用户文件仅作兜底。
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import atomic_io

DEFAULT_TIMEOUT = 3.0          # 探测可用模型时的超时：宁可拿不到，也不能卡住任务
MODELS_CACHE_TTL = 300.0       # 模型列表缓存 5 分钟，避免每次任务都打一次网关
MATTING_CAPS_TTL = 300.0       # 抠图能力位同频缓存（服务端能力很少变）

_MODELS_CACHE: dict[str, Any] = {"ts": 0.0, "models": []}
_MATTING_CAPS_CACHE: dict[str, Any] = {"ts": 0.0, "caps": None}


def _config_dir() -> Path:
    """配置目录：VDL_HOME 可覆盖（测试隔离用）。

    Windows 冻结包必须用 %APPDATA%\\VideoDownloader —— 与 llm_config / auth_store /
    membership 等模块保持同一处，运维下发的 gateway_managed.json 才读得到。
    🔴 2026-10-20 实测缺陷：此前 Windows 也读 ~/.video-downloader，而安装版把
       gateway_managed.json 写在 %APPDATA%\\VideoDownloader ⇒ 网关恒判「未接入」
       ⇒ inject_llm_env 注入不到 LLM_API_KEY ⇒ 解说管线启动即报「LLM_API_KEY 未设置」。
    """
    override = (os.environ.get("VDL_HOME") or "").strip()
    if override:
        base = Path(override)
    elif sys.platform == "win32" and getattr(sys, "frozen", False):
        base = Path(os.environ.get("APPDATA", str(Path.home()))) / "VideoDownloader"
    else:
        base = Path.home() / ".video-downloader"
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return base


def _legacy(path: Path) -> Path:
    """新位置没文件时回落到历史位置 ~/.video-downloader（macOS 上两者相同）。"""
    try:
        if path.is_file():
            return path
        old = Path.home() / ".video-downloader" / path.name
        if old.is_file():
            return old
    except OSError:
        pass
    return path


def _user_path() -> Path:
    return _legacy(_config_dir() / "gateway.json")


def _managed_path() -> Path:
    return _legacy(_config_dir() / "gateway_managed.json")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _normalize_url(url: str) -> str:
    """去掉结尾斜杠，避免拼出 `//v1`。

    支持 `direct://` 前缀（原样保留）：含义见 _DIRECT_PREFIX——网关是国内 ECS、
    无需代理；本机代理（Karing 等）节点断开时会 0.0s 回 502，把本来可达的网关拖死
    （2026-09-15 实测：验收任务 LLM 8 连 502 全是本机代理回的，ECS 日志里根本没有请求）。
    """
    return (url or "").strip().rstrip("/")


_DIRECT_PREFIX = "direct://"


def _strip_direct(url: str) -> str:
    """剥掉 direct:// 前缀，得到真实可请求的 URL（无前缀则原样返回）。"""
    u = url or ""
    return u[len(_DIRECT_PREFIX):] if u.startswith(_DIRECT_PREFIX) else u


def _has_direct(url: str) -> bool:
    return (url or "").startswith(_DIRECT_PREFIX)


def _opener_for(url: str):
    """direct:// 前缀 → 返回绕开系统代理/环境变量代理的 opener；否则 None（urllib 默认）。"""
    if _has_direct(url):
        import urllib.request
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return None


def _cloud_user_token() -> str:
    """取当前登录用户的云端账号 token（按用户鉴权，不落受管文件）。

    2026-12-22 安全加固：公网网关不再接受全端共享的 `vdlt_` key，
    改用云端账号 token（ECS 侧走 license /whoami 校验 + 按账号限流）。
    与 routers/story.py 的 _story_recipe_token() 同源，懒导入避免循环依赖。
    """
    try:
        import app  # 懒导入，避免与 app 初始化循环依赖
        g = getattr(app, "member_store", None)
        if g is None:
            return ""
        if hasattr(g, "_ensure_loaded"):
            g._ensure_loaded()
        return str(g._cloud_token() or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def replace_shared_token(token: str) -> str:
    """把受管配置里的全端共享 `vdlt_` key 换成当前用户账号 token。

    2026-12-22：网关公网入口已拒收共享 key。视觉 / 讲史主备模型等受管配置
    各自保存了 `vdlt_`，统一经此函数替换，避免漏改某条链路导致 401。
    非共享 key（真实上游凭据、测试桩）原样返回。
    """
    t = str(token or "").strip()
    if not t.startswith("vdlt_"):
        return t
    return _cloud_user_token() or t


def get_gateway_config(prefer_user_token: bool = True) -> dict[str, Any]:
    """读取网关配置。

    返回 {enabled, url, token, source, auth}；`enabled` 为 False 时调用方应回退到直连凭据。
    `prefer_user_token=False` 仅供受管配置写入路径读取**原始**下发令牌，
    避免把当前用户的账号 token 回写进全局 `gateway_managed.json` 造成串号。
    """
    cfg: dict[str, Any] = {"enabled": False, "url": "", "token": "", "source": "", "auth": "shared"}

    # 1) 用户文件（最低优先级）
    saved = _read_json(_user_path())
    if saved.get("url"):
        cfg["url"] = _normalize_url(str(saved.get("url") or ""))
        cfg["token"] = str(saved.get("token") or "").strip()
        cfg["enabled"] = bool(saved.get("enabled", True))
        cfg["source"] = "user"

    # 2) 管理员受管文件（覆盖用户文件）
    managed = _read_json(_managed_path())
    if managed.get("url"):
        cfg["url"] = _normalize_url(str(managed.get("url") or ""))
        cfg["token"] = str(managed.get("token") or "").strip()
        cfg["enabled"] = bool(managed.get("enabled", True))
        cfg["source"] = "managed"

    # 3) 环境变量（最终裁决）
    env_url = _normalize_url(os.environ.get("VDL_GATEWAY_URL", ""))
    env_token = (os.environ.get("VDL_GATEWAY_TOKEN") or "").strip()
    if env_url:
        cfg["url"] = env_url
        cfg["source"] = "env"
    if env_token:
        cfg["token"] = env_token
        if not cfg["source"]:
            cfg["source"] = "env"
    env_enabled = (os.environ.get("VDL_GATEWAY_ENABLED") or "").strip().lower()
    if env_enabled in ("0", "false", "no", "off"):
        cfg["enabled"] = False
    elif env_enabled in ("1", "true", "yes", "on"):
        cfg["enabled"] = True

    # 缺 url 或 token 都视为未接入（半配置比不配置更危险：会让人以为在走网关）
    if not cfg["url"] or not cfg["token"]:
        cfg["enabled"] = False
        return cfg

    # 2026-12-22 安全加固：受管下发的 `vdlt_` 是全端共享 key，公网网关已拒收。
    # 登录态下改用当前账号 token（按用户校验/限流）；未登录时保留原值仅供离线/测试，
    # 公网调用会被网关 401 拒绝，不会把共享 key 发去网关冒充他人账号。
    if prefer_user_token and cfg["token"].startswith("vdlt_"):
        user_tok = _cloud_user_token()
        if user_tok:
            cfg["token"] = user_tok
            cfg["auth"] = "user"
    return cfg


def mask_token(token: str) -> str:
    """脱敏：只留前缀与末 4 位，便于用户比对是哪一枚令牌。"""
    t = (token or "").strip()
    if len(t) <= 10:
        return t[:2] + "****" if t else ""
    return t[:6] + "****" + t[-4:]


def gateway_status() -> dict[str, Any]:
    """供界面展示的状态（绝不返回完整令牌）。url 展示剥掉 direct:// 前缀（内部配置保留）。"""
    cfg = get_gateway_config()
    return {
        "enabled": bool(cfg["enabled"]),
        "url": _strip_direct(cfg["url"]),
        "direct": _has_direct(cfg["url"]),
        "has_token": bool(cfg["token"]),
        "token_masked": mask_token(cfg["token"]),
        "source": cfg["source"],
        "managed_file": str(_managed_path()),
    }


def upstream_models(ttl: float = MODELS_CACHE_TTL) -> list[str]:
    """网关可用模型列表；拿不到就返回空列表，由调用方容错。

    三条来源，按优先级：
      1. `VDL_GATEWAY_MODELS` 环境变量（离线/内网运维显式指定，零网络）
      2. 网关 `/gw/health`（缓存 ttl 秒）
      3. 空列表（交给服务端白名单去拒绝，错误信息由服务端给出）
    """
    env_models = (os.environ.get("VDL_GATEWAY_MODELS") or "").strip()
    if env_models:
        return [m.strip() for m in env_models.split(",") if m.strip()]

    cfg = get_gateway_config()
    if not cfg["enabled"]:
        return []
    now = time.time()
    if _MODELS_CACHE["models"] and now - _MODELS_CACHE["ts"] < ttl:
        return list(_MODELS_CACHE["models"])

    models: list[str] = []
    try:
        import urllib.request

        url = _strip_direct(cfg["url"]) + "/health"
        opener = _opener_for(cfg["url"])
        _open = opener.open if opener is not None else urllib.request.urlopen
        with _open(url, timeout=DEFAULT_TIMEOUT) as resp:  # noqa: S310 - 固定内网/自建网关
            data = json.loads(resp.read().decode("utf-8", "replace"))
        raw = data.get("models") or []
        if isinstance(raw, list):
            models = [str(m).strip() for m in raw if str(m).strip()]
    except Exception:  # noqa: BLE001 - 探测失败不影响主流程
        models = []

    if models:
        _MODELS_CACHE["ts"] = now
        _MODELS_CACHE["models"] = models
    return models


def resolve_model(preferred: str = "") -> str:
    """在网关白名单内挑一个可用模型。

    preferred 命中白名单就沿用，否则退到白名单第一个——避免客户端拿着旧模型名
    去撞服务端的 403。拿不到白名单时原样返回（失败由服务端给出明确错误）。
    """
    want = (preferred or "").strip()
    allow = upstream_models()
    if not allow:
        return want
    if want in allow:
        return want
    return allow[0]


def cloud_env(preferred_model: str = "") -> dict[str, str] | None:
    """网关可用时返回注入子进程的环境变量；否则 None（调用方回退直连 Key）。

    注意：这里返回的是**令牌**，不是上游 API Key——本机任何时候都不接触真实 Key。
    """
    cfg = get_gateway_config()
    if not cfg["enabled"]:
        return None
    return {
        "base_url": cfg["url"] + "/v1",
        "model": resolve_model(preferred_model),
        "api_key": cfg["token"],
    }


def gateway_request_base() -> str:
    """可请求的网关基址（剥掉 `direct://` 前缀）；未接入返回空串。"""
    cfg = get_gateway_config()
    if not cfg["enabled"]:
        return ""
    return _strip_direct(cfg["url"])


def gateway_opener():
    """与当前网关配置匹配的 urllib opener（`direct://` 时绕开系统代理）；未接入返回 None。"""
    cfg = get_gateway_config()
    if not cfg["enabled"]:
        return None
    return _opener_for(cfg["url"])


def gateway_token() -> str:
    """网关令牌（可单独吊销）；未接入返回空串。**不是**上游 API Key。"""
    cfg = get_gateway_config()
    return cfg["token"] if cfg["enabled"] else ""


def matting_capability(ttl: float = MATTING_CAPS_TTL, force: bool = False) -> dict[str, bool] | None:
    """服务端能代做哪种抠图：`{'mediakit': bool, 'visual': bool}`。

    返回 None 表示**探不到**（网关未接入 / 网络抖动 / 刚重启）——调用方据此区分
    「服务端明确说没有」与「不知道」，不要混为一谈。
    与 `upstream_models` 同构：短期缓存，避免每张图都打一次网关。
    """
    base = gateway_request_base()
    if not base:
        return None
    now = time.time()
    cached = _MATTING_CAPS_CACHE.get("caps")
    if (not force) and cached is not None and now - float(_MATTING_CAPS_CACHE["ts"]) < ttl:
        return dict(cached)
    try:
        import urllib.request

        req = urllib.request.Request(base + "/v1/matting/capabilities", method="GET")
        req.add_header("Authorization", "Bearer " + gateway_token())
        opener = gateway_opener() or urllib.request.build_opener()
        with opener.open(req, timeout=DEFAULT_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        caps = {"mediakit": bool(data.get("mediakit")), "visual": bool(data.get("visual"))}
        _MATTING_CAPS_CACHE.update({"ts": now, "caps": caps})
        return dict(caps)
    except Exception:  # noqa: BLE001 - 探测失败一律按「未知」处理，绝不抛给调用方
        return None


def save_managed_gateway(data: dict[str, Any]) -> None:
    """管理员下发网关配置到受管文件（0600，用户文件改不动它）。

    🔴 2026-10-05 新增。此前 `gateway_managed.json` **只能手工写** —— `get_gateway_config()`
    会读它，但没有写入路径。与 `cloud_matting_config.save_managed_config` /
    `vision_config.save_managed_vision_config` 同构，三条 AI 链路的下发方式统一。

    注意写入的是**网关地址 + 令牌**，不是上游 DeepSeek Key —— 真实 Key 永远只在
    ECS 网关侧的 `upstream.json`，本机不接触上游凭据。
    """
    payload = {
        "url": _normalize_url(str(data.get("url") or "")),
        "token": str(data.get("token") or "").strip(),
        "enabled": bool(data.get("enabled", True)),
    }
    atomic_io.atomic_write_json(_managed_path(), payload)
    try:
        os.chmod(_managed_path(), 0o600)
    except OSError:
        pass
