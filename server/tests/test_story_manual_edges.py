# -*- coding: utf-8 -*-
"""讲史「手动输入片头/片尾跳过秒数」接线守卫（2026-12-17）。

用户原话：「加个手动输入片头片尾，可以多个一样的选择项」——整部剧每集片头
片尾时长一致，填一次套用到所有集。这里用源码静态检查（不导入 routers.story，
避开循环导入），锁住两端接线，防止只改了一半：
  1. 两个请求模型都有 intro_sec/outro_sec；
  2. 预读和出片两条调用链都把值传给 _plan_by_vision；
  3. 素材带拼接用手动值覆盖自动检测；
  4. 前端有输入框，且预读/出片都提交这两个字段；
  5. plan 复用校验含片头片尾指纹（改值后旧 plan 不复用）。
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_backend_request_models_have_edges():
    s = _read("server/routers/story.py")
    assert s.count("intro_sec: float = 0.0") >= 2, "预读/出片两个请求模型都要有 intro_sec"
    assert s.count("outro_sec: float = 0.0") >= 2, "预读/出片两个请求模型都要有 outro_sec"


def test_backend_both_plan_chains_pass_edges():
    s = _read("server/routers/story.py")
    # 两处 _plan_by_vision 调用都要带 intro/outro
    assert s.count("intro_sec=payload.intro_sec, outro_sec=payload.outro_sec") >= 1
    assert s.count("intro_sec=intro_sec, outro_sec=outro_sec") >= 1
    # 预读线程要把值传进 _run_vision_prepare
    assert "float(payload.intro_sec or 0.0), float(payload.outro_sec or 0.0)" in s


def test_reel_builder_uses_manual_edges():
    s = _read("server/reel_builder.py")
    assert "intro_sec: float = 0.0, outro_sec: float = 0.0" in s
    assert "intro_skips = [_mi for _ in videos]" in s, "手填片头必须覆盖自动检测"
    assert "d - s - _mo" in s, "片尾必须压缩可用时长"


def test_plan_reuse_checks_edge_key():
    s = _read("server/routers/story.py")
    assert "_edge_same" in s and "_edge_key" in s, "改片头片尾后旧 plan 不能复用"
    assert 'task["edge_key"]' in s


def test_frontend_inputs_and_submits_edges():
    idx = _read("web/index.html")
    js = _read("web/app.js")
    assert 'id="storyIntroSec"' in idx and 'id="storyOutroSec"' in idx
    assert "function storyEdgeVal(" in js
    # 预读和出片都提交
    assert js.count("intro_sec: storyEdgeVal('storyIntroSec')") >= 2, "预读/出片都要提交片头"
    assert js.count("outro_sec: storyEdgeVal('storyOutroSec')") >= 2, "预读/出片都要提交片尾"
