"""讲史「原始素材优先」+「原字幕羽化」回归（2026-12-12）。

用户两条原话：
1. 「素材尽量优先找没有经过二次加工的」—— Mixkit/Pexels/Pixabay 是正版空镜库，
   画面没被二次加工（无原字幕/水印/别人的解说音）；百度是聚合入口、B站是二创
   高发地。原来每源均分 2 个 ⇒ 10 个候选里中文站占 4 个，用户实测挑出来的画面
   近一半带别人的字幕和水印。
2. 「配字幕时原字幕得羽化，你参考解说模块」—— 解说模块走
   feather_opt JSON → _parse_feather_opt → VDL_FEATHER_*；讲史原先一个参数都没传。

这组用例钉死：
- rotate_candidates 让原始素材占满第一轮坑位，中文站每源只留 1 个；
- 原始素材不够时才放宽，且不会把未知来源丢掉；
- story_render 确实把 feather_opt 传给了 _commentary_run，且默认带 dynamic。
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("VDL_LOGIN_GATE", "0")

from story_filters import (  # noqa: E402
    ORIGINAL_SOURCES,
    is_original,
    rotate_candidates,
)

STORY_PY = Path(__file__).resolve().parents[1] / "routers" / "story.py"


def _mk(src, n, original=None):
    out = []
    for i in range(n):
        it = {"source": src, "title": "%s-%d" % (src, i)}
        if original is not None:
            it["original"] = original
        out.append(it)
    return out


def test_original_sources_first_and_chinese_capped():
    """3 源各 4 个 + 百度/B站各 4 个：第一轮原始素材就占 9 个，中文站只剩 1 个。"""
    items = (_mk("mixkit", 4) + _mk("pexels", 4) + _mk("pixabay", 4)
             + _mk("baidu", 4) + _mk("bilibili", 4))
    picked = rotate_candidates(items, 10)
    assert len(picked) == 10
    sources = [p["source"] for p in picked]
    original_cnt = sum(1 for s in sources if s in ORIGINAL_SOURCES)
    # 第一轮：原始每源 3 个 = 9 个坑；中文站每源 1 个 = 2 个坑 → 超出 10 的只取 1 个
    assert original_cnt >= 9, sources
    assert sources.count("baidu") + sources.count("bilibili") <= 1, sources


def test_original_only_when_stock_is_enough():
    """原始素材够 10 个时，中文站一个都不该出现。"""
    items = _mk("mixkit", 5) + _mk("pexels", 5) + _mk("pixabay", 5) + _mk("bilibili", 5)
    picked = rotate_candidates(items, 10)
    assert len(picked) == 10
    assert all(p["source"] in ORIGINAL_SOURCES for p in picked)


def test_chinese_sources_fill_up_when_stock_short():
    """空镜库只有 2 个时，剩下 8 个坑必须由中文站补满，不留空位。"""
    items = _mk("mixkit", 1) + _mk("pexels", 1) + _mk("bilibili", 6) + _mk("baidu", 6)
    picked = rotate_candidates(items, 10)
    assert len(picked) == 10
    assert [p["source"] for p in picked[:2]] == ["mixkit", "pexels"]


def test_unknown_source_not_dropped():
    """新加的平台没进 SOURCE_ORDER 也不能被静默丢掉（有坑位就补上）。"""
    items = _mk("mixkit", 1) + [{"source": "iqiyi", "title": "新平台"}]
    picked = rotate_candidates(items, 10)
    assert any(p["source"] == "iqiyi" for p in picked)


def test_is_original_flag_and_source_both_count():
    """显式标记与来源名单任一命中都算原始素材（前端可能只传 original）。"""
    assert is_original({"source": "mixkit"}) is True
    assert is_original({"source": "bilibili", "original": True}) is True
    assert is_original({"source": "bilibili"}) is False
    assert is_original({}) is False


def test_rotate_is_pure_no_side_effect_on_input():
    """轮转不能吃掉调用方列表（原实现用 pop(0)，共用列表时会把候选抽空）。"""
    items = _mk("mixkit", 3) + _mk("bilibili", 3)
    before = len(items)
    rotate_candidates(items, 4)
    assert len(items) == before


def test_story_render_passes_feather_opt():
    """讲史出片必须把 feather_opt 传给 _commentary_run（原来一个都没传）。"""
    src = STORY_PY.read_text(encoding="utf-8")
    # 可能有多个 submit（如写稿后的后台定音），精确定位讲史出片那次 _commentary_run 调用，
    # 不能假设它是「第一个」——否则新增任何更早的 submit 都会让断言切错对象。
    calls = [seg.split("return {", 1)[0] for seg in src.split("app.executor.submit(")[1:]]
    render_calls = [c for c in calls if "_commentary_run" in c]
    assert render_calls, "未找到讲史出片 _commentary_run 的 submit 调用"
    call = render_calls[0]
    assert "feather_opt=feather_opt" in call
    # 默认值必须带 dynamic（逐段自适应），与解说模块勾选时下发的口径一致
    assert '"mode": "fade", "dynamic": True' in src
    assert "payload.feather" in src


def test_story_render_default_feather_is_parseable_by_commentary():
    """默认 feather 串必须能被解说模块的解析器吃下，否则等于白传。"""
    import app as app_mod  # noqa: E402

    opt = app_mod._parse_feather_opt(json.dumps({"mode": "fade", "dynamic": True}))
    assert opt.get("mode") == "fade"
    assert opt.get("dynamic") is True


def test_frontend_shows_original_badge():
    """前端候选列表要把「原始素材」与普通「干净画面」区分开，否则用户看不出差别。"""
    app_js = (Path(__file__).resolve().parents[2] / "web" / "app.js").read_text(encoding="utf-8")
    assert "✔ 原始素材 · " in app_js
    assert "个原始素材" in app_js
    # 标记必须挂在 original 字段上，不能靠标题猜
    assert "c.original ? '✔ 原始素材 · '" in app_js
