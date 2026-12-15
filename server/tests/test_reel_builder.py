"""素材带铺排回归（2026-12-12）。

背景：出片管线只吃一条参考视频，并按 script.json 的 start/end 用 `-ss` 切画面。
多素材出片靠「先把 N 段素材按旁白段落铺成一条素材带」实现，管线不用改。

用户明确要求「不要重复画面」，所以铺排规则是：
- 每条素材只从头往后用一次，绝不回头循环；
- 一段旁白比当前素材剩余部分长时，自动跨到下一条素材接着取；
- 素材总长不够铺满旁白 → 抛 InsufficientMaterial，让上层提示用户补素材。

这组用例钉死上面三条，外加时长/分辨率/无音轨这些物理属性。
"""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from reel_builder import (  # noqa: E402
    InsufficientMaterial, build_material_reel, plan_segments, probe_duration,
    probe_size, reel_durations, top_up_plan)

FFMPEG = shutil.which("ffmpeg") or ""
FFPROBE = shutil.which("ffprobe") or ""

pytestmark = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="需要本机 ffmpeg/ffprobe")


def _make_clip(path, w, h, dur, fps=25):
    r = subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-f", "lavfi",
         "-i", "testsrc2=s=%dx%d:r=%d:d=%s" % (w, h, fps, dur),
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(path)],
        capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-300:]
    return str(path)


def _probe(path):
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,width,height",
         "-of", "default=noprint_wrappers=1", str(path)],
        capture_output=True, text=True, timeout=30).stdout
    dur, types, wh = 0.0, [], []
    for line in out.splitlines():
        k, _, v = line.partition("=")
        if k == "duration":
            dur = float(v)
        elif k == "codec_type":
            types.append(v)
        elif k == "width":
            wh.append(int(v))
        elif k == "height":
            wh.append(int(v))
    return dur, types, (wh[0], wh[1]) if len(wh) >= 2 else (0, 0)


# ---------------- 铺排规则（纯计算） ----------------

def test_reel_durations_uses_five_chars_per_second():
    d = reel_durations(["一二三四五六七八九十", "短句", ""])
    assert d[0] == pytest.approx(2.0)      # 10 字 / 5
    assert d[1] == pytest.approx(1.0)      # 2 字 → 下限 1.0
    assert d[2] == pytest.approx(1.0)      # 空串也保底 1 秒


def test_plan_segments_never_repeats_material():
    """素材只从头往后用一次：所有取片区间互不重叠，且单调前进。"""
    plan = plan_segments([5.0, 3.0], [2.0, 4.0, 2.0])
    assert plan == [
        (0, pytest.approx(0.0), pytest.approx(2.0)),
        (0, pytest.approx(2.0), pytest.approx(3.0)),   # 段 2 先用完素材 0 的剩余 3 秒
        (1, pytest.approx(0.0), pytest.approx(1.0)),   # 再跨到素材 1 取 1 秒
        (1, pytest.approx(1.0), pytest.approx(2.0)),
    ]
    # 取片总时长必须正好等于旁白总长（没多取、没重复取）
    assert sum(t for _, _, t in plan) == pytest.approx(sum([2.0, 4.0, 2.0]))
    # 同一素材内，后一段起点 == 前一段终点（连续、不回头）
    for i in range(1, len(plan)):
        if plan[i][0] == plan[i - 1][0]:
            assert plan[i][1] == pytest.approx(plan[i - 1][1] + plan[i - 1][2])


def test_plan_segments_raises_when_not_enough():
    with pytest.raises(InsufficientMaterial) as ei:
        plan_segments([5.0], [2.0, 4.0])
    assert ei.value.need == pytest.approx(6.0)
    assert ei.value.have == pytest.approx(5.0)
    assert "还差 1.0 秒" in str(ei.value)


def test_plan_segments_exact_fit_ok():
    """刚好等长不算不够（边界）。"""
    plan = plan_segments([6.0], [2.0, 4.0])
    assert sum(t for _, _, t in plan) == pytest.approx(6.0)


# ---------------- 真拼（需要 ffmpeg） ----------------

def test_build_reel_matches_planned_duration_and_size():
    tmp = Path(tempfile.mkdtemp(prefix="reel_test_"))
    try:
        a = _make_clip(tmp / "a.mp4", 640, 360, 3, fps=25)
        b = _make_clip(tmp / "b.mp4", 1280, 720, 3, fps=30)
        out = str(tmp / "reel.mp4")
        durs = [2.0, 2.0, 2.0]             # 合计 6.0s，素材共 6s，刚好够
        build_material_reel([a, b], durs, out, FFMPEG, FFPROBE)

        dur, types, (w, h) = _probe(out)
        assert abs(dur - sum(durs)) < 0.6, "素材带总长应≈各段之和，实测 %.2f" % dur
        assert "audio" not in types, "素材带不该带音轨（旁白由管线单独生成）"
        assert (w, h) == (640, 360), "分辨率应统一到第一条素材，实测 %sx%s" % (w, h)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_build_reel_refuses_when_material_short():
    """素材不够时必须报错，不能循环凑出一条重复画面的带子。"""
    tmp = Path(tempfile.mkdtemp(prefix="reel_short_"))
    try:
        a = _make_clip(tmp / "a.mp4", 320, 180, 2)
        with pytest.raises(InsufficientMaterial):
            build_material_reel([a], [2.0, 2.0], str(tmp / "reel.mp4"), FFMPEG, FFPROBE)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_top_up_plan_fills_gap_from_unused_material():
    """残缺语义 plan 少铺的那几秒，要用别的素材补满（2026-12-14 用户：相近画面也能补）。"""
    # 素材0 已被 plan 用满 10 秒，旁白要 16 秒；素材1 有 30 秒没用过
    plan = [(0, 0.0, 10.0)]
    src = [10.0, 30.0]
    filled = top_up_plan(plan, src, 16.0)
    assert sum(x[2] for x in filled) >= 15.9
    assert any(x[0] == 1 for x in filled[len(plan):]), filled  # 补位来自素材1


def test_top_up_plan_keeps_plan_when_complete():
    plan = [(0, 0.0, 10.0)]
    assert top_up_plan(plan, [30.0], 10.0) == plan


def test_build_reel_tops_up_incomplete_plan():
    """有 plan 但没铺满 → 用相近素材补满出片，不再抛 InsufficientMaterial。"""
    tmp = Path(tempfile.mkdtemp(prefix="reel_topup_"))
    try:
        a = _make_clip(tmp / "a.mp4", 320, 180, 3)
        b = _make_clip(tmp / "b.mp4", 320, 180, 6)
        # plan 只覆盖 a 的 3 秒，旁白要 6 秒（b 有充足未用素材）
        plan = [(0, 0.0, 3.0)]
        out = tmp / "reel.mp4"
        build_material_reel([a, b], [3.0, 3.0], str(out), FFMPEG, FFPROBE, plan=plan)
        assert out.exists() and out.stat().st_size > 1024
        assert probe_duration(str(out), FFPROBE) >= 5.5
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_probe_size_falls_back_without_ffprobe():
    assert probe_size("whatever.mp4", "") == (1920, 1080)


def test_build_reel_rejects_empty_input():
    with pytest.raises(RuntimeError):
        build_material_reel([], [1.0], "/tmp/x.mp4", FFMPEG, FFPROBE)
    with pytest.raises(RuntimeError):
        build_material_reel(["a.mp4"], [], "/tmp/x.mp4", FFMPEG, FFPROBE)
