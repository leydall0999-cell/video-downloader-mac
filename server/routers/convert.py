"""server/routers/convert.py — 由 server/app.py 按域抽取（Phase 1）。
handler 通过 `app.<name>` 访问共享内核（globals/helper/导入）。
所有 profile 均挂载，网页版行为零变化。app 端新功能只改本目录对应文件。
"""
import app
import json
import os
import shutil
import subprocess
import re
from codec_utils import h264_args
from fastapi import APIRouter
from .core import _device_of
from stats import record_event

router = APIRouter()

@router.post("/api/convert")
def create_convert(payload: app.ConvertRequest, request: app.Request) -> dict:
    app._check_rate_limit(request)
    # 🔴 2026-10-06 拆键：按 target 判类型（视频/音乐/图片各自独立额度）
    _ckey, _clabel = app.convert_quota_key(payload.target)
    _gate = app.app_compute_gate(request, _ckey, _clabel)   # 免费 5 次/日
    subscribed, free_used, free_daily = app._check_convert_quota(request)
    # 安全审计 P0-2：源任务必须属于当前用户（此前只传 device_id 且被忽略，等于无校验）
    task = app._require_owned_task(payload.task_id, request)
    if task.status != "completed" or not task.filepath or not task.filepath.exists():
        raise app.HTTPException(status_code=409, detail="原任务文件尚未准备好，无法转换")
    target = payload.target
    if target not in app.CONVERT_TARGETS:
        raise app.HTTPException(status_code=400, detail="不支持的目标格式")
    job_id = app.uuid.uuid4().hex[:12]
    ext = app.CONVERT_EXT[target]
    out_path = app.CONVERT_DIR / f"{task.id}_conv_{job_id}.{ext}"
    with app.CONVERT_LOCK:
        app.CONVERT_JOBS[job_id] = {
            "status": "running",
            "out_path": str(out_path),
            "error": "",
            "filename": out_path.name,
            "device_id": _device_of(request),   # 设备隔离：转换文件仅创建者可见
        }
    app.executor.submit(app._run_convert, job_id, str(task.filepath), target, payload.resolution or "original")
    app.app_compute_count(request, _gate)           # 任务成功创建才计费
    record_event("convert", {"target": target})
    return {
        "job_id": job_id,
        "status": "running",
        "quota": {"subscribed": subscribed, "free_used": free_used, "free_daily": free_daily},
    }

@router.get("/api/convert/{job_id}")
def convert_status(job_id: str, request: app.Request) -> dict:
    job = app.CONVERT_JOBS.get(job_id)
    if not job:
        raise app.HTTPException(status_code=404, detail="转换任务不存在")
    # 设备隔离：job 记录归属时校验（历史无归属 job 兼容可见）
    if job.get("device_id") and job["device_id"] != _device_of(request):
        raise app.HTTPException(status_code=404, detail="转换任务不存在")
    return {"status": job["status"], "error": job.get("error", ""),
            "filename": job.get("filename", ""), "library_id": job.get("library_id", ""),
            "progress": job.get("progress", 0), "stage": job.get("stage", "")}

@router.get("/api/convert/{job_id}/file")
def convert_file(job_id: str, request: app.Request) -> app.FileResponse:
    job = app.CONVERT_JOBS.get(job_id)
    if not job:
        raise app.HTTPException(status_code=404, detail="转换任务不存在")
    # 设备隔离：转换文件仅创建者可下载（query device=，<a href> 无法带 header）
    if job.get("device_id") and job["device_id"] != _device_of(request):
        raise app.HTTPException(status_code=404, detail="转换任务不存在")
    if job["status"] != "completed":
        raise app.HTTPException(status_code=409, detail="转换尚未完成")
    out = app.Path(job["out_path"])
    if not out.exists():
        raise app.HTTPException(status_code=410, detail="转换文件已清理")
    # 下载文件名带参数前缀 `[格式]原名.ext`，与前端 download 属性一致；
    # 否则 FileResponse 的 Content-Disposition 会覆盖浏览器 <a download>，保存成 up_conv_xxx.mp4
    target = job.get("target", "")
    src_name = job.get("src_name", "")
    if target and src_name:
        dl_name = f"[{target.upper()}]{app.Path(src_name).stem}{out.suffix}"
    else:
        dl_name = out.name
    return app.FileResponse(path=str(out), filename=dl_name, media_type="application/octet-stream")


