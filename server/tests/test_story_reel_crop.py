"""讲史素材带「裁底去字幕」回归（2026-12-18 用户拍板：150px / 1.16× / 左右约 7% / 0）。

背景：原字幕压在画布底部（实测对白字幕顶边 y≥935/1080），与其逐段探测擦除（两种版式、
间歇闪现、可能漏擦/糊纹理），不如素材带拼接时直接把底部 150px 裁出画幅、等比放大铺满。
钉死：
1. 几何：1080 高画布裁底 150px → 可见 930 行，等比放大 ≈1.161×，左右各裁 ≈7%；
2. 滤镜链不再有 pad（1920×1080 集数不再被上下垫 36px 把字幕顶上裁切线），
   改为 fill 居中裁切 → 裁底 → 放大；
3. 素材带生成后讲史出片关羽化（feather mode=off），解析器认识 off/none；
4. 没走素材带的单条原生视频仍保留默认羽化口径（不能一刀切）。
"""
import json
import sys
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER))

import reel_builder as rb  # noqa: E402
import app as app_mod  # noqa: E402

STORY_PY = SERVER / "routers" / "story.py"


def test_reel_crop_geometry_1080p_union():
    vw, vh, x, y = rb.reel_crop_geometry(1792, 1080)
    assert vh == 930, "应裁掉底部 150px（1080-150=930）"
    assert vw == 1544 and x == 124 and y == 0
    zoom = 1080.0 / vh
    assert 1.15 < zoom < 1.17, "等比放大应约 1.16×，实测 %.4f" % zoom
    side = (1792 - vw) / 2.0 / 1792.0
    assert abs(side - 0.069) < 0.006, "左右各裁应约 7%%，实测 %.3f" % side


def test_reel_crop_geometry_even_for_other_canvas():
    vw, vh, x, y = rb.reel_crop_geometry(640, 360)
    assert vh % 2 == 0 and vw % 2 == 0 and vw <= 640 and x >= 0
    assert vh == 310, "按 1080 口径等比折算：360*(1-150/1080)=310"
    assert (vw + 2 * x) <= 640


def test_reel_clip_vf_fill_crop_zoom_no_pad():
    vf = rb.reel_clip_vf(1792, 1080)
    assert "pad=" not in vf, "不能再用 pad：会把 1920×1080 集数字幕上移 36px 露出裁切线"
    assert "force_original_aspect_ratio=increase" in vf
    assert "crop=1544:930:124:0" in vf, vf
    assert vf.count("scale=1792:1080") == 2, "先归一化铺满、再等比放大回原画幅"
    assert vf.endswith("fps=30"), vf


def test_parse_feather_opt_accepts_off():
    assert app_mod._parse_feather_opt(json.dumps({"mode": "off"})) == {"mode": "off"}
    assert app_mod._parse_feather_opt(json.dumps({"mode": "none"})) == {"mode": "off"}
    # 未知 mode 仍然丢弃，不影响旧行为
    assert "mode" not in app_mod._parse_feather_opt(json.dumps({"mode": "bogus"}))


def test_story_disables_feather_only_when_reel_built():
    src = STORY_PY.read_text(encoding="utf-8")
    assert "feather_opt = json.dumps({\"mode\": \"off\"})" in src, "素材带分支未关闭羽化"
    # 关闭语句必须落在 if reel_path 分支里、且默认 fade/dynamic 口径仍在（单条原生回退用）
    seg = src.split("if reel_path:", 1)[1][:400]
    assert 'json.dumps({"mode": "off"})' in seg
    assert '"mode": "fade", "dynamic": True' in src
    assert "nonlocal dur, durs, video, vision_plan, vision_info, reel_path, feather_opt" in src
