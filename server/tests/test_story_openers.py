"""讲史开篇「说书开场白」规则回归（2026-12-19 22:50，22:54 补招呼语多变，22:58 补支点式路数）。

用户要求：开头要像说书/故事号那样，先招呼看官、寒暄两句，再报题、
留引子，慢慢进正题；不能每次都是一个模子，也不能一上来就报年份。
22:54 追加：招呼语本身也不能全是「各位看官老爷」，要多变。
22:58 追加：可以从家常、时事新闻、头条热点当「支点」引入正文，路数还要更多。
这里钉五件事：
1. 模板池够多（>= 30 条），每条都带「招呼 + 寒暄/支点 + 报题({name})」骨架，且招呼语互不相同；
2. 池里含家常/时事/头条等「支点·」路数；
3. 每次写开篇随机抽 4 条路数 + 2 句招呼语（不重复、不同次抽取有变化）；
4. 规则只进第 1 章 / 单集写稿提示词，后续章节不重复用；
5. 招呼语池够多，规则里明确不许总用「各位看官老爷」，并对新闻/头条支点设红线禁编造假新闻。
"""
import os
import random
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())

import app  # noqa: F401  先完整加载，避免 routers.story 循环导入

from routers import story


def test_story_opener_pool_has_greeting_smalltalk_and_topic():
    pool = story._STORY_OPENERS
    assert len(pool) >= 44
    assert len({tag for tag, _ in pool}) == len(pool)
    greet = ("看官", "老少爷们", "屏幕前", "诸位", "街坊", "大哥大姐", "叔伯婶子",
             "老板", "观众朋友", "来了您呐", "欢迎各位", "瞧一瞧", "茶余饭后",
             "在座各位", "各位")
    for tag, tpl in pool:
        assert "{name}" in tpl, tag
        assert any(g in tpl for g in greet), tag
        # 寒暄/照面：问好、天气、日子、坐稳、茶、欢迎、赏脸、出门、别急着划走
        assert any(k in tpl for k in (
            "好", "今儿", "日子", "天气", "坐稳", "茶", "欢迎", "赏脸", "出门",
            "闲着", "忙", "别急", "时", "瞧")), tag
        assert ("……" in tpl) or ("——" in tpl), tag
    # 22:54：招呼也要多变——不能条条都是「各位看官老爷」
    assert sum(1 for _, t in pool if "各位看官老爷" in t) == 0
    assert sum(1 for _, t in pool if "看官" in t) <= 2
    heads = {t.split("！")[0].split("——")[0].split("，")[0][:8] for _, t in pool}
    assert len(heads) >= 18


def test_opener_pool_has_support_point_openers():
    """22:58：必须有从家常/时事/头条等「支点」引入正文的路数；23:02 加短视频梗/饭圈弹幕/考试季/旅游打卡。"""
    supports = [(tag, tpl) for tag, tpl in story._STORY_OPENERS if tag.startswith("支点·")]
    assert len(supports) >= 26
    names = "".join(tag for tag, _ in supports)
    for kind in ("饭桌", "菜价", "辅导", "头条", "时事", "加班", "房贷",
                 "节气", "过节", "追剧", "数字", "老话", "地名", "孩子", "先辟个谣",
                 "短视频", "直播", "弹幕", "饭圈", "考试", "志愿", "打卡", "导航"):
        assert kind in names, kind


def test_support_point_openers_for_shortvideo_fandom_exam_travel():
    """23:02 用户点名四类：短视频梗、饭圈/弹幕话术、考试季、旅游打卡。"""
    pool = story._STORY_OPENERS
    tags = [tag for tag, _ in pool]
    for must_tag in ("支点·刷短视频", "支点·短视频反转", "支点·弹幕护体",
                     "支点·饭圈打榜", "支点·考试季", "支点·旅游打卡"):
        assert must_tag in tags, must_tag
    # 招呼池也要跟上这几类人群
    gs = story._STORY_GREETINGS
    for must_greet in ("各位老铁", "各位家人们", "各位考生、各位家长", "各位旅游搭子"):
        assert must_greet in gs, must_greet


def test_greeting_pool_is_varied_and_pickable():
    gs = story._STORY_GREETINGS
    assert len(gs) >= 28 and len(set(gs)) == len(gs)
    a = story._pick_story_greetings(2, rng=random.Random(1))
    b = story._pick_story_greetings(2, rng=random.Random(2))
    assert len(a) == 2 and len(set(a)) == 2
    assert len(b) == 2 and set(a) != set(b)
    seen = set()
    for seed in range(60):
        seen |= set(story._pick_story_greetings(2, rng=random.Random(seed)))
    assert len(seen) >= 12


def test_pick_story_openers_random_and_distinct():
    a = story._pick_story_openers(3, rng=random.Random(1))
    b = story._pick_story_openers(3, rng=random.Random(2))
    assert len(a) == 3 and len({t for t, _ in a}) == 3
    assert len(b) == 3 and len({t for t, _ in b}) == 3
    tags = {t for t, _ in a} | {t for t, _ in b}
    assert len(tags) >= 4  # 两次抽取不应完全一样
    # 抽更多次能覆盖到池里多数路数
    seen = set()
    for seed in range(60):
        seen |= {t for t, _ in story._pick_story_openers(3, rng=random.Random(seed))}
    assert len(seen) >= 10


