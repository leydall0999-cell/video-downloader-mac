# -*- coding: utf-8 -*-
"""server/story_vision 的「声音」补充：把视频音轨转成带时间轴的台词。

2026-12-14 用户要求「台词 + 画面双信号配画面」。画面由 story_vision 负责，
本模块只做一件事：把每条素材的对白转写成 [(start, end, text)]，落盘缓存，
配画面时按时间窗附到候选帧上，让文本模型同时看「画面描述」和「此刻在说什么」。

设计原则（都是实测踩出来的，别改回去）：
1. 🔴 绝不让语音识别失败阻断出片：任何环节异常都返回 {}，调用方退回纯画面。
2. 🔴🔴 转写必须放在**独立子进程**（processes=True）：2026-12-14 实测 8GB 机器上
   即便只 2 路并发、且长音频已切 15 分钟块，faster_whisper/ctranslate2 仍会把
   后端子进程整个打死（日志停在 "Processing audio with duration 15:00"，
   UI 报「未知原因」）。子进程崩了只是这一条没台词，后端和出片都还活着。
3. 权重本地优先（打包版不随包预置，省 141MB）：环境变量 COMMENTARY_MODEL_DIR →
   本机 commentary 源仓 models/whisper-base → 打包内 commentary/models → HF 缓存 →
   最后交给 faster_whisper 按 "base" 名自行下载（首次需联网，之后离线可用）。
4. 缓存键 = 视频绝对路径 + size + mtime + 版本，与画面索引缓存分开，互不干扰。
5. 长音频切 15 分钟块逐块转，单块解码内存封顶；半截缓存标 complete=False，
   不会被下一次当成完整台词。VAD 保持关闭（实测 True 在配乐段会把台词全滤掉）。
"""
import hashlib
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed

CACHE_DIR = os.path.join(os.path.expanduser("~"), ".video-downloader", "story_asr")
INDEX_VERSION = "2"          # 2026-12-14 分块+complete 标记，旧缓存全部失效重转
MODEL_SIZE = "base"          # faster-whisper base，实测 10~20 倍速，中文事件级关键词够用
_WINDOW = 16.0               # 候选帧附台词时，向前/向后各取多少秒（对齐画面时间点）
CHUNK_SECONDS = 900.0
CHUNK_OVERLAP = 2.0
_TRANSCRIBE_LOCK = threading.Lock()   # 同一进程内绝不并发调用同一个模型
_log = logging.getLogger("vdl")


def _run(args, timeout=120):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def resolve_model() -> str:
    """解析 faster-whisper 权重路径；找不到就返回模型名 "base" 交给它自行下载/用缓存。"""
    explicit = (os.environ.get("COMMENTARY_MODEL_DIR") or "").strip()
    if explicit and os.path.isdir(explicit):
        return explicit
    home = os.path.expanduser("~")
    cands = [
        os.path.join(home, "WorkBuddy", "问问题", "commentary-pipeline", "models",
                     "whisper-" + MODEL_SIZE),
        os.path.join(home, "WorkBuddy", "commentary-pipeline", "models",
                     "whisper-" + MODEL_SIZE),
        os.path.join(home, ".video-downloader", "models", "whisper-" + MODEL_SIZE),
    ]
    for env in ("RESOURCE_PATH",):
        base = os.environ.get(env, "").strip()
        if base:
            cands.append(os.path.join(base, "commentary", "models", "whisper-" + MODEL_SIZE))
    try:
        import app as _app  # noqa: PLC0415 打包版可从 app 拿到资源根
        root = getattr(_app, "APP_RESOURCE_DIR", "") or os.path.dirname(
            getattr(_app, "FFMPEG_BIN", "") or "")
        if root:
            cands.append(os.path.join(root, "commentary", "models", "whisper-" + MODEL_SIZE))
            cands.append(os.path.join(os.path.dirname(root), "commentary", "models",
                                      "whisper-" + MODEL_SIZE))
    except Exception:  # noqa: BLE001 - 独立测试时没有 app，忽略
        pass
    for c in cands:
        if os.path.isdir(c) and os.path.isfile(os.path.join(c, "model.bin")):
            return c
    snap_root = os.path.join(home, ".cache", "huggingface", "hub",
                             "models--Systran--faster-whisper-" + MODEL_SIZE, "snapshots")
    if os.path.isdir(snap_root):
        try:
            for d in os.listdir(snap_root):
                p = os.path.join(snap_root, d)
                if os.path.isfile(os.path.join(p, "model.bin")) or \
                        os.path.isfile(os.path.join(p, "model.int8.bin")):
                    return p
        except Exception:  # noqa: BLE001
            pass
    return MODEL_SIZE


