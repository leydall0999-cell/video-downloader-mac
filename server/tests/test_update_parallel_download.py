"""更新包「分段并发下载」的行为锁（2026-12-05）。

背景：更新包改走 Cloudflare R2 后，单连接 2 MB/s、6 连接 4.2 MB/s。
为吃到多连接带宽，`_http_download_parallel` 会先探测 Range 再分段下载。

必须锁住两条硬约束（任一条破了就会给用户装坏包）：
  1. 支持 Range 时：分段拼出来的字节**必须与原文件完全一致**；
  2. 不支持 Range（或分片失败）时：**必须退回单流**，且结果依然正确。

用本地 http.server 造两种服务端，不依赖外网、不依赖 R2。
"""
from __future__ import annotations

import hashlib
import http.server
import os
import socket
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import routers.system as system  # noqa: E402

PAYLOAD = os.urandom(5 * 1024 * 1024)   # 5MB，超过 _DL_MIN_PARALLEL_BYTES(4MB)
EXPECT = hashlib.sha256(PAYLOAD).hexdigest()


class _RangeHandler(http.server.BaseHTTPRequestHandler):
    """支持 Range 的极简服务端（206）。"""

    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        rng = self.headers.get("Range", "")
        total = len(PAYLOAD)
        if rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start = int(a or 0)
            end = int(b) if b else total - 1
            end = min(end, total - 1)
            body = PAYLOAD[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, total))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(total))
        self.end_headers()
        self.wfile.write(PAYLOAD)

    def log_message(self, *args):  # 静音
        pass


class _NoRangeHandler(_RangeHandler):
    """忽略 Range，永远返回 200 整包（模拟不支持分段的服务端）。"""

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.end_headers()
        self.wfile.write(PAYLOAD)


def _serve(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d/pkg.bin" % srv.server_address[1]


def test_parallel_download_bytes_exact(tmp_path):
    """支持 Range：分段下载结果必须逐字节一致，且进度单调不减。"""
    srv, url = _serve(_RangeHandler)
    try:
        dest = tmp_path / "out.bin"
        pcts = []
        system._http_download_parallel(
            url, dest, timeout=20, workers=4,
            on_progress=lambda d, t: pcts.append(int(d * 100 / t)),
        )
        assert dest.read_bytes() == PAYLOAD
        assert hashlib.sha256(dest.read_bytes()).hexdigest() == EXPECT
        assert pcts, "多线程下载必须上报进度"
        assert pcts == sorted(pcts), f"进度必须单调不减，实际 {pcts}"
        assert pcts[-1] == 100
        # 分片临时文件不能残留
        assert not list(tmp_path.glob("*.part*"))
    finally:
        srv.shutdown()


def test_parallel_falls_back_when_no_range(tmp_path):
    """服务端不支持 Range：必须退回单流，结果仍正确。"""
    srv, url = _serve(_NoRangeHandler)
    try:
        dest = tmp_path / "out.bin"
        system._http_download_parallel(url, dest, timeout=20, workers=4)
        assert dest.read_bytes() == PAYLOAD
    finally:
        srv.shutdown()


def test_parallel_falls_back_on_small_file(tmp_path):
    """小于阈值的小文件直接走单流（不值得分段）。"""
    global PAYLOAD
    saved = PAYLOAD
    try:
        PAYLOAD = b"x" * 1024
        srv, url = _serve(_RangeHandler)
        try:
            dest = tmp_path / "small.bin"
            system._http_download_parallel(url, dest, timeout=20, workers=4)
            assert dest.read_bytes() == PAYLOAD
        finally:
            srv.shutdown()
    finally:
        PAYLOAD = saved