@router.post("/api/upload-convert")
def create_upload_convert(
    file: app.UploadFile = app._FastAPIFile(...),
    target: str = app.Form("mp4"),
    resolution: str = app.Form("original"),
    bitrate: str = app.Form(""),
    audio: bool = app.Form(True),
    audio_bitrate: str = app.Form(""),
    rotate: int = app.Form(0),
    remux: bool = app.Form(False),
    to_library: bool = app.Form(False),
    image_quality: int = app.Form(0),
    resize: int = app.Form(0),
    flatten_alpha: bool = app.Form(True),
    is_image: bool = app.Form(False),
    request: app.Request = None,
) -> dict:
    """上传本地视频 → 直接转码（复用 ffmpeg 管线），无需先下载。
    参数：target 目标格式、resolution 分辨率、bitrate 视频码率、audio 是否保留音轨、
    rotate 竖屏旋转(0/90/180/270)、remux 仅换容器无损、to_library 完成后存入媒体库。
    图片目标（png/jpg/webp/bmp/tiff）另用 image_quality/resize/flatten_alpha。
    """
    app._check_rate_limit(request)
    _ckey, _clabel = app.convert_quota_key(target)
    _gate = app.app_compute_gate(request, _ckey, _clabel)   # 免费 5 次/日
    subscribed, free_used, free_daily = app._check_convert_quota(request)
    if target not in app.CONVERT_TARGETS:
        raise app.HTTPException(status_code=400, detail="不支持的目标格式")
    suffix = app.Path(file.filename or "upload.mp4").suffix.lower() or ".mp4"
    if (suffix not in app.UPLOAD_VIDEO_EXTS and suffix not in app.UPLOAD_AUDIO_EXTS
            and suffix not in app.UPLOAD_IMAGE_EXTS):
        raise app.HTTPException(status_code=409, detail="请上传视频、音频或图片文件")
    # 流式落盘并限制大小
    save_path = app.UPLOAD_TMP / f"up_{app.uuid.uuid4().hex[:12]}{suffix}"
    written = 0
    try:
        with save_path.open("wb") as fh:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > app.UPLOAD_MAX_BYTES:
                    fh.close()
                    save_path.unlink(missing_ok=True)
                    raise app.HTTPException(status_code=413, detail="文件超过上传大小上限")
                fh.write(chunk)
    except app.HTTPException:
        raise
    except Exception as e:
        save_path.unlink(missing_ok=True)
        raise app.HTTPException(status_code=500, detail=f"保存上传文件失败：{e}")
    finally:
        file.file.close()

    ext = app.CONVERT_EXT[target]
    job_id = app.uuid.uuid4().hex[:12]
    out_path = app.CONVERT_DIR / f"up_conv_{job_id}.{ext}"
    with app.CONVERT_LOCK:
        app.CONVERT_JOBS[job_id] = {
            "status": "running",
            "out_path": str(out_path),
            "error": "",
            "filename": out_path.name,
            "src_name": file.filename or "",   # 原始上传文件名（媒体库命名用）
            "target": target,                  # 目标格式（下载文件名 [格式]原名.ext 用）
            "stage": "排队中",
            "to_library": to_library,
            "library_id": "",
            "device_id": _device_of(request),   # 设备隔离：上传转换文件仅创建者可见
        }
    app.executor.submit(app._run_convert, job_id, str(save_path), target,
                        resolution, bitrate, audio, rotate, remux, src_is_temp=True,
                        audio_bitrate=audio_bitrate, image_quality=image_quality,
                        resize=resize, flatten_alpha=flatten_alpha, is_image=is_image)
    app.app_compute_count(request, _gate)           # 任务成功创建才计费
    return {
        "job_id": job_id,
        "status": "running",
        "target": target,
        "filename": out_path.name,
        "quota": {"subscribed": subscribed, "free_used": free_used, "free_daily": free_daily},
    }


# ---- 分片上传（大文件提速）：前端 32MB/片 × 4 并发 → /api/upload-chunk → finish 合并转码 ----
_UPLOAD_ID_RE = app.re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _upload_parts(upload_id: str):
    return sorted(app.UPLOAD_TMP.glob(f"up_{upload_id}.p*"))


def _submit_convert_job(save_path, target, resolution, bitrate, audio, rotate, remux,
                        to_library, device_id, src_name="", src_is_temp=True,
                        audio_bitrate: str = "", image_quality: int = 0,
                        resize: int = 0, flatten_alpha: bool = True,
                        is_image: bool = False, request=None) -> tuple:
    """落盘完成后的公共收尾：登记 job + 提交线程池转码（整传/分片 finish 共用）。
    request 传入时执行本地算力账号级配额（免费 5 次/日，超限 402）。"""
    if request is not None:
        # is_image 已由调用方确认源是图片 ⇒ 直接判为图片额度
        _ckey, _clabel = app.convert_quota_key(target, is_image=bool(is_image))
        _gate = app.app_compute_gate(request, _ckey, _clabel)
    ext = app.CONVERT_EXT[target]
    job_id = app.uuid.uuid4().hex[:12]
    out_path = app.CONVERT_DIR / f"up_conv_{job_id}.{ext}"
    with app.CONVERT_LOCK:
        app.CONVERT_JOBS[job_id] = {
            "status": "running",
            "out_path": str(out_path),
            "src_path": str(save_path),   # 源文件路径（/api/convert/reconvert 用；桌面端 src_is_temp=True 转完即删）
            "error": "",
            "filename": out_path.name,
            "src_name": src_name,        # 原始上传文件名（用于媒体库命名 [格式]原名.ext）
            "target": target,            # 目标格式（下载文件名 [格式]原名.ext 用）
            "stage": "排队中",            # 前端据此显示「排队中…」（转码线程繁忙时）
            "to_library": to_library,
            "library_id": "",
            "device_id": device_id,   # 设备隔离：上传转换文件仅创建者可见
        }
    app.executor.submit(app._run_convert, job_id, str(save_path), target,
                        resolution, bitrate, audio, rotate, remux, src_is_temp=src_is_temp,
                        audio_bitrate=audio_bitrate, image_quality=image_quality,
                        resize=resize, flatten_alpha=flatten_alpha, is_image=is_image)
    if request is not None:
        app.app_compute_count(request, _gate)   # 任务成功创建才计费
    return job_id, out_path.name


