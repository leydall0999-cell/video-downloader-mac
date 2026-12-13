"""讲史素材「整集长片」判定回归（2026-12-12）。

背景：出片管线是「一条参考视频按段数均分」。实测翻车——
《【大明风云】之朱元璋  P11 脏掉小明王！朱元璋称帝！》1548 秒，标题里没有
任何二创词（没有「解说/一口气/盘点」），被判成「干净画面」并自动选中，
整条均分给 12 段旁白：解说讲「17 岁大旱全家饿死」，画面是登基大典，
屏幕上还滚着原 UP 主的字幕和 bilibili 水印。

这组用例钉死三件事：
1. is_longform 认得 P11 / 第3集 / 全集 / ≥15 分钟；
2. 真正的空镜和短片段不会被误判（否则干净素材会被误伤排后）；
3. 前端 pickClean 优先挑「非长片」的那条，而不是数组第一条。
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("VDL_LOGIN_GATE", "0")

from story_filters import is_longform  # noqa: E402


def test_p11_episode_title_is_longform():
    """实测翻车标题必须被识别。"""
    assert is_longform("【大明风云】之朱元璋  P11 脏掉小明王！朱元璋称帝！", 1548.7) is True
    assert is_longform("【大明风云】之朱元璋  P11 脏掉小明王！朱元璋称帝！") is True


def test_episode_number_patterns():
    assert is_longform("明朝那些事儿 第13集") is True
    assert is_longform("EP05 濠州起兵") is True
    assert is_longform("朱元璋 纪录片 全集") is True
    assert is_longform("大明王朝 全46集") is True


def test_long_duration_alone_is_enough():
    """标题看不出来，但 25 分钟的长片同样会错位。"""
    assert is_longform("朱元璋的一生", 1548.0) is True
    assert is_longform("朱元璋的一生", 899.0) is False   # 边界：不到 15 分钟不判长片


def test_clean_footage_not_misjudged():
    """空镜/短片段不能被误判，否则干净素材会被排到长片后面。"""
    assert is_longform("空镜 · 城堡(castle)", 8.0) is False
    assert is_longform("空镜 · 刀剑(sword)", 12.0) is False
    assert is_longform("Ming Dynasty 4K empty shot", 30.0) is False
    assert is_longform("【朱元璋】\"你眼前划过的是朱元璋的一生\"", 73.0) is False
    assert is_longform("", 0.0) is False


def test_pickclean_prefers_clean_over_first_item():
    """前端源码级：pickClean 必须按 longform 过滤，不能直接取 [0]。"""
    app_js = (Path(__file__).resolve().parents[2] / "web" / "app.js").read_text(encoding="utf-8")
    assert "function pickClean(list)" in app_js
    body = app_js.split("function pickClean(list)", 1)[1].split("\n    }", 1)[0]
    # 第一优先：干净且画面够长
    assert "!a.longform && !a.derivative && a.fits !== false" in body
    # 第二优先：干净但偏短
    assert "!list[i].longform && !list[i].derivative" in body
    # 兜底才是 list[0]（只有长片可用时）
    assert "return list[0];" in body


def test_startrender_uses_pickclean_not_index_zero():
    """startRender 不能再出现 downloadedItems[0] / lastCandidates[0] 这种取首条。"""
    app_js = (Path(__file__).resolve().parents[2] / "web" / "app.js").read_text(encoding="utf-8")
    assert "pickClean(downloadedItems) || pickClean(lastCandidates)" in app_js
    assert "downloadedItems && downloadedItems[0]" not in app_js
