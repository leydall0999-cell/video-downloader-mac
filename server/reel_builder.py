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
import shutil
import subprocess
import tempfile

from codec_utils import h264_args

FALLBACK_WH = (1920, 1080)
REEL_FPS = 30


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


def _run(cmd, timeout=1800):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def build_material_reel(videos: list, durs: list, out_path: str,
                        ffmpeg_bin: str, ffprobe_bin: str = "",
                        plan: list | None = None) -> str:
    """按 durs 把 videos 铺成一条素材带，返回 out_path。

    做法：先按 plan_segments 逐片段裁出（统一分辨率/帧率/编码），再无损 concat。
    分两步是因为 concat demuxer 要求各段参数完全一致，逐段重编码最稳。

    plan: 可选，外部算好的 [(素材下标, 起始秒, 取几秒), ...]。
          讲史「读懂画面」用它把每句旁白配到语义对得上的位置（story_vision）；
          为 None 时退回老行为（按顺序从头往后铺一次）。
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
    if plan is None:
        plan = plan_segments(src_durs, durs)      # 不够会在这里抛 InsufficientMaterial
    else:
        total = sum(float(x[2]) for x in plan)
        if total + 2.0 < sum(durs):
            # 语义计划没铺满旁白：按真实缺口报，交给上层补素材，别静默截尾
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
                      "-vf", "scale=%d:%d:force_original_aspect_ratio=decrease,"
                             "pad=%d:%d:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=%d"
                             % (w, h, w, h, REEL_FPS)]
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
