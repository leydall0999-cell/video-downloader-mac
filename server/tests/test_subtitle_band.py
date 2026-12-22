"""server/tests/test_subtitle_band.py — 原字幕带探测回归测试（2026-09-16）。

背景：`擦除原字幕` 原先完全靠管线自动探测、UI 零暴露 —— 探测偏了只能跑完整条任务
才发现。现在 App 侧新增「原字幕羽化」面板：预览窗口先用 Canvas 复刻擦除效果、可拖
动微调位置，调好的**比例**再回传给管线渲染（= 预览看到什么，成片就烧什么）。

本算法与管线 `scripts/edit_ffmpeg.py::_prepare_feather / _band_rows` **同源**：
判据（只认白字 >=205、从画面 70% 起扫、允许 2 行间隙、丢 >25% 的异常帧、中位数聚合、
上下各扩 5% 字幕高且至少 0.3% 画面）必须与那边一致 —— 只改一边会让比例漂移，
直观看就是「预览和成片位置不一致」，正是本功能要消灭的问题。

覆盖：
  detect_finds_white_text_band           底部白字带能被找到
  detect_clean_frame_returns_not_found   干净画面不误报
  detect_requires_two_hits               命中帧不足（1/4）时不确认
  detect_10frames_needs_three_hits       10 帧门槛 = max(2, 30% 帧数)（2026-09-18）
  detect_ignores_oversized_band          大字幕墙/演职员表（>25% 高）被丢弃
  detect_pads_band_slightly              返回的带比原字略大（包住描边/辉光）
  band_ratio_independent_of_resolution   同一内容不同分辨率给出同一比例
  band_rows_rejects_bright_spill         亮场景溢出（贴扫描区顶且高 >15%）弃帧
  band_rows_keeps_short_band_touching_scan_top   守卫双条件，不误伤矮带
  mark_matches_pipeline                  关键常量与管线口径一致（防单边漂移）

运行：
    cd server && python tests/test_subtitle_band.py
"""
import os
import sys

_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

from PIL import Image, ImageDraw  # noqa: E402

import subtitle_band  # noqa: E402