def _cache_key(video: str) -> str:
    try:
        st = os.stat(video)
        raw = "%s|%d|%d|%s" % (os.path.abspath(video), st.st_size,
                               int(st.st_mtime), INDEX_VERSION)
    except Exception:
        raw = "%s|%s" % (video, INDEX_VERSION)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def load_dialogue(video: str) -> list:
    """读缓存台词；没有/损坏/只写了一半返回空列表。"""
    try:
        p = os.path.join(CACHE_DIR, _cache_key(video) + ".json")
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh) or {}
        if not d.get("complete", True):
            return []
        return [[float(s), float(e), str(t)] for s, e, t in (d.get("lines") or [])]
    except Exception:  # noqa: BLE001
        return []


def _save_dialogue(video: str, lines: list, complete: bool = True) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        p = os.path.join(CACHE_DIR, _cache_key(video) + ".json")
        payload = {"video": os.path.basename(video), "lines": lines,
                   "complete": bool(complete), "built_at": int(time.time())}
        with open(p + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(p + ".tmp", p)
    except Exception:  # noqa: BLE001
        pass


def _extract_audio(video: str, wav: str, ffmpeg_bin: str) -> bool:
    """16k 单声道 wav，faster-whisper 标准输入。"""
    try:
        r = _run([ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                  "-i", video, "-vn", "-ac", "1", "-ar", "16000", wav], timeout=300)
        return r.returncode == 0 and os.path.isfile(wav) and os.path.getsize(wav) > 0
    except Exception:  # noqa: BLE001
        return False


def _model_holder():
    """进程内复用一个 WhisperModel 实例（子进程各自独立加载）。"""
    if getattr(_model_holder, "model", None) is None:
        try:
            from faster_whisper import WhisperModel  # noqa: PLC0415
            _model_holder.model = WhisperModel(resolve_model(), device="cpu",
                                               compute_type="int8")
        except Exception:  # noqa: BLE001
            _model_holder.model = False
    return _model_holder.model or None


def _safe_workers(requested: int = 4, processes: bool = False) -> int:
    """并发上限按物理内存定：8GB 机子进程模式只开 1 路，线程模式最多 3 路。"""
    try:
        r = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True,
                           text=True, timeout=3)
        mem_gb = int((r.stdout or "0").strip()) / float(1024 ** 3)
    except Exception:  # noqa: BLE001
        mem_gb = 8.0
    if mem_gb <= 10.0:
        cap = 1 if processes else 3
    else:
        cap = 4
    try:
        want = int(requested or 4)
    except (TypeError, ValueError):
        want = 4
    return max(1, min(cap, want))


def _transcribe(model, path: str, offset: float = 0.0, min_start=None) -> list:
    """转一段 wav；offset 平移时间轴，min_start 丢掉块间重叠区重复台词。"""
    lines = []
    # 🔴 同一个进程里同一时刻只允许一个 transcribe：实测并发会原生崩溃。
    with _TRANSCRIBE_LOCK:
        segments, _info = model.transcribe(path, language="zh", beam_size=1,
                                          vad_filter=False)
        for s in segments:
            txt = (s.text or "").strip()
            if not txt:
                continue
            st = round(float(s.start) + offset, 2)
            if min_start is not None and st < min_start:
                continue
            lines.append([st, round(float(s.end) + offset, 2), txt])
    return lines


def _chunk_wav(src_wav: str, dst_wav: str, lo: float, hi: float) -> bool:
    """按秒切一块 16k 单声道 wav，避免把 47 分钟整段喂给模型。"""
    try:
        with wave.open(src_wav, "rb") as src, wave.open(dst_wav, "wb") as dst:
            rate = src.getframerate() or 16000
            dst.setnchannels(src.getnchannels())
            dst.setsampwidth(src.getsampwidth())
            dst.setframerate(rate)
            src.setpos(int(lo * rate))
            dst.writeframes(src.readframes(int(max(0.0, hi - lo) * rate)))
        return os.path.getsize(dst_wav) > 44
    except Exception:  # noqa: BLE001
        return False


