"""server/tests/test_story_openers.py — 讲史旧配方已彻底清空（2026-12-22）。

用户要求：客户端不再持有任何旧配方（开场白池、招呼语、集间衔接、风格规则、读音规则），
一律向服务端 /api/story/ai 取真配方；原有开场白/风格池的全部断言已迁至
ECS /opt/vdl-storyd/story_algo.py（服务端配方完整性由上线守卫覆盖）。

运行：
    cd server && python -m pytest tests/test_story_openers.py -q
"""
import inspect
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())

import app  # noqa: F401  先完整加载，避免 routers.story 循环导入
from routers import story  # noqa: E402


def test_client_has_no_legacy_recipe_symbols():
    """客户端不得残留开场白/招呼语/集间衔接/风格规则池。"""
    gone = ("_STORY_STYLE_RULES", "_STORY_OPENERS", "_STORY_GREETINGS",
            "_TINGFENG_OPENERS", "_EP_TAIL_BRIDGES", "_EP_HEAD_BRIDGES",
            "_pick_ep_bridge", "_pick_story_openers", "_pick_story_greetings",
            "_pick_tingfeng_openers", "_opener_rule")
    for name in gone:
        assert not hasattr(story, name), "客户端仍残留旧配方符号 %s" % name


def test_client_recipe_source_has_no_prompt_literals():
    """story.py 源码不含真配方特征文本。"""
    s = Path(story.__file__).read_text(encoding="utf-8")
    for marker in ("天桥底下说相声的范儿", "醒木一拍", "逐句通读，结合上下文",
                   "说书开场只加在", "本章最后一段必须留钩子", "支点·刷短视频"):
        assert marker not in s, "客户端源码仍内嵌旧配方：%s" % marker


def test_all_recipe_entries_forward_to_cloud():
    """全部写稿配方入口只做云端转发，无本地字面量兜底。"""
    for fn in (story._plan_prompt, story._draft_prompt, story._pron_prompt,
               story._outline_prompt, story._section_prompt, story._sources_prompt):
        src = inspect.getsource(fn)
        assert "_story_cloud_prompt(" in src, "%s 未走云端配方" % fn.__name__
        assert "return (\n" not in src and 'return ("' not in src, \
            "%s 仍含本地提示词字面量" % fn.__name__
