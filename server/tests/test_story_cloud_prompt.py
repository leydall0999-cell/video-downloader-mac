"""server/tests/test_story_cloud_prompt.py — 讲史云端真配方守卫（2026-12-22）。

契约（讲史独立模块，不串台解说）：
  1. 6 个写稿/规划配方函数 + 单段/批量润色，一律向服务端取真配方；
  2. 服务端不可用 / 返回空 / 无授权时抛 503，绝不回落包内旧配方（断网即停）；
  3. 客户端只发参数，不把文稿正文发去配方服务；
  4. action 与参数名必须落在服务端白名单签名内。

运行：
    cd server && python tests/test_story_cloud_prompt.py
    cd server && python -m pytest tests/test_story_cloud_prompt.py -v
"""
import io
import json
import os
import sys

_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

import app as server_app  # noqa: E402  先完成 app 初始化，避免 routers 循环导入
from routers import story as story_router  # noqa: E402

_PASS = 0


def check(name, cond, extra=""):
    global _PASS
    if not cond:
        raise AssertionError("FAIL %s %s" % (name, extra))
    _PASS += 1
    print("  [OK] %s" % name)


class _FakeResp:
    def __init__(self, body):
        self._b = json.dumps(body, ensure_ascii=False).encode("utf-8")

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeOpener:
    def __init__(self, body=None, boom=False, seen=None):
        self.body = body
        self.boom = boom
        self.seen = seen

    def open(self, req, timeout=None):
        if self.seen is not None:
            self.seen.append((req.full_url, req.data.decode("utf-8"), timeout))
        if self.boom:
            raise OSError("offline")
        return _FakeResp(self.body or {})


def _patch(monkeypatch, opener):
    monkeypatch.setattr(story_router.urllib.request, "build_opener", lambda *a, **k: opener)
    monkeypatch.setattr(story_router, "_story_recipe_token", lambda: "acct_user_token")
    monkeypatch.delenv("VDL_STORY_AI", raising=False)


def test_a_cloud_hit(monkeypatch):
    print("\n[A] 云端命中：只发参数，返回真配方")
    seen = []
    _patch(monkeypatch, _FakeOpener({"ok": True, "prompt": "CLOUD_REAL_RECIPE"}, seen=seen))
    got = story_router._plan_prompt("朱元璋", 3)
    check("_plan_prompt 返回云端配方", got == "CLOUD_REAL_RECIPE", got[:60])
    url, body, timeout = seen[0]
    check("请求走 /api/story/ai", "/api/story/ai" in url)
    data = json.loads(body)
    check("只发 action+参数", data["action"] == "_plan_prompt" and data["args"] == {"name": "朱元璋", "episodes": 3})
    check("带云端账号 token（非共享网关 key）", data["token"] == "acct_user_token")
    check("超时短不拖慢写稿", timeout <= 5)


def _expect_503(fn, label):
    try:
        got = fn()
    except story_router.app.HTTPException as exc:
        check(label + " 抛 503", exc.status_code == 503 and "联网" in str(exc.detail), str(exc.detail)[:80])
        return
    raise AssertionError("FAIL %s 未拒绝，返回了旧配方: %s" % (label, str(got)[:80]))


def test_b_no_fallback_on_error(monkeypatch):
    print("\n[B] 服务端异常 / 空返回 / 关闭开关 → 一律 503，不给旧配方")
    _patch(monkeypatch, _FakeOpener(boom=True))
    _expect_503(lambda: story_router._plan_prompt("朱元璋", 3), "断网")

    _patch(monkeypatch, _FakeOpener({"ok": True, "prompt": "  "}))
    _expect_503(lambda: story_router._plan_prompt("朱元璋", 3), "空配方")

    _patch(monkeypatch, _FakeOpener({"ok": False, "error": "bad action"}))
    _expect_503(lambda: story_router._plan_prompt("朱元璋", 3), "服务端 ok=False")

    seen = []
    _patch(monkeypatch, _FakeOpener({"ok": True, "prompt": "CLOUD"}, seen=seen))
    monkeypatch.setenv("VDL_STORY_AI", "0")
    check("开关不再绕过云端", story_router._plan_prompt("朱元璋", 3) == "CLOUD")
    check("开关关闭仍发请求", len(seen) == 1)