def _one_video(video: str, ffmpeg_bin: str) -> list:
    """转一条素材（可在子进程里跑）；任何异常都只让这条返回空。"""
    model = _model_holder()
    if model is None or not ffmpeg_bin:
        return []
    tmp = tempfile.mkdtemp(prefix="story_asr_")
    wav = os.path.join(tmp, "audio.wav")
    try:
        if not _extract_audio(video, wav, ffmpeg_bin):
            return []
        with wave.open(wav, "rb") as wf:
            dur = wf.getnframes() / float(wf.getframerate() or 16000)
        lines = []
        if dur > CHUNK_SECONDS + CHUNK_OVERLAP:
            start = 0.0
            while start < dur:
                end = min(dur, start + CHUNK_SECONDS)
                lo = max(0.0, start - (CHUNK_OVERLAP if start else 0.0))
                part = os.path.join(tmp, "chunk_%d.wav" % int(start))
                if not _chunk_wav(wav, part, lo, end):
                    break
                lines.extend(_transcribe(model, part, offset=lo,
                                         min_start=start if start else None))
                _save_dialogue(video, lines, complete=False)
                start = end
        else:
            lines = _transcribe(model, wav)
        if lines:
            _save_dialogue(video, lines)
        return lines
    except Exception as e:  # noqa: BLE001
        _log.warning("story_asr 转写失败 %s: %s", os.path.basename(video), e)
        return []
    finally:
        try:
            for f in os.listdir(tmp):
                os.remove(os.path.join(tmp, f))
            os.rmdir(tmp)
        except Exception:  # noqa: BLE001
            pass


def ensure_dialogues(videos: list, ffmpeg_bin: str, force: bool = False,
                     progress=None, workers: int = 4, processes: bool = False) -> dict:
    """给多条素材转台词，返回 {video: [[start, end, text], ...]}。

    processes=True：每条素材丢独立子进程，崩了只丢这一条，后端绝不陪葬。
    processes=False：线程版（测试/无多进程环境），同进程内 transcribe 全局串行。
    """
    out, todo = {}, []
    for v in videos:
        if not force:
            hit = load_dialogue(v)
            if hit:
                out[v] = hit
                continue
        todo.append(v)
    total = len(videos)
    done_n = [len(out)]
    lock = threading.Lock()

    def _bump(title=""):
        with lock:
            done_n[0] += 1
            if progress:
                try:
                    progress(done_n[0], total, title or "")
                except Exception:  # noqa: BLE001
                    pass

    if not todo:
        if progress:
            try:
                progress(total, total, "")
            except Exception:  # noqa: BLE001
                pass
        return out

    wk = _safe_workers(workers, processes=processes)
    if processes:
        try:
            import multiprocessing as mp
            from concurrent.futures import ProcessPoolExecutor
            ctx = mp.get_context("spawn")
            with ProcessPoolExecutor(max_workers=wk, mp_context=ctx) as ex:
                futs = {ex.submit(_one_video, v, ffmpeg_bin): v for v in todo}
                for fu in as_completed(futs):
                    v = futs[fu]
                    try:
                        out[v] = fu.result() or []
                    except Exception as e:  # noqa: BLE001
                        _log.warning("story_asr 子进程失败 %s: %r",
                                     os.path.basename(v), e)
                        out[v] = []
                    _bump(os.path.basename(v))
            return out
        except Exception as e:  # noqa: BLE001
            # 子进程池整体失败：绝不退回同进程重跑（那正是把后端打死的路径）。
            _log.warning("story_asr 子进程池不可用，本次放弃台词: %s", e)
            for v in todo:
                if v not in out:
                    out[v] = []
                    _bump(os.path.basename(v))
            return out

    if not ffmpeg_bin:
        for v in todo:
            out[v] = []
            _bump(os.path.basename(v))
        return out
    model = _model_holder()
    if model is None:
        for v in todo:
            out[v] = []
            _bump(os.path.basename(v))
        return out
    with ThreadPoolExecutor(max_workers=min(2, wk)) as ex:
        futs = {ex.submit(_one_video, v, ffmpeg_bin): v for v in todo}
        for fu in as_completed(futs):
            v = futs[fu]
            try:
                out[v] = fu.result() or []
            except Exception:  # noqa: BLE001
                out[v] = []
            _bump(os.path.basename(v))
    return out


def dialogue_window(dialogues: dict, video: str, t: float,
                    window: float = _WINDOW, limit: int = 4) -> str:
    """取视频 v 在时间点 t 前后 window 秒内的台词，拼成给模型看的一小段文本。"""
    lines = dialogues.get(video) or []
    if not lines:
        return ""
    lo, hi = float(t) - window, float(t) + window
    picked = []
    for s, e, txt in lines:
        if float(e) >= lo and float(s) <= hi and (s, e, txt) not in picked:
            picked.append((s, e, txt))
    picked = picked[-limit:]
    return "；".join(txt[:40] for _s, _e, txt in picked)
