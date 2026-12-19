"""讲史文案主备模型互补（2026-12-15）。

背景：智谱免费档「跑得稳的写不全（glm-4-flash 每章只写 6 段），
写得全的跑不稳（glm-4.5-flash 超时/限流）」。收敛为：
主=魔搭 Qwen3.8-Flash（关思考后 6~19s/章、24~25 段/25），
备=智谱 glm-4-flash（稳定但段少）。主失败自动切备，保证不因单一模型限流而全本作废。

配置放在 ~/.video-downloader/llm_story_profiles.json（story 专用），
文件不存在时退化为单主配置——既有过滤重试测试因此不受影响。
"""
import io
import json
import os
import sys
import tempfile
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())

import pytest  # noqa: E402

import app  # noqa: E402
from routers import story as st  # noqa: E402


class _Resp:
    def __init__(self, content, usage=None, finish="stop"):
        self._payload = {
            "choices": [{"message": {"content": content}, "finish_reason": finish}],
            "usage": usage or {"prompt_tokens": 5, "completion_tokens": 7},
        }

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _http_error(code, body):
    return urllib.error.HTTPError("http://test", code, "err", {},
                                  io.BytesIO(body.encode("utf-8")))


def _install(monkeypatch, tmp_home_str, outcomes, profiles=None):
    """搭好隔离环境：HOME 指到临时目录，写 story profiles，mock 配置与网络。"""
    from pathlib import Path as _Path
    tmp_home = _Path(tmp_home_str)
    monkeypatch.setenv("HOME", tmp_home_str)
    cfgdir = tmp_home / ".video-downloader"
    cfgdir.mkdir(parents=True, exist_ok=True)
    if profiles is not None:
        (cfgdir / "llm_story_profiles.json").write_text(
            json.dumps(profiles, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(st, "_llm_config",
                        lambda: ("https://primary.example/v1", "PRIMARY_KEY", "primary-model"))
    monkeypatch.setattr(app, "get_llm_config", lambda: {})
    monkeypatch.setattr(st.time, "sleep", lambda _n: None)

    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append({
            "url": req.full_url,
            "auth": req.headers.get("Authorization"),
            "payload": json.loads(req.data.decode("utf-8")),
        })
        out = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
        if isinstance(out, urllib.error.HTTPError):
            try:
                out.fp.seek(0)
            except Exception:  # noqa: BLE001
                pass
            raise out
        return out

    monkeypatch.setattr(st.urllib.request, "urlopen", fake_urlopen)
    return calls


FALLBACK = {
    "extra_body": {"reasoning_effort": "none", "chat_template_kwargs": {"enable_thinking": False}},
    "fallback": {
        "base_url": "https://backup.example/v1",
        "api_key": "BACKUP_KEY",
        "model": "backup-model",
        "extra_body": {"reasoning_effort": "low"},
    },
}


def test_primary_success_uses_primary_only(monkeypatch):
    """主成功时只用主，带主自己的 extra（关思考），不碰备用。"""
    calls = _install(monkeypatch, tempfile.mkdtemp(prefix="vdl_fb_"), [_Resp("正文")], profiles=FALLBACK)
    content, usage = st._chat("提示词", temperature=0.8)
    assert content == "正文"
    assert len(calls) == 1
    c = calls[0]
    assert "primary.example" in c["url"]
    assert c["auth"] == "Bearer PRIMARY_KEY"
    assert c["payload"]["model"] == "primary-model"
    assert c["payload"]["reasoning_effort"] == "none"
    assert c["payload"]["chat_template_kwargs"] == {"enable_thinking": False}


def test_primary_rate_limit_falls_back_to_backup(monkeypatch):
    """主 429 限流 → 切备用成功；备用带自己的 extra（reasoning_effort=low）。"""
    calls = _install(monkeypatch, tempfile.mkdtemp(prefix="vdl_fb_"),
                     [_http_error(429, '{"error":{"code":"429"}}'), _Resp("备用正文")],
                     profiles=FALLBACK)
    content, usage = st._chat("提示词")
    assert content == "备用正文"
    assert len(calls) == 2
    assert "primary.example" in calls[0]["url"]
    assert "backup.example" in calls[1]["url"]
    assert calls[1]["auth"] == "Bearer BACKUP_KEY"
    assert calls[1]["payload"]["model"] == "backup-model"
    assert calls[1]["payload"]["reasoning_effort"] == "low"
    # 备用不带主的关思考参数（各家用各家）
    assert "chat_template_kwargs" not in calls[1]["payload"]


def test_primary_server_error_falls_back(monkeypatch):
    """主 5xx 也切备。"""
    calls = _install(monkeypatch, tempfile.mkdtemp(prefix="vdl_fb_"),
                     [_http_error(500, "boom"), _Resp("备用正文")],
                     profiles=FALLBACK)
    content, _ = st._chat("提示词")
    assert content == "备用正文"
    assert len(calls) == 2
    assert "backup.example" in calls[1]["url"]


def test_filter_error_retries_within_primary_no_fallback(monkeypatch):
    """内容过滤是『同一家』的中性化重试：第2次成功不应切备。"""
    calls = _install(monkeypatch, tempfile.mkdtemp(prefix="vdl_fb_"),
                     [_http_error(400, '{"error":{"code":"1301","contentFilter":"敏感"}}'),
                      _Resp("主家正文")],
                     profiles=FALLBACK)
    content, _ = st._chat("提示词", temperature=0.8)
    assert content == "主家正文"
    assert len(calls) == 2
    assert all("primary.example" in c["url"] for c in calls)  # 两次都在主家
    assert "保持口语" in calls[1]["payload"]["messages"][0]["content"]


def test_both_fail_raises_last_error(monkeypatch):
    """主备都失败 → 抛最后一个错误（备用的），不静默。"""
    calls = _install(monkeypatch, tempfile.mkdtemp(prefix="vdl_fb_"),
                     [_http_error(429, "primary busy"),
                      _http_error(402, "backup no balance")],
                     profiles=FALLBACK)
    with pytest.raises(app.HTTPException) as ei:
        st._chat("提示词")
    assert ei.value.status_code == 502
    assert "402" in str(ei.value.detail)
    assert len(calls) == 2


def test_no_profile_file_degrades_to_single_primary(monkeypatch):
    """无 story_profiles 文件 → 单主配置，非过滤错误不重试（旧行为）。"""
    calls = _install(monkeypatch, tempfile.mkdtemp(prefix="vdl_fb_"), [_http_error(429, "busy")], profiles=None)
    with pytest.raises(app.HTTPException) as ei:
        st._chat("提示词")
    assert "429" in str(ei.value.detail)
    assert len(calls) == 1
    assert calls[0]["payload"]["reasoning_effort"] == "low"  # 默认 low


# ── 三家（主 + 2 备）扩展，2026-12-15 ──────────────────────────────
THREE_PROFILES = {
    "extra_body": {"reasoning_effort": "none", "chat_template_kwargs": {"enable_thinking": False}},
    "fallbacks": [
        {"base_url": "https://backup1.example/v1", "api_key": "KEY1", "model": "backup-model-1",
         "extra_body": {"reasoning_effort": "low"}},
        {"base_url": "https://backup2.example/v3", "api_key": "KEY2", "model": "backup-model-2",
         "extra_body": {"thinking": {"type": "disabled"}}},
    ],
}


def test_fallbacks_list_reads_three_profiles(monkeypatch):
    """新格式 fallbacks 列表 → 主+2备共 3 家，顺序与各家 extra 正确。"""
    _install(monkeypatch, tempfile.mkdtemp(prefix="vdl_fb_"), [_Resp("正文")], profiles=THREE_PROFILES)
    profiles = st._llm_profiles()
    assert len(profiles) == 3
    assert [p["model"] for p in profiles] == ["primary-model", "backup-model-1", "backup-model-2"]
    assert profiles[1]["extra"] == {"reasoning_effort": "low"}
    assert profiles[2]["extra"] == {"thinking": {"type": "disabled"}}


def test_primary_and_backup1_fail_falls_to_backup2(monkeypatch):
    """主 429 + 备1 429 → 切到第三家备2 成功；各家 extra 互不污染。"""
    calls = _install(monkeypatch, tempfile.mkdtemp(prefix="vdl_fb_"),
                     [_http_error(429, "primary busy"),
                      _http_error(429, "backup1 busy"),
                      _Resp("备2正文")],
                     profiles=THREE_PROFILES)
    content, _ = st._chat("提示词")
    assert content == "备2正文"
    assert len(calls) == 3
    assert "backup2.example" in calls[2]["url"]
    assert calls[2]["auth"] == "Bearer KEY2"
    assert calls[2]["payload"]["model"] == "backup-model-2"
    assert calls[2]["payload"]["thinking"] == {"type": "disabled"}
    # 备2 不带主的关思考参数
    assert "chat_template_kwargs" not in calls[2]["payload"]