class LocalConvertRequest(app.BaseModel):
    """桌面端本地文件直接转码请求。"""
    local_path: str
    target: str = "mp4"
    resolution: str = "original"
    bitrate: str = ""
    audio: bool = True
    audio_bitrate: str = ""
    rotate: int = 0
    remux: bool = False
    to_library: bool = False
    # 图片目标专用：质量档(0-100)、长边像素(0=原尺寸)、jpg/bmp 是否白底合成
    image_quality: int = 0
    resize: int = 0
    flatten_alpha: bool = True
    is_image: bool = False


def _resolve_safe_local_path(path: str) -> app.Path:
    """安全校验本地路径：必须存在、在用户目录下（/Users /home /Volumes C:\）。"""
    p = app.Path(path)
    if not p.is_file():
        raise app.HTTPException(status_code=400, detail=f"文件不存在或不是普通文件：{path}")
    try:
        resolved = p.resolve()
    except Exception:
        raise app.HTTPException(status_code=400, detail=f"无法解析路径：{path}")
    if not str(resolved).startswith(("/Users/", "/home/", "/Volumes/", "C:\\")):
        raise app.HTTPException(status_code=400, detail=f"路径不在用户目录下：{path}")
    return resolved


@router.post("/api/convert/local")
def convert_local_api(payload: LocalConvertRequest, request: app.Request) -> dict:
    """桌面版专用：直接接收本机绝对路径，跳过分片上传，本地读取后转码。"""
    app._check_rate_limit(request)
    subscribed, free_used, free_daily = app._check_convert_quota(request)
    if payload.target not in app.CONVERT_TARGETS:
        raise app.HTTPException(status_code=400, detail="不支持的目标格式")
    resolved = _resolve_safe_local_path(payload.local_path)
    suffix = resolved.suffix.lower() or ".mp4"
    if (suffix not in app.UPLOAD_VIDEO_EXTS and suffix not in app.UPLOAD_AUDIO_EXTS
            and suffix not in app.UPLOAD_IMAGE_EXTS):
        raise app.HTTPException(status_code=409, detail="请上传视频、音频或图片文件")
    job_id, filename = _submit_convert_job(
        str(resolved), payload.target, payload.resolution, payload.bitrate,
        payload.audio, payload.rotate, payload.remux, payload.to_library,
        _device_of(request), src_name=resolved.name, src_is_temp=False,
        audio_bitrate=payload.audio_bitrate, image_quality=payload.image_quality,
        resize=payload.resize, flatten_alpha=payload.flatten_alpha,
        is_image=payload.is_image, request=request,
    )
    return {
        "job_id": job_id,
        "status": "running",
        "target": payload.target,
        "filename": filename,
        "quota": {"subscribed": subscribed, "free_used": free_used, "free_daily": free_daily},
    }


@router.post("/api/upload-chunk")
def upload_chunk(
    upload_id: str = app.Form(...),
    index: int = app.Form(...),
    total: int = app.Form(...),
    file: app.UploadFile = app._FastAPIFile(...),
    request: app.Request = None,
) -> dict:
    """分片上传：单块（32MB）落盘 up_{id}.p{index}，支持并发。
    累计字节超 UPLOAD_MAX_BYTES 即 413 并清理该 upload 全部已传分片。

    注意：分片接口本身**不走**全局限流；finish/convert 等低频入口仍受限流保护，
    避免大文件几十个分片瞬间耗尽每小时 30 次的公共额度。"""
    if not _UPLOAD_ID_RE.match(upload_id) or total <= 0 or index < 0 or index >= total:
        raise app.HTTPException(status_code=400, detail="分片参数非法")
    part_path = app.UPLOAD_TMP / f"up_{upload_id}.p{index:04d}"
    written = 0
    try:
        with part_path.open("wb") as fh:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > app.UPLOAD_CHUNK_MAX:
                    fh.close()
                    part_path.unlink(missing_ok=True)
                    raise app.HTTPException(status_code=413, detail="单个分片超过大小上限")
                fh.write(chunk)
    finally:
        file.file.close()
    total_bytes = sum(p.stat().st_size for p in _upload_parts(upload_id))
    if total_bytes > app.UPLOAD_MAX_BYTES:
        for p in _upload_parts(upload_id):
            p.unlink(missing_ok=True)
        raise app.HTTPException(status_code=413, detail="文件超过上传大小上限")
    return {"ok": True, "received": written, "uploaded_bytes": total_bytes}


@router.post("/api/upload-chunk/abort")
def abort_upload_chunk(upload_id: str = app.Form(...), request: app.Request = None) -> dict:
    """取消分片上传：删除该 upload 已落盘的全部部分（前端删除上传中任务时调用）。
    正常路径 finish 已合并删除；此处兜底用户中途取消/删除，避免孤儿分片占磁盘。"""
    app._check_rate_limit(request)
    if not _UPLOAD_ID_RE.match(upload_id):
        raise app.HTTPException(status_code=400, detail="upload_id 非法")
    n = 0
    for p in _upload_parts(upload_id):
        try:
            p.unlink(missing_ok=True)
            n += 1
        except OSError:
            pass
    return {"ok": True, "removed": n}


