"""server/reel_builder.py — 把多段素材铺成一条「素材带」（2026-12-12）

为什么是「铺一条」而不是改渲染层：
出片管线只吃一条参考视频，并且按 script.json 里每段的 start/end 用
`-ss start -t dur -i video` 切画面（见 commentary-pipeline/scripts/edit_ffmpeg.py）。
只要素材带的时间轴和旁白时间轴一致，管线就会把第 i 段旁白自动配到第 i 段
素材上 —— 一行渲染代码都不用动。

🔴 2026-12-12 用户明确要求「不要重复画面」：
素材池按顺序**只从头往后用一次**，绝不循环回头。一段旁白跨两条素材边界时
自动切成两段接上（画面是连续的，不是重复的）。
素材总长不够就直接报错，让用户补素材，而不是偷偷循环把同一段画面放好几遍。

单独成模块的原因：`routers.story` 会 `import app`，而 app 又反向注册
routers.story，测试里直接导入会撞循环导入。这里只依赖标准库 + 外部 ffmpeg 路径。
"""
import os
import re
import json
import shutil
import subprocess
import tempfile
import hashlib

from codec_utils import h264_args

# 2026-12-22 片头过滤系数走服务端 tuning（拿不到用本地默认值，绝不阻断出片）
try:
    import tuning_cloud as _TC
except Exception:  # noqa: BLE001
    _TC = None

FALLBACK_WH = (1920, 1080)
REEL_FPS = 30

# ── 素材带「裁底去字幕」几何（2026-12-18 用户拍板：150px / 1.16× / 左右约 7% / 0 残留）──
# 讲史素材原字幕（画面内小字、底部黑边粗字）都压在画布底部 150px 内（实测对白字幕顶边
# y≥935/1080）。素材带统一裁掉底部 150px（按画布高 1080 折算）再等比放大铺回原画幅：
# 字幕直接不在画幅里，渲染端关闭羽化也绝不残留；代价是左右各裁约 7%（纯裁剪上限）。
# 之前用「fit+pad」会把 1920×1080 的集数上下各垫 36px 黑边，字幕跟着上移 36px 甚至
# 露出裁切线，所以这里统一改成 fill 居中裁切（不垫黑边），同一套纵向坐标对全剧成立。
REEL_CROP_BOTTOM_PX_1080 = 150.0


