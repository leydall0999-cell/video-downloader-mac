# -*- coding: utf-8 -*-
"""server/tests/test_server_tuning_params.py — 剪辑/羽化/字幕/逐帧视觉/片头过滤
核心系数云端下发守卫（2026-12-22）。

契约：
  1. server/tuning_cloud.py 解析服务端 /api/license/tuning 加密信封，
     无 token / 网络异常 / 信封校验失败一律安静回落本地默认值；
  2. 模块导入期绝不触发 app 初始化（保持 story_vision / reel_builder 轻量可测）；
  3. story_vision / reel_builder / edit_ffmpeg 的关键系数全部走 _TC.get，
     且与服务器 tuning.v1.json 的 key 一一对应。
"""
import base64
import hashlib
import hmac
import importlib
import json
import os
import sys
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER))
import tuning_cloud as TC  # noqa: E402


def _envelope(tok: str, params: dict) -> dict:
    plain = json.dumps({"params": params}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    nonce = os.urandom(16)
    seed = TC._seed(tok)
    ct = bytes(a ^ b for a, b in zip(plain, TC._keystream(seed, nonce, len(plain))))
    mac = hmac.new(seed + nonce, plain, hashlib.sha256).digest()
    return {"ok": True, "v": 1, "count": len(params),
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ct": base64.b64encode(ct).decode("ascii"),
            "mac": base64.b64encode(mac).decode("ascii")}


def test_cloud_envelope_and_fallback(monkeypatch):
    TC._token_override = ""
    TC._cache, TC._source, TC._fetched = None, "none", False
    assert TC.get("_VISION_INTERVAL", 12.0) == 12.0, "无 token 必须回落本地默认值"
    assert TC.source() == "fallback"

    tok = "vdlt_unit_test_token"
    env = _envelope(tok, {"_VISION_INTERVAL": 9.5, "_INTRO_SILENCE_MIN": 3.5,
                          "_SUBTITLE_SIZE": 48})
    monkeypatch.setattr(TC, "_http_post", lambda url, payload: env)
    TC.inject_token(tok)
    assert TC.get("_VISION_INTERVAL", 12.0) == 9.5
    assert TC.get("_INTRO_SILENCE_MIN", 2.5) == 3.5
    assert TC.get("_SUBTITLE_SIZE", 44) == 48 and isinstance(TC.get("_SUBTITLE_SIZE", 44), int)
    assert TC.get("_NOT_EXIST", 7) == 7
    assert TC.source() == "cloud"

    # 信封被篡改 ⇒ 回落，绝不抛异常
    bad = dict(env)
    bad["ct"] = base64.b64encode(b"tampered").decode("ascii")
    monkeypatch.setattr(TC, "_http_post", lambda url, payload: bad)
    TC.inject_token(tok + "_2")
    assert TC.get("_VISION_INTERVAL", 12.0) == 12.0

    # 网络异常 ⇒ 回落
    def boom(url, payload):
        raise RuntimeError("offline")

    monkeypatch.setattr(TC, "_http_post", boom)
    TC.inject_token(tok + "_3")
    assert TC.get("_INTRO_SILENCE_MIN", 2.5) == 2.5
    TC._token_override = ""
    TC._cache, TC._source, TC._fetched = None, "none", False


def test_import_is_lightweight():
    """导入 tuning_cloud / story_vision / reel_builder 不得拉起 app 重型初始化。"""
    import subprocess
    code = ("import sys, time; sys.path.insert(0, %r); "
            "t=time.time(); import tuning_cloud, story_vision, reel_builder; "
            "print(round(time.time()-t, 3))") % str(SERVER)
    out = subprocess.check_output([sys.executable, "-c", code], text=True, timeout=15).strip()
    assert float(out) < 2.0, "轻量模块导入被拖慢：%ss" % out


def test_key_coverage():
    """三处源码的 _TC.get key 必须覆盖服务端下发的字幕/视觉/片头系数。"""
    eff = (SERVER.parent.parent / "commentary-pipeline" / "scripts" / "edit_ffmpeg.py").read_text(encoding="utf-8")
    vis = (SERVER / "story_vision.py").read_text(encoding="utf-8")
    reel = (SERVER / "reel_builder.py").read_text(encoding="utf-8")
    assert 'hasattr(_FR, "judge")' in eff or "_FR.judge" in eff, "远程羽化判据调用缺失"
    for k in ("_SUBTITLE_SIZE", "_SUBTITLE_RAISE_RATIO", "_FEATHER_SIGMA_K",
              "_FEATHER_GRAD_RATIO", "_FEATHER_PAD_RATIO", "_FEATHER_STRIP_RATIO"):
        assert ('_TC.get("%s"' % k) in eff, "edit_ffmpeg 未接入 %s" % k
    for k in ("_VISION_INTERVAL", "_VISION_TOTAL_FRAMES", "_VISION_MIN_PER_VIDEO",
              "_VISION_BATCH_SIZE", "_VISION_FRAME_MAX_SIDE", "_VISION_SHOT_MERGE_SEC",
              "_VISION_SHOT_BEAM", "_VISION_SHOT_CAND_PER_PARA"):
        assert ('_TC.get("%s"' % k) in vis, "story_vision 未接入 %s" % k
    for k in ("_INTRO_SCAN_SEC", "_INTRO_SILENCE_MIN", "_INTRO_MAX_SEC"):
        assert ('_TC.get("%s"' % k) in reel, "reel_builder 未接入 %s" % k


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