def test_c_all_recipe_actions(monkeypatch):
    print("\n[C] 6 个配方入口均优先云端")
    cases = [
        ("_plan_prompt", lambda: story_router._plan_prompt("朱元璋", 3)),
        ("_draft_prompt", lambda: story_router._draft_prompt("朱元璋", "放牛娃", "起兵", ["投军"], 12)),
        ("_outline_prompt", lambda: story_router._outline_prompt("朱元璋", 1, "放牛娃", "起兵", ["投军"], 4, 3)),
        ("_section_prompt", lambda: story_router._section_prompt("朱元璋", 1, "放牛娃", "起兵", ["第一章"], {"title": "第一章"}, 1, 3, "", 3)),
        ("_sources_prompt", lambda: story_router._sources_prompt("朱元璋", "放牛娃")),
        ("_pron_prompt", lambda: story_router._pron_prompt("朱元璋", ["朱重八投奔郭子兴"])),
    ]
    for action, fn in cases:
        seen = []
        _patch(monkeypatch, _FakeOpener({"ok": True, "prompt": "CLOUD_" + action}, seen=seen))
        check(action + " 命中云端", fn() == "CLOUD_" + action)
        check(action + " action 名一致", json.loads(seen[0][1])["action"] == action)


def test_d_no_token_no_network(monkeypatch):
    print("\n[D] 无云端账号 token 不发请求且拒绝出稿（不再使用共享网关 key）")
    seen = []
    _patch(monkeypatch, _FakeOpener({"ok": True, "prompt": "CLOUD"}, seen=seen))
    monkeypatch.setattr(story_router, "_story_recipe_token", lambda: "")
    _expect_503(lambda: story_router._plan_prompt("朱元璋", 3), "未登录")
    check("无 token 不发请求", len(seen) == 0)

    # 客户端取 token 必须走云端账号（member_store._cloud_token），不能读受管 LLM 共享 key
    src = (story_router.__file__ or "")
    with open(src, encoding="utf-8") as _f:
        _s = _f.read()
    check("配方鉴权不再读取 _llm_config 共享 key",
          "_, tok, _ = _llm_config()" not in _s and "g._cloud_token()" in _s)
    check("测试中真正的 _story_recipe_token 不读共享 key",
          "vdlt_" not in _s[_s.index("def _story_recipe_token"):_s.index("def _story_cloud_prompt")])


def test_e_polish_uses_cloud(monkeypatch):
    print("\n[E] 单段/批量润色优先云端配方")
    seen = []
    _patch(monkeypatch, _FakeOpener({"ok": True, "prompt": "CLOUD_POLISH"}, seen=seen))
    monkeypatch.setattr(story_router, "_chat", lambda p, **k: ("改写后", {}))
    monkeypatch.setattr(story_router, "_story_precheck", lambda *a, **k: {"op": "story_polish", "cost": 5, "skip_charge": True})
    monkeypatch.setattr(story_router, "_story_charge_on_success", lambda *a, **k: None)
    req = story_router.StoryPolishRequest(text="朱重八放了牛。", name="朱元璋")
    r = story_router.story_polish(req)
    check("单段润色完成", r["text"] == "改写后")
    check("单段润色走云端配方", json.loads(seen[0][1])["action"] == "_polish_prompt_single")

    req2 = story_router.StoryPolishRequest(texts=["第一段", "第二段"], name="朱元璋")
    r2 = story_router.story_polish(req2)
    check("批量润色段数守恒", r2["paragraphs"] == 2)
    check("批量润色走云端配方", json.loads(seen[1][1])["action"] == "_polish_prompt_batch")


def test_f_network_wait_resume(monkeypatch):
    print("\n[F] 断网挂起等待，连上后从当前步骤继续（不回落旧配方）")
    job = {"status": "running"}
    seen_status = []
    monkeypatch.setattr(story_router.time, "sleep", lambda _s: seen_status.append(job["status"]))

    def _offline():
        raise story_router.app.HTTPException(
            status_code=503, detail="讲史配方服务不可用（连接失败），请联网后重试")

    calls = {"n": 0}
    def _flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise _offline()
        return "CLOUD_OK"

    probes = {"n": 0}
    def _probe():
        probes["n"] += 1
        if probes["n"] == 1:
            raise _offline()

    got = story_router._story_net_call(job, _flaky, "第 1 章", probe=_probe)
    check("连上后从当前步骤继续", got == "CLOUD_OK" and calls["n"] == 2)
    check("断网期间挂起等待", "waiting_network" in seen_status)
    check("恢复后回到 running", job["status"] == "running")
    check("探测成功才重试", probes["n"] == 2)

    def _bad():
        raise story_router.app.HTTPException(status_code=400, detail="参数错误")

    try:
        story_router._story_net_call(job, _bad, "坏请求", probe=_probe)
    except story_router.app.HTTPException as exc:
        check("非网络错误不等不重试", exc.status_code == 400 and calls["n"] == 2)
    else:
        raise AssertionError("FAIL 非网络错误被吞掉")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