@router.post("/api/upload-chunk/finish")
def finish_upload_chunk(
    upload_id: str = app.Form(...),
    total: int = app.Form(...),
    filename: str = app.Form("upload.mp4"),
    target: str = app.Form("mp4"),
    resolution: str = app.Form("original"),
    bitrate: str = app.Form(""),
    audio: bool = app.Form(True),
    audio_bitrate: str = app.Form(""),
    rotate: int = app.Form(0),
    remux: bool = app.Form(False),
    to_library: bool = app.Form(False),
    mode: str = app.Form("convert"),
    image_quality: int = app.Form(0),
    resize: int = app.Form(0),
    flatten_alpha: bool = app.Form(True),
    is_image: bool = app.Form(False),
    request: app.Request = None,
) -> dict:
    """分片上传收尾：校验分片齐全 → 顺序合并 → 精确校验总大小 → 提交转码 job。

    mode='store' 时仅把合并后的文件落地为「拼接素材」（不转码），供 /api/concat 使用。"""
    app._check_rate_limit(request)
    subscribed, free_used, free_daily = app._check_convert_quota(request)
    if not _UPLOAD_ID_RE.match(upload_id) or total <= 0:
        raise app.HTTPException(status_code=400, detail="分片参数非法")
    if target not in app.CONVERT_TARGETS:
        raise app.HTTPException(status_code=400, detail="不支持的目标格式")
    suffix = app.Path(filename or "upload.mp4").suffix.lower() or ".mp4"
    if (suffix not in app.UPLOAD_VIDEO_EXTS and suffix not in app.UPLOAD_AUDIO_EXTS
            and suffix not in app.UPLOAD_IMAGE_EXTS):
        raise app.HTTPException(status_code=409, detail="请上传视频、音频或图片文件")
    parts = _upload_parts(upload_id)
    if len(parts) != total:
        raise app.HTTPException(status_code=400, detail=f"分片不完整（{len(parts)}/{total}），请重试")
    save_path = app.UPLOAD_TMP / f"up_{app.uuid.uuid4().hex[:12]}{suffix}"
    written = 0
    try:
        with save_path.open("wb") as fh:
            for p in parts:
                written += p.stat().st_size
                if written > app.UPLOAD_MAX_BYTES:
                    raise app.HTTPException(status_code=413, detail="文件超过上传大小上限")
                with p.open("rb") as ph:
                    app.shutil.copyfileobj(ph, fh, 1024 * 1024)
                p.unlink(missing_ok=True)
    except app.HTTPException:
        save_path.unlink(missing_ok=True)
        for p in _upload_parts(upload_id):
            p.unlink(missing_ok=True)
        raise
    except Exception as e:
        save_path.unlink(missing_ok=True)
        for p in _upload_parts(upload_id):
            p.unlink(missing_ok=True)
        raise app.HTTPException(status_code=500, detail=f"合并上传文件失败：{e}")

    # mode='store'：仅落地为「拼接素材」，不转码（供 /api/concat 使用）
    if mode == "store":
        seg_id = app.uuid.uuid4().hex[:12]
        seg_name = f"seg_{seg_id}{suffix}"
        seg_path = app.UPLOAD_TMP / seg_name
        try:
            save_path.rename(seg_path)   # 同目录重命名，原子且快
        except Exception as e:
            raise app.HTTPException(status_code=500, detail=f"保存拼接素材失败：{e}")
        return {
            "ok": True, "mode": "store",
            "seg_id": seg_id, "seg_name": seg_name,
            "name": filename,
            "size": seg_path.stat().st_size,
        }

    job_id, out_name = _submit_convert_job(
        save_path, target, resolution, bitrate, audio, rotate, remux,
        to_library, _device_of(request), src_name=filename,
        audio_bitrate=audio_bitrate, image_quality=image_quality,
        resize=resize, flatten_alpha=flatten_alpha, is_image=is_image)
    return {
        "job_id": job_id,
        "status": "running",
        "target": target,
        "filename": out_name,
        "quota": {"subscribed": subscribed, "free_used": free_used, "free_daily": free_daily},
    }


@router.post("/api/convert/reconvert")
def reconvert_from_source(
    job_id: str = app.Form(...),
    target: str = app.Form("mp3"),
    audio_bitrate: str = app.Form(""),
    to_library: bool = app.Form(False),
    request: app.Request = None,
) -> dict:
    """复用已转码任务的源文件再次转码（免重传）。

    网页版 finish 保留源文件 2h（_cleanup_merged_upload_sources TTL）；桌面端
    src_is_temp=True 转完即删，本接口通常 410，前端自动回退重传/localPath 直转。
    设备隔离：仅创建者本人可重转。"""
    app._check_rate_limit(request)
    subscribed, free_used, free_daily = app._check_convert_quota(request)
    if target not in app.CONVERT_TARGETS:
        raise app.HTTPException(status_code=400, detail="不支持的目标格式")
    with app.CONVERT_LOCK:
        old = app.CONVERT_JOBS.get(job_id)
    if not old or old.get("device_id") != _device_of(request):
        raise app.HTTPException(status_code=404, detail="原任务不存在或已过期")
    src = old.get("src_path") or ""
    src_path = app.Path(src) if src else None
    if not src or not src_path.exists():
        raise app.HTTPException(status_code=410, detail="源文件已过期清理，请重新上传")
    new_job_id, out_name = _submit_convert_job(
        src_path, target, "original", "", True, 0, False,
        to_library, _device_of(request), src_name=old.get("src_name") or src_path.name,
        audio_bitrate=audio_bitrate, src_is_temp=True,   # 桌面端无 TTL 清理循环，转完即删防泄漏
        request=request)
    return {
        "job_id": new_job_id,
        "status": "running",
        "target": target,
        "filename": out_name,
        "quota": {"subscribed": subscribed, "free_used": free_used, "free_daily": free_daily},
    }


