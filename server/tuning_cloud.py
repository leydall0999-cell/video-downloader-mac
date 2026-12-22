# -*- coding: utf-8 -*-
"""tuning_cloud — server 侧（讲史逐帧视觉 / 片头过滤）云端调优参数取数层（2026-12-22）。

与 commentary-pipeline/scripts/tuning_cloud.py 共用同一套服务端信封
（`/api/license/tuning`，action=tuning，PBKDF2(token) + XOR + HMAC），
仅 token 取数方式不同：本模块跑在 App 主进程，优先从当前登录的云端账号取。

设计原则：拿不到就用本地内置默认值，绝不抛异常、绝不阻断出片；明文只在内存，
不落盘。改动攒下次发版（本模块随 PYZ 打包，不可热更）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import socket
import threading
import urllib.request

DEFAULT_URL = "https://hanyuxz.top/api/license/tuning"
FETCH_TIMEOUT = 6

_lock = threading.Lock()
_cache: dict | None = None
_source = "none"
_fetched = False
_token_override = ""


def _token() -> str:
    # 绝不在此 import app：story_vision / reel_builder 的 docstring 明确要求脱离 app 可测试，
    # 模块导入期触发 app 初始化会把轻量模块拖成重依赖。token 由讲史入口 inject_token 注入。
    return (_token_override or os.environ.get("VDL_CLOUD_TOKEN") or "").strip()


def inject_token(tok: str) -> None:
    """由 App 讲史入口注入当前云端账号 token，并重置进程级缓存。"""
    global _token_override, _cache, _fetched, _source
    tok = (tok or "").strip()
    if tok:
        with _lock:
            if tok != _token_override:
                _token_override = tok
                _cache, _source, _fetched = None, "none", False


def _seed(tok: str) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", tok.encode("utf-8"), b"vdl-prompts-v2", 20000, 32)


def _keystream(seed: bytes, nonce: bytes, n: int) -> bytes:
    out = bytearray()
    i = 0
    while len(out) < n:
        out += hashlib.sha256(seed + nonce + i.to_bytes(4, "big")).digest()
        i += 1
    return bytes(out[:n])


def _open_envelope(env: dict, tok: str) -> dict:
    nonce = base64.b64decode(env["nonce"])
    ct = base64.b64decode(env["ct"])
    mac = base64.b64decode(env["mac"])
    seed = _seed(tok)
    plain = bytes(a ^ b for a, b in zip(ct, _keystream(seed, nonce, len(ct))))
    want = hmac.new(seed + nonce, plain, hashlib.sha256).digest()
    if not hmac.compare_digest(want, mac):
        raise ValueError("参数信封校验失败")
    return json.loads(plain.decode("utf-8"))


def _http_post(url: str, payload: dict) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json",
                 "Accept": "application/json",
                 "User-Agent": "VideoDownloader/1.0 (ServerTuning)"},
        method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    orig = socket.getaddrinfo

    def v4_only(*args, **kwargs):
        res = orig(*args, **kwargs)
        v4 = [r for r in res if r[0] == socket.AF_INET]
        return v4 or res

    socket.getaddrinfo = v4_only
    try:
        with opener.open(req, timeout=FETCH_TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8", "ignore"))
    finally:
        socket.getaddrinfo = orig


def load(force: bool = False) -> dict:
    global _cache, _source, _fetched
    with _lock:
        if _fetched and not force:
            return dict(_cache or {})
        _fetched = True
        tok = _token()
        if not tok:
            _cache, _source = {}, "fallback"
            return {}
        url = (os.environ.get("VDL_TUNING_URL") or DEFAULT_URL).strip()
        try:
            resp = _http_post(url, {"action": "tuning", "token": tok})
            if not (resp.get("ok") and resp.get("count")):
                _cache, _source = {}, "fallback"
                return {}
            data = _open_envelope(
                {"nonce": resp["nonce"], "ct": resp["ct"], "mac": resp["mac"]}, tok)
            params = data.get("params") if isinstance(data, dict) else None
            if not isinstance(params, dict) or not params:
                _cache, _source = {}, "fallback"
                return {}
            _cache, _source = dict(params), "cloud"
            return dict(_cache)
        except Exception:  # noqa: BLE001
            _cache, _source = {}, "fallback"
            return {}


def get(name: str, default):
    v = load().get(name)
    if v is None:
        return default
    try:
        if isinstance(default, bool):
            return bool(v)
        if isinstance(default, int) and not isinstance(default, bool):
            return int(v)
        if isinstance(default, float):
            return float(v)
    except (TypeError, ValueError):
        return default
    return v


def source() -> str:
    load()
    return _source
