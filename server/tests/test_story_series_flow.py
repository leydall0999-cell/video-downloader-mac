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
import story_asr as sa  # noqa: E402
from routers.story import _paras_hash, _vids_hash  # noqa: E402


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


def test_budget_42eps_in_88_to_100_range():
    """用户 2026-12-14「加到 88 帧到 100 帧左右」：42 集每集帧数必须落在这个区间。"""
    _, mf = sv.index_budget(42, 12)
    assert 88 <= mf <= 100, mf


def test_dialogue_window_picks_only_nearby_lines():
    """台词时间窗只取前后 window 秒内的段，且时间外的一句不混进来。"""
    dlg = {"v": [[10.0, 15.0, "朱元璋出生"],
                 [890.0, 900.0, "郭天叙商议军情"],
                 [905.0, 912.0, "帅位交给谁"],
                 [2000.0, 2005.0, "多年以后"]]}
    got = sa.dialogue_window(dlg, "v", 895.0, window=16.0)
    assert "郭天叙商议军情" in got and "帅位交给谁" in got
    assert "朱元璋出生" not in got and "多年以后" not in got
    assert sa.dialogue_window(dlg, "v", 895.0) != ""
    assert sa.dialogue_window({}, "v", 895.0) == ""


def test_flat_frames_attaches_dialogue_to_matching_frames():
    """双信号候选：有台词时每帧带 s 字段（对应时间窗台词）；无台词时 s 恒空、不影响纯画面。"""
    vids = ["v1"]
    indexes = {"v1": {"frames": [{"t": 0.0, "d": "茅屋"},
                                  {"t": 895.0, "d": "大堂议事"}]}}
    dialogues = {"v1": [[890.0, 900.0, "郭天叙商议军情"]]}
    with_d = sv.flat_frames(vids, indexes, dialogues=dialogues)
    assert len(with_d) == 2
    assert with_d[0]["s"] == ""                       # 0s 处无台词
    assert "郭天叙" in with_d[1]["s"]                  # 895s 处附上台词
    without = sv.flat_frames(vids, indexes)
    assert all(fr["s"] == "" for fr in without)       # 无台词输入退化为纯画面


def test_estimate_includes_dialogue_time():
    """开了台词后预估耗时要反映语音转写（比纯画面大或相等）。"""
    ds = [2815.0] * 42
    mf = sv.index_budget(42, 12)[1]
    vision_only = sv.estimate_prepare_seconds(ds, 12, mf, 12, with_dialogue=False)
    with_dlg = sv.estimate_prepare_seconds(ds, 12, mf, 12, with_dialogue=True)
    assert with_dlg >= vision_only
    assert 0 < with_dlg < 7200  # 别算出「几小时」把人吓跑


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


def test_asr_workers_capped_by_memory(monkeypatch):
    """8GB 机器最多 3 路转写（且必须分块）：6 路整段并发会把后端进程打死。"""
    class R:
        def __init__(self, out):
            self.stdout = out

    monkeypatch.setattr(sa.subprocess, "run", lambda *a, **k: R(str(8 * 1024 ** 3)))
    assert sa._safe_workers(6) == 3
    monkeypatch.setattr(sa.subprocess, "run", lambda *a, **k: R(str(32 * 1024 ** 3)))
    assert sa._safe_workers(6) == 4
    assert sa._safe_workers(0) >= 1


def test_partial_asr_cache_is_not_reused(monkeypatch):
    """分块转写中途崩了留下的半截缓存，绝不能被下一次当成完整台词。"""
    monkeypatch.setattr(sa, "CACHE_DIR", tempfile.mkdtemp(prefix="asr_cache_"))
    v = "/tmp/假视频.mp4"
    sa._save_dialogue(v, [[0, 1, "半句"]], complete=False)
    assert sa.load_dialogue(v) == []
    sa._save_dialogue(v, [[0, 1, "完整一句"]], complete=True)
    assert len(sa.load_dialogue(v)) == 1


