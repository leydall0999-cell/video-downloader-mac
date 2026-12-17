# -*- coding: utf-8 -*-
"""讲史配画面：镜头级索引 + 全篇 DP 排布回归测试。

背景（2026-12-17 用户「画面和文案还不是很贴合」）：
旧链路「选一帧 → 从那一帧连播整段」会让开头对上的画面在几秒后滑进下一个镜头；
逐句独立挑帧又会让画面来回跳。这里锁住两条新铁律：
  1. 每一段素材都落在单个镜头段内（镜头边界来自 ffprobe 关键帧）；
  2. 全篇 DP 保证时间单调前进，且不重复用同一个镜头。
没有镜头缓存时必须原样退回旧逻辑，绝不让新逻辑卡住出片。
"""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import story_vision as sv


def _index(shots, frames, duration=60.0):
    return {"duration": duration, "interval": 12.0, "shots": shots, "frames": frames}


def _chat(picks):
    def fake(prompt, max_tokens=100, temperature=0.2, timeout=60):
        import json
        return json.dumps({"picks": [{"i": i, "f": f} for i, f in picks.items()]}), {}
    return fake


def test_detect_shots_merges_close_keyframes(monkeypatch):
    """ffprobe 关键帧 → 镜头边界；<1.5s 的连切并成一个镜头。"""
    video = "/tmp/vdl_story_shots_fake.mp4"
    monkeypatch.setattr(os.path, "isfile", lambda p: True)
    monkeypatch.setattr(sv, "load_shots", lambda _v, _m=None: [])
    saved = {}
    monkeypatch.setattr(sv, "_save_shots", lambda v, b, m=None: saved.setdefault("b", b))
    raw = (
        "0.023,1000,K__\n"
        "5.100,90000,___\n"
        "10.423,12000,K__\n"
        "11.200,130000,K__\n"
        "23.943,100000,K__\n"
    )
    monkeypatch.setattr(sv, "_run", lambda *a, **k: types.SimpleNamespace(
        stdout=raw, stderr="", returncode=0))
    bounds = sv.detect_shots(str(video), "/fake/ffprobe", duration=30.0)
    assert bounds == [0.0, 10.423, 23.943, 30.0], bounds
    # 5.1s 那帧不是关键帧，未被当作镜头；10.423 与 11.2 相差 <1.5s 已合并到 10.423
    assert saved["b"] == bounds


def test_llm_plan_segments_stay_inside_one_shot():
    """一句跨多个镜头时，每段 take 不得超过所在镜头剩余时长。"""
    videos = ["a.mp4"]
    shots = [0.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0]
    indexes = {"a.mp4": _index(shots, [
        {"t": 0.0, "d": "茅草屋前农田，佃农在田里干活"},
        {"t": 12.0, "d": "宫殿内红色官服众人站在地毯上"},
        {"t": 24.0, "d": "一个人在田里耕地，泥土和秧苗"},
    ], duration=30.0)}
    plan, info = sv.plan_by_llm(
        ["他出生在贫苦农家", "长大后仍在田里劳作"], [7.0, 8.0],
        videos, indexes, _chat({0: 0, 1: 2}))
    assert info.get("layout") == "shot-dp", info
    assert abs(sum(x[2] for x in plan) - 15.0) < 1e-6, plan
    for vi, start, take in plan:
        s, e = sv._shot_at(shots, start)
        assert abs(start - s) < 1e-6, (start, s)
        assert take <= e - s + 1e-6, (start, take, s, e)


def test_llm_plan_is_monotonic_and_never_reuses_a_shot():
    """DP 全篇排布：时间单调前进，同一镜头不出现两次。"""
    videos = ["a.mp4"]
    shots = [float(x) for x in range(0, 61, 5)]
    frames = [{"t": float(t), "d": "农田里有人干活"} for t in range(0, 60, 12)]
    indexes = {"a.mp4": _index(shots, frames, duration=60.0)}
    paras = ["第一句讲农家", "第二句讲耕作", "第三句讲收成"]
    plan, info = sv.plan_by_llm(paras, [6.0, 6.0, 6.0], videos, indexes,
                                _chat({0: 0, 1: 1, 2: 3}))
    assert info.get("layout") == "shot-dp", info
    starts = [float(x[1]) for x in plan]
    assert starts == sorted(starts), starts
    assert len(starts) == len(set(starts)), "同一镜头起点不应重复"


def test_without_shot_cache_falls_back_to_legacy_plan():
    """没有镜头缓存（ffprobe 失败/短视频）时保持旧行为，绝不卡出片。"""
    videos = ["a.mp4"]
    indexes = {"a.mp4": {"duration": 60.0, "interval": 12.0, "frames": [
        {"t": 0.0, "d": "茅草屋前农田"}, {"t": 12.0, "d": "宫殿百官"},
    ]}}
    plan, info = sv.plan_by_llm(["农家生活", "过渡句"], [10.0, 10.0],
                                videos, indexes, _chat({0: 0}))
    assert info.get("layout") is None, info
    assert plan == [(0, 0.0, 10.0), (0, 0.0, 10.0)] or len(plan) == 2
    assert abs(sum(x[2] for x in plan) - 20.0) < 1e-6


def test_score_path_also_clips_to_shots():
    """视觉模型不可用时，打分兜底同样不许一帧滑穿多个镜头。"""
    videos = ["a.mp4"]
    shots = [0.0, 4.0, 8.0, 12.0, 16.0, 20.0]
    indexes = {"a.mp4": _index(shots, [
        {"t": 0.0, "d": "茅草屋前有一片农田，农夫在耕地"},
        {"t": 12.0, "d": "一位穿黄袍的皇帝坐在龙椅上"},
    ], duration=20.0)}
    plan, info = sv.plan_by_vision(videos, ["农夫在农田耕地", "皇帝坐龙椅登基"],
                                   [5.0, 5.0], indexes)
    assert plan, info
    assert abs(sum(x[2] for x in plan) - 10.0) < 1e-6
    for vi, start, take in plan:
        s, e = sv._shot_at(shots, start)
        assert take <= e - s + 1e-6, (start, take, s, e)
