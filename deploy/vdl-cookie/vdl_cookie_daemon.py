#!/usr/bin/env python3
"""VDL Cookie 守护进程（VPS 常驻）。

职责：
  1) 后台线程每 VDL_COOKIE_PUSH_INTERVAL 秒（默认 120）循环推送 B站 Cookie 到网页版公共池；
  2) 提供轻量 HTTP 接口，供 Railway 在「容器重建/重启后公共池被清空」时主动召唤立即补推：
       POST /v1/push?token=<VDL_COOKIE_API_TOKEN>  -> 立即推送一次并返回结果
       GET  /healthz                               -> 200 健康检查
  3) 提供多平台 Playwright 解析接口（绕开已失效的 yt-dlp 提取器）：
       GET /v1/resolve?token=<token>&platform=<douyin|kuaishou>&url=<链接>
       （兼容旧路径 GET /v1/douyin/resolve、/v1/kuaishou/resolve）
  3.5) GET /v1/pull-cookie?token=<token> 返回本地缓存的 B站 Cookie，供 Railway 经
       反向隧道主动拉取（替代 VPS 主动推送，规避 VPS→Railway 跨境链路抖动）。

配置来自 .cookie_sync.env：VDL_COOKIE_SYNC_URL / VDL_COOKIE_SYNC_TOKEN / VDL_BILI_SESSDATA
  + VDL_COOKIE_API_TOKEN（Railway 调用 /v1/push、/v1/resolve 的令牌，务必与
    Railway 的 VDL_COOKIE_REFILL_TOKEN 一致）
  + VDL_COOKIE_API_PORT（默认 18731）/ VDL_COOKIE_PUSH_INTERVAL（默认 120）
"""
import os
import re
import signal
import subprocess
import sys
import time
import json
import threading
import concurrent.futures
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from pathlib import Path
import logging
import atexit

logger = logging.getLogger("vdl-daemon")

# ── 2026-10-10 补日志捕获 ────────────────────────────────────────────────
# 背景：vdl-cookie 历史重启 12846 次，但风暴期查不到任何应用级 traceback。
# 实测三条原因：
#   ① 早期 unit 没有 StandardError=append（现已有，写 /opt/vdl-worker/daemon.log）；
#   ② 本模块从未 basicConfig —— logger 走 logging.lastResort，只放行 WARNING+，
#      INFO/DEBUG 全被丢弃，所以日志常年只有 3 行；
#   ③ 未捕获异常只在 stderr 打一次且无时间戳/线程名，daemon 线程内异常尤其难定位。
# 这里补：显式 handler 写 stderr（unit 已 append 落盘）+ 两个 excepthook，
# 保证任何未捕获异常都带完整栈、时间戳、线程名落盘。
if not logger.handlers:
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s"))
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def _vdl_excepthook(exc_type, exc, tb):
    logger.critical("未捕获异常，进程即将退出", exc_info=(exc_type, exc, tb))
    try:
        sys.stderr.flush()
    except Exception:
        pass


