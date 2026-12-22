#!/usr/bin/env python3
"""Speechify 本机桥接：让 App 的「云端免配置音色」像 edge-tts 一样即选即用。

只监听 127.0.0.1:7873，凭据读 ~/.video-downloader/speechify_api_key（0600），
绝不写进 web/、安装包或仓库。接口与 /api/commentary/voice-preview 同形：
  POST /api/commentary/voice-preview  multipart/form-data(voice, text, ...)
  POST /tts                           application/json({voice, text})
  GET  /health
返回 mp3 二进制，前端与渲染脚本都可直接消费。

安全（2026-12-22 安全审计 P1）：
  · 强制要求 `X-VDL-Bridge-Token`（token 文件 0600，由 App 启动/登录时生成，
    只发给已登录的官方前端）；token 文件未建立时一律 401，不留匿名兼容口。
  · CORS 仅回显本机回环 Origin（127.0.0.1/localhost/[::1]），不再 `*`。
  · 文本长度（MAX_TEXT）、请求体大小（MAX_BODY）与每分钟频率（RATE_MAX）限制。
  · /health 只回 {"ok": true}，不暴露凭据是否配置/模型名。
"""
import base64
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from email.parser import BytesParser
from email.policy import default as _email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("VDL_SPEECHIFY_PORT", "7873"))
KEY_PATH = os.path.expanduser("~/.video-downloader/speechify_api_key")
KEY_CANDS = (KEY_PATH, os.path.expanduser("~/.vdl_secrets/speechify_api_key"))
TOKEN_PATH = os.path.expanduser("~/.video-downloader/speechify_bridge_token")
PRON_PATH = os.path.expanduser("~/.video-downloader/tts_pronunciation.json")
API = "https://api.speechify.ai/v1/audio/speech"
MODEL = "simba-3.5"
LANG = "zh-CN"
TIMEOUT = 45
MAX_TEXT = int(os.environ.get("VDL_SPEECHIFY_MAX_TEXT", "1500"))
MAX_BODY = int(os.environ.get("VDL_SPEECHIFY_MAX_BODY", str(2 * 1024 * 1024)))
RATE_MAX = int(os.environ.get("VDL_SPEECHIFY_RATE_MAX", "30"))
RATE_WINDOW = float(os.environ.get("VDL_SPEECHIFY_RATE_WINDOW", "60"))
_VOICE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_LOOPBACK_RE = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$")
_RL_LOCK = threading.Lock()
_RL_HITS: "list[float]" = []


def _key():
    for p in KEY_CANDS:
        try:
            with open(p, "r", encoding="utf-8") as f:
                s = f.read().strip()
            if s:
                return s
        except OSError:
            continue
    return os.environ.get("SPEECHIFY_API_KEY", "").strip()