# ---- 视频/音频桥接（拼接合并）：无损优先，编码不一致时自动转码兜底 ----
# 前端先把每个片段经分片上传 + finish(mode=store) 落地为 seg_{id}.ext，
# 再提交本接口按列表顺序合并。复用 CONVERT_JOBS 进度与下载机制。
from pydantic import BaseModel

class ConcatRequest(BaseModel):
    segments: list          # 已落地素材文件名列表（seg_{id}.ext），按拼接顺序
    out_format: str = "mp4"
    out_name: str = "merged"
    to_library: bool = False
    audio_only: bool = False   # 前端提示：所有素材均为音频
    # 2026-12-05 裁剪：与 segments 等长的 [{start,end}]（秒，float；None/0=不裁）。
    # 合并前先按关键帧切出各段，再走原有无损/转码链路。
    trims: list = []


def _safe_out_name(name):
    """安全审计 2026-10-11（R-01）：净化用户可控的输出文件名。

    用户传入的 out_name 会被拼进 DOWNLOAD_DIR 下的落盘路径
    （见 _store_library），若含目录分隔符或 ".." 即可越界写。这里只保留
    最后一个路径分量，并剥离前导点/空白，防止路径穿越。
    """
    base = os.path.basename(str(name or "merged").replace("\\", "/")).strip()
    base = base.strip(". ") or "merged"
    return base or "merged"


def _ffprobe_bin():
    """解析 ffprobe 路径（app 未定义全局 FFPROBE_BIN，这里兜底探测）。"""
    ffmpeg = getattr(app, "FFMPEG_BIN", "") or ""
    if ffmpeg:
        cand = os.path.join(os.path.dirname(ffmpeg), "ffprobe")
        if os.path.exists(cand):
            return cand
    return shutil.which("ffprobe") or "ffprobe"


def _probe_streams(p):
    """用 ffprobe 探测单文件流类型/分辨率/时长。"""
    try:
        pp = subprocess.run([_ffprobe_bin(), "-v", "error",
                            "-show_entries", "stream=codec_type,width,height",
                            "-show_entries", "format=duration", "-of", "json", str(p)],
                           capture_output=True, text=True, timeout=30)
        d = json.loads(pp.stdout or "{}")
    except Exception:
        return {"has_video": False, "has_audio": False, "width": 0, "height": 0, "duration": 0.0}
    has_video = has_audio = False
    w = h = 0
    for s in d.get("streams", []):
        ct = s.get("codec_type")
        if ct == "video":
            has_video = True
            w = int(s.get("width") or 0) or w
            h = int(s.get("height") or 0) or h
        elif ct == "audio":
            has_audio = True
    dur = float((d.get("format") or {}).get("duration") or 0) or 0.0
    return {"has_video": has_video, "has_audio": has_audio, "width": w, "height": h, "duration": dur}


# 纯音频合并时的转码参数（按输出格式）
AUDIO_REENCODE = {
    "mp3":  ["-c:a", "libmp3lame", "-q:a", "4"],
    "m4a":  ["-c:a", "aac", "-b:a", "192k"],
    "wav":  ["-c:a", "pcm_s16le"],
    "flac": ["-c:a", "flac"],
    "aac":  ["-c:a", "aac", "-b:a", "192k"],
    "opus": ["-c:a", "libopus", "-b:a", "128k"],
    "wma":  ["-c:a", "wmav2", "-b:a", "192k"],
    "mp2":  ["-c:a", "mp2", "-b:a", "192k"],
}


def _trim_segment(src, dst, start, end):
    """按起止秒把 src 裁到 dst（2026-12-05 桥接裁剪）。

    先 `-ss` 输入侧快进 + `-c copy`（秒级、无损、不重编码）；
    容器关键帧对齐失败或产物异常时，退回重编码兜底（慢但一定能裁）。
    返回 True/False。end<=start 视为「裁到片尾」。
    """
    start = max(0.0, float(start or 0.0))
    end = float(end or 0.0)
    dur = (end - start) if end > start else 0.0
    base = [app.FFMPEG_BIN, "-y", "-ss", f"{start:.3f}", "-i", str(src)]
    if dur > 0:
        base += ["-t", f"{dur:.3f}"]
    # ① 无损快切（-c copy 只能从关键帧起切，所以必须校验误差）
    try:
        cmd = base + ["-c", "copy", "-avoid_negative_ts", "make_zero", str(dst)]
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if r.returncode == 0 and dst.exists() and dst.stat().st_size > 1024:
            # 🔴 2026-12-05 实测：3 秒素材裁 [1,2] 会得到 2.1 秒（关键帧在 0，copy 无法从 1s 起切）。
            #   用户要的是精确起止，所以这里比对实际时长，偏差 >0.35s 就退回重编码。
            # 目标时长：正常情况 = end-start；只给起点时 = 源时长-start
            if dur <= 0:
                _src_dur = float(_probe_streams(src).get("duration") or 0.0)
                want = max(0.0, _src_dur - start) if _src_dur > 0 else 0.0
            else:
                want = dur
            got = float(_probe_streams(dst).get("duration") or 0.0)
            if want > 0 and abs(got - want) <= 0.35:
                return True                      # 关键帧正好对齐/误差可接受
            dst.unlink(missing_ok=True)          # 否则丢弃这份不准的产物，走重编码
    except Exception:
        pass
    # ② 重编码兜底（先探测有没有视频轨，避免对纯音频套 -c:v）
    try:
        st = _probe_streams(src)
        if st.get("has_video"):
            vargs = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"]
        else:
            vargs = ["-vn"]
        aargs = ["-c:a", "aac", "-b:a", "192k"] if st.get("has_audio") else ["-an"]
        dst.unlink(missing_ok=True)
        cmd = base + vargs + aargs + [str(dst)]
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return r.returncode == 0 and dst.exists() and dst.stat().st_size > 1024
    except Exception:
        return False


