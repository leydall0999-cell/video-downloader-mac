"""成片挑选必须排除 `.nomusic.mp4` sidecar（2026-12-02 事故回归）。

事故现场：一集拆 4 个观点，4 条 `*_标题.txt` 都在源目录，但合集里只有 1 个标题。
真因是 `app._commentary_run` 用 `glob(f"{stem}*.mp4")` 找成片时把
`<成片>.nomusic.mp4` 也匹配了进来；它与正式片是同一份内容的硬链接，大小/mtime 完全相同
⇒ 排序不稳定，4 条里 3 条把 output_path 记成了 nomusic 版本。标题按正式片名存，
合集聚合时按 output_path 的 stem 去找 ⇒ 3 条匹配不到。

覆盖：
  A. nomusic 与正式片并存（含 nomusic 的 mtime 更晚的最坏情况）→ 必须挑正式片
  B. 主 stem 找不到时回退到 base stem，仍要排除 nomusic
  C. 排除输入文件本身（避免把上传的源片当成成片）
  D. 合集聚合时 output_path 指向历史 nomusic 名 → 标题要能兜底找到
"""
import os
import sys
import tempfile
import time
import shutil
from pathlib import Path

_SERVER_DIR = str(Path(__file__).resolve().parent.parent)
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

import app as server_app  # noqa: E402


def _touch_but_newer(path: str, seconds: int = 30) -> None:
    t = time.time() + seconds
    os.utime(path, (t, t))


def main() -> int:
    root = tempfile.mkdtemp(prefix="vdl_output_pick_")
    try:
        # ── A. 同名正式片 + nomusic，且 nomusic 时间戳更晚（旧逻辑必踩）
        stem = "情满四合院 第2集-寡妇的示弱经济学-解说完成202612021400"
        main_mp4 = os.path.join(root, stem + ".mp4")
        side_mp4 = os.path.join(root, stem + ".nomusic.mp4")
        with open(main_mp4, "wb") as f:
            f.write(b"MAIN" * 2000)
        shutil.copy2(main_mp4, side_mp4)
        _touch_but_newer(side_mp4)
        got = server_app._pick_commentary_output(Path(root), (stem,), "input-source.mp4")
        assert got is not None and got.name == os.path.basename(main_mp4), (
            f"应挑正式片，实际 {got}")
        print("  A nomusic 时间戳更晚仍挑正式片 ✅")

        # ── B. 主 stem 不存在 → 回退 base，仍排除 nomusic
        base = "deadbeef1234"
        base_mp4 = os.path.join(root, base + ".mp4")
        base_side = os.path.join(root, base + ".nomusic.mp4")
        with open(base_mp4, "wb") as f:
            f.write(b"BASE" * 1000)
        shutil.copy2(base_mp4, base_side)
        _touch_but_newer(base_side)
        got = server_app._pick_commentary_output(
            Path(root), ("这集没有这个文件", base), "input-source.mp4")
        assert got is not None and got.name == os.path.basename(base_mp4), (
            f"回退后应挑正式片，实际 {got}")
        print("  B stem 回退仍挑正式片 ✅")

        # ── C. 输入文件本身要排除
        got = server_app._pick_commentary_output(
            Path(root), (base,), os.path.basename(base_mp4))
        assert got is None, f"输入文件不应被当成成片，实际 {got}"
        print("  C 输入源片被排除 ✅")

        # ── D. 合集聚合的历史 nomusic output_path → 标题兜底
        d = os.path.join(root, "drama")
        os.makedirs(d, exist_ok=True)
        _pstem = "剧-观点1-解说完成202612021400.nomusic"
        mp4 = os.path.join(d, _pstem + ".mp4")
        with open(mp4, "wb") as f:
            f.write(b"VIDEO" * 1000)
        with open(os.path.join(d, "剧-观点1-解说完成202612021400_标题.txt"), "w",
                  encoding="utf-8") as f:
            f.write("主标题：从正式片名找到的标题\n")
        # 聚合要求至少 2 条，再造一条观点 2（也故意用 nomusic 路径）
        _pstem2 = "剧-观点2-解说完成202612021400.nomusic"
        mp4_2 = os.path.join(d, _pstem2 + ".mp4")
        with open(mp4_2, "wb") as f:
            f.write(b"VIDEO2" * 1000)
        with open(os.path.join(d, "剧-观点2-解说完成202612021400_标题.txt"), "w",
                  encoding="utf-8") as f:
            f.write("主标题：第二条\n")

        pid = "pickparent"
        kids = ["pickkid1", "pickkid2"]
        server_app.commentary_jobs[pid] = {
            "title": "剧", "viewpoint_children": [
                {"job_id": kids[0], "viewpoint": "观点1"},
                {"job_id": kids[1], "viewpoint": "观点2"},
            ],
        }
        for k, p in zip(kids, (mp4, mp4_2)):
            server_app.commentary_jobs[k] = {
                "status": "completed", "output_path": p, "parent_script_job": pid,
            }
        try:
            server_app._maybe_build_viewpoint_parts(kids[0])
        finally:
            server_app.commentary_jobs.pop(pid, None)
            for k in kids:
                server_app.commentary_jobs.pop(k, None)
        parts_dir = os.path.join(d, "剧-解说完成202612021400_分段")
        tf = os.path.join(parts_dir, "01_标题.txt")
        assert os.path.isfile(tf), f"合集里缺标题：{os.listdir(parts_dir)}"
        assert "从正式片名找到的标题" in open(tf, encoding="utf-8").read(), (
            "标题兜底没生效")
        print("  D 历史 nomusic 路径的标题兜底 ✅")
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print("✅ 成片挑选 / nomusic 排除 / 标题兜底全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
