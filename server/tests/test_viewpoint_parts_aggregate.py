"""多观点「_分段」合集聚合的并发/兜底回归（2026-12-02 新增）。

背景：发 1.1.39 前代码审查发现，`app._maybe_build_viewpoint_parts()` 有两个会伤到
用户的缺陷，都已修掉，这里钉住不许回归：

  ① **静默覆写成片**：最后两条子任务几乎同时收尾时，两个线程会同时通过「全部结束」
     的检查、各自聚合一遍。一个 `os.link` 成功，另一个落进 `copy2` 兜底，而兜底的
     目标正是刚 link 出来的**同一个 inode**（= 源成片）⇒ 用户那条视频被覆写成另一
     个观点的内容，全程无任何报错。
     ⚠️ 附加事实：本机（以及注入了 sitecustomize 的环境）`os.link` 对**已存在**目标
     抛的是 `PermissionError` 而不是 `FileExistsError`，所以「按异常类型区分」本身
     就是错的 —— 定版做法是「拷贝到临时名 → 仅当目标仍不存在才 os.replace」。

  ② **同分钟混批**：成片名里的「解说完成<戳>」只到分钟，同一部剧同一分钟内跑两批
     会算出同一个「_分段」目录 ⇒ 清单互相覆盖、两批视频混在一起。
     定版做法：目录里写 `.parts_owner` 记录 parent job，发现被别的批次占用就退一个
     带批次号的名字。

覆盖：
  A. 5 线程并发触发 → 只聚合一次；源成片 sha 不变；无 .tmp 残留
  B. 竞态窗口（检查时目标「不存在」、link 时已存在）→ 已有文件被保留、源成片不变
  C. 跨卷（link 抛 EXDEV）→ 走拷贝，源片不变、副本内容与源一致
  D. 同剧同分钟两批 → 分到两个不同目录，各自条数正确
  E. 幂等：状态丢失后重跑不重复加条目

设计约束：只用 tempfile 造目录，不写用户家目录、不联网、不碰真实成片。
"""
import hashlib
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

_SERVER_DIR = str(Path(__file__).resolve().parent.parent)
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

import app as server_app  # noqa: E402  先完成 app 初始化