def _mk_frame(w=480, h=270, band_top=None, band_h=24, bg=(30, 40, 60)):
    """合成一帧：底部可选一条「白字」带（交替短竖条模拟文字笔画）。"""
    im = Image.new("RGB", (w, h), bg)
    if band_top is not None:
        d = ImageDraw.Draw(im)
        step = max(4, w // 22)
        bar = max(2, w // 44)
        x = int(w * 0.18)
        while x < w * 0.82:
            d.rectangle([x, band_top, x + bar, band_top + band_h], fill=(255, 255, 255))
            x += step
    return im


def test_detect_finds_white_text_band():
    imgs = [_mk_frame(band_top=222) for _ in range(4)]
    r = subtitle_band.detect_band_ratio(imgs)
    assert r["found"] is True, r
    # 原字 222/270 ≈ 0.822；扣除「带比原字略大」的 padding 后，带顶应略高于此
    assert 0.78 < r["band_y_ratio"] < 0.845, r
    assert 0.03 < r["band_h_ratio"] < 0.16, r
    assert r["hits"] == 4 and r["total"] == 4, r


def test_detect_clean_frame_returns_not_found():
    r = subtitle_band.detect_band_ratio([_mk_frame() for _ in range(4)])
    assert r["found"] is False, r
    assert r["hits"] == 0, r
    assert "未探测到" in r["note"], r


def test_detect_requires_two_hits():
    # 4 帧里只有 1 帧有字幕 → 不足以确认（避免把偶然出现的画面元素当成字幕带）
    imgs = [_mk_frame(band_top=222)] + [_mk_frame() for _ in range(3)]
    r = subtitle_band.detect_band_ratio(imgs)
    assert r["found"] is False, r
    assert r["hits"] == 1, r


def test_detect_10frames_needs_three_hits():
    # 2026-09-18 前端抽帧 4→10：门槛随帧数走（max(2, 30% 帧数)），10 帧要求 ≥3。
    # 2/10 命中不确认；3/10 命中确认且带位置贴合真实字幕。
    good = _mk_frame(band_top=228, band_h=20)
    r2 = subtitle_band.detect_band_ratio([good, good] + [_mk_frame() for _ in range(8)])
    assert r2["found"] is False, r2
    assert r2["hits"] == 2, r2
    r3 = subtitle_band.detect_band_ratio([good] * 3 + [_mk_frame() for _ in range(7)])
    assert r3["found"] is True, r3
    assert 0.78 < r3["band_y_ratio"] < 0.9 and r3["band_h_ratio"] < 0.16, r3


def _mk_bright_spill_frame(w=480, h=270):
    """合成「亮场景」帧：白窗/白墙从画面 50% 高一直亮到底（占宽 30%，落在
    hi_w=45% 以内 —— 正是少帅实测里骗过旧判据的亮窗形态）。"""
    im = Image.new("RGB", (w, h), (30, 40, 60))
    d = ImageDraw.Draw(im)
    d.rectangle([int(w * 0.10), int(h * 0.50), int(w * 0.40), h - 1], fill=(255, 255, 255))
    return im


def test_band_rows_rejects_bright_spill():
    # 亮场景溢出守卫（2026-09-18）：带贴扫描区顶（0.70h）且高 >15% 画面 → 弃帧。
    # 不弃的话少帅实测 4 帧里 3 帧亮场景会把中位带高撑到 ~0.17（糊掉大片画面）。
    b = subtitle_band._band_rows(_mk_bright_spill_frame().convert("L"), 480, 270)
    assert b is None, b


def test_band_rows_keeps_short_band_touching_scan_top():
    # 守卫是「贴顶 + 高」双条件，不误伤：贴着扫描区顶但矮（≤15% 画面）的带仍保留
    b = subtitle_band._band_rows(_mk_frame(band_top=192, band_h=26).convert("L"), 480, 270)
    assert b is not None, b
    assert b[0] == 192, b


def test_band_rows_run_length_criterion():
    # 游程判据（2026-09-19，与管线 edit_ffmpeg.py::_band_rows 同源同文）：
    # 白物行（单条长游程，实测白桌布 38~118px）必须整行拒绝；文字行（短游程）
    # 不误伤。这是「牌桌亮场景羽化带被撑到 12~17% 画高」的根因修复。
    w, h = 480, 270
    # ① 白物：底部一条 30% 宽实心白块（单条游程 144px ≫ 24px）→ 拒
    im = Image.new("RGB", (w, h), (30, 40, 60))
    ImageDraw.Draw(im).rectangle([96, 230, 240, 250], fill=(255, 255, 255))
    assert subtitle_band._band_rows(im.convert("L"), w, h) is None
    # ② 文字：同一位置改成 10px 短竖条（游程 ≤24px）→ 保留
    im2 = Image.new("RGB", (w, h), (30, 40, 60))
    d2 = ImageDraw.Draw(im2)
    x = int(w * 0.18)
    while x < w * 0.82:
        d2.rectangle([x, 206, x + 10, 226], fill=(255, 255, 255))
        x += 24
    b = subtitle_band._band_rows(im2.convert("L"), w, h)
    assert b is not None and b[0] == 206, b


def test_detect_ignores_oversized_band():
    # 带高占画面 >25%（演职员表/大字幕墙）应被整帧丢弃，不能把整屏当字幕带
    r = subtitle_band.detect_band_ratio([_mk_frame(band_top=190, band_h=70) for _ in range(4)])
    assert r["found"] is False, r
    assert r["hits"] == 0, r


def test_detect_pads_band_slightly():
    # 返回的带必须略大于原字（上下各扩 _PAD_RATIO＝5% 字幕高），否则描边/辉光会残字；
    # 但也不该扩到翻倍（那会糊住带外一大片）。
    # ⚠️ 2026-09-19 用户反馈默认带高偏大（9.5 → 想 9）后由 8% 收到 5%。
    imgs = [_mk_frame(band_top=230, band_h=20) for _ in range(4)]
    r = subtitle_band.detect_band_ratio(imgs)
    assert r["found"] is True, r
    raw = 20 / 270.0
    assert r["band_h_ratio"] > raw, r
    assert r["band_h_ratio"] < raw * 1.5, r


def test_band_ratio_independent_of_resolution():
    # 「传比例而非像素」的前提：同一画面内容在不同分辨率下必须给出同一比例。
    # 这是竖屏（管线 canvas 固定 480x854）与横屏（canvas = 源分辨率）能共用一套参数的基础。
    small = subtitle_band.detect_band_ratio([_mk_frame(480, 270, band_top=228, band_h=20)
                                             for _ in range(4)])
    big = subtitle_band.detect_band_ratio([_mk_frame(1280, 720, band_top=608, band_h=53)
                                           for _ in range(4)])
    assert small["found"] and big["found"], (small, big)
    assert abs(small["band_y_ratio"] - big["band_y_ratio"]) < 0.03, (small, big)
    assert abs(small["band_h_ratio"] - big["band_h_ratio"]) < 0.03, (small, big)


def test_detect_covers_varying_subtitle_position():
    """🔴 2026-09-18 用户反馈「有部分字预览没有擦除」的回归锁。

    实测根因：同一条片子里字幕位置并不恒定（两处交替 / 缓慢漂移 / 单行与双行混排），
    而旧实现**只取中心中位数**，会把带放在"两头都不沾"的位置——字幕在 620/560 两处
    交替时实测只盖住字高 42%~47%（露 28~30 行），正是用户截图里「字的下半截露在带外」。

    现在改为「鲁棒并集」（顶 p10 / 底 p90，相对中位带最多再长 6% 画高），
    要求两个位置的字体**都要被盖满**。间距取实测幅度：两处相差约 8% 画高
    （270px 高的合成帧 → 22px；真机那一例是 720p 里差 60px）。"""
    imgs = []
    for i in range(10):
        imgs.append(_mk_frame(band_top=222 if i % 2 == 0 else 206))   # 两处交替，相距 6% 画高
    r = subtitle_band.detect_band_ratio(imgs)
    assert r["found"] is True, r
    top = r["band_y_ratio"] * 270
    bot = (r["band_y_ratio"] + r["band_h_ratio"]) * 270
    for band_top in (222, 206):
        band_bot = band_top + 24
        cov = max(0, min(bot, band_bot) - max(top, band_top))
        assert cov >= 24 * 0.95, (
            "位置 %d~%d 未被盖满（覆盖 %.0f%%，带 %.0f~%.0f）" % (band_top, band_bot, 100.0 * cov / 24, top, bot))
    # 并集必须仍然受增长上限约束，不许退化成糊一大片
    assert r["band_h_ratio"] < 0.25, r


def test_detect_keeps_tight_band_when_position_fixed():
    """位置固定时不许被"并集"改胖：固定片子的带应与中位数口径一致（约 24/270 + padding）。"""
    imgs = [_mk_frame(band_top=222) for _ in range(10)]
    r = subtitle_band.detect_band_ratio(imgs)
    assert r["found"] is True, r
    assert r["band_h_ratio"] < 0.13, r          # 24/270=0.089 + 8% padding ≈ 0.096
    assert 0.78 < r["band_y_ratio"] < 0.845, r


def test_per_frame_empty_when_not_found():
    """未达门槛时 per_frame 必须是空列表：整片结论都不可信，零星噪声更不该拿去跟幕。"""
    imgs = [_mk_frame(band_top=214)] + [_mk_frame() for _ in range(9)]
    r = subtitle_band.detect_band_ratio(imgs)
    assert r["found"] is False, r
    assert r.get("per_frame") == [], r


def test_per_frame_tracks_each_scene():
    """per_frame 与入参**索引对齐**，且给出的是**该帧自己**的带 —— 前端「跟幕」全靠它。

    2026-09-18 第三轮：用户「有部分字预览没有擦除」修完之后接着问「我们不是有探测
    原字幕的设计吗？根据这幕来羽化吗，为什么没有产生作用？」——光回一条全片聚合带不够：
    同一片内字幕位置会变，预览必须能取到**每一帧/每一幕**的带才行。
    """
    # ⚠️ 两个位置都必须落在扫描区内（y0 = int(h*0.70) = 189）：低于 189 的字会被
    #    扫描起点截断，逐帧带自然盖不全 —— 那是用法问题，不是跟幕的问题。
    tops = [195 if i % 2 == 0 else 226 for i in range(12)]
    imgs = [_mk_frame(band_top=t) for t in tops]
    r = subtitle_band.detect_band_ratio(imgs)
    assert r["found"] is True, r
    pf = r.get("per_frame")
    assert isinstance(pf, list) and len(pf) == len(imgs), (len(pf) if pf else pf, len(imgs))
    h = 270
    for i, t in enumerate(tops):
        assert pf[i]["found"] is True, (i, pf[i])
        y = pf[i]["band_y_ratio"] * h
        bh = pf[i]["band_h_ratio"] * h
        # 逐帧带必须单独贴合自己那一帧的字（含 pad），既不能漏也不能是别的帧的带
        assert y <= t + 1, (i, y, t)
        assert y + bh >= t + 24 - 1, (i, y, bh, t)
    # 关键：两处必须有明显落差 —— 若相等就说明退化回了「全片一条带」
    assert abs(pf[0]["band_y_ratio"] - pf[1]["band_y_ratio"]) * h > 30, pf[:2]


def test_bottom_anchor_drops_outlier_band():
    """底边锚定门：一簇稳定字幕带里混入一个底边偏离 >4% 的亮块帧，应被剔除。

    复刻 21 集现场：8 帧里 7 帧底边 ~0.89~0.93，1 帧台阶误报底边 0.96。
    高度离群门抓不住它（它是矮带），只有底边锚定能剔。净化后仍留 ≥3 帧且过半 ⇒ 生效。
    """
    SB = subtitle_band
    # 复刻 21 集现场（帧 11 台阶误报）：真字幕中心 ~0.877、底边 ~0.90；
    # 误报帧中心 0.944（偏差 0.067 < 宽容差 0.081 ⇒ 通过位置投票）、
    # 高度 0.030 < 中位高 0.041×1.5 ⇒ 通过高度门，唯独底边 0.959 偏离中位 0.90 达 0.059>0.04。
    # 前置足够多的「中心略有波动」帧把 MAD 撑大 ⇒ tol 放宽，让误报帧通过位置投票。
    bands = [
        (0.86, 0.90), (0.86, 0.90), (0.86, 0.90),
        (0.87, 0.91), (0.87, 0.91), (0.87, 0.91),
        (0.85, 0.89), (0.92, 0.96),   # 末帧台阶误报
    ]
    stats = {}
    keep, _, _, _ = SB._keep_by_position(bands, stats=stats)
    assert stats.get("pre_anchor_count", 0) >= 4, "锚定门前应保留误报帧（位置投票/高度门放过）"
    assert 7 not in keep, "底边偏离 >0.04 的亮块帧应被锚定门剔除"
    assert len(keep) >= 3, "净化后仍应保留 ≥3 帧真字幕"
    assert stats["pre_anchor_count"] > len(keep), "锚定门确实剔了帧"


def test_bottom_anchor_keeps_legit_two_cluster():
    """保护：合法双版式字幕（底边差 >4% 且接近各半）不该被锚定门整簇误杀。"""
    SB = subtitle_band
    # 4 帧底边 0.90、4 帧底边 0.96（两种合法版式各半）——底边偏离中位数 >0.03，
    # 但剔除任一簇都会让剩余 <一半 ⇒ 锚定门应放行，保留全部 8 帧。
    bands = [(0.86, 0.90)] * 4 + [(0.92, 0.96)] * 4
    keep, _, _, _ = SB._keep_by_position(bands)
    assert len(keep) == 8, "双版式各半时不该被锚定门误杀（保护：剩余须过半）"


def test_mark_matches_pipeline():
    # 关键常量与管线同源：改任一处都要同步，否则预览与成片位置会漂移
    src = open(os.path.join(_SERVER_DIR, "subtitle_band.py"), encoding="utf-8").read()
    assert "0.70" in src, "起扫位置应为画面高 70%（同管线 y0 = int(h0 * 0.70)）"
    assert ">= 205" in src, "白字阈值应与管线一致（近白像素 >= 205）"
    assert "0.08" in src, "带外扩比例应与管线一致（字幕高的 8%）"
    assert "0.25" in src, ">25% 的异常帧丢弃口径应与管线一致"
    assert "0.045" in src, "双行合并阈值应与管线 v9 一致（max(6 行, 4.5%)）"
    assert "0.15" in src, "亮场景溢出守卫应与管线一致（贴扫描区顶且高 >15% 弃帧）"
    # 2026-09-18：聚合口径从「纯中位数」升级为「鲁棒并集 + 增长上限」，
    # 管线的 _prepare_feather 与自适应那处必须用同一个 _GROW_CAP=0.06
    assert "_GROW_CAP = 0.06" in src, "鲁棒并集的增长上限 0.06 必须显式写死，供管线对照同步"
    assert "_percentile" in src, "并集用 p10/p90 分位，别退回 min/max（会被单点撑大）"
    # 2026-09-19 三次根治：第四判据（游程形状）+ 帧间位置投票，两边必须同值同源
    assert "_N_RUNS_STRONG = 12" in src, "游程条数强阈值固定 12，供管线对照同步"
    assert "_POS_TOL_FLOOR = 0.06" in src, "帧间位置投票容差下限 0.06，供管线对照同步"
    assert "0.0125" in src, "游程平均宽上限 = 1.25% 画宽，供管线对照同步"
    assert "_keep_by_position" in src, "帧间位置投票必须显式成函数，管线那边同名同源"
    # 🔴 2026-12-21 底边锚定门：App 与管线两侧必须同值同源（容差退化根治）
    assert "_BOTTOM_ANCHOR_TOL = 0.04" in src, "底边锚定容差 0.04 必须显式写死，供管线对照同步"
    _pipe = "/Users/suixindelang/WorkBuddy/问问题/commentary-pipeline/scripts/edit_ffmpeg.py"
    if os.path.exists(_pipe):
        psrc = open(_pipe, encoding="utf-8").read()
        # 2026-12-22 起管线侧可被云端 tuning 覆盖，但回退默认值必须仍与 App 同值 0.04
        _anchor_lines = [ln for ln in psrc.splitlines()
                         if ln.startswith("_BOTTOM_ANCHOR_TOL =")]
        assert _anchor_lines, "管线侧必须有 _BOTTOM_ANCHOR_TOL 常量"
        assert "0.04" in _anchor_lines[0], "管线侧底边锚定容差默认值必须与 App 同值 0.04"
        assert ('"_BOTTOM_ANCHOR_TOL", 0.04' in psrc
                or "_BOTTOM_ANCHOR_TOL = 0.04" in psrc), \
            "管线侧底边锚定容差默认值 0.04 必须显式写死，供 App 对照同源"
        assert '"feather_version": 33' in psrc, "feather_version 必须递增到 33 作废旧缓存"


def _mk_frame_with_block(w=480, h=270, block_top=None, text_top=None):
    """合成一帧，可选两块内容：
      ① `block_top`：**亮块**——5 条 12px 宽白条、间距 40px（＝实测「土黄军装高光」
         的游程形态：n_runs 少而 avg_run 宽）；
      ② `text_top`：**细笔画字幕行**——2px 细条、间距 12px（＝真字笔画：条数多而窄）。
    """
    im = Image.new("RGB", (w, h), (30, 40, 60))
    d = ImageDraw.Draw(im)
    if block_top is not None:
        for k in range(5):
            x = int(w * 0.10) + k * 40
            d.rectangle([x, block_top, x + 12, block_top + 24], fill=(255, 255, 255))
    if text_top is not None:
        x = int(w * 0.10)
        while x < w * 0.85:
            d.rectangle([x, text_top, x + 2, text_top + 18], fill=(255, 255, 255))
            x += 12
    return im


def test_band_rows_rejects_wide_run_bright_block():
    """🔴 2026-09-19 用户第 2 张截图（虚线框压在军装上、真字幕在框外）的回归锁。

    实测现场（帧 2334.9s，480×270）：军装高光块占 0.700~0.789，真字幕在 0.837~0.900；
    高光块命中行数**比真字幕还多**，被「取最长段」选中。
    """
    im = _mk_frame_with_block(block_top=189, text_top=226)
    g = im.convert("L")
    b = subtitle_band._band_rows(g, 480, 270)
    assert b is not None, "细笔画字幕行应被探测到"
    assert b[0] >= 220, f"应选中细笔画字幕行（y≈226），实际 {b} —— 亮块又被选中了"
    # 反证：关掉第四判据（＝放宽重试路径的形态判据）时，亮块确实会赢
    # ⇒ 说明本 fixture 真复现了病灶，而不是碰巧通过
    loose = subtitle_band._band_rows(g, 480, 270, avg_run_max=0)
    assert loose is not None and loose[0] < 200, f"反证失败：关掉判据后亮块仍未胜出 {loose}"


def test_detect_drops_position_outlier_frame():
    """帧间位置投票：个别帧位置离群（片头/片尾字幕、某镜头大片高光）不得污染结果，
    也不得让预览「跟幕」跳到那一帧的错位置上。"""
    # 4 帧真字幕（同位置）+ 1 帧位置明显不同的带（模拟片头字幕 / 高光误报）
    imgs = [_mk_frame(band_top=228) for _ in range(4)] + [_mk_frame(band_top=196)]
    r = subtitle_band.detect_band_ratio(imgs)
    assert r["found"] is True, r
    pf = r["per_frame"]
    assert len(pf) == 5, pf
    assert pf[4]["found"] is False, f"离群帧应被剔除，实际 {pf[4]}"
    assert pf[4].get("note") == "position-outlier", pf[4]
    for i in range(4):
        assert pf[i]["found"] is True, (i, pf[i])
    # 4 帧一致 → 带落在 228/270≈0.844 附近（含 pad 会略早）
    assert 0.78 < r["band_y_ratio"] < 0.86, r


def test_band_rows_rejects_bottom_pollution():
    # 近底守卫（2026-09-19 收尾）：白物污染探到 0.94h~0.99h 时，绝不产出带底 > 0.93h 的带。
    # 少帅第8集 t165/166/625.5/626s 实测：亮场景/白物「伪字幕带」底探到 0.944h~0.967h，
    # 比真字幕（~0.90h）更低更靠下，会被「取最长段」选中把带子拉低拉高。守卫保证
    # 任何被接受的带，其带底都不越过 0.93h（251px @270h）；贴底白物要么被剔除、要么整帧弃用。
    w, h = 480, 270
    # 真字幕（0.81h~0.89h）+ 紧贴其下的文字状白物污染（探到 0.97h）
    im = Image.new("RGB", (w, h), (30, 40, 60))
    d = ImageDraw.Draw(im)
    x = int(w * 0.18)
    while x < w * 0.82:
        d.rectangle([x, 218, x + 10, 238], fill=(255, 255, 255))   # 真字幕 218~238
        x += 24
    x = int(w * 0.20)
    while x < w * 0.80:
        d.rectangle([x, 241, x + 8, 262], fill=(255, 255, 255))    # 污染 241~262（游程短，过②③判据）
        x += 20
    b = subtitle_band._band_rows(im.convert("L"), w, h)
    # 要么整帧弃用（污染与真字幕纠缠，最长段贴底被剔除后无候选），要么带底不越 0.93h
    assert b is None or b[1] <= h * 0.93, b


_TESTS = [
    test_detect_finds_white_text_band,
    test_detect_clean_frame_returns_not_found,
    test_detect_requires_two_hits,
    test_detect_10frames_needs_three_hits,
    test_detect_ignores_oversized_band,
    test_detect_pads_band_slightly,
    test_band_ratio_independent_of_resolution,
    test_band_rows_rejects_bright_spill,
    test_band_rows_keeps_short_band_touching_scan_top,
    test_detect_covers_varying_subtitle_position,
    test_detect_keeps_tight_band_when_position_fixed,
    test_mark_matches_pipeline,
    test_per_frame_empty_when_not_found,
    test_per_frame_tracks_each_scene,
    test_band_rows_rejects_bottom_pollution,
    test_bottom_anchor_drops_outlier_band,
    test_bottom_anchor_keeps_legit_two_cluster,
]

if __name__ == "__main__":
    failed = 0
    for t in _TESTS:
        try:
            t()
            print(f"  ✓ {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  ✗ {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  ✗ {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(_TESTS) - failed}/{len(_TESTS)} 通过")
    raise SystemExit(1 if failed else 0)