def reel_crop_geometry(w: int, h: int) -> tuple:
    """素材带裁底放大几何：返回 (vis_w, vis_h, x, y)。

    从归一化到 w×h 的画幅里，扣掉底部 150px（1080 高口径），居中取剩余区域；
    再把这块等比放大回 w×h，等价于整体等比放大 ≈1.16×、底边不出画。
    """
    w, h = int(w), int(h)
    cut = int(round(h * REEL_CROP_BOTTOM_PX_1080 / 1080.0))
    vis_h = max(2, h - cut)
    vis_h -= vis_h % 2
    vis_w = int(round(w * vis_h / float(h) / 2.0)) * 2
    vis_w = max(2, min(w, vis_w))
    x = max(0, (w - vis_w) // 2)
    return vis_w, vis_h, x, 0


def reel_clip_vf(w: int, h: int, fps: int = REEL_FPS) -> str:
    """单段素材铺进素材带的滤镜：fill 铺满 → 裁底 150px → 等比放大回原画幅。"""
    vw, vh, x, y = reel_crop_geometry(w, h)
    return (
        "scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,"
        "crop=%d:%d:%d:%d,scale=%d:%d:flags=lanczos,setsar=1,fps=%d"
        % (w, h, w, h, vw, vh, x, y, w, h, fps)
    )

# ── 静态强调图片（2026-12-17 用户「相关图片插几秒表示强调，漫画图也可以」）────
# 图片不是动态视频，不受「真人/动漫题材一致」限制；但只能当几秒强调，不能占满整段旁白。
# 做法是在缓存目录把每张图定格成一个 3 秒 mp4，再当普通素材交给 plan/selection，
# 这样语义配画面可以把它放在相关旁白处，干净利落地 3 秒后切回动态素材。
IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"})
EMPHASIS_SEC = 3.0
EMPHASIS_WH = (1280, 720)

# ── 片头自动跳过（2026-12-16 用户「片头不要加进去，素材要用正片」）────────────
# 讲史素材整部剧每集开头都有 1~2 分钟片头（书法大字/演职员表/片头曲）。素材带
# 若从第 0 秒切，每集片头都会被拼进去。检测法：片头曲结束后有一段明显静音/黑场，
# 取开头第一个「长静音」的结束时刻当正片起点。纯 ffmpeg、无依赖、带磁盘缓存。
# 复用解说模块同款思路（_ep_head_guard 的多信号取保守值），但这里只需静音一路
# 即可（实测该静音点 = 黑场点，稳定可靠）；检测不到返回 0（不跳过，绝不误伤正片）。
_INTRO_CACHE = os.path.expanduser("~/.vdl_reel_intro_cache.json")
_INTRO_SCAN_SEC = 180.0       # 只扫开头 3 分钟（国产剧片头都在这段内）
_INTRO_SILENCE_MIN = 2.5      # 静音≥2.5s 才算片头结束（片头曲→正片的停顿）
_INTRO_MAX_SEC = 300.0        # 片头再长也不跳超过 5 分钟（防误判长静音切掉正片）
if _TC:
    _INTRO_SCAN_SEC = _TC.get("_INTRO_SCAN_SEC", _INTRO_SCAN_SEC)
    _INTRO_SILENCE_MIN = _TC.get("_INTRO_SILENCE_MIN", _INTRO_SILENCE_MIN)
    _INTRO_MAX_SEC = _TC.get("_INTRO_MAX_SEC", _INTRO_MAX_SEC)


def _intro_skip_seconds(path, ffprobe_bin, ffmpeg_bin):
    """返回该素材开头应跳过的秒数（片头终点）；检测不到/失败返回 0。带缓存。"""
    if not ffmpeg_bin:
        return 0.0
    try:
        st = os.stat(path)
        key = hashlib.md5(
            f"{os.path.abspath(path)}|{st.st_size}|{int(st.st_mtime)}".encode("utf-8")
        ).hexdigest()
    except Exception:
        return 0.0
    cache = {}
    try:
        if os.path.exists(_INTRO_CACHE):
            with open(_INTRO_CACHE, encoding="utf-8") as f:
                cache = json.load(f) or {}
            if not isinstance(cache, dict):
                cache = {}
    except Exception:
        cache = {}
    if key in cache:
        try:
            return max(0.0, min(float(cache[key]), _INTRO_MAX_SEC))
        except Exception:
            pass
    skip = 0.0
    try:
        r = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-ss", "0", "-t", f"{_INTRO_SCAN_SEC:.0f}",
             "-i", path, "-af",
             f"silencedetect=noise=-32dB:d={_INTRO_SILENCE_MIN}", "-f", "null", "-"],
            capture_output=True, text=True, timeout=180,
        )
        # 第一个 silence_start 之后紧跟的 silence_end 即片头曲结束点。
        # 取 silence_end（宁可多让半秒，绝不露片头尾帧）。
        m = re.search(r"silence_end:\s*([0-9.]+)", r.stderr or "")
        if m:
            v = float(m.group(1))
            if 3.0 < v <= _INTRO_MAX_SEC:
                skip = round(v + 0.5, 2)
    except Exception:
        skip = 0.0
    try:
        cache[key] = round(skip, 2)
        if len(cache) > 500:
            for k in list(cache.keys())[:max(0, len(cache) - 500)]:
                cache.pop(k, None)
        tmp = _INTRO_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, _INTRO_CACHE)
    except Exception:
        pass
    if skip > 0:
        print(f"[片头跳过] {os.path.basename(path)}：开头跳过 {skip:.0f}s 正片起点", flush=True)
    return skip