def _run_concat(job_id, seg_names, out_format, out_name, device_id, to_library, audio_only=False, trims=None):
    """顺序合并多个片段。
    无损优先：编码/分辨率一致时走 concat demuxer -c copy；失败时回退 concat 滤镜重新编码，
    可处理编码/分辨率不一致、缺音轨、纯音频或音视频混合等情况。"""
    job = app.CONVERT_JOBS[job_id]
    ext = app.CONVERT_EXT.get(out_format, out_format)
    out_path = app.CONVERT_DIR / f"concat_{job_id}.{ext}"
    seg_paths = []
    for name in seg_names:
        p = app.UPLOAD_TMP / name
        if not p.exists():
            job["status"] = "failed"; job["error"] = f"素材缺失：{name}（可能已过期，请重新添加）"; return
        seg_paths.append(p)

    # ---- 裁剪预处理（2026-12-05）：与 segments 等长的 trims[{start,end}] ----
    # 只对「确实要裁」的段落生成临时文件，未裁的段原样复用，不影响无损合并。
    _trimmed = []
    try:
        if trims:
            job["stage"] = "裁剪中"
            for _i, _p in enumerate(list(seg_paths)):
                _t = trims[_i] if _i < len(trims) else None
                if not isinstance(_t, dict):
                    continue
                _s0 = float(_t.get("start") or 0.0)
                _e0 = float(_t.get("end") or 0.0)
                if _s0 <= 0.005 and _e0 <= 0:
                    continue            # 整段保留
                _dst = app.UPLOAD_TMP / f"trim_{job_id}_{_i}{_p.suffix}"
                if _trim_segment(_p, _dst, _s0, _e0):
                    seg_paths[_i] = _dst
                    _trimmed.append(_dst)
                else:
                    job["status"] = "failed"
                    job["error"] = f"第 {_i + 1} 个片段裁剪失败（文件可能损坏）"
                    for _x in _trimmed:
                        try:
                            _x.unlink(missing_ok=True)
                        except OSError:
                            pass
                    return
    except Exception as _te:
        job["status"] = "failed"; job["error"] = f"裁剪失败：{_te}"
        for _x in _trimmed:
            try:
                _x.unlink(missing_ok=True)
            except OSError:
                pass
        return

    # 预探测各段流类型与时长（裁剪后，进度按实际长度算）
    probes = [_probe_streams(p) for p in seg_paths]
    total_dur = sum(p["duration"] for p in probes) or 0.0
    has_any_video = any(p["has_video"] for p in probes)
    all_audio = bool(audio_only) or (not has_any_video)

    _re_out = re.compile(r"^out_time_us=(-?\d+)")

    def _track(proc):
        for line in proc.stdout:
            line = line.strip()
            m = _re_out.match(line)
            if m and total_dur > 0:
                cur = int(m.group(1)) / 1_000_000
                job["progress"] = int(min(99, max(0, cur / total_dur * 100)))

    def _store_library():
        if not to_library:
            return
        # 安全审计 2026-10-11（R-01）：落盘名 basename 兜底 + 落点 containment 校验，
        # 防止 un-sanitized 的 out_name 越界写（纵深防御，入口已净化一次）。
        _sn = os.path.basename(str(out_name or "merged")) or "merged"
        dest = app.DOWNLOAD_DIR / f"[{out_format.upper()}]{_sn}.{ext}"
        if app.DOWNLOAD_DIR.resolve() not in dest.resolve().parents:
            _sn = f"{_sn}_{app.uuid.uuid4().hex[:6]}"
            dest = app.DOWNLOAD_DIR / f"[{out_format.upper()}]{_sn}.{ext}"
        if dest.exists() and dest.resolve() != out_path.resolve():
            dest = app.DOWNLOAD_DIR / f"[{out_format.upper()}]{_sn}_{app.uuid.uuid4().hex[:6]}.{ext}"
        app.shutil.copy2(out_path, dest)

    # ---- 阶段1：无损合并 ----
    job["stage"] = "拼接中"; job["progress"] = 0
    list_path = app.UPLOAD_TMP / f"concat_{job_id}.txt"
    with list_path.open("w", encoding="utf-8") as fh:
        for p in seg_paths:
            fh.write(f"file '{p}'\n")
    copy_cmd = [app.FFMPEG_BIN, "-y", "-f", "concat", "-safe", "0", "-i", str(list_path),
                "-c", "copy", str(out_path)]
    proc = subprocess.Popen(copy_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            bufsize=0, text=True)
    _track(proc)
    proc.wait()
    list_path.unlink(missing_ok=True)
    if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
        for _x in _trimmed:
            try:
                _x.unlink(missing_ok=True)
            except OSError:
                pass
        job["status"] = "completed"; job["progress"] = 100
        _store_library()
        return

    # ---- 阶段2：重新编码兜底（处理编码/分辨率/缺流不一致）----
    out_path.unlink(missing_ok=True)
    try:
        if all_audio:
            n = len(seg_paths)
            ins = []
            for p in seg_paths:
                ins += ["-i", str(p)]
            filt = "".join(f"[{i}:a]" for i in range(n)) + f"concat=n={n}:v=0:a=1[a]"
            cmd = [app.FFMPEG_BIN, "-y"] + ins + ["-filter_complex", filt, "-map", "[a]"] \
                  + AUDIO_REENCODE.get(out_format, AUDIO_REENCODE["mp3"]) + [str(out_path)]
        else:
            n = len(seg_paths)
            max_w = max([p["width"] for p in probes if p["has_video"]] or [1280])
            max_h = max([p["height"] for p in probes if p["has_video"]] or [720])
            ins = []
            for p in seg_paths:
                ins += ["-i", str(p)]
            extra = []   # 补足缺失流的 lavfi 源（黑画面 / 静音）
            vrefs = []; arefs = []
            for k, p in enumerate(seg_paths):
                st = probes[k]
                if st["has_video"]:
                    vrefs.append(f"[{k}:v]")
                else:
                    dur = max(0.1, st["duration"] or 1)
                    extra += ["-f", "lavfi", "-i", f"color=c=black:s={max_w}x{max_h}:r=25:d={dur}"]
                    vrefs.append(f"[{n + len(extra) - 1}:v]")
                if st["has_audio"]:
                    arefs.append(f"[{k}:a]")
                else:
                    dur = max(0.1, st["duration"] or 1)
                    extra += ["-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate=44100:d={dur}"]
                    arefs.append(f"[{n + len(extra) - 1}:a]")
            pairs = "".join(vrefs[i] + arefs[i] for i in range(n))
            filt = pairs + f"concat=n={n}:v=1:a=1[v][a]"
            # 按输出容器选用对应编码（avi→libmp3lame / wmv→msmpeg4+wmav2 / mpeg→mpeg2video+mp2 / hevc→libx265）；
            # gif 不应走视频重编码兜底，退回 mp4 编码参数
            vparams = app.CONVERT_TARGETS.get(out_format, app.CONVERT_TARGETS["mp4"])
            if out_format == "gif":
                vparams = h264_args(app.FFMPEG_BIN, "balanced") + ["-c:a", "aac"]
            cmd = [app.FFMPEG_BIN, "-y"] + ins + extra + [
                "-filter_complex", filt, "-map", "[v]", "-map", "[a]",
                "-pix_fmt", "yuv420p"] + vparams + [str(out_path)]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                bufsize=0, text=True)
        _track(proc)
        proc.wait()
    except Exception as e:
        out_path.unlink(missing_ok=True)
        job["status"] = "failed"; job["error"] = f"拼接失败（转码兜底异常）：{e}"; return
    if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        out_path.unlink(missing_ok=True)
        for _x in _trimmed:
            try:
                _x.unlink(missing_ok=True)
            except OSError:
                pass
        job["status"] = "failed"
        job["error"] = "拼接失败：素材编码差异过大或文件损坏，请检查后重试"
        return
    for _x in _trimmed:
        try:
            _x.unlink(missing_ok=True)
        except OSError:
            pass
    job["status"] = "completed"; job["progress"] = 100
    _store_library()


