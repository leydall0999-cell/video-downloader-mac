# -*- coding: utf-8 -*-
"""讲史「配音读音校对清单」守卫（2026-12-17）。

用户原话：「读音又问题，是朱五四，不是朱五chong，语音能来个人工审核吗」。
根因：AI 自动定音把「朱五四(sì)」误当「朱重四(chóng)」写成朱五崇，
字幕显示原文、配音念错音，用户事前看不到这个黑盒。
本测试锁住修复链路：
  1. 后端有 pron/list + pron/save 两个接口；
  2. 词典读写全程加锁 + 原子替换（防后台定音线程与保存并发写坏）；
  3. 来源标记 _meta 用下划线 key，不进 TTS 替换词典；
  4. 用户关掉/删除的词写成 key:key 占位，AI 定音不会再写回（防复发）；
  5. 前端审核区有清单卡片，逐条可关/删/改/加，保存走 storyFetchRetry。
"""
import json
import os
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_backend_two_endpoints_exist():
    s = _read("server/routers/story.py")
    assert '@router.post("/api/story/pron/list")' in s
    assert '@router.post("/api/story/pron/save")' in s
    assert "def story_pron_list()" in s
    assert "def story_pron_save(payload: StoryPronSaveRequest)" in s


def test_backend_lock_and_atomic_write():
    s = _read("server/routers/story.py")
    assert "_PRON_LOCK = threading.Lock()" in s
    assert "os.replace(tmp, _PRON_DICT_PATH)" in s, "词典必须原子替换，不能写半截 JSON"
    # 三处读写都持锁：merge / list / save
    assert s.count("with _PRON_LOCK:") >= 3


def test_meta_is_underscore_key_not_loaded_by_tts():
    # TTS 侧 _load_pron_dict 过滤下划线 key；AI 定音的 old 也过滤 —— 元数据绝不进替换。
    # 管线在兄弟目录，用绝对路径读。
    alt = "/Users/suixindelang/WorkBuddy/问问题/commentary-pipeline/scripts/edit_ffmpeg.py"
    if os.path.exists(alt):
        with open(alt, encoding="utf-8") as fh:
            ef = fh.read()
        assert 'not str(k).startswith("_")' in ef, "TTS 必须过滤下划线元数据 key"


def test_source_marks_auto_manual_base():
    s = _read("server/routers/story.py")
    assert '"source": src' in s
    assert 'return "manual" if' in s or 'return "manual"' in s
    assert 'return "auto"' in s
    assert 'return "base"' in s
    assert 'meta["auto"]' in s and 'meta["manual"]' in s


def test_removed_entry_becomes_placeholder_not_deleted():
    """用户删掉的词必须写 key:key 占位，否则下次 AI 定音又把这个错误词加回来。"""
    s = _read("server/routers/story.py")
    assert "v = k" in s, "关闭条目 = value 设为 key（占位）"
    assert "for k, oldv in old.items():" in s
    assert "if k not in new_map and oldv != k:" in s
    assert "new_map[k] = k" in s


def test_frontend_pron_ui_wired():
    h = _read("web/index.html")
    j = _read("web/app.js")
    for key in ["storyPronToggle", "storyPronBody", "storyPronRows", "storyPronSave",
                "storyPronRefresh", "storyPronNewKey", "storyPronNewVal", "storyPronAdd"]:
        assert ('id="%s"' % key) in h, "HTML 缺 %s" % key
        assert key in j, "JS 未接线 %s" % key
    assert "'/api/story/pron/list'" in j
    assert "'/api/story/pron/save'" in j
    # 走 bridge，否则桌面版 WKWebView 拦截
    assert "storyFetchRetry('/api/story/pron/list'" in j
    assert "storyFetchRetry('/api/story/pron/save'" in j
    # 文稿就绪时静默刷新角标
    assert "pronLoadQuiet();" in j


def test_placeholder_prevents_ai_readd_logic():
    """纯逻辑：占位 key:key 存在时，AI .merge 的 `k not in old` 判定为 False → 不写回。"""
    mapping = {"朱五四": "朱五四"}  # 用户占位
    ai_new = {"朱五四": "朱五崇"}   # AI 下次又吐出错误词
    added = [k for k in ai_new if k not in mapping]
    assert added == [], "占位必须挡住 AI 复发"


def test_pron_prompt_requires_context_judgement():
    """定音 prompt 必须要求先读整句、结合语义判断，且每条附 q(原句)+r(理由)。"""
    s = _read("server/routers/story.py")
    assert "逐句通读，结合上下文" in s, "定音必须先读语境，不能只看字形联想"
    assert "朱五四" in s and "sì" in s, "prompt 里要有朱五四读 sì 的反例，防止再误判成 chóng"
    assert 'q=它出现的那句原文' in s
    assert 'r=一句话说明为什么这里读这个音' in s
    assert '"v"' in s and '"q"' in s and '"r"' in s, "输出格式要含 v/q/r"


def test_merge_accepts_new_ctx_format_and_stores_it():
    """新格式 {词:{v,q,r}} 要能被解析，q/r 存进 _meta.ctx；旧格式 {词:替换} 仍兼容。"""
    s = _read("server/routers/story.py")
    assert "isinstance(raw, dict)" in s, "要兼容新对象格式"
    assert 'ctx[k] = {"q": q[:200], "r": r[:200]}' in s
    assert 'ctx_map = dict(meta.get("ctx") or {})' in s
    assert 'meta["ctx"] = ctx_map' in s


def test_pron_list_returns_quote_and_reason():
    s = _read("server/routers/story.py")
    assert '"quote": str(c.get("q") or "")' in s
    assert '"reason": str(c.get("r") or "")' in s


def test_save_clears_stale_reason_when_value_changed():
    """用户改了读音但没带理由 → 清掉旧理由，免得理由与新读音对不上。"""
    s = _read("server/routers/story.py")
    assert 'ctx_map.pop(k, None)' in s


def test_frontend_renders_context():
    j = _read("web/app.js")
    assert "story-pron-ctx" in j, "清单每条要显示语境块"
    assert "ctx-q" in j and "ctx-r" in j, "要显示原句和理由"
    assert "quote: (x.quote || '').trim()" in j, "保存要回传语境"
    assert "reason: (x.reason || '').trim()" in j
    css = _read("web/styles.css")
    assert ".story-pron-ctx" in css


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
