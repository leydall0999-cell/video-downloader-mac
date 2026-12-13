"""整部剧（多集）读画面 + 出片复用的回归测试（2026-12-14）。

用户原话：「我整部剧给你怎么就参考其中一集呢？不应该整部剧都读进去吗」
—— 这里钉住三件事：
  1. 抽帧预算按素材条数摊，整部剧（42 集）不会退化成「每集 420 帧、要读几小时」；
  2. 长片/整部剧走逐点 seek 抽帧（不整片解码），抽到的帧数与时间点正确；
  3. 预读算好的「配画面计划」凭正文指纹才能被出片复用，正文一变就重新算。
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())

import app  # noqa: F401  先完整加载，避免 routers.story 循环导入
import story_vision as sv  # noqa: E402
from routers.story import _paras_hash  # noqa: E402


def test_budget_shrinks_with_video_count():
    """单集保持精细；集数一多，每集帧数必须降下来，总帧数有上限。"""
    iv1, mf1 = sv.index_budget(1, 12)
    assert (iv1, mf1) == (12.0, sv.DEFAULT_MAX_FRAMES)
    iv42, mf42 = sv.index_budget(42, 12)
    assert mf42 < mf1
    assert 42 * mf42 <= sv.SERIES_TOTAL_FRAMES * 1.1
    assert mf42 >= sv.SERIES_MIN_PER_VIDEO
    # 单调不增：集数越多，每集抽得越稀
    prev = None
    for n in (2, 4, 8, 16, 32, 42):
        _, mf = sv.index_budget(n, 12)
        if prev is not None:
            assert mf <= prev
        prev = mf


def test_budget_stable_so_drama_is_read_once():
    """预算只跟集数有关：先出 12 段试试、再出整本，帧数必须一样 —— 否则同一部剧读两遍。"""
    a = sv.index_budget(42, 12)
    b = sv.index_budget(42, 12)
    assert a == b
    _, mf = a
    assert 42 * mf <= sv.SERIES_TOTAL_FRAMES * 1.1
    # 整本 400+ 段也够挑：全剧候选帧数至少是段数的两倍
    assert 42 * mf >= 400 * 2


def test_budget_interval_unchanged():
    """预算只调帧数，不改用户选的抽帧间隔（间隔由单集时长/帧数推出）。"""
    for n in (1, 3, 42):
        iv, _ = sv.index_budget(n, 8)
        assert iv == 8.0


def test_paras_hash_changes_with_text():
    a = ["朱元璋出生在濠州钟离。", "他小时候放牛。"]
    b = ["朱元璋出生在濠州钟离。", "他小时候放牛，常挨饿。"]
    assert _paras_hash(a) == _paras_hash(list(a))
    assert _paras_hash(a) != _paras_hash(b)
    assert _paras_hash([]) == _paras_hash([])


def _ffmpeg() -> str:
    for cand in (os.environ.get("VDL_FFMPEG"), "ffmpeg", "/opt/homebrew/bin/ffmpeg"):
        if not cand:
            continue
        try:
            r = subprocess.run([cand, "-version"], capture_output=True, timeout=10)
            if r.returncode == 0:
                return cand
        except Exception:  # noqa: BLE001
            continue
    pytest.skip("没有可用的 ffmpeg")


def test_seek_extract_on_long_video():
    """长片走逐点 seek：90 秒样片按 30 秒抽 3 帧，时间点必须是 0/30/60。"""
    ff = _ffmpeg()
    tmp = tempfile.mkdtemp(prefix="series_seek_")
    src = os.path.join(tmp, "long.mp4")
    r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10:duration=90",
                        "-pix_fmt", "yuv420p", src], capture_output=True, timeout=120)
    assert r.returncode == 0 and os.path.isfile(src)
    out = os.path.join(tmp, "frames")
    rows = sv.extract_frames(src, out, 30.0, 3, ff, duration=90.0)
    assert len(rows) == 3, rows
    assert [t for t, _ in rows] == [0.0, 30.0, 60.0]
    assert all(os.path.getsize(p) > 0 for _, p in rows)


def test_dense_extract_still_uses_filter():
    """短片/密集抽帧仍走整片解码（fps 滤镜），别把老路径改坏。"""
    ff = _ffmpeg()
    tmp = tempfile.mkdtemp(prefix="series_dense_")
    src = os.path.join(tmp, "short.mp4")
    r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10:duration=6",
                        "-pix_fmt", "yuv420p", src], capture_output=True, timeout=120)
    assert r.returncode == 0
    rows = sv.extract_frames(src, os.path.join(tmp, "f2"), 2.0, 10, ff, duration=6.0)
    assert len(rows) == 3  # 6 秒 / 2 秒 = 3 帧