def _create_concat_job(segs, out_format, out_name, to_library, audio_only, request, trims=None):
    """为 /api/concat 与 /api/concat/local 共用的 job 创建逻辑（含本地算力配额）。"""
    # 安全审计 2026-10-11（R-01）：out_name 用户可控且会用于落盘（写侧 path traversal）
    # 与前端展示，入口统一净化。
    out_name = _safe_out_name(out_name)
    # 🔴 2026-10-06 第二轮拆池：拼接是**独立功能**，不再按输出格式记到
    # convert_video / convert_audio（那会让「视频拼接」和「视频格式转换」共用一份，
    # 用户想拼 3 段视频就把格式转换的额度用光了）。音频拼接同理独立。
    # 判据：显式 audio_only，或输出格式是音频类 → 音频拼接；否则视频拼接。
    _ckey = "concat_audio" if (audio_only or str(out_format or "").lower().lstrip(".") in app._CONVERT_AUDIO_TARGETS) else "concat_video"
    _clabel = app._APP_COMPUTE_LABELS.get(_ckey, "拼接")
    _gate = app.app_compute_gate(request, _ckey, _clabel)   # 免费 5 次/日
    if len(segs) < 2:
        raise app.HTTPException(status_code=400, detail="至少需要 2 个片段")
    probes = [_probe_streams(p) for p in segs]
    all_audio = bool(audio_only) or (not any(p["has_video"] for p in probes))
    if all_audio and out_format not in AUDIO_REENCODE:
        out_format = "mp3"
    job_id = app.uuid.uuid4().hex[:12]
    ext = app.CONVERT_EXT.get(out_format, out_format)
    out_path = app.CONVERT_DIR / f"concat_{job_id}.{ext}"
    with app.CONVERT_LOCK:
        app.CONVERT_JOBS[job_id] = {
            "status": "running",
            "out_path": str(out_path),
            "error": "",
            "filename": out_path.name,
            "src_name": out_name or "merged",
            "target": out_format,
            "stage": "排队中",
            "to_library": to_library,
            "library_id": "",
            "device_id": _device_of(request),
            "audio": all_audio,
        }
    seg_names = [str(p) for p in segs]
    app.executor.submit(_run_concat, job_id, seg_names, out_format, out_name or "merged",
                        _device_of(request), to_library, all_audio, trims)
    return {"job_id": job_id, "status": "running"}