def test_opener_rule_contains_four_steps_and_four_refs():
    rule = story._opener_rule("朱元璋")
    for must in ("先招呼", "再寒暄", "再报题", "留引子", "朱元璋", "不许照抄原句",
                 "支点", "支点红线", "家常", "时事新闻", "头条",
                 "短视频", "弹幕", "饭圈", "考试季", "旅游打卡"):
        assert must in rule, must
    assert rule.count("参考路数「") == 4
    assert "别动不动就是「各位看官老爷」" in rule
    assert "这次随机抽到 2 句招呼可借：" in rule
    assert any(("「%s」" % g) in rule for g in story._STORY_GREETINGS)
    assert "不得编造具体的新闻标题" in rule
    assert "您敢信吗" in rule  # 明确禁用
    assert "{name}" not in rule


def test_opener_rule_only_on_first_chapter_and_draft():
    sec = {"title": "濠州贫农", "points": ["p1"]}
    p1 = story._section_prompt("朱元璋", 1, "朱元璋的一生", "概要", ["一", "二", "三"],
                               sec, 1, 3, "", 25, life=True)
    p2 = story._section_prompt("朱元璋", 1, "朱元璋的一生", "概要", ["一", "二", "三"],
                               sec, 2, 3, "上一章结尾", 25, life=True)
    d = story._draft_prompt("朱元璋", "第1集", "概要", ["a"], 20)
    assert "先招呼看官" in p1 and "参考路数「" in p1
    assert "先招呼看官" not in p2
    assert "先招呼看官" in d and "参考路数「" in d


def test_tingfeng_pool_coexists_with_shuoshu_and_rule_offers_both():
    """2026-12-20：听风式与说书式两池并存、二选一；旧 46 条一条不减。"""
    tf = story._TINGFENG_OPENERS
    assert len(tf) >= 16, len(tf)
    assert len({tag for tag, _ in tf}) == len(tf)
    for tag, tpl in tf:
        assert "{name}" in tpl, tag
        assert ("……" in tpl), tag
        assert any(k in tpl for k in ("哎", "您", "咱", "你说", "今儿", "那", "啊", "呢", "这", "嘿", "有句话")), tag
    # 旧池不许被删
    assert len(story._STORY_OPENERS) >= 46
    # 7 种形式都要在
    names = "".join(tag for tag, _ in tf)
    for kind in ("反常识", "断言", "场景", "书接上回", "自嘲", "代号", "金句", "数字", "辟谣", "自问自答", "细节"):
        assert kind in names, kind
    # 抽取随机且不重复
    a = story._pick_tingfeng_openers(3, rng=random.Random(1))
    b = story._pick_tingfeng_openers(3, rng=random.Random(2))
    assert len(a) == 3 and len({t for t, _ in a}) == 3
    assert {t for t, _ in a} != {t for t, _ in b}
    # 规则里两套都给，明确二选一
    rule = story._opener_rule("朱元璋")
    assert "两套开场范式二选一" in rule
    assert rule.count("听风式路数「") == 3
    assert rule.count("参考路数「") == 4
    assert "零寒暄" in rule and "不许套固定签名" in rule


def test_episode_bridge_head_and_tail_and_boundaries():
    """2026-12-20：集间衔接——中间集两头接、首集只钩下集、末集只接上集、单集无衔接。"""
    assert len(story._EP_TAIL_BRIDGES) >= 6 and len(story._EP_HEAD_BRIDGES) >= 6
    for tpl in story._EP_TAIL_BRIDGES:
        assert "{next}" in tpl
    for tpl in story._EP_HEAD_BRIDGES:
        assert "{prev}" in tpl
    # 抽取随机不重复
    a = story._pick_ep_bridge(2, "tail", rng=random.Random(1))
    b = story._pick_ep_bridge(2, "tail", rng=random.Random(2))
    assert len(a) == 2 and len(set(a)) == 2
    assert a != b
    # 中间集
    p_mid = story._draft_prompt("朱元璋", "少年游方", "游方三年", ["云游"], 12,
                                ep_no=2, total_eps=3, prev_title="贫苦降生", next_title="投奔义军")
    assert "集间衔接" in p_mid and "不是第一集" in p_mid and "不是最后一集" in p_mid
    assert "贫苦降生" in p_mid and "投奔义军" in p_mid
    # 首集 / 末集 / 单集
    p1 = story._draft_prompt("朱元璋", "降生", "出身", [], 12, ep_no=1, total_eps=3, next_title="少年游方")
    assert "不是第一集" not in p1 and "不是最后一集" in p1
    p3 = story._draft_prompt("朱元璋", "起兵", "投军", [], 12, ep_no=3, total_eps=3, prev_title="少年游方")
    assert "不是第一集" in p3 and "不是最后一集" not in p3
    p1only = story._draft_prompt("朱元璋", "全传", "一生", [], 12)
    assert "集间衔接" not in p1only