def _vdl_thread_excepthook(args):
    logger.critical(
        "线程 %s 抛出未捕获异常，该线程退出（主进程仍在运行，功能可能已半残）"
        % getattr(getattr(args, "thread", None), "name", "?"),
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


sys.excepthook = _vdl_excepthook
threading.excepthook = _vdl_thread_excepthook

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bilibili_ecs_cookie import push_once, _collect_cookies, _push_to_cloud  # noqa: E402
from douyin_resolve import resolve as douyin_resolve  # noqa: E402
import douyin_direct  # noqa: E402  抖音 a_bogus 签名直连（快路，免 Chromium）
from kuaishou_resolve import resolve as kuaishou_resolve  # noqa: E402
from weibo_resolve import resolve as weibo_resolve  # noqa: E402
from ximalaya_album_resolve import resolve_album as ximalaya_album_resolve  # noqa: E402
from iqiyi_resolve import resolve as iqiyi_resolve  # noqa: E402
from douyu_resolve import resolve as douyu_resolve  # noqa: E402
from ysp_resolve import resolve as ysp_resolve  # noqa: E402
from m1905_resolve import resolve as m1905_resolve  # noqa: E402
from fun_resolve import resolve as fun_resolve  # noqa: E402
from bestv_resolve import resolve as bestv_resolve  # noqa: E402
from hongguo_resolve import resolve as hongguo_resolve  # noqa: E402
from inke_resolve import resolve as inke_resolve  # noqa: E402
from cc_resolve import resolve as cc_resolve  # noqa: E402
from weishi_resolve import resolve as weishi_resolve  # noqa: E402
from finder_resolve import resolve as finder_resolve  # noqa: E402
from xiaohongshu_resolve import resolve as xiaohongshu_resolve  # noqa: E402
from migu_resolve import resolve as migu_resolve  # noqa: E402


def _load_env_file(path: str) -> None:
    """启动时自加载同目录 .cookie_sync.env（VAR=value 或 VAR='value' 格式）。

    不覆盖已存在的环境变量（显式注入的优先）。这样无论 daemon 由 systemd /
    nohup / 手动哪种方式启动，配置都可靠加载，不会因外部 source 失效而丢 token。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = val
    except Exception:
        pass


_load_env_file(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cookie_sync.env"))

API_TOKEN = os.environ.get("VDL_COOKIE_API_TOKEN", "")
API_PORT = int(os.environ.get("VDL_COOKIE_API_PORT", "18731"))
SYNC_URL = os.environ.get("VDL_COOKIE_SYNC_URL", "https://hanyuxz.top")
SYNC_TOKEN = os.environ.get("VDL_COOKIE_SYNC_TOKEN", "")
SESSDATA = os.environ.get("VDL_BILI_SESSDATA", "")
INTERVAL = int(os.environ.get("VDL_COOKIE_PUSH_INTERVAL", "120"))

_lock = threading.Lock()
# 推送锁：仅串行化「云端 Cookie 推送」自身（推送不启动 Chromium）。
_push_lock = threading.Lock()
# 解析锁：串行化各平台 Playwright 解析，确保任意时刻只有一个 Chromium 实例
# （VPS 内存吃紧，并发会卡死）。注意：解析与推送各用各的锁，互不阻塞——
# 否则推送因网络抖动（urlopen 无 timeout）长期占锁会把所有 /v1/resolve 饿死。
_resolve_lock = threading.Lock()
_state = {"ts": 0, "ok": None, "msg": ""}
# pull-cookie 限流计数（(动作, IP) -> [时间戳]，红队 2026-12-23 收口）
_rate = {}
# 主动推送开关：默认开启；设为 false 时仅收集并缓存 Cookie（供 Railway 经隧道拉取），
# 不再直连 Railway 推送——规避 VPS→Railway 跨境公网链路抖动导致的推送失败。
PUSH_ENABLED = os.environ.get("VDL_COOKIE_PUSH_ENABLED", "true").lower() in ("1", "true", "yes")
# 本地缓存有效期（秒）：/v1/pull-cookie 在有效期内直接返回缓存，避免每次起 Chromium。
COOKIE_TTL = int(os.environ.get("VDL_COOKIE_CACHE_TTL", "1800"))
# 最近一次收集到的 B站 Cookie 缓存（供 Railway 经隧道 /v1/pull-cookie 拉取）。
_cached = {"cookie": "", "cookies": [], "ts": 0, "passed": False, "hit_slider": False}

# 平台 → Playwright 解析函数映射（新增平台在此注册即可）
_RESOLVERS = {
    "douyin": douyin_resolve,
    "kuaishou": kuaishou_resolve,
    "weibo": weibo_resolve,
    "ximalaya_album": ximalaya_album_resolve,
    "iqiyi": iqiyi_resolve,
    "douyu": douyu_resolve,
    "yangshipin": ysp_resolve,
    "1905": m1905_resolve,
    "funshion": fun_resolve,
    "bestv": bestv_resolve,
    "hongguo": hongguo_resolve,
    "inke": inke_resolve,
    "cc": cc_resolve,
    "weishi": weishi_resolve,
    "finder": finder_resolve,
    "xiaohongshu": xiaohongshu_resolve,
    "migu": migu_resolve,
}


PUSH_RETRIES = int(os.environ.get("VDL_COOKIE_PUSH_RETRIES", "2"))
PUSH_RETRY_BACKOFF = int(os.environ.get("VDL_COOKIE_PUSH_BACKOFF", "15"))

# 抖音快路（a_bogus 签名直连）的时间预算常量（见下方 do_resolve 的 douyin 分支）：
# 该快路无内置超时，卡住会拖死整台 daemon，必须在外面加闸。正常快路实测 ~0.7s，
# 20s 绰绰有余；超预算即回落 Playwright（85s 硬上限），总耗时仍可控。
# 这里单独定义成常量只是为了让两处（定义 + 使用）保持同名、便于环境变量覆盖。
_DOUYIN_DIRECT_TIMEOUT = int(os.environ.get("VDL_DOUYIN_DIRECT_TIMEOUT", "20"))


def _collect_and_cache():
    """串行起 Chromium 收集一次 B站 Cookie 并写入 _cached（不推送）。

    用 _resolve_lock 串行化，避免与 /v1/resolve 并发起多个 Chromium 撑爆 VPS 内存。
    等待上限 8s：后台收集是低优先级，用户解析优先，等不到就跳过本轮（120s 后重试）。
    """
    if not _resolve_lock.acquire(blocking=False):
        if not _resolve_lock.acquire(timeout=8):
            logger.info("[collect] 解析占用中，跳过本轮收集（120s 后重试）")
            return None
    try:
        header, passed, hit_slider, cookies = _collect_cookies(SESSDATA)
        with _lock:
            _cached.update(cookie=header, cookies=cookies, ts=int(time.time()),
                           passed=passed, hit_slider=hit_slider)
        return header
    finally:
        _resolve_lock.release()


def _push_once_to_cloud(header):
    """推送一次到云端，返回 (ok, msg)。仅封装底层，不含重试。"""
    try:
        resp = _push_to_cloud(SYNC_URL, SYNC_TOKEN, header)
        return bool(resp and resp.get("ok")), str(resp)[:200]
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:200]


def do_push(wait: bool = True):
    """收集并（可选）推送一次 B站 Cookie。

    - 收集始终执行并写入 _cached（Railway 可经隧道拉取，独立于推送成败）。
    - 推送受 VDL_COOKIE_PUSH_ENABLED 开关控制：默认开启，采用「重试 + 退避」，
      且推送与解析已拆锁（见 _resolve_lock），推送抖动不再饿死 /v1/resolve。
    - 推送失败仅更新状态、不刷屏（避免 VPS→Railway 跨境链路抖动时日志刷屏）。
    - 关闭主动推送（PUSH_ENABLED=false）时仅维持缓存供 Railway 拉取。
    """
    if not PUSH_ENABLED:
        try:
            _collect_and_cache()
        except Exception as e:  # noqa: BLE001
            with _lock:
                _state.update(ts=int(time.time()), ok=False,
                              msg="collect failed: %s" % str(e)[:120])
        return False, {"error": "push disabled (Railway pulls instead)"}
    if not _push_lock.acquire(blocking=False):
        if not wait:
            return False, {"error": "push already in progress"}
        _push_lock.acquire()  # 阻塞等待上一轮完成
    try:
        try:
            header = _collect_and_cache()
        except Exception as e:  # noqa: BLE001
            with _lock:
                _state.update(ts=int(time.time()), ok=False,
                              msg="collect failed: %s" % str(e)[:120])
            return False, {"error": "collect failed: %s" % str(e)[:120]}
        last_err = None
        for attempt in range(1, PUSH_RETRIES + 1):
            ok, msg = _push_once_to_cloud(header)
            if ok:
                with _lock:
                    _state.update(ts=int(time.time()), ok=True, msg="pushed ok")
                return True, {"ok": True, "msg": msg}
            last_err = msg
            if attempt < PUSH_RETRIES:
                time.sleep(PUSH_RETRY_BACKOFF)
        with _lock:
            _state.update(ts=int(time.time()), ok=False,
                          msg="push failed after %d tries: %s" % (PUSH_RETRIES, last_err))
        return False, {"error": "push failed after %d tries: %s" % (PUSH_RETRIES, last_err)}
    finally:
        _push_lock.release()


def _kill_all_chromium():
    """清掉所有残留 chrome-headless 进程（Playwright 的 browser.close() 偶发漏杀，
    1.6GB 小内存 VPS 上孤儿 chromium 会拖慢后续解析甚至导致 Railway 90s 超时）。
    do_resolve 串行化 + 每次解析前清理，保证同一时刻只有本次解析的 chromium 存活。"""
    try:
        out = subprocess.run(
            ["ps", "-eo", "pid=,comm="],
            capture_output=True, text=True, timeout=5,
        ).stdout
        for line in out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or "chrom" not in parts[1].lower():
                continue
            try:
                pid = int(parts[0])
                if pid > 0 and pid != os.getpid():
                    os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass
    except Exception:
        pass


def _prune_profile_caches(max_age_hours: float = 48.0) -> int:
    """清理各 Playwright profile 目录下的 Chromium 缓存（保留登录态数据）。

    背景：bili_profile 等持久 profile 是「登录态持久化」设计（删了要重新扫码），
    但其中 Default/Cache、Code Cache、GPUCache 等纯缓存目录会无限膨胀
    （实测 bili_profile 1.1G 里 1004M 是 Cache）。这里只删缓存目录，
    不动 Cookies/IndexedDB/Local Storage 等登录态数据；超时超过 max_age_hours
    的文件才删（避免删到正在运行的浏览器刚写的新缓存）。
    """
    import shutil
    root = Path(__file__).resolve().parent
    n = 0
    freed = 0
    try:
        for prof in root.glob("*_profile"):
            if not prof.is_dir():
                continue
            for cache_dir in ("Default/Cache", "Default/Code Cache", "Default/GPUCache",
                              "Default/DawnWebGPUCache", "Default/Service Worker/CacheStorage",
                              "Default/Service Worker/ScriptCache"):
                p = prof / cache_dir
                if not p.exists():
                    continue
                # 只删 48h 前写入的缓存文件；目录本身保留
                try:
                    for f in p.rglob("*"):
                        if f.is_file():
                            try:
                                if time.time() - f.stat().st_mtime > max_age_hours * 3600:
                                    sz = f.stat().st_size
                                    f.unlink(missing_ok=True)
                                    freed += sz
                                    n += 1
                            except OSError:
                                pass
                    # 清完后把空的深层目录也清掉
                    for d in sorted(p.rglob("*"), key=lambda x: -len(str(x))):
                        if d.is_dir() and not any(d.iterdir()):
                            try:
                                d.rmdir()
                            except OSError:
                                pass
                except Exception:
                    pass
    except Exception:
        pass
    if n:
        logger.info("[prune] profile caches: removed %s files, freed %s MB", n, int(freed / 1024 / 1024))
    return n


def _prune_loop():
    """每 12 小时清一次 profile 缓存；启动先跑一次。"""
    while True:
        try:
            _prune_profile_caches()
        except Exception:
            pass
        time.sleep(12 * 3600)


def _url_is_safe(url: str) -> bool:
    """SSRF 纵深防御（红队 2026-12-23）：/v1/resolve 的 url 会被 Playwright 型
    resolver 真正 goto 打开，若不加校验，持令牌者可让 VPS 浏览器访问内网/云元数据。
    仅放行 http/https 且非私网/环回/链路本地/云元数据的地址，作为 resolver 各自
    域名白名单之外的兜底（正常平台链接均为公网 https，不受影响）。
    """
    if not url:
        return False
    p = urlparse(url)
    if p.scheme.lower() not in ("http", "https"):
        return False
    host = (p.hostname or "").lower()
    if not host:
        return False
    # 环回 / 链路本地 / 私网 / 云元数据 / 保留段
    if host in ("localhost", "0.0.0.0", "::1", "169.254.169.254", "metadata.google.internal"):
        return False
    if host.startswith("127.") or host == "::1" or host.startswith("10.") \
            or host.startswith("192.168.") or host.startswith("169.254."):
        return False
    if host.startswith("172."):
        try:
            second = int(host.split(".")[1])
            if 16 <= second <= 31:
                return False
        except (ValueError, IndexError):
            pass
    return True


def do_resolve(platform, url, cookie=""):
    """用 Playwright 解析指定平台视频。用 _resolve_lock 串行化 Chromium，
    与推送锁独立，避免被云端推送的网络抖动饿死。

    ``cookie``：可选登录态 Cookie，仅透传给支持该平台的平台（如 finder 微信
    视频号 worker 用其注入浏览器会话）；其余平台 resolver 不接受该参数，传空串。
    """
    resolver = _RESOLVERS.get(platform)
    if resolver is None:
        return False, "不支持的平台: %s" % platform
    if not _url_is_safe(url):
        return False, "非法的链接（协议或地址不允许）"
    # 抖音快路：a_bogus 签名纯 HTTP 直连（免 Chromium、不占 _resolve_lock，
    # 实测 ~0.7s/条 vs Playwright 20s+）。签名被抖音风控升级打掉或链接
    # 非视频页时才回落 Playwright 浏览器方案，快路失败对用户透明。
    if platform == "douyin":
        # 🔴 2026-10-26 实测修复：快路 douyin_direct.resolve() 是纯 HTTP 直连，
        # **没有任何超时保护**（urllib/requests 未设 timeout），一旦卡在读 socket
        # 上就永久挂住（curl 实测新链接 100s / 115s 全无响应）。更糟的是它跑在
        # _resolve_lock **之外**，不受下方 Playwright 那条 85s 硬兜底约束 ——
        # 于是 /v1/resolve 永不返回、 hung 线程只增不减，最后连已解析过的链接
        # 也一起卡死（整台 daemon 被拖死）。
        # 这里给它 20s 预算：超时或异常一律**回落 Playwright**（有 85s 上限，
        # 必定返回 ok/错误），保证 /v1/resolve 最坏 ~105s 内必有结论。
        try:
            _dex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            _dfut = _dex.submit(douyin_direct.resolve, url)
            try:
                return True, _dfut.result(timeout=_DOUYIN_DIRECT_TIMEOUT)
            except concurrent.futures.TimeoutError:
                # shutdown(wait=False)：卡死的线程无法强杀，只能不再等它；
                # 它在后台自然结束后结果被丢弃，不影响本次回落。
                _dex.shutdown(wait=False)
                logger.warning(
                    "[douyin-direct] %ss 未返回（疑似卡在读 socket），回落 Playwright: %s",
                    _DOUYIN_DIRECT_TIMEOUT, url[:80])
        except douyin_direct.VideoNotFoundError as e:
            # 签名有效但视频确证不存在：确定性结论，回落浏览器也是同样结果
            return False, str(e)
        except Exception as e:  # noqa: BLE001
            logger.warning("[douyin-direct] 直连失败，回落 Playwright: %s", str(e)[:150])
    if not _resolve_lock.acquire(blocking=False):
        # 上一轮 Chromium 还在跑：最多等 8s（避免并发请求无限排队 + 线程堆积
        # 撑爆小内存 VPS；等不到就返回「解析忙」让 Railway 端给用户可读提示）
        if not _resolve_lock.acquire(timeout=8):
            return False, "解析服务正忙（上一个解析任务未完成），请稍后重试"
    try:
        # 解析前清残留 chromium：上一轮若异常退出（客户端断连/超时杀线程），
        # browser.close() 的 finally 未必执行，孤儿会占内存拖慢本轮。
        _kill_all_chromium()
        # 硬超时兜底：worker 内部已有时间预算，但 VPS 内存压力下 Playwright 启动
        # 可能显著变慢（>90s），超出 Railway 限时。这里强制 85s 上限，超时杀
        # chromium 并返回干净错误，避免请求堆积在 _resolve_lock 后饿死后续请求。
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        # 仅接受 cookie 参数的平台透传（finder 微信视频号 / migu 咪咕）
        if platform in ("finder", "migu") and cookie:
            fut = ex.submit(resolver, url, cookie=cookie)
        else:
            fut = ex.submit(resolver, url)
        try:
            result = fut.result(timeout=85)
            ex.shutdown(wait=False)
            return True, result
        except concurrent.futures.TimeoutError:
            # shutdown(wait=False)：不阻塞等待卡死的 worker 线程（线程无法强杀，
            # 但 chromium 已被清掉，线程会在下次访问页面时自然抛错退出）
            ex.shutdown(wait=False)
            _kill_all_chromium()
            return False, "解析超时（>85s，VPS 资源紧张或平台变慢），请稍后重试"
    except Exception as e:
        _kill_all_chromium()
        return False, str(e)[:300]
    finally:
        _kill_all_chromium()
        _resolve_lock.release()


def _loop():
    while True:
        do_push()
        time.sleep(INTERVAL)


# ── 运行时自检（红队 2026-12-23 深挖：cookie daemon /healthz 级联自检）──────── #
# 旧 /healthz 只回 ok:true + ts，掩盖「SESSDATA 未配 / cookie 缓存失效」等失明状态。
# 本 daemon 是 B 站 Cookie 采集与各平台 Playwright 解析的唯一真源，失明 = 下游
# 全部 B 站解析失效、多平台 resolve 挂掉。
def _self_check() -> dict:
    checks = []

    def _add(name, level, ok, detail=""):
        checks.append({"name": name, "level": level, "ok": ok, "detail": detail})

    # 1) B 站 SESSDATA：未配 = Cookie 采集无从谈起，B 站解析全挂。
    if SESSDATA:
        _add("sessdata", "ok", True, "configured")
    else:
        _add("sessdata", "error", False, "VDL_BILI_SESSDATA 未配置（B 站 Cookie 采集失效）")

    # 2) 鉴权令牌：API_TOKEN / SYNC_TOKEN 全空 = 端点无人可鉴权。
    #    _check_token 对空 token 是 fail-closed（return False），故为 warn 而非 error。
    if API_TOKEN or SYNC_TOKEN:
        _add("auth_token", "ok", True, "configured")
    else:
        _add("auth_token", "warn", False, "API/SYNC 令牌均未配置")

    # 3) Cookie 缓存新鲜度：空或过期 = /v1/pull-cookie 返回空，B 站解析降级。
    try:
        cookie = _cached.get("cookie", "")
        ts = int(_cached.get("ts") or 0)
        fresh = bool(cookie) and (time.time() - ts) < COOKIE_TTL
        _add("cookie_fresh", "ok" if fresh else "warn", fresh,
             "新鲜" if fresh else ("缓存过期/为空" if cookie else "尚无缓存"))
    except Exception as e:  # noqa: BLE001
        _add("cookie_fresh", "warn", False, f"缓存状态读取失败: {e}")

    # 4) 平台解析器注册数（能力面）。
    try:
        _add("resolvers", "ok", True, f"{len(_RESOLVERS)} 个平台解析器")
    except Exception:  # noqa: BLE001
        _add("resolvers", "warn", False, "解析器表不可用")

    errors = [c for c in checks if c["level"] == "error"]
    return {"status": "degraded" if errors else "ok", "service": "vdl-cookie",
            "checks": checks, "error_count": len(errors)}


class _Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_token(self, q, headers=None):
        token = q.get("token", [""])[0]
        # 红队 2026-12-23 收口：token 允许走 Authorization: Bearer 头（URL query 会进
        # access log / 反代日志 / 进程命令行快照，改用头避免令牌泄漏）。仍兼容旧
        # query 方式（向后兼容，Railway 老版本仍用 query）。
        if headers is not None:
            try:
                auth = (headers.get("Authorization") or headers.get("authorization") or "").strip()
                if auth.lower().startswith("bearer "):
                    token = auth[7:].strip()
            except Exception:
                pass
        if not token:
            return False
        import hmac
        # compare_digest：恒定时间比较，消除时序侧信道（红队 2026-12-23 收口）。
        if API_TOKEN and hmac.compare_digest(token, API_TOKEN):
            return True
        if SYNC_TOKEN and hmac.compare_digest(token, SYNC_TOKEN):
            return True
        return False

    def _rate_ok(self, key: str, limit: int = 10, window: int = 60) -> bool:
        """滑动窗口限流（按 IP + 动作维度，红队 2026-12-23 收口）。

        /v1/pull-cookie 返回 B 站 Cookie 明文，即便令牌有效也应限频，降低令牌
        泄露后的批量抽取面。
        """
        now = time.time()
        ip = (getattr(self, "client_address", ("?", 0)) or ("?", 0))[0]
        k = (key, str(ip))
        with _lock:
            hits = [t for t in _rate.get(k, []) if now - t < window]
            if len(hits) >= limit:
                _rate[k] = hits
                return False
            hits.append(now)
            _rate[k] = hits
            return True

    def do_GET(self):
        p = urlparse(self.path)
        path = p.path
        q = parse_qs(p.query)
        headers = self.headers
        if path == "/healthz":
            report = _self_check()
            self._send(200 if report["status"] == "ok" else 503, report)
            return
        # 供 Railway 经反向隧道主动拉取本地缓存的 B站 Cookie（替代 VPS 主动推送，
        # 规避 VPS→Railway 跨境公网链路抖动）。Railway 经本机隧道代理 127.0.0.1:18889
        # 转发到本机 127.0.0.1:18731 即达此端点。
        if path == "/v1/pull-cookie":
            if not self._check_token(q, headers):
                self._send(403, {"error": "forbidden"})
                return
            if not self._rate_ok("pull-cookie"):
                self._send(429, {"error": "rate limited"})
                return
            with _lock:
                fresh = _cached.get("cookie") and (time.time() - _cached["ts"]) < COOKIE_TTL
            if not fresh:
                try:
                    _collect_and_cache()
                except Exception:  # noqa: BLE001
                    pass  # 收集失败也尽量返回已有缓存
            with _lock:
                c = dict(_cached)
            self._send(200, {
                "ok": True,
                "domain": "bilibili.com",
                "cookie": c.get("cookie", ""),
                "cookies": c.get("cookies", []),
                "ts": c.get("ts", 0),
                "passed": c.get("passed", False),
                "hit_slider": c.get("hit_slider", False),
            })
            return
        # 通用 resolve 端点：/v1/resolve?platform=xx&url=yy
        # 兼容旧路径 /v1/<platform>/resolve?url=yy
        platform = None
        if path == "/v1/resolve":
            platform = q.get("platform", [""])[0]
        elif path.startswith("/v1/") and path.endswith("/resolve"):
            platform = path[len("/v1/"):-len("/resolve")]
        if platform is not None:
            if not self._check_token(q, headers):
                self._send(403, {"error": "forbidden"})
                return
            url = q.get("url", [""])[0]
            if not url:
                self._send(400, {"error": "missing url"})
                return
            # 可选登录态 Cookie（如微信视频号 finder 需要）；其余平台忽略
            cookie = q.get("cookie", [""])[0]
            ok, result = do_resolve(platform, url, cookie=cookie)
            if not ok:
                # 业务失败（链接无效/需登录/视频删除/未开播等）返回 200 + ok:false，
                # 让 Railway 端 _call_vps_worker 透传真实业务原因；只有解析器
                # 内部异常才返回 5xx。
                self._send(200, {"ok": False, "error": result})
                return
            # 成功：透传 worker 返回的 dict（worker 内部自带 ok:true）
            self._send(200, result)
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        p = urlparse(self.path)
        if p.path == "/v1/push":
            q = parse_qs(p.query)
            if not self._check_token(q, self.headers):
                self._send(403, {"error": "forbidden"})
                return
            ok, resp = do_push(wait=False)
            with _lock:
                st = dict(_state)
            self._send(200, {"ok": ok, "result": resp, "last": st})
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, *a):
        pass


def main():
    t = threading.Thread(target=_loop, daemon=True, name="cookie-loop")
    t.start()
    # profile 缓存清理（12h 周期）：防持久 profile 的 Chromium 缓存无限膨胀撑爆 VPS 磁盘
    tp = threading.Thread(target=_prune_loop, daemon=True, name="prune-loop")
    tp.start()
    # 红队 2026-12-23 收口：仅监听本机回环。本服务持有 B 站 SESSDATA（登录态明文）
    # 与 17 个平台的 Playwright 解析器（可被滥用为 SSRF/免费代理），且设计上只被
    # Railway 经本机隧道（127.0.0.1:18889 → 127.0.0.1:18731）访问，无任何公网直连
    # 需求。原来监听 0.0.0.0 会把「令牌一旦泄露」的后果从内网放大到公网可直达。
    host = os.environ.get("VDL_COOKIE_BIND_HOST", "127.0.0.1")
    srv = ThreadingHTTPServer((host, API_PORT), _Handler)
    print(f"✅ cookie daemon up: loop={INTERVAL}s api={host}:{API_PORT}", flush=True)
    logger.info("cookie daemon 启动: loop=%ss api=0.0.0.0:%s pid=%s", INTERVAL, API_PORT, os.getpid())
    atexit.register(lambda: logger.info("cookie daemon 正常退出 pid=%s", os.getpid()))
    try:
        srv.serve_forever()
    except BaseException:
        logger.critical("HTTP 服务循环异常终止", exc_info=True)
        raise


if __name__ == "__main__":
    main()