def _sha(p: str) -> str:
    with open(p, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _make_batch(root: str, tag: str, drama: str, stamp: str, n: int,
                parent_id: str | None = None):
    """造 n 条假成片 + 父子 job 表，返回 (outs, parent_id, kids)。"""
    work = os.path.join(root, f"out_{tag}")
    os.makedirs(work, exist_ok=True)
    outs = []
    for i in range(1, n + 1):
        p = os.path.join(work, f"{drama}-观点{i}-解说完成{stamp}.mp4")
        with open(p, "wb") as f:
            f.write(os.urandom(64_000) + str(i).encode() * 500)
        outs.append(p)
    pid = parent_id or f"par{tag}"
    server_app.commentary_jobs[pid] = {"title": drama, "viewpoint_children": []}
    kids = []
    for i, p in enumerate(outs, 1):
        kid = f"kid{tag}{i}"
        server_app.commentary_jobs[kid] = {
            "status": "completed", "output_path": p, "parent_script_job": pid,
            "viewpoint_title": f"观点{i}",
        }
        server_app.commentary_jobs[pid]["viewpoint_children"].append(
            {"job_id": kid, "viewpoint": f"观点{i}"})
        kids.append(kid)
    return outs, pid, kids


def case_concurrent(root: str) -> int:
    outs, pid, kids = _make_batch(root, "A", "并发剧 第1集", "202612021200", 5)
    before = {p: _sha(p) for p in outs}
    errs = []
    gate = threading.Barrier(len(kids))

    def run(k):
        try:
            gate.wait(timeout=5)
            server_app._maybe_build_viewpoint_parts(k)
        except Exception as e:                     # noqa: BLE001
            errs.append(repr(e))

    ts = [threading.Thread(target=run, args=(k,)) for k in kids]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    d = server_app.commentary_jobs[pid].get("parts_dir") or ""
    assert not errs, f"并发调用抛异常：{errs[:2]}"
    assert d and os.path.isdir(d), "未生成合集目录"
    names = os.listdir(d)
    mp4 = sorted(n for n in names if n.endswith(".mp4"))
    assert len(mp4) == 5, f"合集目录条数应为 5，实际 {len(mp4)}：{mp4}"
    assert not [n for n in names if ".tmp-" in n], f"残留临时文件：{names}"
    assert {p: _sha(p) for p in outs} == before, "源成片内容被改写了（数据损坏）"
    for p in outs:
        sp = os.path.splitext(p)[0] + ".parts.json"
        assert os.path.isfile(sp), f"缺 sidecar：{sp}"
    # E. 幂等：模拟父任务状态丢失后重跑 → 不重复加条目
    server_app.commentary_jobs[pid].pop("parts_dir", None)
    server_app._maybe_build_viewpoint_parts(kids[0])
    assert len(os.listdir(d)) == len(names), "重跑后又多出了条目（不幂等）"
    assert {p: _sha(p) for p in outs} == before, "重跑把源成片改坏了"
    return len(names)


def case_race_existing(root: str) -> None:
    """竞态窗口：`os.path.exists(dst)` 第一次返回 False（看起来还没人建），
    link 时目标其实已存在 —— 必须原样保留已有文件，且不碰源成片。"""
    outs, pid, kids = _make_batch(root, "B", "竞态剧 第1集", "202612021201", 3)
    d = os.path.join(os.path.dirname(outs[0]), "竞态剧 第1集-解说完成202612021201_分段")
    os.makedirs(d, exist_ok=True)
    existing = {}
    for i in range(1, 4):
        q = os.path.join(d, f"0{i}_观点{i}.mp4")
        with open(q, "wb") as f:
            f.write(b"EXISTING-" + str(i).encode())
        existing[q] = _sha(q)
    before = {p: _sha(p) for p in outs}

    real_exists = os.path.exists
    seen = {}
    shadow = {os.path.abspath(q) for q in existing}

    def _once_false(p):
        ap = os.path.abspath(p)
        if ap in shadow:
            n = seen.get(ap, 0)
            seen[ap] = n + 1
            if n == 0:
                return False            # 第一次「看起来还不存在」→ 进入 link 分支
        return real_exists(p)

    os.path.exists = _once_false
    try:
        server_app._maybe_build_viewpoint_parts(kids[0])
    finally:
        os.path.exists = real_exists

    assert {q: _sha(q) for q in existing} == existing, "已有的合集文件被覆盖了"
    assert {p: _sha(p) for p in outs} == before, "源成片被改写了（数据损坏）"


def case_cross_device(root: str) -> None:
    """跨卷：link 抛 EXDEV → 走临时名拷贝 + replace，源片必须完好、副本内容一致。"""
    outs, pid, kids = _make_batch(root, "C", "跨卷剧 第1集", "202612021202", 3)
    before = {p: _sha(p) for p in outs}
    real_link = os.link

    def _exdev(src, dst, **kw):
        raise OSError(18, "Invalid cross-device link")   # errno.EXDEV

    os.link = _exdev
    try:
        server_app._maybe_build_viewpoint_parts(kids[0])
    finally:
        os.link = real_link

    d = server_app.commentary_jobs[pid].get("parts_dir") or ""
    assert d and os.path.isdir(d), "跨卷时未生成合集目录"
    assert {p: _sha(p) for p in outs} == before, "跨卷拷贝把源成片改坏了"
    for i, p in enumerate(outs, 1):
        cp = os.path.join(d, f"{i:02d}_观点{i}.mp4")
        assert os.path.isfile(cp), f"缺副本：{cp}"
        assert _sha(cp) == before[p], f"副本内容与源不一致：{cp}"
    assert not [n for n in os.listdir(d) if ".tmp-" in n], "跨卷分支残留临时文件"


def case_same_minute(root: str) -> None:
    """同一部剧、同一分钟跑两批 → 不许混进同一个「_分段」目录。"""
    outs1, pid1, kids1 = _make_batch(root, "D1", "同分钟剧", "202612021203", 2)
    server_app._maybe_build_viewpoint_parts(kids1[0])
    d1 = server_app.commentary_jobs[pid1].get("parts_dir") or ""
    # 第二批：换 parent，但剧名与戳完全相同（真实场景：上一批失败后立刻重跑）
    outs2, pid2, kids2 = _make_batch(root, "D2", "同分钟剧", "202612021203", 2)
    server_app._maybe_build_viewpoint_parts(kids2[0])
    d2 = server_app.commentary_jobs[pid2].get("parts_dir") or ""
    assert d1 and d2, "两批都应生成目录"
    assert d1 != d2, f"两批混进了同一个目录：{d1}"
    for d, outs in ((d1, outs1), (d2, outs2)):
        n = len([x for x in os.listdir(d) if x.endswith(".mp4")])
        assert n == 2, f"{os.path.basename(d)} 条数应为 2，实际 {n}"


def main() -> int:
    root = tempfile.mkdtemp(prefix="vdl_parts_test_")
    try:
        n = case_concurrent(root)
        print(f"  A/E 并发+幂等：合集 {n} 个条目，5 条成片未改写、无临时残留")
        case_race_existing(root)
        print("  B 竞态：已存在的合集文件原样保留，源成片未变")
        case_cross_device(root)
        print("  C 跨卷：副本内容与源一致，源成片未变")
        case_same_minute(root)
        print("  D 同分钟两批：分到两个目录，各 2 条")
    finally:
        shutil.rmtree(root, ignore_errors=True)
        for _k in [k for k in list(server_app.commentary_jobs) if k.startswith(("par", "kid"))]:
            server_app.commentary_jobs.pop(_k, None)
    print("✅ 多观点合集聚合（并发 / 竞态 / 跨卷 / 同分钟）全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
