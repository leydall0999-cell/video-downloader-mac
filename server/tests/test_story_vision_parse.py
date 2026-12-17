# -*- coding: utf-8 -*-
"""讲史「读懂画面」的解析规则回归测试。

背景（2026-12-13）：视觉模型会把我们标注的时间抄错，甚至凭空给出超过素材时长
的时间点（实测一段 215 秒素材被解析出 460 秒的帧）。索引里一旦出现不存在的时间点，
拼素材带时就会取到别的画面 —— 正是用户反复投诉的「文案讲 A、画面是 B」。
所以铁律是：**时间戳只用我们自己抽帧的 batch 时间，模型说的一个都不信。**

这里锁住三条：
  1. 行数 == 帧数 → 严格按顺序对齐；
  2. 模型时间戳乱报 → 不许出现在结果里；
  3. 行数不足 → 宁可少，也不许错位到不存在的时间点。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import story_vision as sv


BATCH = [(0.0, "f0.jpg"), (6.0, "f1.jpg"), (12.0, "f2.jpg")]


def test_lines_in_order_map_to_real_frame_times():
    rows = sv._parse_frame_lines("甲画面\n乙画面\n丙画面", BATCH)
    assert [t for t, _d in rows] == [0.0, 6.0, 12.0]
    assert [d for _t, d in rows] == ["甲画面", "乙画面", "丙画面"]


def test_model_timestamps_are_never_trusted():
    # 模型把 06:00 抄成 01:00 / 07:40（远超素材时长）
    rows = sv._parse_frame_lines("[01:00] 甲\n[07:40] 乙\n[00:12] 丙", BATCH)
    times = [t for t, _d in rows]
    assert times == [0.0, 6.0, 12.0], "模型乱报的时间戳不许进索引：%r" % (times,)
    assert all(t <= 12.0 for t in times)
    assert [d for _t, d in rows] == ["甲", "乙", "丙"]


def test_numbered_lines_are_cleaned():
    rows = sv._parse_frame_lines("1. [00:06] 甲\n2. [00:12] 乙", BATCH)
    assert [d for _t, d in rows] == ["甲", "乙"]
    assert [t for t, _d in rows] == [0.0, 6.0]


def test_fewer_lines_still_land_on_real_times():
    rows = sv._parse_frame_lines("甲\n乙", BATCH)
    assert [t for t, _d in rows] == [0.0, 6.0]
    assert len(rows) == 2


def test_empty_reply_yields_nothing():
    assert sv._parse_frame_lines("", BATCH) == []
    assert sv._parse_frame_lines("   \n  \n", BATCH) == []


def test_noise_frames_score_negative_and_skip():
    # 片头/片尾/黑场这类帧不该被当成好画面选进素材带
    assert sv.is_noise("演职员表滚动，一堆人名")
    assert sv.is_noise("画面全黑，只有右下角一个台标")
    assert sv.score_pair("他登上祭坛祭告天地", "画面全黑，只有台标") < 0
    # 正常剧情描述不能被误判成噪声
    assert not sv.is_noise("一位穿黄袍的皇帝坐在龙椅上，两侧宫女站立")


def test_single_generic_char_must_not_link_two_scenes():
    """共享一个「官」「租」不算同类场景。

    真机实测（2026-12-13）：旁白「父亲是个佃农，靠租种别人的田过活」与画面
    「身穿深色长袍、红色官服的众人站在红色地毯上」因为「租」「官」两个单字被判成
    同类场景，打分 4.50（高相关），于是贫苦农家的旁白配上了大殿百官 —— 用户投诉的
    「对不上」就是这么来的。单字表里的词只许是真不会歧义的（刀/庙/雪…）。
    """
    vo = "到了朱五四这一辈，日子也没好到哪里去，他父亲是个佃农，靠租种别人的田过活"
    palace = "宫殿内，身穿深色长袍、红色官服及盔甲的众人站在红色地毯上"
    assert sv.score_pair(vo, palace) < 2.0, "佃农旁白不该被官服画面判为强相关"
    # 真正的同类场景仍要能命中
    field = "一个穿着灰色长袍的男子站在茅草屋前的田埂上，双脚踩在泥里"
    assert sv.score_pair("祖父是淘金户口，交不出金子只能弃了田地逃走", field) > 0


def test_llm_pick_overrides_score_and_respects_minus_one():
    """模型复选的落地：给了编号就用编号，给了 -1 就顺着上一句往下走。"""
    videos = ["/tmp/a.mp4", "/tmp/b.mp4"]
    indexes = {
        "/tmp/a.mp4": {"interval": 12.0, "duration": 120.0, "frames": [
            {"t": 0.0, "d": "五个小孩坐在草地上，穿着破旧布衣"},
            {"t": 24.0, "d": "宫殿内，红色官服的众人站在地毯上"},
        ]},
        "/tmp/b.mp4": {"interval": 12.0, "duration": 120.0, "frames": [
            {"t": 12.0, "d": "男子站在茅草屋前，背景有农田"},
        ]},
    }
    paras = ["他出生在贫苦农家", "实在对不上的过渡句", "长大后在田里干活"]
    durs = [10.0, 10.0, 10.0]

    def fake_chat(prompt, max_tokens=1000, temperature=0.2, timeout=60):
        assert "画面候选" in prompt and "旁白" in prompt
        # 帧顺序：0=a@0, 1=a@24, 2=b@12
        return '{"picks":[{"i":0,"f":0},{"i":1,"f":-1},{"i":2,"f":2}]}', {}

    plan, info = sv.plan_by_llm(paras, durs, videos, indexes, chat=fake_chat)
    assert plan, info
    assert info["by_llm"] == 2, info
    assert plan[0] == (0, 0.0, 10.0)
    assert plan[-1][0] == 1 and plan[-1][1] == 12.0
    # 中间那句 -1：回落到顺序推进（不复用别的素材的强相关画面）
    assert info["trace"][1]["by"] == "seq"



def test_recollection_lyric_frames_are_filtered():
    """2026-12-17 用户「片头不要放进去」：主题曲MV回忆歌词大字帧不许配画面。

    实测这类帧散落在每集中段/结尾（第10集 t=2604s「童年朱重八」），
    首尾时间窗抓不到，必须靠描述特征过滤。
    """
    assert sv._is_credit_frame("一个穿灰色长袍的小男孩站在干草堆前，背景有书法文字“童年我的”。")
    assert sv._is_credit_frame("画面右侧有书法文字“少年我知”，制作人员名单")
    assert sv._is_credit_frame("士兵行进，书法文字“马蹄踏碎英雄梦”")
    assert sv._is_credit_frame("背景黑色大字“问天下谁是英雄”，回忆画面")


def test_plain_calligraphy_scenes_are_kept():
    """防误伤：正片里墙上挂字/书法作品是合法画面，不能因为“书法”二字被剔。"""
    assert not sv._is_credit_frame("男子站在室内，墙上挂着一幅书法作品，旁边有绿植")
    assert not sv._is_credit_frame("官员坐在桌前写字，背景有书法作品和山水画")
    assert not sv._is_credit_frame("手持毛笔，背景有书法作品和装饰物")


def test_usable_frames_drops_recollection_but_keeps_plot():
    frames = [
        {"t": 100.0, "d": "宫殿里百官朝拜，红毯金砖"},
        {"t": 2604.0, "d": "小男孩站草堆前，背景书法文字“童年我的”"},
        {"t": 2605.0, "d": "皇帝在御书房批阅奏折"},
    ]
    kept = sv._usable_frames(frames, duration=2800.0)
    assert [f["t"] for f in kept] == [100.0, 2605.0], kept




def test_trim_index_edges_cuts_head_and_tail():
    """2026-12-17 用户「手动输入片头片尾」：填一次套全部，裁掉每集两端帧。"""
    indexes = {
        "ep01.mp4": {"duration": 2800.0, "frames": [
            {"t": 10.0, "d": "片头剧名集数"},
            {"t": 120.0, "d": "正片剧情A"},
            {"t": 2760.0, "d": "片尾定格变黑"},
        ]},
    }
    out = sv.trim_index_edges(indexes, intro_sec=90.0, outro_sec=60.0)
    # 片头 10s、片尾 2760s（>2800-60=2740）都被裁，只剩正片 120s。
    assert [f["t"] for f in out["ep01.mp4"]["frames"]] == [120.0]
    # 入参未被修改
    assert len(indexes["ep01.mp4"]["frames"]) == 3


def test_trim_index_edges_keeps_frames_when_all_cut():
    """极端：填的片头片尾超过素材长度时保留原帧，绝不让出片无画面。"""
    indexes = {"short.mp4": {"duration": 100.0, "frames": [{"t": 5.0, "d": "x"}]}}
    out = sv.trim_index_edges(indexes, intro_sec=90.0, outro_sec=20.0)
    assert out["short.mp4"]["frames"] == [{"t": 5.0, "d": "x"}]


def test_recollection_mv_neighbor_drops_unclear_desc_frame():
    """2026-12-17 用户「片头片尾还是没解决」：主题曲MV帧描述不稳定，
    有的写书法歌词、有的只写「戴草帽小孩+豆子」；后者时间上紧邻前者（实测差11秒），
    必须随锚点一起剔除，否则又被配到旁白开头。"""
    idx = {
        "朱元璋 第23集.mp4": {
            "duration": 2803.5,
            "frames": [
                {"t": 120.0, "d": "宫殿里百官朝拜"},
                {"t": 2597.0, "d": "荒地上黑衣人，右侧书法文字“少年我知是鹏”"},
                {"t": 2607.9, "d": "画面中有一个戴着草帽的小孩，背景中有一些豆子。"},
                {"t": 2700.0, "d": "将军带兵行军"},
            ],
        },
    }
    out = sv.drop_recollection_mv_frames(idx)
    kept = [f["t"] for f in out["朱元璋 第23集.mp4"]["frames"]]
    assert 2597.0 not in kept, "锚点MV帧应被剔"
    assert 2607.9 not in kept, "描述不清的相邻MV帧也应被剔"
    assert 120.0 in kept and 2700.0 in kept, "正片帧必须保留"
    assert [f["t"] for f in idx["朱元璋 第23集.mp4"]["frames"]] == [120.0, 2597.0, 2607.9, 2700.0], "不得修改入参"


def test_recollection_mv_short_video_untouched():
    """空镜/短视频（<600s）不碰，避免误伤。"""
    idx = {"空镜.mp4": {"duration": 30.0, "frames": [
        {"t": 1.0, "d": "书法文字童年我的"},
        {"t": 2.0, "d": "草帽小孩"},
    ]}}
    out = sv.drop_recollection_mv_frames(idx)
    assert len(out["空镜.mp4"]["frames"]) == 2


def test_recollection_mv_keeps_frames_when_all_dropped():
    """极端：素材全是MV帧时保留原帧，绝不让出片无画面。"""
    idx = {"ep.mp4": {"duration": 2800.0, "frames": [
        {"t": 2600.0, "d": "书法文字“童年我的”"},
    ]}}
    out = sv.drop_recollection_mv_frames(idx)
    assert len(out["ep.mp4"]["frames"]) == 1
