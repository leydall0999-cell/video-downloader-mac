"""server/tests/test_story_progress_resume.py — 讲史写稿每章增量落盘 + 断点续跑（2026-12-22）。

覆盖：
  1. 每写完一章立即原子落盘进度文件；
  2. 中途失败 / App 重启后重开同一任务，跳过已完成章节，只补剩余章节；
  3. 全文落盘成功后进度文件自动清除；
  4. 参数变化（集数/章数/每章段数）不误续旧进度。

运行：
    cd server && python tests/test_story_progress_resume.py
"""
import json
import os
import sys
import tempfile

_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

import app as server_app  # noqa: E402
from routers import story as story_router  # noqa: E402


def _install(monkeypatch, tmp, chat_fn):
    monkeypatch.setattr(story_router, "STORY_ROOT", tmp)
    monkeypatch.setenv("VDL_STORY_PARALLEL", "1")
    monkeypatch.setattr(story_router, "_story_cloud_prompt", lambda action, **kw: "CLOUD_" + action)
    monkeypatch.setattr(story_router, "_chat", chat_fn)
    monkeypatch.setattr(story_router.app.executor, "submit", lambda fn, job_id: fn(job_id))
    monkeypatch.setattr(story_router, "_llm_config", lambda: ("http://gw", "vdlt_test", "m"))


def _outline_raw():
    return json.dumps({"sections": [
        {"no": 1, "title": "第一章", "points": ["p1"]},
        {"no": 2, "title": "第二章", "points": ["p2"]},
        {"no": 3, "title": "第三章", "points": ["p3"]},
    ]}, ensure_ascii=False)


def main():
    tmp = tempfile.mkdtemp(prefix="vdl_story_resume_")
    calls = {"sec": []}

    def _chat_by_order(prompt, fail_at=None):
        if prompt == "CLOUD__outline_prompt":
            return _outline_raw(), {}
        if prompt == "CLOUD__sources_prompt":
            return "《明史》", {}
        if prompt == "CLOUD__section_prompt":
            idx = len(calls["sec"]) + 1   # 串行写章，调用序即章号
            calls["sec"].append(idx)
            if fail_at is not None and idx == fail_at:
                raise RuntimeError("模拟中途失败 / App 重启")
            n = calls.get("n", 0) + 1     # 全局唯一内容序号，避免测试文案被跨章去重
            calls["n"] = n
            return ("第%d章甲句：朱元璋年少时给地主放牛，日子过得紧巴巴，却总爱琢磨世事，后来一步步走进义军。\n"
                    "第%d章乙句：郭子兴看他办事稳妥，便把义女许配给他，从此他在濠州站稳脚跟，慢慢攒起人马。"
                    % (n, n)), {}
        return "甲句。\n乙句。", {}

    def chat_fail_at_2(prompt, **kw):
        return _chat_by_order(prompt, fail_at=2)

    class _MP:
        def __init__(self): self._saved = []
        def setattr(self, obj, name, val):
            old = getattr(obj, name)
            self._saved.append((obj, name, old))
            setattr(obj, name, val)
        def setenv(self, name, val):
            self.setattr(os, "environ", dict(os.environ))
            os.environ[name] = val
        def undo(self):
            for obj, name, old in reversed(self._saved):
                setattr(obj, name, old)

    mp = _MP()
    try:
        _install(mp, tmp, chat_fail_at_2)
        req = story_router.StoryFullRequest(name="朱元璋", scope="life", sections=3, paragraphs_per_section=8)
        j1 = story_router.story_full_start(req)["job_id"]
        job1 = story_router.STORY_JOBS[j1]
        assert job1["status"] == "error", job1["status"]
        assert calls["sec"] == [1, 2], calls["sec"]
        prog_path = story_router._progress_path("朱元璋", "life", 1)
        assert os.path.isfile(prog_path), "第 1 章完成后未落盘进度"
        prog = json.load(open(prog_path, encoding="utf-8"))
        assert "1" in prog["chapter_ps"] and len(prog["chapter_ps"]["1"]) == 2, prog
        print("  [OK] 每章增量落盘，中途失败保留已完成章节")

        calls["sec"].clear()
        mp.setattr(story_router, "_chat", lambda prompt, **kw: _chat_by_order(prompt))

        j2 = story_router.story_full_start(req)["job_id"]
        job2 = story_router.STORY_JOBS[j2]
        assert job2["status"] == "done", job2.get("error")
        assert calls["sec"] == [1, 2], "已完成章节被重复生成：%s" % calls["sec"]
        assert len(job2["paragraphs"]) == 6, job2["paragraphs"]
        assert any("第2章甲句：" in p for p in job2["paragraphs"])
        assert any("第3章甲句：" in p for p in job2["paragraphs"])
        assert not os.path.isfile(prog_path), "成功后未清除进度文件"
        print("  [OK] 断点续跑只补剩余章节，成功后清理进度")

        # 参数变化不误续
        story_router._progress_save(job2, {"cur": {}, "eps": [], "secs": [], "chapter_ps": {"1": ["旧"]}})
        assert story_router._progress_load({"name": "朱元璋", "scope": "life", "episode": 1,
                                            "episodes": 3, "sections": 9, "per_sec": 8}) == {}
        print("  [OK] 参数变化不误续旧进度")
    finally:
        mp.undo()
    print("🎉 讲史断点续跑守卫全部通过")


if __name__ == "__main__":
    main()