def test_long_audio_is_transcribed_in_chunks(monkeypatch):
    """长集按块转写：时间轴按块起点平移，块间重叠的重复台词被丢掉。"""
    import wave

    monkeypatch.setattr(sa, "CACHE_DIR", tempfile.mkdtemp(prefix="asr_chunk_"))
    monkeypatch.setattr(sa, "CHUNK_SECONDS", 1.0)
    monkeypatch.setattr(sa, "CHUNK_OVERLAP", 0.2)

    tmp = tempfile.mkdtemp(prefix="asr_wav_")
    wav = os.path.join(tmp, "a.wav")
    with wave.open(wav, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(1600)
        wf.writeframes(b"\x00\x00" * 1600 * 3)   # 3 秒 → 应切 3 块

    calls = []

    class FakeModel:
        def transcribe(self, path, **kw):
            calls.append(os.path.basename(path))
            seg = type("Seg", (), {})()
            # 每块吐两句：第一句在重叠区（应被丢），第二句在本块起点（应保留）
            return ([type("S", (), {"start": 0.0, "end": 0.5, "text": "重复"})(),
                     type("S", (), {"start": 0.5, "end": 0.9, "text": "正句"})()], {})

    monkeypatch.setattr(sa, "_model_holder", lambda: FakeModel())

    def fake_extract(video, target, ffmpeg_bin):
        with open(wav, "rb") as src, open(target, "wb") as dst:
            dst.write(src.read())
        return True

    monkeypatch.setattr(sa, "_extract_audio", fake_extract)
    lines = sa.ensure_dialogues(["/tmp/3秒视频.mp4"], "/usr/bin/ffmpeg",
                                force=True, workers=1)["/tmp/3秒视频.mp4"]
    assert len(calls) == 3, calls
    # 第 1 块两句（假模型固定吐"重复+正句"）；第 2/3 块的重叠句被丢掉。
    # 第 2/3 块从 0.8/1.8 秒起，所以时间是 0.0 / 0.5 / 1.3 / 2.3。
    assert [x[0] for x in lines] == [0.0, 0.5, 1.3, 2.3], lines
    assert [x[2] for x in lines] == ["重复", "正句", "正句", "正句"]
    assert len(sa.load_dialogue("/tmp/3秒视频.mp4")) == 4


def test_vids_hash_changes_when_new_material_added():
    """🔴 补进空镜后素材指纹必须变 —— 否则出片复用旧 plan，新素材一个都不用，
    缺口 150→182 秒怎么补都不动。这是那次假缺口的根因回归。"""
    base = ["/剧/朱元璋 第6集.mp4", "/剧/朱元璋 第7集.mp4"]
    h0 = _vids_hash(base)
    # 补一段空镜：指纹必须不同 ⇒ 出片不再复用旧配画面计划
    assert _vids_hash(base + ["/下载/空镜 01.mp4"]) != h0
    # 删一条素材：同样必须变
    assert _vids_hash(base[:1]) != h0
    # 顺序变换也算不同（plan 的 vidx 是下标，顺序一变就全错位）
    assert _vids_hash(list(reversed(base))) != h0
    # 同一组素材、重复调用必须稳定（否则每次出片都白重算十几分钟）
    assert _vids_hash(list(base)) == h0
    assert _vids_hash([]) == _vids_hash([])


def test_render_reuse_requires_matching_vids_hash():
    """🔴 出片复用预读计划必须同时校验正文与素材指纹（源码级钉住）。
    少了素材指纹这一条，补进的空镜就被旧 plan 无视 —— 那次假缺口就是这么来的。"""
    src = (Path(__file__).resolve().parents[1] / "routers" / "story.py").read_text(
        encoding="utf-8")
    # 预读时把素材指纹写进任务
    assert 'task["vids_hash"] = _vids_hash(vids)' in src
    # 出片复用条件里必须引用它，且要求与当前素材一致
    reuse = src.split("_reuse = False", 1)[1].split("if not _reuse:", 1)[0]
    assert "_material_same" in reuse
    assert "_plan_vh == _cur_vh" in reuse
    assert "plan_hash" in reuse  # 正文校验不能丢


def test_expand_series_from_dir_pulls_all_episodes():
    """🔴 2026-12-15 真缺口根因：前端只传整部剧的第 1 集，旁白 48 分钟比
    这一集 46 分钟长，就报「还差 103 秒」，可同目录 42 集有 32 小时。
    扩展函数必须：只给一集时把同目录整部剧按集号拉进来、去重、剔 ._ 垃圾，
    且不碰普通命名视频。"""
    import tempfile
    from pathlib import Path as _Path
    from routers.story import _expand_series_from_dir

    d = _Path(tempfile.mkdtemp(prefix="vdl_series_"))
    # 造一部 5 集的剧 + AppleDouble 垃圾 + 一部隔壁剧
    for n in (1, 2, 3, 4, 5):
        (d / ("朱元璋 第%d集.mp4" % n)).write_bytes(b"x")
    (d / "._朱元璋 第6集.mp4").write_bytes(b"x")   # ._ 垃圾不能被算进来
    (d / "朱元璋 番外.mp4").write_bytes(b"x")      # 非「第N集」命名不碰
    (d / "射雕 第1集.mp4").write_bytes(b"x")       # 隔壁剧不混进来

    one = [str(d / "朱元璋 第3集.mp4")]            # 用户只给了第 3 集
    out = _expand_series_from_dir(one)
    names = [os.path.basename(x) for x in out]
    assert names == ["朱元璋 第%d集.mp4" % n for n in (3, 1, 2, 4, 5)], names
    assert "._朱元璋 第6集.mp4" not in names
    assert "朱元璋 番外.mp4" not in names
    assert not any("射雕" in x for x in names)

    # 普通单条视频：不扩展
    single = [str(d / "朱元璋 番外.mp4")]
    assert _expand_series_from_dir(single) == single
    # 空列表：原样返回不报错
    assert _expand_series_from_dir([]) == []
    # 目录不存在：静默返回原样
    assert _expand_series_from_dir(["/不存在/朱元璋 第1集.mp4"]) == ["/不存在/朱元璋 第1集.mp4"]


def test_series_expand_wired_in_prepare_and_render():
    """源码级钉住：预读和出片两个入口都必须调用整部剧扩展，且同一函数。
    少一处，预读按 42 集算 plan、出片只用 1 集，vidx 就全错位。"""
    src = (Path(__file__).resolve().parents[1] / "routers" / "story.py").read_text(
        encoding="utf-8")
    assert src.count("_expand_series_from_dir(") >= 3  # 定义1 + 预读/出片两处调用
    # 预读入口：2026-12-17 起先做题材过滤（filter_consistent_videos），再做整部剧扩展
    prep_at = src.find("def story_vision_prepare")
    assert prep_at != -1
    prep = src[prep_at:prep_at + 4000]
    assert "_vision_videos(payload)" in prep and "_expand_series_from_dir(vids)" in prep
    assert prep.find("_vision_videos(payload)") < prep.find("_expand_series_from_dir(vids)")
    # 出片入口（在 story_render 的 vids 去重之后，同样先题材过滤再扩展）
    assert src.count("vids = _expand_series_from_dir(vids)") >= 2