def _token() -> str:
    """桥接访问令牌；空串 = 令牌未就绪，此时一律拒绝请求（fail-closed）。"""
    env = os.environ.get("VDL_SPEECHIFY_BRIDGE_TOKEN", "").strip()
    if env:
        return env
    try:
        with open(TOKEN_PATH, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _origin_ok(origin: str) -> bool:
    return (not origin) or bool(_LOOPBACK_RE.match(origin or ""))


def _rate_ok() -> bool:
    now = time.time()
    with _RL_LOCK:
        cutoff = now - RATE_WINDOW
        while _RL_HITS and _RL_HITS[0] < cutoff:
            _RL_HITS.pop(0)
        if len(_RL_HITS) >= RATE_MAX:
            return False
        _RL_HITS.append(now)
        return True


def _pronunciations(text):
    """把本机发音词典转成 Speechify 原生 pronunciations（simba-3.5 支持中文）。"""
    try:
        with open(PRON_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return []
    if not isinstance(d, dict):
        return []
    out = []
    for k, v in d.items():
        if k.startswith("_") or not isinstance(v, str):
            continue
        k, v = k.strip(), v.strip()
        if k and v and k in text:
            out.append({"text": k, "alias": v})
        if len(out) >= 200:
            break
    return out


def _parse_multipart(body, content_type):
    raw = ("Content-Type: " + content_type + "\r\nMIME-Version: 1.0\r\n\r\n").encode("utf-8") + body
    msg = BytesParser(policy=_email_policy).parsebytes(raw)
    out = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name:
            out[name] = part.get_payload(decode=True).decode("utf-8", "replace")
    return out


def _norm_voice(voice) -> str:
    vid = str(voice or "").strip()
    if vid.startswith("speechify:"):
        vid = vid[len("speechify:"):].strip()
    if not vid:
        raise ValueError("未指定 Speechify 音色")
    if not _VOICE_RE.match(vid):
        raise ValueError("音色标识格式不合法")
    return vid


def synthesize(text, voice):
    key = _key()
    if not key:
        raise RuntimeError("缺少 Speechify 凭据：" + KEY_PATH)
    vid = _norm_voice(voice)
    payload = {
        "input": text,
        "voice_id": vid,
        "model": MODEL,
        "language": LANG,
        "audio_format": "mp3",
    }
    pr = _pronunciations(text)
    if pr:
        payload["pronunciations"] = pr
    req = urllib.request.Request(
        API,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            d = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")[:600]
        raise RuntimeError("Speechify HTTP %s: %s" % (exc.code, detail)) from exc
    except Exception as exc:
        raise RuntimeError("Speechify 请求失败: %s: %s" % (type(exc).__name__, exc)) from exc
    audio = base64.b64decode(d.get("audio_data") or "")
    if len(audio) < 100:
        raise RuntimeError("Speechify 返回空音频")
    return audio


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("[speechify-bridge] " + (fmt % args) + "\n")

    def _cors(self):
        origin = self.headers.get("Origin") or ""
        if origin and _origin_ok(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-VDL-Bridge-Token")

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth_ok(self):
        tok = _token()
        if not tok:
            return False  # 令牌未就绪 ⇒ 拒绝一切 /tts，绝不留无鉴权兼容口
        got = (self.headers.get("X-VDL-Bridge-Token") or "").strip()
        return bool(got) and hmac.compare_digest(got, tok)

    def do_OPTIONS(self):
        origin = self.headers.get("Origin") or ""
        if not _origin_ok(origin):
            self._json(403, {"detail": "来源不允许"})
            return
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path.split("?")[0] == "/health":
            # 仅探活，不暴露凭据是否配置 / 模型名
            self._json(200, {"ok": True})
            return
        self.send_error(404)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/tts", "/api/commentary/voice-preview"):
            self.send_error(404)
            return
        if not _origin_ok(self.headers.get("Origin") or ""):
            self._json(403, {"detail": "来源不允许"})
            return
        if not self._auth_ok():
            self._json(401, {"detail": "缺少或错误的桥接令牌"})
            return
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
            if n < 0 or n > MAX_BODY:
                self._json(413, {"detail": "请求体过大"})
                return
            body = self.rfile.read(n) if n > 0 else b""
            ctype = self.headers.get("Content-Type", "")
            if "multipart/form-data" in ctype.lower():
                fields = _parse_multipart(body, ctype)
            else:
                fields = json.loads(body.decode("utf-8")) if body else {}
            text = str(fields.get("text") or "").strip()
            voice = str(fields.get("voice") or "")
            if not text:
                raise ValueError("文本为空")
            if len(text) > MAX_TEXT:
                self._json(400, {"detail": "文本过长（上限 %d 字）" % MAX_TEXT})
                return
            _norm_voice(voice)
            if not _rate_ok():
                self._json(429, {"detail": "请求过于频繁，请稍后再试"})
                return
            audio = synthesize(text, voice)
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(audio)))
            self.end_headers()
            self.wfile.write(audio)
        except ValueError as exc:
            self._json(400, {"detail": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"detail": str(exc)})


if __name__ == "__main__":
    ThreadingHTTPServer.allow_reuse_address = True
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    sys.stderr.write("[speechify-bridge] listening on 127.0.0.1:%d\n" % PORT)
    srv.serve_forever()