class InsufficientMaterial(RuntimeError):
    """素材总长不够铺满旁白。上层据此给用户明确的「还差多少秒」提示。"""

    def __init__(self, need: float, have: float):
        self.need = need
        self.have = have
        super().__init__(
            "素材总长 %.1f 秒，铺不满 %.1f 秒旁白（还差 %.1f 秒）"
            % (have, need, max(0.0, need - have)))


def probe_size(path: str, ffprobe_bin: str = "") -> tuple:
    """取素材宽高（只用于定素材带画幅，失败回退 1920x1080）。"""
    if not ffprobe_bin:
        return FALLBACK_WH
    try:
        out = subprocess.run(
            [ffprobe_bin, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0:s=,", path],
            capture_output=True, text=True, timeout=20,
        ).stdout.strip()
        w, h = (int(x) for x in out.split(",")[:2])
        if w > 0 and h > 0:
            return w, h
    except Exception:
        pass
    return FALLBACK_WH


def probe_duration(path: str, ffprobe_bin: str = "") -> float:
    """素材时长（秒）。读不到返回 0，由调用方判为不可用。"""
    if not ffprobe_bin:
        return 0.0
    try:
        out = subprocess.run(
            [ffprobe_bin, "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=20,
        ).stdout.strip()
        return float(out or 0.0)
    except Exception:
        return 0.0


def is_image(path: str) -> bool:
    """路径是不是静态图片（讲史强调素材）。"""
    return os.path.splitext(str(path or ""))[1].lower() in IMAGE_EXTS


def is_image_clip(path: str) -> bool:
    """是不是本模块生成的强调图片定格片段（用于跳过台词转写等无关步骤）。"""
    return os.path.basename(str(path or "")).startswith("story_emphasis_")


def _emphasis_dir() -> str:
    d = os.path.expanduser("~/.video-downloader/story_emphasis")
    os.makedirs(d, exist_ok=True)
    return d


def image_clip_path(image: str, seconds: float = EMPHASIS_SEC) -> str:
    """图片 → 定格片段的稳定路径：源文件不变就复用，换图/改图自动失效。"""
    stat = os.stat(image)
    key = "%s|%d|%d|%.3f" % (
        os.path.abspath(image), stat.st_size, stat.st_mtime_ns, float(seconds))
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:18]
    return os.path.join(_emphasis_dir(), "story_emphasis_%s.mp4" % digest)


def ensure_image_clips(images: list, ffmpeg_bin: str,
                       seconds: float = EMPHASIS_SEC) -> list:
    """把静态图片转成几秒 mp4，返回可直接进素材带的视频路径列表。

    失败只跳过那张图，不阻断出片 —— 图片是强调点缀，不是主素材。
    """
    if not ffmpeg_bin or not images:
        return []
    out = []
    for raw in images:
        p = str(raw or "").strip()
        if not p or not is_image(p) or not os.path.isfile(p):
            continue
        if os.path.basename(p).startswith("._"):
            continue
        tmp = ""
        try:
            target = image_clip_path(p, seconds)
            if not os.path.isfile(target) or os.path.getsize(target) < 1024:
                cache = _emphasis_dir()
                fd, tmp = tempfile.mkstemp(prefix="story_emphasis_", suffix=".mp4", dir=cache)
                os.close(fd)
                w, h = EMPHASIS_WH
                w -= w % 2
                h -= h % 2
                enc = h264_args(ffmpeg_bin, "balanced", pix_fmt="yuv420p")
                r = _run([
                    ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                    "-loop", "1", "-framerate", str(REEL_FPS),
                    "-t", "%.3f" % float(seconds), "-i", p,
                    "-vf", "scale=%d:%d:force_original_aspect_ratio=decrease,"
                           "pad=%d:%d:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=%d"
                           % (w, h, w, h, REEL_FPS),
                ] + enc + ["-an", tmp])
                if r.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) < 1024:
                    raise RuntimeError((r.stderr or "")[-200:])
                os.replace(tmp, target)
            if target not in out:
                out.append(target)
        except Exception as e:  # noqa: BLE001 - 一张图失败不该毁掉整次出片
            try:
                if tmp and os.path.isfile(tmp):
                    os.unlink(tmp)
            except Exception:
                pass
            print("[强调图片] 跳过 %s：%s" % (os.path.basename(p), str(e)[:120]), flush=True)
    return out


