"""讲史大纲章数守卫的纯函数回归（2026-12-21）。

背景：主位 spark-x2.6 在「完整一生」大纲只给 4~5 章就 finish=stop（JSON 合法、
token 够用，只是章数不够），旧代码只校验「非空」⇒ 照单全收 ⇒ 24 章变 5 章。
守卫逻辑：章数 < 目标 60% 判不足 → 加大预算重试 → 仍不足切备用模型。
这里钉住阈值判定与「选章数更多的一版」两个纯函数，防止改坏。
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())

import app  # noqa: F401  先完整加载，避免 routers.story 循环导入

from routers.story import _outline_min_sections, _pick_better_outline


def test_min_sections_threshold():
    """下限=目标 60%：24 章下限 14；腰斩到 4~5 章明确不足；少 1~2 章不误伤。"""
    assert _outline_min_sections(24) == 14
    assert _outline_min_sections(8) == 4
    assert _outline_min_sections(1) == 2          # 至少 2，防 0/1 章
    # 「完整一生」目标 24：5 章/4 章不足，22 章达标
    assert 5 < _outline_min_sections(24)
    assert 4 < _outline_min_sections(24)
    assert 22 >= _outline_min_sections(24)
    assert 14 >= _outline_min_sections(24)        # 刚好到下限算达标（不重试）


def test_pick_better_outline_prefers_more_chapters():
    cur = [{"no": i} for i in range(1, 6)]        # 5 章
    cand24 = [{"no": i} for i in range(1, 25)]    # 24 章
    cand3 = [{"no": i} for i in range(1, 4)]      # 3 章，更差
    assert len(_pick_better_outline(cur, cand24)) == 24
    assert len(_pick_better_outline(cur, cand3)) == 5       # 候选更差 ⇒ 沿用
    assert len(_pick_better_outline(cur, None)) == 5        # 候选无效 ⇒ 沿用
    assert len(_pick_better_outline(cur, [])) == 5
    assert len(_pick_better_outline(None, cand24)) == 24    # 当前无效 ⇒ 取候选


if __name__ == "__main__":
    test_min_sections_threshold()
    test_pick_better_outline_prefers_more_chapters()
    print("test_story_outline_chapter_guard: OK")
