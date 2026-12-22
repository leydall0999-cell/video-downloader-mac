"""server/routers/system.py — 关于 / 版本 / 自动更新（/api/system/*）。

更新源：阿里云 VPS 静态目录（latest.json + VideoDownloader.app.zip），
由 build_mac.sh 在 VDL_PUBLISH_UPDATE=1 时 scp 上传。

- GET  /api/system/info   当前运行实例的版本（冻结于导入时）+ 平台 + 是否可更新
- GET  /api/system/latest 代理 VPS latest.json，并比出版本判断是否有更新
- POST /api/system/update 下载目标版本 zip → 校验 sha256 → 派生「脱离父进程」的
                          更新助手 → 返回 ok，由前端调用 quit_app() 退出；
                          助手等待主进程退出后 ditto 覆盖 /Applications 并重新 open。

macOS 自更新难点：运行中的 .app 不能覆盖自身。解法是用 start_new_session
派生的独立助手进程，主程序退出后由助手完成替换与重启。
"""
from __future__ import annotations

import logging
import os
import sys
import time
import uuid
import json
import hashlib
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Optional

import urllib.request
from fastapi import APIRouter, Body, HTTPException, Request

import atomic_io
import engine_idle

router = APIRouter()

# ---- 配置（可用环境变量覆盖，便于测试/换源） ----
# VPS 静态目录 /opt/vdl-update 经 nginx HTTPS 反代到 8765（2026-12-22 安全审计：
# 更新源默认改 HTTPS；仍允许 VDL_UPDATE_BASE_URL 覆盖，便于测试/换源）。
UPDATE_BASE_URL = os.environ.get("VDL_UPDATE_BASE_URL", "https://hanyuxz.top/updates").rstrip("/")
UPDATE_GUARD_SECONDS = int(os.environ.get("VDL_UPDATE_GUARD_SECONDS", "120"))
_DOWNLOAD_TIMEOUT = int(os.environ.get("VDL_UPDATE_DL_TIMEOUT", "1800"))

# ---- 更新清单签名（Ed25519，防「明文更新源被中间人替换」） --------------------
# 安全审计 P0-1（2026-10-11）：此前 latest.json 与安装包 sha256 都取自同一条未认证
# 通道，攻击者可在网络路径上同时替换清单与包，校验随之自洽 → 供应链 RCE。
# 现改为：发布侧用私钥对 latest.json 的**原始字节**签名，客户端用内置公钥验签；
# 只有验签通过的清单才允许使用其中的 url / sha256 / patch_sha256。
#   · 公钥：随包内置（下方常量），或经 VDL_UPDATE_PUBKEY 覆盖（换源/测试）。
#   · 私钥：仅存在于发布机，经 VDL_UPDATE_SIGNING_KEY 指向（见 tools/gen_update_signing_key.py）。
#   · 未配置公钥时默认**拒绝更新**（fail-closed），可用 VDL_UPDATE_ALLOW_UNSIGNED=1 临时放行。
UPDATE_MANIFEST_PUBKEY_B64 = (os.environ.get("VDL_UPDATE_PUBKEY") or "2EWZ3ZQFAdePJ28uGNcT9BxU/z8fefrrUW7kGVyE99A=").strip()
UPDATE_ALLOW_UNSIGNED = (os.environ.get("VDL_UPDATE_ALLOW_UNSIGNED", "").strip() == "1")
UPDATE_SIG_SUFFIX = ".sig"
# 可选：要求更新包由指定 Developer ID 团队签名 / 通过公证（配合已验签清单形成纵深防御）。
UPDATE_EXPECT_TEAM_ID = (os.environ.get("VDL_UPDATE_EXPECT_TEAM_ID") or "").strip()
UPDATE_REQUIRE_NOTARIZATION = (os.environ.get("VDL_UPDATE_REQUIRE_NOTARIZATION", "").strip() == "1")

_logger = logging.getLogger("vdl.update")
if UPDATE_BASE_URL.startswith("http://"):
    _logger.warning(
        "更新源使用明文 HTTP（%s）。清单签名已强制启用可防篡改；仍建议尽快改为 HTTPS。",
        UPDATE_BASE_URL,
    )

_LAUNCH_LOG = Path.home() / ".vdl_launch.log"

# 更新任务状态机（异步）：前端通过 pywebview 原生 bridge 触发，后端在后台线程执行
# 下载/套用/派生助手，前端轮询 /api/system/update/status 获取进度。
# 这样「触发更新」完全不经过 WKWebView 的 fetch，从原理上规避其偶发 "Load failed" 拦截。
_UPDATE_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# 版本读取（冻结于导入时，避免部署后旧进程报假版本）
# --------------------------------------------------------------------------- #
def _candidates_version_txt() -> list[Path]:
    cands: list[Path] = []
    exe = getattr(sys, "executable", "")
    if exe:
        ep = Path(exe).resolve()
        # macOS .app：Contents/Resources/version.txt
        cands.append(ep.parent.parent / "Resources" / "version.txt")
        # Windows onedir（PyInstaller）等：可执行文件同级放一份，跨平台兜底。
        # macOS 下该路径为 Contents/MacOS/version.txt（不存在，自动跳过），无副作用。
        cands.append(ep.parent / "version.txt")
    cands.append(Path(__file__).resolve().parent.parent / "version.txt")
    return cands


def _candidates_build_txt() -> list[Path]:
    cands: list[Path] = []
    exe = getattr(sys, "executable", "")
    if exe:
        ep = Path(exe).resolve()
        cands.append(ep.parent.parent / "Resources" / "build_version.txt")
        cands.append(ep.parent / "build_version.txt")
    cands.append(Path(__file__).resolve().parent.parent / "build_version.txt")
    return cands