def reel_durations(paras: list) -> list:
    """每段旁白估时（秒）。中文旁白实测约 5 字/秒，与 story_render 的 need 同源。"""
    return [max(1.0, len(re.sub(r"\s+", "", p)) / 5.0) for p in paras]


def plan_segments(src_durs: list, durs: list) -> list:
    """把旁白时间轴映射到素材池，返回 [(素材下标, 起始秒, 取几秒), ...]。

    每条素材只从头往后用一次，绝不回头 —— 这是「不要重复画面」的硬约束。
    一段旁白比当前素材剩余部分长时，自动跨到下一条素材接着取。
    素材不够铺满就抛 InsufficientMaterial（不循环、不凑合）。
    """
    plan = []
    idx = 0
    off = 0.0
    total_need = sum(durs)
    for need in durs:
        left = float(need)
        while left > 1e-6:
            if idx >= len(src_durs):
                raise InsufficientMaterial(total_need, sum(src_durs))
            room = float(src_durs[idx]) - off
            if room <= 1e-6:
                idx += 1
                off = 0.0
                continue
            take = min(left, room)
            plan.append((idx, off, take))
            off += take
            left -= take
            if off >= float(src_durs[idx]) - 1e-6:
                idx += 1
                off = 0.0
    return plan


def top_up_plan(plan: list, src_durs: list, need_total: float) -> list:
    """语义计划没铺满旁白时，用素材池里**尚未用过**的素材把缺口接着铺满。

    2026-12-14 用户明确要求：「相近的、差的画面也可以补上去」，不要再因为
    语义计划少铺几十秒就报「素材不够」拦住出片。做法是：先记下语义计划
    已经占用了每条素材的哪些时间段，再从没被占用的部分顺序取，直到铺满。

    - 优先用别的素材（整部剧 42 集，语义计划往往只点了 1~2 集，剩下的全能用）；
    - 同一条素材内部没用过的后半段也能用；
    - 只有素材池**真的一寸不剩**时，才返回原 plan 让上层报真缺口。
    """
    have = sum(float(x[2]) for x in plan)
    gap = float(need_total) - have
    if gap <= 2.0:
        return plan
    # 每条素材已被语义计划占用的区间
    used: dict = {}
    for idx, start, take in plan:
        i = int(idx)
        s, e = float(start), float(start) + float(take)
        used.setdefault(i, []).append((s, e))
    extra = []
    for i, total in enumerate(src_durs):
        if gap <= 0.05:
            break
        total = float(total)
        if total <= 0.5:
            continue
        spans = sorted(used.get(i, []))
        cursor = 0.0
        # 找这条素材里没被占用的空档
        for s, e in spans:
            if s - cursor > 0.5 and gap > 0.05:
                take = min(s - cursor, gap)
                extra.append((i, round(cursor, 3), round(take, 3)))
                gap -= take
            cursor = max(cursor, e)
        if cursor < total - 0.5 and gap > 0.05:
            take = min(total - cursor, gap)
            extra.append((i, round(cursor, 3), round(take, 3)))
            gap -= take
    return list(plan) + extra


