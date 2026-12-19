"""讲史「一键复制 / 总框粘回归位」后端回归（2026-12-20）。

验证两件事：
1. /api/story/save 携带 section_breaks 时，章节边界与标题随正文一起写回 full.json
   （段数增删后不写回会串位），非法区间则保留旧值不破坏文稿；
2. /api/story/latest 能取回 mtime 最新的一份 full.json（供 App 重启后自动恢复审核区）。
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())

import app  # noqa: F401  先完整加载，避免 routers.story 循环导入

from routers import story


def _seed(td, name, paras, breaks=None):
    d = os.path.join(td, name)
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "full.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump({
            "name": name, "episode": 1, "title": name + "的一生",
            "paragraphs": paras,
            "section_breaks": breaks or [],
            "sections": [b.get("title", "") for b in (breaks or [])],
            "sources": ["《明史》"],
        }, fh, ensure_ascii=False)
    return p


def test_save_persists_section_breaks(monkeypatch):
    td = tempfile.mkdtemp()
    monkeypatch.setattr(story, "STORY_ROOT", td)
    old = [{"no": 1, "title": "旧章", "start": 0, "end": 2}]
    p = _seed(td, "测试人", ["甲", "乙"], old)
    new_paras = ["甲改", "乙改", "丙新增"]
    new_breaks = [
        {"no": 1, "title": "新章一", "start": 0, "end": 2},
        {"no": 2, "title": "新章二", "start": 2, "end": 3},
    ]
    res = story.story_save(story.StorySaveRequest(
        name="测试人", episode=1, title="测试人的一生",
        paragraphs=new_paras, scope="life",
        section_breaks=new_breaks, sections=["新章一", "新章二"]))
    assert res["saved"] is True and res["paragraphs"] == 3
    with open(p, encoding="utf-8") as fh:
        d = json.load(fh)
    assert [x["title"] for x in d["section_breaks"]] == ["新章一", "新章二"]
    assert d["section_breaks"][-1]["end"] == 3
    assert d["sections"] == ["新章一", "新章二"]
    assert d["paragraphs"] == new_paras
    assert os.path.isfile(p + ".bak"), "保存前必须留 .bak 备份"


def test_save_invalid_breaks_keeps_old(monkeypatch):
    td = tempfile.mkdtemp()
    monkeypatch.setattr(story, "STORY_ROOT", td)
    old = [{"no": 1, "title": "旧章", "start": 0, "end": 2}]
    p = _seed(td, "测试人", ["甲", "乙"], old)
    # 区间越界/没覆盖到末尾 → 视为非法，保留旧边界
    bad = [{"no": 1, "title": "坏章", "start": 0, "end": 1}]
    story.story_save(story.StorySaveRequest(
        name="测试人", paragraphs=["甲", "乙"], scope="life", section_breaks=bad))
    with open(p, encoding="utf-8") as fh:
        d = json.load(fh)
    assert d["section_breaks"] == old
    assert d["sections"] == ["旧章"]


def test_latest_picks_newest_full(monkeypatch):
    td = tempfile.mkdtemp()
    monkeypatch.setattr(story, "STORY_ROOT", td)
    p1 = _seed(td, "旧人", ["旧一", "旧二"],
               [{"no": 1, "title": "章", "start": 0, "end": 2}])
    p2 = _seed(td, "新人", ["新一", "新二", "新三"],
               [{"no": 1, "title": "新章", "start": 0, "end": 3}])
    now = time.time()
    os.utime(p1, (now - 100, now - 100))
    os.utime(p2, (now, now))
    d = story.story_latest()
    assert d["found"] is True
    assert d["name"] == "新人"
    assert d["paragraphs"] == ["新一", "新二", "新三"]
    assert d["section_titles"] == ["新章"]
    assert d["words"] == 6
    # 指定名字也能取
    one = story.story_latest(name="旧人")
    assert one["found"] is True and one["name"] == "旧人"


def test_latest_empty(monkeypatch):
    td = tempfile.mkdtemp()
    monkeypatch.setattr(story, "STORY_ROOT", td)
    assert story.story_latest() == {"found": False}