def _read_first(cands: list[Path]) -> str:
    for c in cands:
        try:
            if c.exists():
                return c.read_text(encoding="utf-8").strip()
        except Exception:
            pass
    return ""


VERSION = _read_first(_candidates_version_txt()) or "0.0.0"
BUILD = _read_first(_candidates_build_txt()) or "dev"

# ---- 平台判定（真实上报，不再硬编码） ----
def _current_platform() -> str:
    """返回标准化的平台名：macos / windows / linux。

    历史缺陷（2026-09-26）：/api/system/info 里 platform 写死 "macos"，
    Windows 打包版对外谎报自己是 macOS，排查时极具误导性。
    """
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("win"):
        return "windows"
    return "linux"


PLATFORM = _current_platform()

# 打包态（PyInstaller 冻结）：**平台中立**。Windows 的 .exe / 单目录产物同样成立。
IS_FROZEN = bool(getattr(sys, "frozen", False))
# macOS .app bundle：只有它具备完整的自更新链路（ditto 解压 / codesign 重签 /
# 脱离父进程的更新助手 / open 重启），其余平台暂不支持应用内更新。
IS_BUNDLED = IS_FROZEN and ".app" in str(getattr(sys, "executable", ""))
# Windows 打包态：PyInstaller onedir（{app}\VideoDownloader.exe + _internal\），
# 没有 .app 结构，但自更新由 Inno Setup 安装包完成（2026-10-16 支持）。
IS_WIN_BUNDLED = IS_FROZEN and sys.platform.startswith("win")

# 可更新：macOS 需要完整 .app（ditto 替换 + 重签）；Windows 需要打包态的 exe。
UPDATABLE = bool(IS_BUNDLED or IS_WIN_BUNDLED)

# Windows 静默安装参数（Inno Setup）：
#   /VERYSILENT        全程无界面、无提示（/SILENT 仍会显示进度窗）
#   /NORESTART         装完不重启系统
#   /CLOSEAPPLICATIONS 关闭占用 {app} 文件的进程（即正在运行的本应用）
#   /RESTARTAPPLICATIONS 装完把被关闭的应用重新拉起（需 installer.iss 里
#                      RestartApplications=yes，否则该参数无效）
_WIN_SETUP_ARGS = ["/VERYSILENT", "/NORESTART", "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"]


def _update_unsupported_reason() -> str:
    """不可更新时给前端/用户的**真实原因**（空串=可更新）。

    历史缺陷（2026-09-26）：旧代码用 `IS_BUNDLED`（内含 ".app" 判断）当打包态，
    Windows 打包版恒为 False ⇒ 走到「开发模式不支持更新」分支，
    用户拿到的是**完全错误的原因**，属于把平台缺失伪装成运行模式问题。
    """
    if not IS_FROZEN:
        return "当前为未打包的运行环境（开发模式），请下载安装包"
    if PLATFORM == "windows":
        # 2026-10-16：Windows 应用内更新已支持（下载新 Setup.exe → sha256 校验 →
        # Inno Setup 静默覆盖安装）。此前这里一刀切地禁掉全部非 macOS 平台。
        return ""
    if PLATFORM != "macos":
        return "当前平台（%s）暂不支持应用内更新，请下载最新安装包覆盖安装" % PLATFORM
    return ""


def _bundle_path() -> Optional[Path]:
    """当前运行中的 .app 路径（仅打包态有效）。"""
    if not IS_BUNDLED:
        return None
    exe = Path(sys.executable).resolve()
    # .../VideoDownloader.app/Contents/MacOS/VideoDownloader → up 3
    if "Contents/MacOS" in str(exe):
        return exe.parents[2]
    return None


def _parse_ver(v: str) -> tuple[int, ...]:
    nums = []
    for part in v.split("."):
        digs = "".join(ch for ch in part if ch.isdigit())
        nums.append(int(digs) if digs else 0)
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums[:3])


def _is_newer_version(target: str, current: str = "") -> bool:
    """更新入口单调性校验（安全审计 2026-12-22 P2）：目标版本必须严格高于当前版本。

    否则持有旧签名清单的攻击者可重放旧版本，诱导客户端装回含已知漏洞的旧包。
    """
    return _parse_ver(str(target or "")) > _parse_ver(str(current or VERSION))


# --------------------------------------------------------------------------- #
# 辅助：HTTP 拉取 / 下载
# --------------------------------------------------------------------------- #
def _http_get_json(url: str, timeout: int = 15) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "VDL-Update/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_get_bytes(url: str, timeout: int = 15) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "VDL-Update/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


class ManifestError(RuntimeError):
    """更新清单不可信（缺签名 / 验签失败 / 格式异常）。"""


def _verify_manifest_signature(raw: bytes, sig_b64: str, pubkey_b64: str) -> bool:
    """用 Ed25519 公钥校验 latest.json 的**原始字节**签名。任何异常都视为不通过。"""
    try:
        import base64

        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(pubkey_b64))
        pub.verify(base64.b64decode(sig_b64), raw)
        return True
    except Exception:  # noqa: BLE001 —— InvalidSignature / 解码失败 / 依赖缺失一律不通过
        return False


def _manifest_name() -> str:
    """按平台返回更新清单文件名。

    🔴 为什么 Windows 用**独立**的 `latest-win.json`，而不是往 latest.json 里加字段：
    latest.json 的 url / size / sha256 指向的是 **macOS 的 VideoDownloader.app.zip**
    （430MB），老版本 Mac 客户端正是读这几个顶层字段。Windows 复用同一份清单，
    就会下载一个装不上的 mac 包 —— 这正是 2026-10-16 之前必须一刀切禁用
    Windows 更新的根因。独立清单 = 两端彻底解耦、零回归风险。
    """
    return "latest-win.json" if PLATFORM == "windows" else "latest.json"