def _log_plan_topup(plan: list, before: float, need: float) -> None:
    """把「相近素材补缺口」记进后端日志，便于用户核对用的哪条素材。"""
    try:
        import logging
        logging.getLogger("reel_builder").warning(
            "[reel] 语义画面没铺满，已用相近/未用素材补满：%.1fs → %.1fs（需 %.1fs），片段 %d",
            before, sum(float(x[2]) for x in plan), need, len(plan))
    except Exception:  # noqa: BLE001
        pass


def _run(cmd, timeout=1800):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def build_material_reel(videos: list, durs: list, out_path: str,
                        ffmpeg_bin: str, ffprobe_bin: str = "",
                        plan: list | None = None,
                        intro_sec: float = 0.0, outro_sec: float = 0.0) -> str:
    """按 durs 把 videos 铺成一条素材带，返回 out_path。

    做法：先按 plan_segments 逐片段裁出（统一分辨率/帧率/编码），再无损 concat。
    分两步是因为 concat demuxer 要求各段参数完全一致，逐段重编码最稳。

    plan: 可选，外部算好的 [(素材下标, 起始秒, 取几秒), ...]。
          讲史「读懂画面」用它把每句旁白配到语义对得上的位置（story_vision）；
          为 None 时退回老行为（按顺序从头往后铺一次）。
    intro_sec/outro_sec: 用户手填的片头/片尾跳过秒数（整部剧每集一致，填一次套全部）。
        >0 时覆盖自动静音检测，且同时压缩每条素材的可用时长（补位也不会落进片头片尾）。
        语义 plan 的帧已在索引层过滤过，这里主要管顺序拼接与补位。
    """
    if not videos or not durs:
        raise RuntimeError("没有可铺的素材")
    if not ffmpeg_bin:
        raise RuntimeError("找不到 ffmpeg")
    # ffprobe 拿不到就量不出素材时长 —— 必须在这里说清楚，否则下面会报成
    # 「读不到素材时长：xxx.mp4」，让人以为是素材文件坏了（打包版曾因此误判）。
    if not ffprobe_bin:
        raise RuntimeError("找不到 ffprobe（无法读取素材时长），请检查安装是否完整")
    src_durs = [probe_duration(v, ffprobe_bin) for v in videos]
    bad = [v for v, d in zip(videos, src_durs) if d <= 0.1]
    if bad:
        raise RuntimeError("读不到素材时长：%s" % os.path.basename(bad[0]))
    # 片头自动跳过：每条素材算出正片起点，规划用「可用时长」= 全长 - 跳过量，
    # 实际切片时把起点加回跳过量。plan=None 的顺序拼接和语义 plan 都走同一处。
    intro_skips = [_intro_skip_seconds(v, ffprobe_bin, ffmpeg_bin) for v in videos]
    _mi, _mo = max(0.0, float(intro_sec or 0.0)), max(0.0, float(outro_sec or 0.0))
    if _mi > 0:
        # 用户手填片头：覆盖自动检测，整部剧每条都套同样的跳过秒数。
        intro_skips = [_mi for _ in videos]
        print("[片头跳过] 用户手填：每条素材开头跳过 %.0fs" % _mi, flush=True)
    if any(s > 0 for s in intro_skips) or _mo > 0:
        usable_durs = [max(0.0, d - s - _mo)
                       for d, s in zip(src_durs, intro_skips)]
        print("[片头/片尾跳过] 已对素材跳过片头%.0fs/片尾%.0fs，正片可用时长已压缩"
              % (_mi, _mo), flush=True)
    else:
        usable_durs = list(src_durs)
    seq_plan = (plan is None)   # 顺序拼接的 start 是相对正片的，需叠加片头跳过；语义 plan 不动
    if plan is None:
        plan = plan_segments(usable_durs, durs)   # 不够会在这里抛 InsufficientMaterial
    else:
        total = sum(float(x[2]) for x in plan)
        if total + 2.0 < sum(durs):
            # 🔴 2026-12-14 用户要求：「相近画面也能补，作为候选，没有才补上」。
            #    语义计划挑不满时，不拦出片 —— 用素材池里没被用过的画面（相近场景）
            #    把缺口接着铺满。只有整池素材都用尽仍不够，才是真缺口。
            topped = top_up_plan(plan, usable_durs, sum(durs))
            if sum(float(x[2]) for x in topped) + 2.0 >= sum(durs):
                plan = topped
                _log_plan_topup(plan, total, sum(durs))
            else:
                # 素材池真的见底：报真缺口（此时多给它素材才能出片）
                raise InsufficientMaterial(sum(durs), total)
        for idx, start, take in plan:
            if idx < 0 or idx >= len(videos) or float(take) <= 0.05:
                raise RuntimeError("画面计划包含非法片段：%r" % ((idx, start, take),))
        # 相邻接续的片段合并（2026-12-14 整部剧）：整部剧出片时计划有几百段，
        # 每段单独裁一次要几百个 ffmpeg 进程；同一素材首尾相接的直接并成一段，
        # 画面完全一样、耗时和碎片都少一大截。
        merged = []
        for idx, start, take in plan:
            if merged:
                pi, ps, pt = merged[-1]
                if idx == pi and abs(float(start) - (float(ps) + float(pt))) < 0.35:
                    merged[-1] = (pi, ps, round(float(pt) + float(take), 3))
                    continue
            merged.append((idx, float(start), float(take)))
        plan = merged

    # 片头跳过落地：顺序拼接的 start 是「正片相对时间」，加回该素材片头终点变成
    # 文件绝对时间；语义 plan 的 start 本就是视觉选的绝对帧时间，保持不动。
    if seq_plan and any(s > 0 for s in intro_skips):
        plan = [(idx, round(float(start) + intro_skips[idx], 3), float(take))
                for idx, start, take in plan]

    w, h = probe_size(videos[0], ffprobe_bin)
    if w > 1920:                              # 宽上限 1920，等比缩，别把 4K 原样重编码
        h = int(round(h * 1920.0 / w))
        w = 1920
    w -= w % 2                                # yuv420p 要求偶数宽高
    h -= h % 2

    tmp = tempfile.mkdtemp(prefix="reel_parts_")
    try:
        # 🔴 不能写死 libx264：分发版 ffmpeg 是 LGPL 构建，**没有 libx264**
        #    （只有 h264_videotoolbox / libopenh264 / mpeg4）。写死 libx264 的后果是
        #    开发机（Homebrew ffmpeg）一切正常、装好的 App 里每段都编码失败，
        #    异常被上层静默吞掉后退回「单条均分」，用户看到的是
        #    「参考视频太短…请换更长的视频」—— 跟真实原因毫无关系的提示。
        #    codec_utils.h264_args 会按当前 ffmpeg 实际能力挑编码器（LGPL 安全）。
        enc = h264_args(ffmpeg_bin, "balanced", pix_fmt="yuv420p")
        parts = []
        for n, (idx, start, take) in enumerate(plan):
            part = os.path.join(tmp, "p%03d.mp4" % n)
            r = _run([ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                      "-ss", f"{start:.3f}", "-t", f"{take:.3f}", "-i", videos[idx],
                      "-vf", reel_clip_vf(w, h)]
                     + enc + ["-an", part])
            if r.returncode != 0 or not os.path.isfile(part):
                raise RuntimeError("裁片段失败（第 %d 段）：%s" % (n + 1, (r.stderr or "")[-300:]))
            parts.append(part)
        lst = os.path.join(tmp, "list.txt")
        with open(lst, "w", encoding="utf-8") as fh:
            for p in parts:
                fh.write("file '%s'\n" % p.replace("'", r"'\''"))
        r = _run([ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                  "-f", "concat", "-safe", "0", "-i", lst,
                  "-c", "copy", "-movflags", "+faststart", out_path])
        if r.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) < 1024:
            raise RuntimeError("素材带拼接失败：%s" % (r.stderr or "")[-400:])
        return out_path
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
