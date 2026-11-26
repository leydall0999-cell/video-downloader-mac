#!/usr/bin/env python3
"""回归：下载「假完成」与「文件在根目录却 409」两个修复（2026-11-27）。

背景：
  1) HLS 分片 `x.mp4.part-Frag476` 的 pathlib.suffix 是 `.part-Frag476`（≠ `.part`），
     旧 `_locate_output` 的 `p.suffix != ".part"` 会把分片当成品，标记 completed，
     之后点保存 409、分片被清理 → 文件彻底没了。
  2) 桌面「保存到本机」把文件落到 ~/Downloads/ 根目录（不在清理范围），但任务
     filepath 指向中转目录，被 TTL 清掉后 file_expired=True → 保存 409，
     而用户要的文件其实就在根目录。

本测试直接读源码做结构断言（不启服务、不弹窗、不写用户家目录）。
运行：cd server && python tests/test_download_completion_guard.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SERVER = REPO / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp(prefix="vdl_dlguard_"))

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def main() -> None:
    print("▶ _locate_output 分片排除")
    src = (SERVER / "downloader.py"). read_text(encoding="utf-8")
    start = src.index("def _locate_output(")
    end = src.index("\ndef ", start + 10)
    fn = src[start:end]
    check("按名字排除所有 .part 系分片", '".part" not in p.name' in fn)
    _code_lines = [ln for ln in fn.splitlines() if not ln.strip().startswith("#")]
    check("不再用 suffix != '.part' 的旧判断",
          not any("p.suffix !=" in ln for ln in _code_lines))
    check("排除 ytdl/临时态", ".ytdl" in fn and ".tmp" in fn)
    check("空候选时抛 ResolveError", "raise ResolveError" in fn)

    # 行为验证：造一个只有分片、没有成品的目录，_locate_output 必须抛错而不是返回分片
    import downloader  # noqa: E402
    work = Path(tempfile.mkdtemp(prefix="vdl_locout_"))
    (work / "情满四合院 第32集.mp4.part-Frag476").write_bytes(b"frag" * 1024)
    (work / "情满四合院 第32集.mp4.part-Frag475.part").write_bytes(b"frag" * 1024)
    (work / "情满四合院 第32集.mp4.ytdl").write_text("{}", encoding="utf-8")
    threw = False
    try:
        downloader._locate_output({}, work)
    except Exception:
        threw = True
    check("只有分片时抛错（不再假完成）", threw)

    good = work / "情满四合院 第32集.mp4"
    good.write_bytes(b"video" * 1024)
    got = downloader._locate_output({}, work)
    check("成品存在时正确返回成品", got == good, f"got={got}")

    print("▶ download_file 根目录回退")
    core = (SERVER / "routers" / "core.py").read_text(encoding="utf-8")
    dstart = core.index("def download_file(")
    dend = core.index("\ndef ", dstart + 10)
    dfn = core[dstart:dend]
    check("回退查 ~/Downloads/<filename>", "'Downloads' / task.filename" in dfn)
    check("回退在 409 之前", dfn.index("task.filename") < dfn.index("status_code=409"))
    check("限定 completed 才回退", "task.status == 'completed'" in dfn)

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