def _fetch_manifest(timeout: int = 15, name: Optional[str] = None) -> dict:
    """拉取并**验签**更新清单；验签不通过一律抛 ManifestError（fail-closed）。

    签名覆盖清单的原始字节，因此清单里的 url / sha256 / patch_sha256
    一旦被篡改，验签必然失败——sha256 与签名由此绑定，MITM 无法同时替换两者。
    """
    base = UPDATE_BASE_URL.rstrip("/")
    name = name or _manifest_name()
    raw = _http_get_bytes(base + "/" + name, timeout=timeout)
    pubkey = (os.environ.get("VDL_UPDATE_PUBKEY") or UPDATE_MANIFEST_PUBKEY_B64 or "").strip()
    if pubkey:
        try:
            sig_raw = _http_get_bytes(base + "/" + name + UPDATE_SIG_SUFFIX, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            raise ManifestError("更新清单缺少签名文件（%s），已拒绝更新" % e) from None
        sig_b64 = sig_raw.decode("utf-8", "ignore").strip()
        if not _verify_manifest_signature(raw, sig_b64, pubkey):
            raise ManifestError("更新清单签名校验失败，已拒绝本次更新（疑似被篡改）")
    elif not UPDATE_ALLOW_UNSIGNED:
        raise ManifestError(
            "更新源未配置签名公钥，出于安全已拒绝更新；"
            "请配置 VDL_UPDATE_PUBKEY，或设置 VDL_UPDATE_ALLOW_UNSIGNED=1 临时放行"
        )
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise ManifestError("更新清单格式异常：%s" % e) from None
    if not isinstance(data, dict):
        raise ManifestError("更新清单格式异常")
    return data


def _http_download(url: str, dest: Path, timeout: int = _DOWNLOAD_TIMEOUT,
                   on_progress: Optional[Callable[[int, int], None]] = None) -> None:
    """下载 url 到 dest。on_progress(done_bytes, total_bytes) 分片回调（total 未知时不回调）。

    ⚠️ 2026-10-08 前这里把算好的百分比直接丢弃（`_ = int(done * 100 / total)`），
    下载过程不上报任何进度，界面于是全程停在 _run_update 硬编码的 10%（用户反馈
    「更新没有实时进度一直在10%」）。现在把进度回调出去、由任务状态对外暴露。
    """
    req = urllib.request.Request(url, headers={"User-Agent": "VDL-Update/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        total = int(resp.headers.get("Content-Length", "0") or "0")
        done = 0
        last_pct = -1
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if on_progress and total:
                    pct = int(done * 100 / total)
                    if pct != last_pct:  # 节流：只在整数百分比变化时回调（472MB ≈ 472 次读）
                        last_pct = pct
                        try:
                            on_progress(done, total)
                        except Exception:
                            pass  # 进度上报失败绝不能中断下载


# ── 多线程分段下载（2026-12-05）──────────────────────────────────────────────
# 动因：更新包改走 Cloudflare R2 后实测「单连接 5.87 Mbps，8 连接合计约 4 MB/s」——
#   CF 单流受 TCP 窗口/RTT 限制，单线程吃不满带宽；20.4 MB 增量单流约 29 秒，
#   多线程可压到 2~3 秒。ECS 直连那边是**总带宽硬顶**（4 并发合计仅 2.5 Mbps），
#   多线程对它无害（总和不变），故可无条件开启。
# 三条约束（缺一条就会产出坏包）：
#   1) 先探测 Range 支持（206 + Content-Range）；不支持直接退回单流。盲拼分片会把
#      整包当分片写进去，文件必坏。
#   2) 任一分片重试后仍失败 → 丢弃全部分片、退回单流整包。宁可慢，不能坏。
#   3) 进度用「已落盘总字节 / 总大小」汇总并节流到整数百分比，避免多线程刷爆回调。
_DL_WORKERS_DEFAULT = 6
_DL_MIN_PARALLEL_BYTES = 4 * 1024 * 1024


def _range_total(url: str, timeout: int) -> int:
    """探测服务端是否支持 Range 并返回总字节数；不支持返回 0。"""
    req = urllib.request.Request(
        url, headers={"User-Agent": "VDL-Update/1.0", "Range": "bytes=0-0"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if getattr(resp, "status", None) != 206:
            return 0
        cr = resp.headers.get("Content-Range", "") or ""
        if "/" not in cr:
            return 0
        tail = cr.rsplit("/", 1)[-1].strip()
        return int(tail) if tail.isdigit() else 0


def _http_download_parallel(url: str, dest: Path, timeout: int = _DOWNLOAD_TIMEOUT,
                            on_progress=None, workers: int = 0) -> None:
    """分段并发下载；不支持 Range 或任一分片失败 → 退回单流 _http_download。"""
    import threading

    n = int(workers or os.environ.get("VDL_UPDATE_DL_WORKERS") or _DL_WORKERS_DEFAULT)
    n = max(1, min(12, n))

    def _fallback() -> None:
        _http_download(url, dest, timeout=timeout, on_progress=on_progress)

    try:
        total = _range_total(url, timeout) if n > 1 else 0
    except Exception:
        total = 0
    if total < _DL_MIN_PARALLEL_BYTES or n < 2:
        _fallback()
        return

    step = (total + n - 1) // n
    parts = [dest.parent / (dest.name + ".part%d" % i) for i in range(n)]
    lock = threading.Lock()
    prog = [0] * n          # 每个分片自己已落盘的字节数
    seen = [-1]             # 上次上报的整数百分比（节流）

    def _emit() -> None:
        if not on_progress or not total:
            return
        with lock:
            done_now = sum(prog)
            pct = int(min(1.0, done_now / total) * 100)
            if pct == seen[0]:
                return
            seen[0] = pct
        try:
            on_progress(done_now, total)
        except Exception:
            pass            # 进度上报失败绝不能中断下载

    def _get_range(i: int) -> bool:
        start = i * step
        if start >= total:
            prog[i] = 0
            return True
        end = min(total - 1, start + step - 1)
        expect = end - start + 1
        for _attempt in range(3):
            with lock:
                prog[i] = 0
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": "VDL-Update/1.0",
                    "Range": "bytes=%d-%d" % (start, end),
                })
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if getattr(resp, "status", None) != 206:
                        return False
                    got = 0
                    with open(parts[i], "wb") as f:
                        while True:
                            blk = resp.read(1024 * 1024)
                            if not blk:
                                break
                            f.write(blk)
                            got += len(blk)
                            with lock:
                                prog[i] = got
                            _emit()
                if got == expect:
                    return True
            except Exception:
                pass
        return False

    results = [False] * n

    def _run(k: int) -> None:
        results[k] = _get_range(k)

    threads = [threading.Thread(target=_run, args=(i,), daemon=True) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    if all(results):
        try:
            with open(dest, "wb") as out:
                for p in parts:
                    with open(p, "rb") as f:
                        while True:
                            blk = f.read(4 * 1024 * 1024)
                            if not blk:
                                break
                            out.write(blk)
            if dest.stat().st_size == total:
                for p in parts:
                    try:
                        p.unlink()
                    except OSError:
                        pass
                return
        except Exception:
            pass

    # 失败：清干净分片与半成品，退回单流整包（从头下，绝不复用坏数据）
    for p in parts:
        try:
            p.unlink()
        except OSError:
            pass
    try:
        dest.unlink()
    except OSError:
        pass
    _fallback()


def _sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(blk)
    return h.hexdigest()


# --------------------------------------------------------------------------- #
# 增量更新：文件级 delta（服务端生成「变更文件包」，客户端复制已装 app 到
# staging 后套用 delta；仅变更文件下传，故下载是几 MB 级而非 312MB 全量）
# --------------------------------------------------------------------------- #
def _apply_delta(staging_app: Path, pkg_zip: Path) -> bool:
    """把文件级增量包套用到 staging_app（已含旧版完整副本）上，得到新版。"""
    import shutil
    import zipfile

    tmp = staging_app.parent / "_deltatmp"
    try:
        with zipfile.ZipFile(str(pkg_zip)) as z:
            manifest = json.loads(z.read("manifest.json").decode("utf-8"))
            # 记号：zip 条目里记录了 Unix 权限（external_attr >> 16），用于 new 文件复原可执行位
            zip_modes = {}
            for info in z.infolist():
                if info.filename == "manifest.json":
                    continue
                m = (info.external_attr >> 16) & 0o777
                if m:
                    zip_modes[info.filename] = m
            for n in z.namelist():
                if n == "manifest.json":
                    continue
                z.extract(n, str(tmp))  # 解出 <idx> 字节块到临时目录
        for entry in manifest:
            op = entry.get("op")
            rel = entry.get("path")
            dst = staging_app / rel
            if op == "del":
                if dst.exists() or dst.is_symlink():
                    dst.unlink()
                continue
            if op == "link":
                if dst.exists() or dst.is_symlink():
                    dst.unlink()
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(entry.get("target", ""), str(dst))
                continue
            idx = str(entry.get("idx"))
            blob = tmp / idx
            dst.parent.mkdir(parents=True, exist_ok=True)
            if op == "bsdiff":
                oldf = dst  # staging 里已是旧文件副本
                newf = dst.with_name(dst.name + ".new")
                subprocess.run(
                    ["/usr/bin/bspatch", str(oldf), str(newf), str(blob)],
                    check=True,
                )
                # ⚠️ 关键：bspatch 生成的临时文件是 0644，若直接 replace 会让可执行文件
                # （如 Contents/MacOS/VideoDownloader）丢失 +x，导致更新后应用无法启动。
                # 必须沿用被替换文件的原始权限。
                try:
                    os.chmod(str(newf), os.stat(str(oldf)).st_mode)
                except OSError:
                    pass
                newf.replace(dst)
            else:  # new
                if dst.exists() or dst.is_symlink():
                    dst.unlink()
                blob.replace(dst)
                # 新增文件同样需要复原权限（清单里的 mode 优先，其次 zip 条目自带权限）
                try:
                    mode = int(entry.get("mode") or 0) or zip_modes.get(idx, 0)
                    if mode:
                        os.chmod(str(dst), mode)
                except (OSError, ValueError, TypeError):
                    pass
        # 兜底保险：套用后确认主可执行文件带执行位。历史上 bsdiff 替换会让 0755 变 0644，
        # 导致更新后 macOS 直接拒绝启动（Launch failed）。此处再校验一次并自愈。
        try:
            import plistlib
            exe = "VideoDownloader"
            pl = staging_app / "Contents" / "Info.plist"
            if pl.exists():
                with open(str(pl), "rb") as f:
                    exe = plistlib.load(f).get("CFBundleExecutable") or exe
            main_bin = staging_app / "Contents" / "MacOS" / exe
            if main_bin.exists() and not (os.stat(str(main_bin)).st_mode & 0o111):
                os.chmod(str(main_bin), 0o755)
        except Exception:
            pass
        return True
    except Exception:
        return False
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)


def _verify_app(app: Path, target_ver: str) -> bool:
    """校验还原出的 app：签名完整性 + （可选）签名主体/公证 + 版本号匹配。

    安全审计 P0-1 加固：仅 `codesign --verify` 只证明「包内签名自洽」，ad-hoc 自签
    同样返回 0，不校验签名者身份。因此额外支持：
      · VDL_UPDATE_EXPECT_TEAM_ID —— 要求签名团队 ID 匹配（防自签包冒充）；
      · VDL_UPDATE_REQUIRE_NOTARIZATION=1 —— 要求通过 spctl 公证校验。
    两者默认关闭，但一旦配置即强制；配合已验签的清单构成纵深防御。
    """
    r = subprocess.run(
        ["codesign", "--verify", "--verbose=2", str(app)],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        return False
    if UPDATE_EXPECT_TEAM_ID:
        try:
            d = subprocess.run(
                ["codesign", "-dv", "--verbose=4", str(app)],
                capture_output=True,
                text=True,
            )
            blob = (d.stdout or "") + (d.stderr or "")
            if UPDATE_EXPECT_TEAM_ID not in blob:
                return False
        except Exception:
            return False
    if UPDATE_REQUIRE_NOTARIZATION:
        try:
            s = subprocess.run(
                ["spctl", "-a", "-vv", "--type", "execute", str(app)],
                capture_output=True,
                text=True,
            )
            if s.returncode != 0:
                return False
        except Exception:
            return False
    vt = app / "Contents" / "Resources" / "version.txt"
    try:
        return vt.read_text(encoding="utf-8").strip() == target_ver
    except Exception:
        return False


def _prepare_update(data: dict, work: Path, bundle: Path, target_ver: str,
                    on_pct: Optional[Callable[[float], None]] = None) -> Optional[Path]:
    """准备好新 .app 的 staging 路径。优先增量补丁，失败自动回退全量。

    on_pct(百分比 0~100)：把下载阶段真实进度映射到 [10, 80] 上报，让界面在
    下载 400+MB 全量包时有实时进度（此前该区间完全不上报，全程停在 10%）。
    """
    staging = work / "VideoDownloader.app"

    def _dl(url_: str, dest_: Path, lo: float, hi: float) -> None:
        """下载并把进度线性映射到 [lo, hi] 后交给 on_pct。"""
        def _cb(done: int, total: int) -> None:
            if on_pct and total > 0:
                frac = min(1.0, float(done) / float(total))
                on_pct(lo + (hi - lo) * frac)
        _http_download_parallel(url_, dest_, timeout=_DOWNLOAD_TIMEOUT, on_progress=_cb)

    # —— 增量分支：已装版本 == from_version 且补丁可用 ——
    from_ver = str(data.get("from_version") or "")
    patch_url = data.get("patch_url") or ""
    patch_sha = (data.get("patch_sha256") or "").lower().strip()
    if from_ver and patch_url and VERSION == from_ver:
        try:
            patch_path = work / "patch.delta"
            _dl(patch_url, patch_path, 10, 45)
            if patch_sha and _sha256_of(patch_path).lower() != patch_sha:
                raise RuntimeError("补丁 sha256 不匹配")
            # 复制已装 app 到 staging（本地 I/O，避免触碰运行中的 /Applications）
            subprocess.run(["ditto", str(bundle), str(staging)], check=True)
            if not _apply_delta(staging, patch_path):
                raise RuntimeError("delta 套用失败")
            # 套用后文件已变更，原 ad-hoc 签名失效，需重新 ad-hoc 签名（macOS 自带 codesign）。
            # 安全说明（P0-1）：ad-hoc 重签本身不再构成信任缺口——因为补丁的完整性由
            # **已验签清单**里的 patch_sha256 保证，攻击者无法在不破坏签名的前提下替换 delta。
            subprocess.run(
                ["codesign", "--force", "--deep", "--sign", "-", str(staging)],
                check=True,
                capture_output=True,
            )
            if _verify_app(staging, target_ver):
                return staging
        except Exception:
            pass  # 增量失败 -> 回退全量

    # —— 全量分支（兜底）——
    url = data.get("url") or ""
    expect_sha = (data.get("sha256") or "").lower().strip()
    if not url:
        return None
    zip_path = work / "VideoDownloader.app.zip"
    try:
        _dl(url, zip_path, 10, 80)
        if expect_sha and _sha256_of(zip_path).lower() != expect_sha:
            return None
        # 解压到独立临时目录：发布包由 `ditto -c -k <app>` 生成，zip 根部直接是
        # bundle 内容（Contents/…）而非外层 VideoDownloader.app/ 目录，故先解开再
        # 把内容整体搬进 staging/VideoDownloader.app，兼容两种打包形态。
        extract = work / "_extract"
        shutil.rmtree(str(extract), ignore_errors=True)
        extract.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ditto", "-x", "-k", str(zip_path), str(extract)], check=True)
        nested = extract / "VideoDownloader.app"
        src = nested if nested.is_dir() else extract
        shutil.rmtree(str(staging), ignore_errors=True)
        subprocess.run(["ditto", str(src), str(staging)], check=True)
        shutil.rmtree(str(extract), ignore_errors=True)
    except Exception:
        return None
    if not staging.exists():
        return None
    # 全量分支的历史缺陷（2026-09-11 补）：解压成功就直接返回，未验证签名与版本号。
    # 实测 `ditto -x -k` 会完整保留包内签名（对解压副本 codesign --verify rc=0），
    # 故此处与增量分支对齐：签名完好 + version.txt == 目标版本，任一不过即返回 None
    # （前端报「更新准备失败」，而不是把一个坏包交给助手去覆盖 /Applications）。
    if not _verify_app(staging, target_ver):
        return None
    return staging


# --------------------------------------------------------------------------- #
# 更新助手（独立进程，脱离父进程存活）
# --------------------------------------------------------------------------- #
_ASSISTANT_SRC = r'''#!/bin/bash
# VDL update assistant — 脱离父进程运行：等待主程序退出后替换 .app 并重新打开。
STAGING="$1"
TARGET="$2"
MAIN_PID="$3"
PORT="$4"
GUARD="$5"
LOG="$6"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $1" >> "$LOG" 2>/dev/null; }

wait_main() {
  local waited=0
  while [ "$waited" -lt "$GUARD" ]; do
    alive=0
    if [ -n "$MAIN_PID" ] && kill -0 "$MAIN_PID" 2>/dev/null; then alive=1; fi
    if lsof -ti:"$PORT" >/dev/null 2>&1; then alive=1; fi
    if [ "$alive" -eq 0 ]; then log "assistant: main gone after ${waited}s"; return 0; fi
    sleep 1
    waited=$((waited+1))
  done
  log "assistant: guard(${GUARD}s) timeout, proceeding anyway"
  return 0
}

install_app() {
  local dst_parent
  dst_parent="$(dirname "$TARGET")"
  mkdir -p "$dst_parent" 2>/dev/null
  if [ -w "$dst_parent" ]; then
    log "assistant: ditto (direct) $STAGING -> $TARGET"
    ditto "$STAGING" "$TARGET"
  else
    local script="ditto $(printf '%q' "$STAGING") $(printf '%q' "$TARGET")"
    log "assistant: ditto (admin) $script"
    osascript -e "do shell script \"$script\" with administrator privileges"
  fi
}

log "assistant start (staging=$STAGING target=$TARGET pid=$MAIN_PID port=$PORT guard=${GUARD}s)"
wait_main
install_app
log "assistant: open $TARGET"
open "$TARGET"
# 清理临时工作目录（含 old.tar / new.tar / patch / staging）
rm -rf "$(dirname "$STAGING")" 2>/dev/null
log "assistant done"
'''


# --------------------------------------------------------------------------- #
# 路由
# --------------------------------------------------------------------------- #
@router.get("/api/system/info")
def system_info() -> dict[str, Any]:
    return {
        "ok": True,
        "version": VERSION,
        "build": BUILD,
        # 平台如实上报（曾写死 "macos"）：Windows/Linux 打包版不再谎报自己是 macOS
        "platform": PLATFORM,
        # 打包态：Windows .exe / Linux 单目录产物同样为 True（曾错误地只对 .app 为真）
        "bundled": IS_FROZEN,
        "updatable": UPDATABLE,
        # 不可更新时给真实原因（空串=可更新），前端可直接展示，避免误导用户与排障
        "update_unsupported_reason": _update_unsupported_reason(),
        "update_base_url": UPDATE_BASE_URL,
    }


@router.get("/api/engine/idle")
def engine_idle_status() -> dict[str, Any]:
    """AI 引擎空闲卸载状态（开关 / 空闲多久 / 各引擎是否已加载）。"""
    return {"ok": True, **engine_idle.status()}


# ---- YouTube 下载代理设置（proxy.json，桌面本机配置；云端多用户版禁用） ----

_PROXY_URL_PREFIXES = ("http://", "https://", "socks5://", "socks5h://", "socks4://")


def _is_local_direct(request: Request) -> bool:
    """仅桌面 App（webview 直连 127.0.0.1）可读写代理配置。

    云端多用户部署经 nginx 反代，请求必带 X-Forwarded-For 且所有用户共享同一份
    proxy.json——绝不允许单个登录用户改全局网络配置，因此 GET/POST 双向拦截。

    安全审计 2026-10-11（P3-1）：改用共享真源 `app._is_local_direct`。本函数原先
    只查 `X-Forwarded-For`（思路正确、但覆盖面窄：`X-Real-IP` / `CF-Connecting-IP` /
    `Forwarded` 等同样说明请求经过反代）。真源已把全部代理头纳入判据。
    """
    from app import _is_local_direct as _impl   # 局部导入：本模块被 app.py 反向 include
    return bool(_impl(request))


def _read_proxy_file() -> dict[str, Any]:
    from downloader import _proxy_config_path
    try:
        data = json.loads(_proxy_config_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


@router.get("/api/settings/proxy")
def proxy_settings_get(request: Request) -> dict[str, Any]:
    """回显 YouTube 独立代理当前生效值与来源（env 优先于文件）。"""
    if not _is_local_direct(request):
        raise HTTPException(status_code=403, detail="仅桌面版可查看/修改下载代理")
    from downloader import _proxy_config_path, _yt_proxy_override
    env_val = (os.environ.get("VDL_PROXY_YT") or "").strip()
    return {
        "ok": True,
        "youtube": _yt_proxy_override(),
        "source": "env" if env_val else "file",
        "path": str(_proxy_config_path()),
    }


@router.post("/api/settings/proxy")
def proxy_settings_save(request: Request, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """保存 YouTube 独立代理到 proxy.json（立即生效，下一次下载任务即用新值）。

    body: {"youtube": "socks5h://127.0.0.1:40000"}；空串 = 清除该配置。
    """
    if not _is_local_direct(request):
        raise HTTPException(status_code=403, detail="仅桌面版可查看/修改下载代理")
    from downloader import _proxy_config_path
    data = payload if isinstance(payload, dict) else {}
    raw = str(data.get("youtube") or "").strip()
    if raw and not raw.lower().startswith(_PROXY_URL_PREFIXES):
        raise HTTPException(status_code=400, detail="代理地址需以 http(s):// 或 socks5(h):// 开头")
    cfg = _read_proxy_file()
    if raw:
        cfg["youtube"] = raw
    else:
        cfg.pop("youtube", None)
    path = _proxy_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_io.atomic_write_json(path, cfg)
    return {"ok": True, "youtube": raw}


@router.post("/api/engine/idle")
def engine_idle_save(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """保存空闲卸载开关，或立即释放一次。

    body: {"enabled": bool, "ttl_seconds": int, "release_now": bool}
    """
    data = payload if isinstance(payload, dict) else {}
    if data.get("release_now"):
        freed = engine_idle.release_all()
        return {"ok": True, "freed": freed, **engine_idle.status()}
    if "ttl_seconds" in data or "enabled" in data:
        cfg = engine_idle.save_config(data)
        return {"ok": True, **engine_idle.status(), "saved": cfg}
    return {"ok": True, **engine_idle.status()}


@router.get("/api/system/latest")
def system_latest() -> dict[str, Any]:
    try:
        data = _fetch_manifest(timeout=15)
    except ManifestError as e:
        # 清单不可信（缺签名 / 验签失败）→ 不展示任何可下载信息，直接报错
        return {"ok": False, "error": str(e), "current": VERSION, "untrusted": True}
    except Exception as e:
        return {"ok": False, "error": "无法连接更新服务器（%s）" % e, "current": VERSION}
    latest_ver = str(data.get("version") or "")
    update_available = bool(latest_ver) and _parse_ver(latest_ver) > _parse_ver(VERSION)
    # 更新内容（2026-09-26）：发布侧按行写入 notes/notes_list，客户端渲染成条目列表；
    # 老版本 latest.json 只有 notes，这里按换行兜底拆分，保证客户端拿到的一定是列表。
    latest_notes = str(data.get("notes") or "")
    notes_list = data.get("notes_list")
    if not isinstance(notes_list, list):
        notes_list = [ln.strip() for ln in latest_notes.replace("\r\n", "\n").split("\n") if ln.strip()]
    notes_list = [str(x).strip() for x in notes_list if str(x).strip()]
    return {
        "ok": True,
        "current": VERSION,
        "latest": {
            "version": latest_ver,
            "notes": latest_notes,
            "notes_list": notes_list,
            "published_at": data.get("published_at") or "",
            "url": data.get("url") or "",
            "size": data.get("size") or 0,
            "sha256": data.get("sha256") or "",
            "from_version": data.get("from_version") or "",
            "patch_url": data.get("patch_url") or "",
            "patch_size": data.get("patch_size") or 0,
            "patch_sha256": data.get("patch_sha256") or "",
        },
        "update_available": update_available,
    }


@router.get("/api/system/changelog")
def system_changelog() -> dict[str, Any]:
    """内置更新日志（2026-09-26）。

    不再依赖线上更新源读「更新内容」：线上长期停在 v1.0.18，导致本机 v1.0.25
    只能显示 1.0.18 的说明。改由随包内置的 changelog 提供，离线也有内容，
    并标出哪一条对应当前版本（version 与仓库 VERSION 一致者）。
    """
    from changelog import build_payload  # noqa: PLC0415 —— 同目录模块，避免导入期耦合

    return build_payload(VERSION)


@router.post("/api/system/update")
def system_update(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    # 更新涉及磁盘写入与进程派生，限定已登录用户触发
    uid = _require_user(request)
    if not uid:
        return {"ok": False, "error": "请先登录账号", "code": "NO_AUTH"}
    if not IS_FROZEN:
        return {"ok": False, "error": "当前为未打包的运行环境（开发模式），不支持一键更新，请下载安装包", "code": "NOT_BUNDLED"}
    # 更新链路按平台分流（2026-10-16）：
    #   macOS   → 下载 .app.zip（增量优先）→ ditto 覆盖 /Applications + 重签 + open 重启
    #   Windows → 下载 Setup.exe → sha256 校验 → Inno Setup 静默覆盖安装
    # ⚠️ 其余平台（Linux 等）必须显式拦停并返回真原因 —— 否则会一路走到下载
    #    latest.json 里那份 macOS 资产，下几百 MB 后才在一个看不懂的环节失败。
    if PLATFORM not in ("macos", "windows"):
        return {
            "ok": False,
            "error": _update_unsupported_reason(),
            "code": "PLATFORM_UNSUPPORTED",
        }

    target_ver = str(payload.get("version") or "").strip()
    if not target_ver:
        return {"ok": False, "error": "缺少目标版本"}

    # 取最新信息（含下载地址与校验和）—— 必须验签通过，否则拒绝更新
    try:
        data = _fetch_manifest(timeout=15)
    except ManifestError as e:
        return {"ok": False, "error": str(e), "code": "MANIFEST_UNTRUSTED"}
    except Exception as e:
        return {"ok": False, "error": "无法连接更新服务器：%s" % e}
    if str(data.get("version")) != target_ver:
        return {"ok": False, "error": "目标版本与服务器不一致，请重试"}
    if not _is_newer_version(target_ver, VERSION):
        return {"ok": False, "code": "VERSION_NOT_NEWER",
                "error": "目标版本不高于当前版本，已拒绝更新"}

    # macOS：就地替换「当前正在运行的 bundle」本身，绝不硬编码 "VideoDownloader.app"：
    # .app 目录名可被改名（如「视频工坊.app」），硬编码会在 /Applications 里额外造出
    # 第二个 app，旧的那份则永远留在原地（2026-09-12 统一改名时踩过）。
    bundle = None if PLATFORM == "windows" else _bundle_path()
    if PLATFORM == "macos" and not bundle:
        return {"ok": False, "error": "无法确定当前 App 路径"}

    # 改为异步：立即创建 job 并启动后台线程执行「下载/套用/派生助手」，
    # 前端（pywebview 原生 bridge）轮询 /api/system/update/status 获取进度。
    # 这样「触发更新」完全不经过 WKWebView 的 fetch，从原理上规避其偶发拦截。
    job_id = uuid.uuid4().hex[:12]
    work = Path(tempfile.gettempdir()) / ("vdl_update_" + job_id)
    try:
        work.mkdir(parents=True, exist_ok=True)
    except Exception:
        return {"ok": False, "error": "无法创建临时工作目录"}
    with _JOBS_LOCK:
        _UPDATE_JOBS[job_id] = {
            "status": "queued", "progress": 0, "error": "",
            "target_ver": target_ver, "created_at": time.time(),
        }
    if PLATFORM == "windows":
        t = threading.Thread(
            target=_run_update_win,
            args=(job_id, data, work, target_ver),
            daemon=True,
        )
    else:
        t = threading.Thread(
            target=_run_update,
            args=(job_id, data, work, bundle, bundle, target_ver),
            daemon=True,
        )
    t.start()
    return {"ok": True, "job_id": job_id, "async": True,
            "message": "更新任务已启动，正在后台下载并准备安装"}


def _run_update(job_id: str, data: dict, work: Path, bundle: Path,
                target_app: Path, target_ver: str) -> None:
    """后台线程：准备新 .app（增量优先，失败回退全量）+ 派生更新助手。"""
    def _set(status: str, progress: int = 0, error: str = "") -> None:
        with _JOBS_LOCK:
            j = _UPDATE_JOBS.get(job_id)
            if j:
                j["status"] = status
                j["progress"] = progress
                if error:
                    j["error"] = error

    try:
        _set("downloading", 10)
        staging_app = _prepare_update(data, work, bundle, target_ver,
                                      on_pct=lambda pct: _set("downloading", int(pct)))
        if not staging_app:
            _set("error", 0, "更新准备失败，请稍后重试或手动下载安装包")
            return

        _set("applying", 80)
        # 派生脱离父进程的更新助手（纯 bash：等待主程序退出后 ditto 覆盖并重新 open）
        assistant_sh = work / "assistant.sh"
        assistant_sh.write_text("#!/bin/bash\n" + _ASSISTANT_SRC, encoding="utf-8")
        try:
            os.chmod(assistant_sh, 0o755)
        except Exception:
            pass
        log_path = Path.home() / ".vdl_update.log"
        try:
            log_path.write_text("", encoding="utf-8")
        except Exception:
            pass
        subprocess.Popen(
            ["/bin/bash", str(assistant_sh),
             str(staging_app), str(target_app), str(os.getpid()),
             "8321", str(UPDATE_GUARD_SECONDS), str(log_path)],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _set("ready", 100)
    except Exception as e:
        _set("error", 0, "更新失败：%s" % e)


def _run_update_win(job_id: str, data: dict, work: Path, target_ver: str) -> None:
    """后台线程（Windows）：下载 Setup.exe → sha256 校验 → 派生静默安装程序。

    与 macOS 的三点本质差异：
      1) 不需要 staging / ditto 替换：Inno Setup 安装包自己完成覆盖安装；
      2) 不需要更新助手脚本：安装器带 /CLOSEAPPLICATIONS，会关掉占用 {app}
         文件的本进程；装完 /RESTARTAPPLICATIONS 再把应用拉起来；
      3) 校验失败必须**删掉下载物且绝不启动**——启动一个来源不明的 exe 是最
         坏的结果，宁可让用户手动下载。

    状态机与 macOS 保持一致：downloading → verifying → applying → ready，
    前端在 ready 后可提示「安装程序已启动」。
    """
    def _set(status: str, progress: int = 0, error: str = "") -> None:
        with _JOBS_LOCK:
            j = _UPDATE_JOBS.get(job_id)
            if j:
                j["status"] = status
                j["progress"] = progress
                if error:
                    j["error"] = error

    try:
        url = str(data.get("url") or "").strip()
        expect_sha = str(data.get("sha256") or "").strip().lower()
        if not url:
            _set("error", 0, "更新清单缺少下载地址，已取消")
            return
        if not expect_sha:
            _set("error", 0, "更新清单缺少 sha256 校验值，已取消（不校验不安装）")
            return

        _set("downloading", 5)
        dest = work / ("VideoDownloader-Setup-%s.exe" % target_ver)

        def _on_prog(done: int, total: int) -> None:
            if total:
                _set("downloading", max(5, min(95, int(done * 100 / total))))

        _http_download(url, dest, on_progress=_on_prog)

        _set("verifying", 96)
        actual = _sha256_of(dest).lower()
        if actual != expect_sha:
            try:
                dest.unlink()
            except Exception:
                pass
            _set("error", 0, "安装包校验失败（sha256 与清单不符），已删除，未做任何改动")
            return

        _set("applying", 98)
        # 脱离父进程启动：本进程随后会被安装器关闭（/CLOSEAPPLICATIONS），
        # 安装器不能是子进程树里的成员，否则一并被杀。
        # 🔴 2026-10-18 修复：DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP 只是
        #    "无控制台/新进程组"，**并不能**把安装器带出主进程的 Windows 作业对象
        #    （launcher _setup_win_job_object，KILL_ON_JOB_CLOSE）——安装器
        #    /CLOSEAPPLICATIONS 关停本进程 → 作业句柄关闭 → 级联终结会把安装器
        #    一起杀掉，更新烂尾。正确解法：安装器侧 CREATE_BREAKAWAY_FROM_JOB
        #    （0x01000000）+ 作业侧 JOB_OBJECT_LIMIT_BREAKAWAY_OK（已配对，
        #    见 launcher）。两者缺一不可；作业设置失败时该标志被系统忽略，无害。
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = (
                0x00000008 | 0x00000200 | 0x01000000
            )  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(
            [str(dest), *_WIN_SETUP_ARGS],
            cwd=str(work),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
        _set("ready", 100)
    except Exception as e:  # noqa: BLE001
        _set("error", 0, "更新失败：%s" % e)


@router.get("/api/system/update/status")
def system_update_status(job: str = "") -> dict[str, Any]:
    with _JOBS_LOCK:
        j = _UPDATE_JOBS.get(job)
        if not j:
            return {"ok": False, "error": "任务不存在或已过期"}
        return {"ok": True, **j}


def _require_user(request: Request) -> Optional[str]:
    from user_membership import get_current_user_id
    return get_current_user_id(request)
