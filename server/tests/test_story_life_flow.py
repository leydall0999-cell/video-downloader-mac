"""完整一生 → 审核 → 分集 的纯函数回归（2026-12-14）。

背景：用户要求「给名字→写完整个人→我审完→再决定分成几集」。
实测踩到两个致命点，这里各钉一个用例，防止以后改坏：
1. 模型大纲里偶发少一个引号（`{"no:6,`），旧解析会退到出错点，24 章只剩 5 章；
2. 分集必须按章节边界切、段落守恒，用户删段后也不能丢正文。
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())

import app  # noqa: F401  先完整加载，避免 routers.story 循环导入

from routers.story import _split_chapters, _extract_json, _fix_key_quotes, _salvage_sections


def test_split_chapters_even():
    assert _split_chapters(24, 3, "even", []) == [list(range(1, 9)),
                                                   list(range(9, 17)),
                                                   list(range(17, 25))]
    # 30 章切 4 集：余数摊到前面
    groups = _split_chapters(30, 4, "even", [])
    assert [len(g) for g in groups] == [8, 8, 7, 7]
    # 章数少于集数：不产生空集
    assert len(_split_chapters(3, 5, "even", [])) == 3


def test_split_chapters_manual():
    assert _split_chapters(24, 3, "manual", [8, 16]) == [list(range(1, 9)),
                                                         list(range(9, 17)),
                                                         list(range(17, 25))]


def test_extract_json_survives_missing_key_quote():
    """`"no:6` 缺闭合引号时，必须救回全部章节，而不是只剩出错点之前的几章。"""
    secs = [{"no": i, "title": "章%d" % i, "points": ["要%d" % i, "点%dB" % i]}
            for i in range(1, 25)]
    good = json.dumps({"sections": secs}, ensure_ascii=False)
    # json.dumps 默认带空格（"no": 6），坏样本要把这一段整体换掉
    bad = good.replace('"no": 6,', '"no:6,', 1)
    assert '"no:6,' in bad
    d = _extract_json(bad)
    assert isinstance(d, dict)
    assert len(d["sections"]) == 24, "只救回 %d 章" % len(d["sections"])


def test_fix_key_quotes_keeps_normal_text():
    """修键引号不能把正文里的「18:30」这类内容改坏。"""
    t = '{"sections":[{"no":1,"title":"夜里 18:30 起事","points":["准时"]}]}'
    fixed = _fix_key_quotes(t)
    assert "18:30" in fixed
    assert json.loads(fixed)["sections"][0]["title"].endswith("18:30 起事")


def test_salvage_sections_reads_flat_chapters():
    text = ('{"sections":[{"no:1,"title":"开篇","points":["甲","乙"]},'
            '{"no":2,"title":"承接","points":["丙","丁"]}]}')
    out = _salvage_sections(text)
    assert [s["no"] for s in out] == [1, 2]
    assert out[0]["title"] == "开篇"
    assert out[1]["points"] == ["丙", "丁"]
