"""豆包每日软上限调度（2026-12-18）。

用户策略：豆包当天采集量到 190 万前一直优先（走协作奖励≈免费），到顶后让位给
智谱/魔搭等免费模型，豆包只在它们全挂时才作付费兜底。每次 _chat 都重算 ⇒ 当天内
可逆（跨天归零后豆包回主位），且即使当天走过付费兜底，再次使用仍先试免费模型。

计数口径与火山「今日采集」一致：pt+ct（pt 已含缓存命中，ct 已含推理，不重复相加）。
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())

import pytest  # noqa: E402

import app  # noqa: E402
from routers import story as st  # noqa: E402

from test_story_llm_fallback import _Resp, _http_error, _install  # noqa: E402


DOUBAO = {
    "base": "https://ark.cn-beijing.volces.com/api/v3",
    "key": "ARK_KEY",
    "model": "doubao-seed-evolving",
    "extra": {},
}
FREE1 = {"base": "https://open.bigmodel.cn/api/paas/v4", "key": "K1",
         "model": "glm-4.5-flash", "extra": {}}
FREE2 = {"base": "https://api-inference.modelscope.cn/v1", "key": "K2",
         "model": "Qwen3.8-Flash-Next", "extra": {}}


def _write_ledger(monkeypatch, records):
    p = Path(tempfile.mkdtemp(prefix="vdl_cap_")) / "usage.jsonl"
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records), encoding="utf-8")
    monkeypatch.setenv("VDL_USAGE_LEDGER", str(p))
    return p


def _rec(tokens, *, model="doubao-seed-evolving", days_ago=0):
    """pt=tokens、ct=0（pt 含缓存命中，采集量即 pt+ct）。"""
    return {"ts": time.time() - days_ago * 86400, "model": model,
            "pt": tokens, "ct": 0, "cached": 0, "rt": 0}


# ── 单元：账本统计 ────────────────────────────────────────────────
def test_used_today_only_counts_today_doubao(monkeypatch):
    _write_ledger(monkeypatch, [
        _rec(1_000_000),                      # 今天豆包 100 万
        _rec(500_000, days_ago=1),            # 昨天豆包 50 万 → 不计
        _rec(300_000, model="glm-4.5-flash"),  # 今天免费模型 → 不计
    ])
    assert st._doubao_used_today() == 1_000_000


def test_used_today_tolerates_broken_lines_and_missing_file(monkeypatch):
    p = Path(tempfile.mkdtemp(prefix="vdl_cap_")) / "usage.jsonl"
    p.write_text('{坏行\n' + json.dumps(_rec(123)) + '\nnot-json\n', encoding="utf-8")
    monkeypatch.setenv("VDL_USAGE_LEDGER", str(p))
    assert st._doubao_used_today() == 123
    monkeypatch.setenv("VDL_USAGE_LEDGER", str(p.parent / "none.jsonl"))
    assert st._doubao_used_today() == 0


def test_used_today_counts_pt_plus_ct(monkeypatch):
    _write_ledger(monkeypatch, [{"ts": time.time(), "model": "doubao-seed-evolving",
                                  "pt": 800, "ct": 200}])
    assert st._doubao_used_today() == 1000


# ── 单元：链重排 ─────────────────────────────────────────────────
def test_before_cap_doubao_stays_first(monkeypatch):
    monkeypatch.setenv("VDL_DOUBAO_DAILY_CAP", "100")
    _write_ledger(monkeypatch, [_rec(99)])
    out = st._apply_daily_cap([DOUBAO, FREE1, FREE2])
    assert [p["model"] for p in out] == ["doubao-seed-evolving", "glm-4.5-flash",
                                         "Qwen3.8-Flash-Next"]


def test_after_cap_doubao_defers_but_stays_as_fallback(monkeypatch):
    monkeypatch.setenv("VDL_DOUBAO_DAILY_CAP", "100")
    _write_ledger(monkeypatch, [_rec(100)])
    out = st._apply_daily_cap([DOUBAO, FREE1, FREE2])
    # 豆包挪到末尾，但**仍在链里**——免费模型全挂时还能回豆包付费兜底
    assert [p["model"] for p in out] == ["glm-4.5-flash", "Qwen3.8-Flash-Next",
                                         "doubao-seed-evolving"]


def test_reversible_within_day(monkeypatch):
    """当天内可逆：用量回落到上限内，豆包立刻回主位。"""
    monkeypatch.setenv("VDL_DOUBAO_DAILY_CAP", "100")
    _write_ledger(monkeypatch, [_rec(200)])
    assert st._apply_daily_cap([DOUBAO, FREE1])[0]["model"] == "glm-4.5-flash"
    _write_ledger(monkeypatch, [_rec(10)])
    assert st._apply_daily_cap([DOUBAO, FREE1])[0]["model"] == "doubao-seed-evolving"


def test_doubao_only_or_none_no_reorder(monkeypatch):
    monkeypatch.setenv("VDL_DOUBAO_DAILY_CAP", "10")
    _write_ledger(monkeypatch, [_rec(9999)])
    assert st._apply_daily_cap([DOUBAO]) == [DOUBAO]
    assert st._apply_daily_cap([FREE1, FREE2]) == [FREE1, FREE2]


def test_config_file_cap_value(monkeypatch):
    """上限可从 story 配置读（环境变量未设时）。"""
    monkeypatch.delenv("VDL_DOUBAO_DAILY_CAP", raising=False)
    cfg = Path(tempfile.mkdtemp(prefix="vdl_cfg_")) / ".video-downloader"
    cfg.mkdir(parents=True)
    (cfg / "llm_story_profiles.json").write_text(
        json.dumps({"doubao_daily_cap": 777}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(cfg.parent))
    assert st._doubao_daily_cap() == 777


# ── 端到端：_chat 走重排后真的先打免费模型 ───────────────────────
def test_chat_after_cap_hits_free_first(monkeypatch):
    monkeypatch.setenv("VDL_DOUBAO_DAILY_CAP", "100")
    _write_ledger(monkeypatch, [_rec(200)])
    calls = _install(
        monkeypatch, tempfile.mkdtemp(prefix="vdl_cap_e2e_"),
        [_Resp("免费模型正文")],
        profiles=None,
    )
    # 直接 mock _llm_profiles 返回豆包主 + 免费备，绕过配置文件
    monkeypatch.setattr(st, "_llm_profiles", lambda: [DOUBAO, FREE1])
    content, _ = st._chat("提示词")
    assert content == "免费模型正文"
    assert len(calls) == 1
    assert "bigmodel.cn" in calls[0]["url"], "到顶后第一发应打免费模型，而非豆包"


def test_chat_after_cap_falls_back_to_paid_doubao_when_free_down(monkeypatch):
    """免费模型全挂 → 回豆包付费兜底（保证出片，这一步才花钱）。"""
    monkeypatch.setenv("VDL_DOUBAO_DAILY_CAP", "100")
    _write_ledger(monkeypatch, [_rec(200)])
    calls = _install(
        monkeypatch, tempfile.mkdtemp(prefix="vdl_cap_fb_"),
        [_http_error(429, "free busy"), _Resp("豆包付费兜底正文")],
        profiles=None,
    )
    monkeypatch.setattr(st, "_llm_profiles", lambda: [DOUBAO, FREE1])
    content, _ = st._chat("提示词")
    assert content == "豆包付费兜底正文"
    assert len(calls) == 2
    assert "bigmodel.cn" in calls[0]["url"]
    assert "volces.com" in calls[1]["url"]


def test_chat_non_doubao_profiles_untouched(monkeypatch):
    """主备都不含豆包时（既有测试场景），账本再大也不重排——保护既有行为。"""
    monkeypatch.setenv("VDL_DOUBAO_DAILY_CAP", "1")
    _write_ledger(monkeypatch, [_rec(9_999_999)])
    calls = _install(
        monkeypatch, tempfile.mkdtemp(prefix="vdl_cap_nodeu_"),
        [_Resp("正文")], profiles=FALLBACK_PROFILES,
    )
    content, _ = st._chat("提示词")
    assert content == "正文"
    assert len(calls) == 1
    assert "primary.example" in calls[0]["url"]


FALLBACK_PROFILES = {
    "fallback": {"base_url": "https://backup.example/v1", "api_key": "BK",
                 "model": "backup-model"},
}
