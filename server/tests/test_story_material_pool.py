"""讲史「全素材混合池 + 题材一致 + 静态图强调」回归（2026-12-17）。

用户明确要求：
1. 所有能用的素材都不要限制，整部剧 / 本机候选 / 已下载 / 全网下载后落盘的短素材
   一起进池（旧前端 `seriesVideos.length` 时直接 return，是整部剧排他的根因）；
2. 动态视频题材必须一致 —— 真人故事只配真人实拍/空镜，不能中间插一截动漫视频；
3. 静态相关图片可以插几秒作强调，漫画/插画图也允许（不按动漫视频过滤）。

这组用例钉住：素材池不再排他、题材过滤按第一条主片、图片转 3 秒定格片段且
预读/出片两端都提交 images（否则 plan 的 vidx 会错位）。
"""
import os
import sys
import tempfile
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]
ROOT = SERVER.parent
sys.path.insert(0, str(SERVER))

_TMP_HOME = tempfile.mkdtemp(prefix="vdl_story_pool_")
os.environ["HOME"] = _TMP_HOME
os.environ.setdefault("VDL_DATA_DIR", str(Path(_TMP_HOME) / ".video-downloader"))
os.environ.setdefault("VDL_LOGIN_GATE", "0")

from story_filters import filter_consistent_videos, looks_anime  # noqa: E402
import reel_builder as rb  # noqa: E402

STORY_PY = SERVER / "routers" / "story.py"
APP_JS = ROOT / "web" / "app.js"


def _strip_line_comments(src: str, marker: str) -> str:
    return "\n".join(line for line in src.splitlines()
                     if not line.lstrip().startswith(marker))


def test_anime_video_is_filtered_out_of_live_action_pool():
    """真人主片 + 动漫视频混排时，只剔动漫，真人整部剧/空镜都留下。"""
    pool = ["朱元璋第01集.mp4", "某动漫解说.mp4", "麦田空镜.mp4"]
    assert looks_anime("某动漫解说.mp4") is True
    assert looks_anime("朱元璋第01集.mp4") is False
    assert filter_consistent_videos(pool) == ["朱元璋第01集.mp4", "麦田空镜.mp4"]
    # 全真人 / 全动漫时不改动，也不误伤拿不准的标题
    assert filter_consistent_videos(["a.mp4", "b.mp4"]) == ["a.mp4", "b.mp4"]
    assert filter_consistent_videos(["某番剧01.mp4", "某动画02.mp4"]) == [
        "某番剧01.mp4", "某动画02.mp4"]
    print("✅ 动态视频按第一条主片题材过滤，真人故事不会插进动漫视频")


def test_image_path_and_stable_clip_name():
    """图片扩展名识别 + 定格片段路径稳定（预读与出片必须生成同一路径）。"""
    img = Path(_TMP_HOME) / "插图.png"
    img.write_bytes(b"png")
    assert rb.is_image(str(img)) is True
    assert rb.is_image("素材.mp4") is False
    a = rb.image_clip_path(str(img))
    b = rb.image_clip_path(str(img))
    assert a == b and "story_emphasis_" in os.path.basename(a)
    assert rb.is_image_clip(a) is True
    other = Path(_TMP_HOME) / "另一张.jpg"
    other.write_bytes(b"jpg")
    assert rb.image_clip_path(str(other)) != a
    print("✅ 强调图片识别正确，定格片段路径按源图指纹稳定复用")


def test_image_clip_is_three_seconds_and_lgpl_safe():
    """每张图定格 3 秒；命令必须带 -loop 1，编码器不写死 libx264。"""
    img = Path(_TMP_HOME) / "漫画.jpg"
    img.write_bytes(b"jpg")
    calls = []

    class _R:
        returncode = 0
        stderr = ""

    orig_run, orig_enc = rb._run, rb.h264_args

    def _fake_run(cmd, timeout=1800):
        calls.append(cmd)
        Path(cmd[-1]).write_bytes(b"mp4fake" * 1000)
        return _R()

    rb._run = _fake_run
    rb.h264_args = lambda *a, **kw: ["-c:v", "mpeg4", "-pix_fmt", "yuv420p"]
    try:
        clips = rb.ensure_image_clips([str(img)], "/fake/ffmpeg")
    finally:
        rb._run, rb.h264_args = orig_run, orig_enc
    assert len(clips) == 1 and os.path.isfile(clips[0])
    cmd = calls[0]
    assert cmd[cmd.index("-loop") + 1] == "1"
    assert cmd[cmd.index("-t") + 1] == "3.000"
    assert cmd[cmd.index("-i") + 1] == str(img)
    assert "libx264" not in cmd
    print("✅ 静态图转成 3 秒定格片段，可当普通素材进素材带")


def test_frontend_no_longer_exclusive_and_submits_images():
    """前端必须全量合并素材池、支持图片选择，并把 images 同时发给预读与出片。"""
    js = _strip_line_comments(APP_JS.read_text(encoding="utf-8"), "//")
    assert "function collectMaterialItems(" in js
    assert "function filterMaterialItems(" in js
    assert "if (seriesVideos.length) return seriesVideos.slice();" not in js
    assert "chooseFiles('any')" in js
    assert "images: emphasisImages.map" in js, "预读接口必须提交 images"
    assert "images: _imgs" in js, "出片接口必须提交 images（否则 plan 的 vidx 会错位）"
    assert "STORY_IMAGE_RE" in js
    assert "addEmphasisImages" in js
    print("✅ 前端整部剧不再排他，视频/图片混选且两端都提交 images")


def test_backend_accepts_images_in_both_endpoints():
    """两个请求模型都要有 images；渲染/预读都要做题材过滤 + 图片定格。"""
    story = _strip_line_comments(STORY_PY.read_text(encoding="utf-8"), "#")
    assert story.count("images: list[str] = []") >= 2
    assert story.count("filter_consistent_videos(") >= 2
    assert story.count("ensure_image_clips(payload.images") >= 2
    assert is_image_clip_name_ok(story)
    print("✅ 后端预读/出片同源：题材过滤 + 强调图片片段路径一致")


def is_image_clip_name_ok(src: str) -> bool:
    return "is_image_clip" in src and "_dynamic_vids" in src


if __name__ == "__main__":
    test_anime_video_is_filtered_out_of_live_action_pool()
    test_image_path_and_stable_clip_name()
    test_image_clip_is_three_seconds_and_lgpl_safe()
    test_frontend_no_longer_exclusive_and_submits_images()
    test_backend_accepts_images_in_both_endpoints()
    print("\n🎉 讲史全素材池回归全部通过（5 项）")