class ConcatProbeRequest(app.BaseModel):
    segments: list[str]
    local: bool = False          # True=segments 是本机绝对路径（桌面端免上传）


@router.post("/api/concat/probe")
def concat_probe_api(payload: ConcatProbeRequest, request: app.Request) -> dict:
    """桥接前探测各片段时长/流类型（2026-12-05 裁剪功能需要）。

    前端据此显示每段总时长、并在裁剪时校验起止范围；探测失败返回 duration=0，
    不阻断流程（用户仍可手动填写）。
    """
    app._check_rate_limit(request)
    out = []
    _up_root = app.UPLOAD_TMP.resolve()
    for name in (payload.segments or []):
        p = None
        try:
            if payload.local:
                cand = app.Path(str(name))
                p = cand.resolve() if cand.is_file() else None
            else:
                rp = (app.UPLOAD_TMP / str(name)).resolve()
                if rp != _up_root and _up_root in rp.parents and rp.is_file():
                    p = rp
        except Exception:
            p = None
        if not p:
            out.append({"duration": 0.0, "has_video": False, "has_audio": False, "ok": False})
            continue
        st = _probe_streams(p)
        out.append({
            "duration": round(float(st.get("duration") or 0.0), 3),
            "has_video": bool(st.get("has_video")),
            "has_audio": bool(st.get("has_audio")),
            "ok": float(st.get("duration") or 0.0) > 0,
        })
    return {"items": out}


@router.post("/api/concat")
def concat_api(payload: ConcatRequest, request: app.Request) -> dict:
    """视频/音频桥接：接收已落地的片段列表，按顺序合并为单个文件（无损优先，必要时转码兜底）。"""
    app._check_rate_limit(request)
    if payload.out_format not in app.CONVERT_TARGETS:
        raise app.HTTPException(status_code=400, detail="不支持的输出格式")
    segs = payload.segments or []
    seg_paths = []
    # 安全审计 2026-10-11（R-01）：segments 为用户可控文件名，resolve 后必须严格落在
    # UPLOAD_TMP 内，拒绝 "../" 穿越与绝对路径（原实现仅判 exists，可读任意文件）。
    _up_root = app.UPLOAD_TMP.resolve()
    for name in segs:
        try:
            rp = (app.UPLOAD_TMP / str(name)).resolve()
        except Exception:
            raise app.HTTPException(status_code=400, detail=f"素材路径非法：{name}")
        if rp != _up_root and _up_root not in rp.parents:
            raise app.HTTPException(status_code=400, detail=f"素材路径越界：{name}")
        if not rp.is_file():
            raise app.HTTPException(status_code=400, detail=f"素材不存在或已过期：{name}")
        seg_paths.append(rp)
    return _create_concat_job(seg_paths, payload.out_format, payload.out_name,
                                payload.to_library, payload.audio_only, request,
                                getattr(payload, "trims", None))


class LocalConcatRequest(app.BaseModel):
    segments: list[str]
    out_format: str = "mp4"
    out_name: str = "merged"
    to_library: bool = False
    audio_only: bool = False
    trims: list = []   # 同 ConcatRequest.trims


@router.post("/api/concat/local")
def concat_local_api(payload: LocalConcatRequest, request: app.Request) -> dict:
    """桌面版专用：直接接收本机绝对路径列表，跳过分片上传，本地读取后合并。"""
    app._check_rate_limit(request)
    if payload.out_format not in app.CONVERT_TARGETS:
        raise app.HTTPException(status_code=400, detail="不支持的输出格式")
    segs = payload.segments or []
    seg_paths = []
    for path in segs:
        p = app.Path(path)
        if not p.is_file():
            raise app.HTTPException(status_code=400, detail=f"文件不存在或不是普通文件：{path}")
        # 安全校验：拒绝明显可疑的路径（如系统根目录、父目录穿越）
        try:
            resolved = p.resolve()
        except Exception:
            raise app.HTTPException(status_code=400, detail=f"无法解析路径：{path}")
        # ⚠️ 2026-10-20 实测修复两处：
        #   ① Windows 前缀写字面量 `"C:\\\\"`（= C: + 两个反斜杠），而 str(Path) 是单反斜杠，
        #      于是**任何** Windows 本机路径都被判「不在用户目录下」→ 本机合并必定 400；
        #   ② 原来的 except Exception 把上面刚抛的 HTTPException 也吞了，
        #      真正的「路径不在用户目录下」被改写成「无法解析路径」，排障方向被带偏。
        if not str(resolved).startswith(("/Users/", "/home/", "/Volumes/", "C:\\")):
            raise app.HTTPException(status_code=400, detail=f"路径不在用户目录下：{path}")
        seg_paths.append(resolved)
    return _create_concat_job(seg_paths, payload.out_format, payload.out_name,
                              payload.to_library, payload.audio_only, request,
                              getattr(payload, "trims", None))
