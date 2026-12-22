# -*- coding: utf-8 -*-
"""server/story_vision.py — 讲史「读懂画面」：逐帧画面索引 + 按文案语义配画面。

为什么需要它（2026-12-13 用户明确要求）：
    讲史出片原先是 `step = 素材总长 / 段数` 的「按段数均分」—— 不管那一秒演的是
    登基还是乞讨，第 5 句旁白就配第 5 等分处的画面。结果就是「讲祭天、画面在龙案
    前说话」。用户要求「先把视频内容全部过一遍，再逐句配画面」，并且给了判定标准：
    点名人物要出现对应的人，没点名只要场景对（打仗是打仗、登基是坐龙椅）。

做法（不改渲染管线一行代码）：
    1. 抽帧（默认每 12 秒 1 帧）→ 批量送视觉模型 → 得到「[mm:ss] 画面描述」时间轴；
    2. 每句旁白 × 每条画面描述做「场景词类 + 中文 bigram」语义打分；
    3. 按句顺序贪心选点：语义分最高、且不与已用画面大量重叠；语义相近的相邻句
       尽量沿当前位置继续播（画面连续、少跳切、少裁剪段数）；
    4. 输出 reel_builder 认识的 plan `[(素材下标, 起始秒, 取几秒)]`，铺成素材带。
       素材带的时间轴严格等于旁白时间轴，管线照旧按段均分 → 每句自然落在
       语义对得上的画面上。

兜底（用户要求「预防不能用可以有代替」）：
    端点链 = 配置里的主模型 → 智谱同 key 的免费视觉模型 → 用户自备的
    `~/.video-downloader/vision_fallback.json`（enabled 端点，火山/魔搭/本机都行）。
    某个模型失败/限流就切下一个；整链全挂 → 返回空索引，出片自动退回「按顺序
    均分」的老行为，绝不阻断出片。

为什么单独成模块：
    `routers.story` 会 `import app`，反向注册会撞循环导入。这里只依赖标准库 +
    vision_config（纯标准库）+ 调用方传入的 ffmpeg/ffprobe 路径，便于单测。
"""
import base64
import bisect
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

# 2026-12-22 逐帧视觉/配画面核心系数走服务端 tuning（拿不到用本地默认值，绝不阻断出片）
try:
    import tuning_cloud as _TC
except Exception:  # noqa: BLE001
    _TC = None

CACHE_DIR = os.path.join(os.path.expanduser("~"), ".video-downloader", "story_vision")
DEFAULT_INTERVAL = 12.0
DEFAULT_MAX_FRAMES = 420        # 单条素材最多抽多少帧（约 40 分钟 / 12 秒 = 200 帧）
# 整部剧/多集的总帧预算（2026-12-14 用户「整部剧都读进去」+ 当天「加到 88~100 帧」）：
# 42 集 × 默认 420 帧 = 17640 帧，实测约 3 小时，不可用；改为把总预算摊到每集。
# 2026-12-14 用户嫌 33 帧太粗（实测每 8.5 个镜头才看到 1 个），要 88~100 帧/集：
# 总预算 4000 ⇒ 42 集约 95 帧/集（约 30 秒一帧），配合「台词双信号」用事件定位弥补采样间隔。
# 单集帧数 ≤140 仍走逐点 seek（实测每集十几秒），不落到整片解码分支。
SERIES_TOTAL_FRAMES = 4000
SERIES_MIN_PER_VIDEO = 60       # 单集最少抽多少帧：多集时再少就认不出剧情段落了
BATCH_SIZE = 6                  # 一次请求送几张图（智谱 4.6v-flash 实测可多图）
FRAME_MAX_SIDE = 640            # 送模型的图长边（够认场景，省 token）
# 索引格式版本：解析/时间戳规则一变就 +1，旧缓存自动失效（否则会沿用坏索引）
INDEX_VERSION = "2"

# ── 镜头级配画面（2026-12-17 用户「画面和文案还不是很贴合」）──────────────────
# 旧链路是「选一帧 → 从那一帧连播整段旁白」。一帧对了，后面几秒很容易滑进下一个
# 镜头，正是用户说的「开头对、后面飘」。这里用 ffprobe 的关键帧当镜头边界
# （实测电视剧编码器会在每次切镜插 I 帧，关键帧时刻与 scene 检测几乎重合），
# 把候选从「时间点」升级成「镜头段」；再用 beam DP 做全篇联合排布。
# 关键帧单独缓存，不改现有画面索引缓存键 —— 已读好的 42 集不用重读视觉模型。
SHOT_VERSION = "1"
SHOT_MERGE_SEC = 1.5        # 相隔 <1.5s 的关键帧并成一个镜头，避免碎镜头刷屏
SHOT_BEAM = 24              # DP 每句保留的最优状态数（整本也只几千次转移）
SHOT_CAND_PER_PARA = 5      # 每句考虑的候选镜头数（模型首选 + 邻镜）

if _TC:
    DEFAULT_INTERVAL = _TC.get("_VISION_INTERVAL", DEFAULT_INTERVAL)
    SERIES_TOTAL_FRAMES = _TC.get("_VISION_TOTAL_FRAMES", SERIES_TOTAL_FRAMES)
    SERIES_MIN_PER_VIDEO = _TC.get("_VISION_MIN_PER_VIDEO", SERIES_MIN_PER_VIDEO)
    BATCH_SIZE = _TC.get("_VISION_BATCH_SIZE", BATCH_SIZE)
    FRAME_MAX_SIDE = _TC.get("_VISION_FRAME_MAX_SIDE", FRAME_MAX_SIDE)
    SHOT_MERGE_SEC = _TC.get("_VISION_SHOT_MERGE_SEC", SHOT_MERGE_SEC)
    SHOT_BEAM = _TC.get("_VISION_SHOT_BEAM", SHOT_BEAM)
    SHOT_CAND_PER_PARA = _TC.get("_VISION_SHOT_CAND_PER_PARA", SHOT_CAND_PER_PARA)

# ── 正片过滤（2026-12-16 用户「片头片尾不要加进去，素材要用正片」）────────────
# 用户实测：成片开头出现「大风歌」书法字 + 制作人员名单 —— 那是电视剧片头，
# 被当成剧情画面配了旁白。画面索引里这类帧的描述普遍带演职员/出品字样，
# 或在每集首尾固定一段（片头曲/片尾曲/下集预告）。这里在**选帧前**把它们剔掉，
# 不改抽帧和缓存（缓存键不变、已读的 42 集不用重抽），只过滤候选 + 兜底起点。
_CREDIT_WORDS = (
    "制作", "制片", "出品", "监制", "总监制", "策划", "编剧", "导演", "领衔主演",
    "主演", "演员", "配音", "合演", "合唱", "演奏", "音乐", "美术", "摄影", "剪辑",
    "片头", "片尾", "主题曲", "片尾曲", "字幕", "字幕组", "鸣谢", "赞助", "联合",
    "版权所有", "禁止转载", "本剧", "本片", "下集预告", "敬请期待", "电视剧",
    "演员表",
)
# 2026-12-17 用户「片头不要放进去」二次修复：这部剧的主题曲MV/回忆预告不只在
# 开头，而是散落在每集中段/结尾（实测「童年朱重八」书法大字在第10集 t=2604s），
# 首尾 75s 时间窗抓不到。画面描述里这类帧固定是「回忆向歌词大字」，单独识别：
# 童年/少年/马蹄踏碎/问天下英雄/白首不相离/夕阳无限 等 + 同时出现书法/大字特征。
# ⚠️ 绝不能只凭「书法」二字过滤——正片里墙上挂字/书法作品是合法画面（实测 183 帧），会误伤。
_RECOLLECTION_WORDS = (
    "童年我的", "童年我们", "少年我知", "少年我的", "少年我知是鹏",
    "马蹄踏碎", "马蹄踏破", "问天下英雄", "问天下谁是英雄", "白首不相离",
    "夕阳无限", "夕阳下再会", "朱重八（少年）", "朱重八(少年)",
)
_BIGTEXT_WORDS = ("书法", "大字", "字迹", "题字")
# 首尾各留多少秒不取（覆盖纯画面、描述里没文字的片头曲/片尾曲）。
# 只在「这条素材像整集剧集」时生效：时长 > 600s。空镜/短视频不碰。
_CREDIT_EDGE_SEC = 75.0
_CREDIT_MIN_DUR = 600.0


def _is_credit_frame(desc: str) -> bool:
    """画面描述是否像片头/片尾字幕（演职员表、出品方、主题曲等）。"""
    d = str(desc or "")
    if any(w in d for w in _CREDIT_WORDS):
        return True
    # 回忆歌词大字（主题曲MV/预告）：必须「回忆词 + 大字特征」同时出现，避免误伤正片书法。
    if any(w in d for w in _RECOLLECTION_WORDS) and any(w in d for w in _BIGTEXT_WORDS):
        return True
    return False


def _usable_frames(frames: list, duration: float = 0.0) -> list:
    """过滤掉片头片尾帧，返回可用于配画面的帧列表（不修改入参）。

    - 描述带演职员/出品/片头片尾特征 → 剔除；
    - 整集剧集（时长 > 600s）首尾 _CREDIT_EDGE_SEC 内的帧 → 剔除；
    - 过滤后为空则退回原列表（宁可保留片头，也不能让出片无画面）。
    """
    frames = list(frames or [])
    if not frames:
        return frames
    dur = float(duration or 0.0)
    full_episode = dur >= _CREDIT_MIN_DUR
    kept = []
    for fr in frames:
        t = float((fr or {}).get("t") or 0.0)
        d = str((fr or {}).get("d") or "")
        if _is_credit_frame(d):
            continue
        if full_episode and (t < _CREDIT_EDGE_SEC or t > dur - _CREDIT_EDGE_SEC):
            continue
        kept.append(fr)
    return kept or frames


def _main_start(frames: list, duration: float = 0.0) -> float:
    """这条素材正片的起点秒数 —— 兜底选帧/续接时的起点，不再无条件回 t=0。"""
    kept = _usable_frames(frames, duration)
    if kept:
        return min(float((f or {}).get("t") or 0.0) for f in kept)
    return 0.0


def trim_index_edges(indexes: dict, intro_sec: float, outro_sec: float) -> dict:
    """按用户手填的片头/片尾秒数裁掉每条素材两端的画面帧（不改磁盘缓存）。

    2026-12-17 用户「加个手动输入片头片尾，多个一样的选择项」：整部剧每集片头
    片尾时长一致，填一次套用到所有集。裁剪只作用于候选帧，抽帧缓存键不含这两个
    值 ⇒ 已读好的几十集不用重读。返回新的 indexes（不修改入参）。
    """
    out = {}
    lo = max(0.0, float(intro_sec or 0.0))
    hi = max(0.0, float(outro_sec or 0.0))
    for v, idx in (indexes or {}).items():
        idx = dict(idx or {})
        dur = float(idx.get("duration") or 0.0)
        frames = idx.get("frames") or []
        end = max(lo + 1.0, dur - hi) if dur > 0 else 0.0
        kept = [fr for fr in frames
                if float((fr or {}).get("t") or 0.0) >= lo
                and (end <= 0 or float((fr or {}).get("t") or 0.0) <= end)]
        # 极端情况（填的片头片尾超过素材长度）保留原帧，绝不让出片无画面。
        idx["frames"] = kept or frames
        out[v] = idx
    return out


# 2026-12-17 用户「片头片尾还是没解决」三次修复：主题曲MV/回忆歌词大字的自动剔除。
# 实测这类画面在每集片尾前约 90~230 秒的多个位置出现，且视觉模型描述**不稳定**：
# 同一段画面有的帧写「书法文字 童年我的」（旧规则能抓），有的只写「戴草帽的小孩+豆子」
# （旧规则抓不到，这次就被配到成片第 1 段）。但同一集里两种描述的时间只差约 11 秒。
# 所以：以「命中回忆歌词大字」的帧为锚点，把它前后 _MV_NEIGHBOR_SEC 秒内的所有帧
# 一并剔除（含描述不清的相邻帧）。只作用于整集剧集（>600s），空镜/短视频不碰；
# 不改抽帧/缓存键，已读好的几十集不用重读。
_MV_NEIGHBOR_SEC = 35.0


def _recollection_anchor_tails(video: str, extra_frames: list = None,
                               extra_duration: float = 0.0) -> list:
    """收集某视频「回忆歌词大字帧」距片尾的秒数锚点。

    🔴 关键（2026-12-17 三次修复）：同一集可能有多份索引缓存（interval/max_frames 不同，
    抽帧相位也不同）。本次出片用的那一份可能恰好没采到书法大字帧、只采到旁边的
    「戴草帽小孩+豆子」帧，单看这份抓不到锚点。所以扫磁盘上该视频的**所有缓存**，
    把任一份里出现过的回忆歌词大字帧「距片尾秒数」都收集来，再换算到当前帧时间。
    extra_frames/extra_duration 让调用方把当前这份索引自己也计入（兼容未落盘的调用）。
    """
    tails = set()
    for fr in extra_frames or []:
        desc = str((fr or {}).get("d") or "")
        if (any(w in desc for w in _RECOLLECTION_WORDS)
                and any(w in desc for w in _BIGTEXT_WORDS) and extra_duration > 0):
            tails.add(round(extra_duration - float((fr or {}).get("t") or 0.0), 1))
    try:
        names = os.listdir(CACHE_DIR)
    except Exception:
        return sorted(tails)
    want = str(video or "")
    for name in names:
        if not name.endswith(".json"):
            continue
        p = os.path.join(CACHE_DIR, name)
        try:
            with open(p, encoding="utf-8") as fh:
                d = json.load(fh) or {}
        except Exception:
            continue
        # 镜头边界缓存也是 .json，但内容是 list —— 别把它当索引 dict 读
        if not isinstance(d, dict):
            continue
        if str(d.get("video") or "") != want:
            continue
        dur = float(d.get("duration") or 0.0)
        if dur <= 0:
            continue
        for fr in d.get("frames") or []:
            desc = str((fr or {}).get("d") or "")
            if any(w in desc for w in _RECOLLECTION_WORDS) and any(w in desc for w in _BIGTEXT_WORDS):
                tails.add(round(dur - float((fr or {}).get("t") or 0.0), 1))
    return sorted(tails)


def drop_recollection_mv_frames(indexes: dict, neighbor_sec: float = _MV_NEIGHBOR_SEC) -> dict:
    """自动剔除主题曲MV/回忆歌词大字区（含描述里没写出歌词大字、但时间相邻的帧）。

    锚点来自「该视频所有磁盘缓存」里出现过回忆歌词大字的帧（见 _recollection_anchor_tails），
    再按距片尾秒数换算到本次用的这份索引，因此抽帧相位错开也能覆盖。
    返回新的 indexes（不修改入参）。某集若剔完为空则保留原帧，绝不让出片无画面。
    """
    out = {}
    span = max(0.0, float(neighbor_sec))
    for v, idx in (indexes or {}).items():
        idx = dict(idx or {})
        dur = float(idx.get("duration") or 0.0)
        frames = idx.get("frames") or []
        if dur < _CREDIT_MIN_DUR or not frames:
            out[v] = idx
            continue
        # 锚点：距片尾秒数（跨该视频所有缓存收集）。
        tail_anchors = _recollection_anchor_tails(v, frames, dur)
        if not tail_anchors:
            out[v] = idx
            continue
        kept = [fr for fr in frames
                if not any(abs((dur - float((fr or {}).get("t") or 0.0)) - tail) <= span
                           for tail in tail_anchors)]
        idx["frames"] = kept or frames
        out[v] = idx
    return out


def index_budget(n_videos: int, interval: float = 0.0) -> tuple:
    """统一「读画面」的抽帧预算，返回 (interval, max_frames)。

    为什么要按条数摊：单集 420 帧没问题，整部剧 42 集就是 1.7 万帧（实测要几小时）。
    这里把总预算固定成 SERIES_TOTAL_FRAMES 再平摊，保证「整部剧全读」十几分钟读得完，
    且全剧候选帧数仍远多于旁白段数（42 集 × 28 帧 = 1176 个候选画面）。

    🔴🔴 预算只跟**集数**有关，绝不能跟旁白段数有关（2026-12-14 实测教训）：
       按段数自适应会让「先出 12 段试试」和「出整本」算出不同帧数 → 缓存键不同 →
       同一部剧被读两遍（7 分钟 + 13 分钟）。固定预算 ⇒ 读一次，之后任何段数都秒过。

    🔴 预读接口和出片接口必须调同一个函数算，否则间隔/帧数不一致也会命中不同缓存键。
    """
    iv0 = float(interval or DEFAULT_INTERVAL)
    n = max(1, int(n_videos or 1))
    if n <= 1:
        return iv0, DEFAULT_MAX_FRAMES
    # 单集上限 140 帧：超过就落到「整片解码」分支（实测每集多花 2 分钟），140 内走逐点 seek。
    # 42 集 → 4000/42≈95 帧/集；集数少时封顶 140（仍走 seek）。
    mf = int(SERIES_TOTAL_FRAMES // n)
    mf = max(SERIES_MIN_PER_VIDEO, min(140, mf))
    return iv0, mf


# 场景词类：讲史旁白与画面描述共用的「语义词袋」。
# 不追求覆盖全，只覆盖朱元璋/历史剧里反复出现的那些场面 —— 讲祭天就得配上祭天。
SCENE_WORDS = {
    "祭天": ("祭天", "祭坛", "祭告", "祭祀", "焚香", "上香", "跪拜天地", "郊祀", "圜丘",
             "拜天", "天地", "祷"),
    "登基": ("登基", "龙椅", "宝座", "黄袍", "龙袍", "加冕", "即位", "登极", "万岁",
             "山呼", "金銮", "受贺", "御座"),
    "朝会": ("朝会", "上朝", "百官", "朝拜", "群臣", "奏事", "议事", "朝堂", "列立",
             "跪拜", "大臣", "殿下"),
    "战争": ("战", "兵", "军", "盔甲", "铠甲", "刀", "枪", "箭", "厮杀", "攻城", "军营",
             "旗", "阵", "杀", "血", "士", "骑兵", "步卒", "攻"),
    "水战": ("船", "水战", "火攻", "江", "湖", "帆", "水寨", "战船", "火船", "楼船"),
    "灾荒": ("旱", "干裂", "裂", "荒", "饥", "饿", "灾", "蝗", "瘟", "尸", "逃荒",
             "灾民", "草根", "树皮"),
    "乞讨": ("乞", "讨饭", "破碗", "化缘", "沿街", "施舍", "要饭", "讨"),
    "寺庙": ("庙", "寺", "和尚", "僧", "佛", "袈裟", "念经", "剃度", "方丈", "香火"),
    "农家": ("农家", "田", "耕", "牛", "村", "茅屋", "锄", "麦", "稻", "放牛",
             "田野", "土屋", "农舍", "篱笆", "贫农", "农夫", "农人", "庄稼", "佃",
             "种地", "禾", "秧", "犁", "茅草", "青草", "草地"),
    "宫廷": ("宫", "太监", "宫女", "后宫", "妃", "寝", "御", "内侍", "皇后", "殿内",
             "屏风", "帷幔"),
    "牢狱": ("牢", "狱", "枷", "囚", "审", "刑", "押", "铁链", "牢房"),
    "葬礼": ("葬", "棺", "灵", "哭", "丧", "坟", "祭拜", "白衣", "灵堂", "抬"),
    "文书": ("诏", "圣旨", "宣", "文书", "奏折", "笔", "印", "榜", "告示", "读书",
             "写字", "书"),
    "宴饮": ("宴", "酒", "席", "饮", "杯", "歌舞", "举杯", "筵"),
    "病榻": ("病", "榻", "药", "衰", "老", "咳", "卧", "昏迷", "弥留"),
    "夜火": ("夜", "灯", "烛", "火把", "黑", "火", "燃", "烧", "烟"),
    "雪": ("雪", "冬", "寒", "霜", "冰"),
    "马": ("马", "骑", "鞍", "缰", "奔驰", "驰"),
    # 🔴 这里**只能放两字以上的词**：曾写过 "官"/"租"/"催"/"税"/"板"，
    # 结果「红色官服」与「靠租种别人的田」被判成同一类场景，把贫苦农家的旁白
    # 配到大殿百官（真机实测抓到的错配）。单字一律不许进这张表。
    "牢狱2": ("衙门", "官府", "官差", "差役", "催税", "催租", "税吏", "收租",
              "鞭打", "板子", "升堂", "枷锁", "铁链", "公堂"),
}


# 片头片尾的演职员/片名字幕帧：模型能认出来，但对配画面毫无用处（还会抢走
# 本该给「大旱」「乞讨」的位置）。命中就打负分，让它们永远排在真画面前面。
NOISE_WORDS = ("演职员", "监制", "摄影", "导演", "出品", "片名", "职员表",
               "编剧", "制片", "发行", "片头", "片尾", "字幕表", "滚动字幕",
               # 纯色/黑屏帧没有任何可用画面（片头片尾、转场黑场），一律当噪声，
               # 否则会被当「相关帧」选进素材带，出现几秒全黑。
               "全黑", "纯黑", "一片黑", "黑屏", "白屏", "无画面", "没有任何内容")


def is_noise(desc: str) -> bool:
    d = desc or ""
    return any(w in d for w in NOISE_WORDS)


def _hanzi(text: str) -> str:
    """只留汉字，去掉标点/空白/数字/英文 —— bigram 打分用。"""
    return "".join(re.findall(r"[\u4e00-\u9fff]", text or ""))


def _bigrams(text: str) -> set:
    s = _hanzi(text)
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else ({s} if s else set())


def scene_hits(text: str) -> set:
    """命中的场景类别集合。"""
    t = text or ""
    return {k for k, words in SCENE_WORDS.items() if any(w in t for w in words)}


# 允许「靠一个单字就认定场景」的字：本身几乎不会歧义（刀就是刀、庙就是庙）。
# 官/兵/军/书/印/士 这些绝不在内——它们在「官服」「文书」「人士」里到处都是，
# 一个单字就能把两段毫不相干的画面粘在一起。
_STRONG_SINGLE = set("战杀血刀枪箭船马牛田禾秧犁庙寺僧佛牢狱枷囚葬棺坟哭"
                     "酒宴病药火夜灯雪冰宫妃骑")


def _shared_tokens(sentence: str, desc: str) -> tuple:
    """共同命中的场景数 (强, 弱)。强=共享两字以上的词；弱=共享白名单单字。"""
    strong = weak = 0
    for words in SCENE_WORDS.values():
        strong_hit = False
        for w in words:
            if len(w) >= 2 and w in sentence and w in desc:
                strong_hit = True
                break
        if strong_hit:
            strong += 1
        elif any(len(w) == 1 and w in _STRONG_SINGLE and w in sentence and w in desc
                 for w in words):
            weak += 1
    return strong, weak


def score_pair(sentence: str, desc: str) -> float:
    """旁白句 × 画面描述的语义相关分（越大越相关，噪声帧为负）。

    三项：
      1. 场景类别命中（硬相关）：讲祭天 vs 画面是祭天，一次 +3；
      2. bigram 重合（软相关）：**按两边长度做余弦归一化**——不归一化的话，
         描述越长越容易撞词，「十个字的主体」永远打不过「八十个字的背景铺陈」，
         实测会让「即皇帝位」配上「盔甲士兵」；
      3. 主体加成：描述开头 40 字通常是主体（「一位穿龙袍的皇帝坐在宝座上」），
         开头就命中句子场景的，再 +1.5。

    🔴 2026-12-13 真机教训：场景命中必须是**共享词**（两字以上），共享一个单字
    不算。否则「红色官服」的「官」会和「靠租种别人的田」的「租」粘成同类场景，
    让贫苦农家的旁白配上大殿百官。
    """
    if is_noise(desc):
        return -3.0
    strong, weak = _shared_tokens(sentence, desc)
    a, b = _bigrams(sentence), _bigrams(desc)
    soft = 0.0
    if a and b:
        soft = 8.0 * len(a & b) / ((len(a) * len(b)) ** 0.5)
    head_bonus = 0.0
    if strong:
        hs, _hw = _shared_tokens(sentence, (desc or "")[:40])
        head_bonus = 1.5 if hs else 0.0
    return strong * 3.0 + weak * 1.2 + soft + head_bonus


# --------------------------------------------------------------------------- #
# 视觉端点：主模型 + 备选（用户要求「预防不能用可以有代替」）
# --------------------------------------------------------------------------- #
_DEAD = {}          # "base|model" -> 冷却截止时间戳（进程内）


def _vision_cfg() -> dict:
    try:
        from vision_config import get_vision_config
        cfg = get_vision_config() or {}
    except Exception:
        cfg = {}
    return {
        "api_key": str(cfg.get("api_key") or "").strip(),
        "base_url": str(cfg.get("base_url") or "").strip().rstrip("/"),
        "model": str(cfg.get("model") or "").strip(),
        "provider": str(cfg.get("provider") or "").strip(),
    }


def _fallback_file_endpoints() -> list:
    """用户自备兜底端点（与解说模块同一文件格式，互不影响）。"""
    p = os.path.join(os.path.expanduser("~"), ".video-downloader", "vision_fallback.json")
    try:
        if not os.path.isfile(p):
            return []
        with open(p, encoding="utf-8") as fh:
            raw = json.load(fh) or {}
        items = raw.get("endpoints") if isinstance(raw.get("endpoints"), list) else (
            [raw] if isinstance(raw, dict) else [])
        out = []
        for it in items:
            if not isinstance(it, dict) or not it.get("enabled"):
                continue
            k = str(it.get("api_key") or "").strip()
            u = str(it.get("base_url") or "").strip().rstrip("/")
            m = str(it.get("model") or "").strip()
            if k and u and m:
                out.append((k, u, m, str(it.get("label") or "备用")))
        return out
    except Exception:
        return []


def _batch_of(model: str) -> int:
    """每个模型一次能吃的图片数。glm-4v-flash / 4.1v 系列只吃 1 张（code1210）。"""
    m = (model or "").lower()
    if m.startswith("glm-4v") or m.startswith("glm-4.1v"):
        return 1
    return BATCH_SIZE


def endpoint_chain() -> list:
    """返回 [(api_key, base_url, model, label, batch), ...]，已剔除冷却中的端点。"""
    cfg = _vision_cfg()
    chain = []
    if cfg["api_key"] and cfg["base_url"] and cfg["model"]:
        chain.append((cfg["api_key"], cfg["base_url"], cfg["model"], "主模型", _batch_of(cfg["model"])))
    # 用户自备端点（火山/魔搭/本机 Ollama 等）——排在智谱同 key 免费备选之前，
    # 让付费兜底（豆包）在主模型失败后立刻接上，不再先撞 4.6v/4.1v 的 429。
    for k, u, m, label in _fallback_file_endpoints():
        if all(not (x[1].rstrip("/") == u and x[2] == m) for x in chain):
            chain.append((k, u, m, label, _batch_of(m)))
    # 同 key 的免费备选（只在智谱端点下有意义）
    if "bigmodel.cn" in (cfg["base_url"] or ""):
        for m in ("glm-4.6v-flash", "glm-4v-flash", "glm-4.1v-thinking-flash"):
            if all(x[2] != m for x in chain):
                chain.append((cfg["api_key"], cfg["base_url"], m, "智谱免费", _batch_of(m)))
    # 环境变量显式指定备选模型（同主端点）
    env_models = [x.strip() for x in (os.environ.get("VDL_VISION_FALLBACK_MODELS") or "").split(",") if x.strip()]
    for m in env_models:
        if all(x[2] != m for x in chain):
            chain.append((cfg["api_key"], cfg["base_url"], m, "备选", _batch_of(m)))
    now = time.time()
    alive = [ep for ep in chain if _DEAD.get(ep[1] + "|" + ep[2], 0) <= now]
    return alive or chain       # 全在冷却也返回（让调用方报最后的错）


def _opener():
    """显式禁代理：用户机器常年挂着 VPN/代理，走代理调国内 VLM 会莫名超时。"""
    import urllib.request
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _post_chat(ep: tuple, messages: list, timeout: int = 150) -> str:
    import urllib.error
    import urllib.request
    key, base, model, label, _batch = ep
    body = {
        "model": model,
        "messages": messages,
        # 🔴 1000 不能改大：智谱 glm 系列 max_tokens 上限 1024，写 1200 会
        #    HTTP 400(code1210) —— 主模型直接被打挂、自动降级到「思考型」小模型，
        #    描述质量差一截且一集只成功几批（实测 24 帧只回来 9 帧）。
        "max_tokens": 1000,
        "temperature": 0.2,
    }
    # 火山豆包视觉默认开「思考」，85% 输出是 reasoning token（6 图批 25~30s）。
    # 显式关掉：thinking=false，实测 6 图批 8.3s、reasoning_tokens=0、6 行齐全。
    # 只对豆包端点的模型加，智谱 glm 系列不认这个字段（会 400）。
    if "doubao" in (model or "").lower() or "volces.com" in (base or ""):
        body["thinking"] = {"type": "disabled"}
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        base + "/chat/completions", data=payload,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
        method="POST")
    try:
        import urllib.error
    except Exception:  # pragma: no cover
        urllib = None  # type: ignore
    last = None
    for attempt in range(3):
        try:
            with _opener().open(req, timeout=timeout) as r:
                resp = json.loads(r.read().decode("utf-8", "ignore"))
            content = resp["choices"][0]["message"]["content"]
            if "</think>" in content:
                content = content.split(" response", 1)[1]
            return (content or "").strip()
        except Exception as e:  # noqa: BLE001
            last = e
            body = ""
            try:
                body = getattr(e, "read", lambda: b"")().decode("utf-8", "ignore")[:160]
            except Exception:
                pass
            # 限流/拥塞（智谱 code 1305、HTTP 429）是瞬时的：先短退避重试两次。
            # 一遇高峰就整条降级到「单图模型」要多花 5 倍请求，反而更慢更易被限。
            busy = isinstance(e, urllib.error.HTTPError) and (
                e.code == 429 or '"code":"1305"' in body or '"code": "1305"' in body)
            if busy and attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            # 只有「确定性错误」（HTTP 4xx）才让端点冷却；超时/断流多为偶发。
            if isinstance(e, urllib.error.HTTPError):
                _DEAD[base + "|" + model] = time.time() + 20
            raise RuntimeError("视觉模型 %s(%s) 失败：%s %s"
                               % (model, label, type(e).__name__, body or e))
    raise RuntimeError("视觉模型 %s(%s) 失败：%s" % (model, label, last))


def _b64(path: str) -> str:
    with open(path, "rb") as fh:
        return base64.b64encode(fh.read()).decode("ascii")


def _fmt(sec: float) -> str:
    s = int(round(sec))
    return "%02d:%02d" % (s // 60, s % 60)


def _parse_frame_lines(text: str, batch: list) -> list:
    """把模型回复解析成 [(t, desc)]。

    🔴 铁律：**时间戳一律用我们自己抽帧的 batch 时间，绝不信模型报的**。
    实测（2026-12-13）模型会把「↑ 时间 06:00」抄错成别的分钟数，甚至凭空
    给出 460 秒这种超过素材时长的值 —— 一旦采信，索引里就会出现不存在的时间点，
    拼素材带时取到的画面对不上旁白（正是用户抱怨的「画面和文案完全对不上」）。
    所以：行数对得上就按顺序对齐；对不上才把模型时间戳「吸附」到最近的真实帧时间。
    """
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]

    def _clean(s: str) -> str:
        s = re.sub(r"^[\-\*\d\.、\s]+", "", s)                       # 去掉编号/项目符号
        s = re.sub(r"^[\[\(【]\s*\d{1,2}[:：]\d{2}[^\]\)】]*[\]\)】]\s*", "", s)  # 去掉 [mm:ss]
        s = re.sub(r"^时间[:：]?\s*", "", s)
        return s.strip()

    out, plain = [], []
    for ln in lines:
        m = re.match(r"^[\-\*\s]*[\[\(【]?\s*(\d{1,2})[:：](\d{2})", ln)
        if m:
            out.append((int(m.group(1)) * 60 + int(m.group(2)), _clean(ln) or ln))
        else:
            c = _clean(ln)
            if c:
                plain.append(c)
    cand = out if out else [(None, d) for d in plain]
    if not cand:
        return []
    # ① 行数正好等于帧数：最可靠，直接按顺序对齐到真实抽帧时间
    if len(cand) == len(batch):
        return [(float(batch[i][0]), (cand[i][1] or "").strip()) for i in range(len(batch))]
    # ② 行数不等但有时间戳：把模型报的时间吸附到最近的真实帧时间（容差一帧半）
    times = [float(t) for t, _p in batch]
    if out and len(times) > 1:
        tol = max(3.0, (times[1] - times[0]) * 1.5)
        snapped, seen = [], set()
        for t, d in out:
            near = min(times, key=lambda x: abs(x - t))
            if abs(near - t) <= tol and near not in seen:
                seen.add(near)
                snapped.append((near, d))
        if snapped:
            return snapped
    # ③ 兜底：按顺序对齐前几帧（宁可少也不要错位到不存在的时间点）
    return [(float(batch[i][0]), cand[i][1]) for i in range(min(len(cand), len(batch)))]



def _describe_batch(ep: tuple, batch: list) -> list:
    """一批帧交给视觉模型，返回 [(t, desc)]。"""
    content = [{
        "type": "text",
        "text": ("下面这些图片是按时间顺序从一部中国古装历史剧里抽出的画面。"
                 "请用中文依次描述每张画面：出现了什么人（身份/服饰）、在做什么、"
                 "场景与关键物件（如祭坛、龙椅、盔甲、战船、破碗、旱地、棺材）。"
                 "只写看得见的，不要推测剧情。\n"
                 "输出要求：每张图写一行、严格按图片顺序，**不要写时间戳、不要编号**，"
                 "一行只写一句描述。"),
    }]
    for t, path in batch:
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + _b64(path)}})
        content.append({"type": "text", "text": "↑ 时间 " + _fmt(t)})
    messages = [
        {"role": "system", "content": "你是严谨的画面分析助手，只描述画面可见信息，不编造剧情。"},
        {"role": "user", "content": content},
    ]
    return _parse_frame_lines(_post_chat(ep, messages), batch)


def describe_frames(frames: list, progress=None) -> tuple:
    """逐批描述所有帧，自动切端点。返回 (rows, model_used, errors)。

    rows: [(t, desc)]；model_used: 成功的端点描述；errors: 失败端点说明。
    """
    rows, errs = [], []
    chain = endpoint_chain()
    if not chain:
        return [], "", ["视觉模型未配置（设置 → 视觉模型 里选一个并填 Key）"]
    ep = chain[0]
    for b0 in range(0, len(frames), max(1, ep[4])):
        batch = frames[b0:b0 + max(1, ep[4])]
        ok = False
        for attempt in range(len(chain) + 1):
            try:
                got = _describe_batch(ep, batch)
                if got:
                    rows.extend(got)
                    ok = True
                    break
                errs.append("%s 返回空" % ep[2])
            except Exception as e:  # noqa: BLE001
                errs.append(str(e)[:200])
            # 切下一个可用端点
            rest = [x for x in endpoint_chain() if x[1] + "|" + x[2] != ep[1] + "|" + ep[2]]
            if not rest:
                break
            ep = rest[0]
            batch = frames[b0:b0 + max(1, ep[4])]
        if not ok:
            break
        if progress:
            try:
                progress(len(rows), len(frames), ep[2])
            except Exception:
                pass
    return rows, ("%s(%s)" % (ep[2], ep[3]) if rows else ""), errs


# --------------------------------------------------------------------------- #
# 抽帧 + 索引缓存
# --------------------------------------------------------------------------- #
def _run(cmd, timeout=900):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def probe_duration(path: str, ffprobe_bin: str) -> float:
    if not ffprobe_bin:
        return 0.0
    try:
        out = _run([ffprobe_bin, "-v", "error", "-show_entries", "format=duration",
                    "-of", "csv=p=0", path], timeout=30).stdout.strip()
        return float(out or 0.0)
    except Exception:
        return 0.0


def _shot_cache_key(video: str, merge_sec: float = SHOT_MERGE_SEC) -> str:
    try:
        st = os.stat(video)
        raw = "%s|%d|%d|%.2f|%s" % (os.path.abspath(video), st.st_size,
                                    int(st.st_mtime), merge_sec, SHOT_VERSION)
    except Exception:
        raw = "%s|%.2f|%s" % (video, merge_sec, SHOT_VERSION)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def load_shots(video: str, merge_sec: float = SHOT_MERGE_SEC) -> list:
    """读镜头边界缓存（秒）；没有就返回 []。"""
    try:
        p = os.path.join(CACHE_DIR, "shots_%s.json" % _shot_cache_key(video, merge_sec))
        with open(p, encoding="utf-8") as fh:
            rows = json.load(fh) or []
        return [float(x) for x in rows if float(x) >= 0.0]
    except Exception:
        return []


def _save_shots(video: str, bounds: list, merge_sec: float = SHOT_MERGE_SEC) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        p = os.path.join(CACHE_DIR, "shots_%s.json" % _shot_cache_key(video, merge_sec))
        with open(p + ".tmp", "w", encoding="utf-8") as fh:
            json.dump([round(float(x), 3) for x in bounds], fh)
        os.replace(p + ".tmp", p)
    except Exception:
        pass


def detect_shots(video: str, ffprobe_bin: str, duration: float = 0.0,
                 merge_sec: float = SHOT_MERGE_SEC) -> list:
    """用关键帧时刻当镜头边界，返回递增的边界秒数（含 0 与片尾）。

    实测（朱元璋第1集）scene 检测切点 29.863/52.743/69.063/80.583...
    与 ffprobe 的 I 帧时刻几乎逐点重合，而 ffprobe 只读容器包、不解码：
    47 分钟单集约 28 秒，42 集并发 4 路几分钟就能全读完一次，之后永久命中缓存。
    失败返回 []（上层自动退回旧的「时间点」链路，绝不出不了片）。
    """
    if not video or not os.path.isfile(video) or not ffprobe_bin:
        return []
    hit = load_shots(video, merge_sec)
    if hit:
        return hit
    try:
        r = _run([ffprobe_bin, "-v", "error", "-select_streams", "v:0",
                  "-show_entries", "packet=pts_time,size,flags",
                  "-of", "csv=p=0", video], timeout=600)
    except Exception:
        return []
    times = []
    for line in (r.stdout or "").splitlines():
        parts = line.split(",")
        if len(parts) < 3:
            continue
        try:
            t = float(parts[0])
        except (TypeError, ValueError):
            continue
        # ffprobe 的 csv 顺序实际是 pts_time,size,flags（show_entries 的顺序不生效）
        if "K" not in parts[2] or t <= 0.5:
            continue
        times.append(t)
    times.sort()
    merged = []
    span = max(0.5, float(merge_sec or SHOT_MERGE_SEC))
    for t in times:
        if not merged or t - merged[-1] >= span:
            merged.append(round(t, 3))
    dur = float(duration or 0.0)
    if dur > 0:
        merged = [t for t in merged if 0.0 < t < dur - 0.5]
    bounds = [0.0] + merged + ([round(dur, 3)] if dur > 0 else [])
    if len(bounds) < 2:
        return []
    _save_shots(video, bounds, merge_sec)
    return bounds


def ensure_shots(videos: list, indexes: dict, ffprobe_bin: str, workers: int = 0) -> dict:
    """给已有画面索引补上镜头边界（并发、带缓存）；失败不影响配画面。"""
    if not indexes or not videos:
        return indexes
    todo = []
    for v in videos:
        idx = indexes.get(v)
        if not idx:
            continue
        shots = load_shots(v)
        if shots:
            idx["shots"] = shots
        else:
            todo.append(v)
    if todo:
        wk = _workers(workers)

        def _one(v):
            dur = float((indexes.get(v) or {}).get("duration") or 0.0)
            return v, detect_shots(v, ffprobe_bin, dur)

        with ThreadPoolExecutor(max_workers=min(wk, max(1, len(todo)))) as ex:
            futs = {ex.submit(_one, v): v for v in todo}
            for fu in as_completed(futs):
                v = futs[fu]
                try:
                    v2, shots = fu.result()
                except Exception:
                    v2, shots = v, []
                if shots and v2 in indexes:
                    indexes[v2]["shots"] = shots
    return indexes


def _shot_at(bounds: list, t: float) -> tuple:
    """t 落在哪个镜头段；返回 (start, end)。无边界时退化成 t 起 8 秒。"""
    t = float(t or 0.0)
    if bounds and len(bounds) >= 2:
        starts = [float(x) for x in bounds[:-1]]
        i = bisect.bisect_right(starts, t) - 1
        i = max(0, min(i, len(starts) - 1))
        return starts[i], float(bounds[i + 1])
    return t, t + 8.0


def _extract_by_seek(video: str, out_dir: str, interval: float, n: int,
                     ffmpeg_bin: str, duration: float) -> list:
    """逐点 seek 抽帧：只解「需要的那一瞬间」，不把整片解码一遍。

    🔴 整部剧必须这么抽：42 集 × 47 分钟 = 33 小时素材，用 fps 滤镜整片解码
       实测要几小时（CPU 全被吃满还不一定出得来）；逐点 seek 每集十几秒。
    """
    rows = []
    step = max(1.0, float(interval))
    for k in range(int(max(1, n))):
        t = k * step
        if duration > 0 and t > duration - 1.0:
            break
        out = os.path.join(out_dir, "f_%05d.jpg" % k)
        try:
            r = _run([ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
                      "-ss", "%.3f" % t, "-i", video, "-frames:v", "1",
                      "-vf", "scale=%d:-2" % FRAME_MAX_SIDE, "-q:v", "5", out])
        except Exception:  # noqa: BLE001
            continue
        if r.returncode == 0 and os.path.isfile(out) and os.path.getsize(out) > 512:
            rows.append((round(t, 2), out))
    return rows


def extract_frames(video: str, out_dir: str, interval: float, max_frames: int,
                   ffmpeg_bin: str, duration: float = 0.0) -> list:
    """按 interval 抽帧，返回 [(t, path)]；超过 max_frames 时自动放稀间隔。"""
    if not video or not os.path.isfile(video):
        return []
    os.makedirs(out_dir, exist_ok=True)
    # 抽得稀（整集/整部剧）时走逐点 seek，别整片解码 —— 见 _extract_by_seek 注释
    if duration > 0 and float(interval or 0) >= 15 and int(max_frames or 0) <= 200:
        return _extract_by_seek(video, out_dir, interval, int(max_frames or 0),
                                ffmpeg_bin, duration)
    pattern = os.path.join(out_dir, "f_%05d.jpg")
    try:
        r = _run([ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y", "-i", video,
                  "-vf", "fps=1/%.3f,scale=%d:-2" % (max(1.0, interval), FRAME_MAX_SIDE),
                  "-q:v", "5", pattern])
        if r.returncode != 0:
            return []
    except Exception:
        return []
    files = sorted(f for f in os.listdir(out_dir) if f.startswith("f_") and f.endswith(".jpg"))
    rows = [(round(i * interval, 2), os.path.join(out_dir, f)) for i, f in enumerate(files)]
    if len(rows) > max_frames:
        step = len(rows) / float(max_frames)
        rows = [rows[min(len(rows) - 1, int(round(k * step)))] for k in range(max_frames)]
    return rows


def _cache_key(video: str, interval: float, max_frames: int) -> str:
    try:
        st = os.stat(video)
        raw = "%s|%d|%d|%.3f|%d|%s" % (os.path.abspath(video), st.st_size, int(st.st_mtime),
                                       interval, max_frames, INDEX_VERSION)
    except Exception:
        raw = "%s|%.3f|%d|%s" % (video, interval, max_frames, INDEX_VERSION)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def load_index(video: str, interval: float = 0.0, max_frames: int = 0) -> dict:
    """读取磁盘缓存的索引（不建索引）。interval/max_frames 为 0 时用默认。"""
    iv = float(interval or DEFAULT_INTERVAL)
    mf = int(max_frames or DEFAULT_MAX_FRAMES)
    p = os.path.join(CACHE_DIR, _cache_key(video, iv, mf) + ".json")
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def _save_index(video: str, iv: float, mf: int, idx: dict) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        p = os.path.join(CACHE_DIR, _cache_key(video, iv, mf) + ".json")
        with open(p + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(idx, fh, ensure_ascii=False)
        os.replace(p + ".tmp", p)
    except Exception:
        pass


def _describe_with_failover(batch: list) -> tuple:
    """描述一批帧，失败自动切端点。返回 (rows, ep, errors)。

    并发安全：每次尝试前重新取端点链（已被标记冷却的会跳过）。
    若当前端点一次只吃 1 张图（glm-4v-flash），就在本批内分小块串行发。
    """
    errs = []
    for attempt in range(8):
        chain = endpoint_chain()
        if not chain:
            break
        ep = chain[0]
        try:
            rows = []
            step = max(1, int(ep[4] or 1))
            for k in range(0, len(batch), step):
                rows.extend(_describe_batch(ep, batch[k:k + step]))
            if rows:
                return rows, ep, errs
            # 返回空不是「成功」：并发高时免费档会静默给空，退避一下再来，
            # 否则这一批帧就永久丢了（画面描述缺失 ⇒ 配对变差）。
            errs.append("%s 返回空" % ep[2])
            time.sleep(1.0 * (attempt + 1))
        except Exception as e:  # noqa: BLE001
            errs.append(str(e)[:160])
            time.sleep(0.6 * (attempt + 1))
    return [], None, errs


def _workers(n=0) -> int:
    """并发路数：默认 4、上限 8。

    实测（2026-12-13，glm-4v-flash 只能一图一请求）：3 路 35s/47 帧，
    8 路 30s/40 帧 —— 提并发只快 15%，却丢了 7 帧（免费档限流）。
    丢帧 = 画面描述缺失 = 配对变差，所以默认给 4，别贪快。
    """
    try:
        v = int(n or os.environ.get("VDL_STORY_VISION_WORKERS") or 4)
    except (TypeError, ValueError):
        v = 4
    return max(1, min(8, v))


def ensure_indexes(videos: list, ffmpeg_bin: str, ffprobe_bin: str,
                   interval: float = 0.0, max_frames: int = 0,
                   force: bool = False, progress=None, workers: int = 0) -> dict:
    """给多条素材建索引（并发），返回 {video: index}。

    并发分两层（用户 2026-12-13：「能不能像下载那样多条同时开工」）：
      1. 抽帧按素材并行 —— ffmpeg 解码是 CPU 活，2~3 路能吃掉多核；
      2. 视觉请求按「批」并行 —— 只选一条素材时也能快几倍。
    免费档限流未知，路数默认 3（`VDL_STORY_VISION_WORKERS` 可调，上限 6）。
    progress(done_videos, total_videos, current_video)：一条素材的所有批读完才 +1。
    """
    iv0 = float(interval or DEFAULT_INTERVAL)
    mf = int(max_frames or DEFAULT_MAX_FRAMES)
    wk = _workers(workers)
    out, todo = {}, []
    for v in videos:
        dur = probe_duration(v, ffprobe_bin)
        iv_v = max(iv0, (dur / float(mf)) if dur > 0 else 0.0)
        if not force:
            hit = load_index(v, iv_v, mf)
            if hit and hit.get("frames"):
                out[v] = hit
                continue
        todo.append((v, dur, iv_v))
    if not todo:
        if progress:
            try:
                progress(len(videos), len(videos), "")
            except Exception:
                pass
        return ensure_shots(videos, out, ffprobe_bin, workers=workers)

    total_videos = len(videos)
    done_videos = [len(out)]
    lock = threading.Lock()

    def _bump(title=""):
        with lock:
            done_videos[0] += 1
            n = done_videos[0]
        if progress:
            try:
                progress(n, total_videos, title)
            except Exception:
                pass

    # 1) 并行抽帧
    preps = {}

    def _extract(v, dur, iv_v):
        tmp = tempfile.mkdtemp(prefix="story_vis_")
        return {"tmp": tmp, "frames": extract_frames(v, tmp, iv_v, mf, ffmpeg_bin, duration=dur),
                "dur": dur, "iv": iv_v}

    with ThreadPoolExecutor(max_workers=min(wk, max(1, len(todo)))) as ex:
        futs = {ex.submit(_extract, v, dur, iv_v): v for (v, dur, iv_v) in todo}
        for fu in as_completed(futs):
            v = futs[fu]
            try:
                preps[v] = fu.result()
            except Exception:
                preps[v] = {"tmp": "", "frames": [], "dur": 0, "iv": iv0}

    # 2) 视觉请求：所有素材的批摊平后并发
    jobs = []
    for v, p in preps.items():
        fr = p["frames"]
        for k in range(0, len(fr), BATCH_SIZE):
            jobs.append((v, k // BATCH_SIZE, fr[k:k + BATCH_SIZE]))
    if not jobs:
        for p in preps.values():
            shutil.rmtree(p.get("tmp") or "", ignore_errors=True)
        return ensure_shots(videos, out, ffprobe_bin, workers=wk)

    batch_total = Counter(j[0] for j in jobs)
    batch_done = Counter()
    results = {}
    errs = []
    with ThreadPoolExecutor(max_workers=wk) as ex:
        futs = {ex.submit(_describe_with_failover, batch): (v, bi)
                for (v, bi, batch) in jobs}
        for fu in as_completed(futs):
            v, bi = futs[fu]
            try:
                rows, ep, es = fu.result()
            except Exception as e:  # noqa: BLE001
                rows, ep, es = [], None, [str(e)[:160]]
            results[(v, bi)] = (rows, ep)
            errs.extend(es)
            batch_done[v] += 1
            if batch_done[v] >= batch_total.get(v, 0):
                _bump(os.path.basename(v))

    # 3) 组装 + 落盘（按素材顺序拼回时间轴）
    for v, p in preps.items():
        try:
            rows, model = [], ""
            for bi in range(batch_total.get(v, 0)):
                got, ep = results.get((v, bi), ([], None))
                rows.extend(got or [])
                if ep and not model:
                    model = "%s(%s)" % (ep[2], ep[3])
            seen, clean = set(), []
            for t, d in sorted(rows, key=lambda x: x[0]):
                if t in seen or not (d or "").strip():
                    continue
                seen.add(t)
                clean.append({"t": round(float(t), 1), "d": (d or "").strip()[:120]})
            if not clean:
                continue
            idx = {"video": v, "duration": round(p["dur"], 2), "interval": round(p["iv"], 2),
                   "frames": clean, "model": model, "built_at": int(time.time())}
            _save_index(v, p["iv"], mf, idx)
            out[v] = idx
        finally:
            shutil.rmtree(p.get("tmp") or "", ignore_errors=True)
    return ensure_shots(videos, out, ffprobe_bin, workers=wk)


def build_index(video: str, ffmpeg_bin: str, ffprobe_bin: str,
                interval: float = 0.0, max_frames: int = 0,
                force: bool = False, progress=None) -> dict:
    """单条素材建索引（有缓存直接返回）。失败返回 {}，调用方退回均分。"""
    return ensure_indexes([video], ffmpeg_bin, ffprobe_bin,
                          interval=interval, max_frames=max_frames,
                          force=force, progress=progress, workers=1).get(video, {})


# --------------------------------------------------------------------------- #
# 逐句配画面
# --------------------------------------------------------------------------- #
def _overlap_ratio(used: list, start: float, need: float) -> float:
    """[start, start+need] 与已用区间集合的重叠占比（0~1）。"""
    if need <= 0:
        return 0.0
    ov = 0.0
    end = start + need
    for s0, e0 in used:
        lo, hi = max(s0, start), min(e0, end)
        if hi > lo:
            ov += hi - lo
    return min(1.0, ov / need)


def plan_by_vision(videos: list, paras: list, durs: list, indexes: dict) -> tuple:
    """按语义给每句旁白挑画面位置，返回 (plan, trace)。

    plan: [(素材下标, 起始秒, 取几秒)]，累计时长严格等于 sum(durs)；
    trace: 每句的选择记录（便于排查「为什么这句配了这个画面」）。
    """
    cands = []
    main_start = {}
    for vi, v in enumerate(videos):
        idx = indexes.get(v) or {}
        full_frames = idx.get("frames") or []
        dur_v = float(idx.get("duration") or 0.0)
        # 2026-12-16 正片过滤：片头片尾帧不进候选，兜底起点用正片首帧
        usable = _usable_frames(full_frames, dur_v)
        main_start[vi] = _main_start(full_frames, dur_v)
        for fr in usable:
            cands.append((vi, float(fr.get("t") or 0), str(fr.get("d") or "")))
    if not cands or len(paras) != len(durs):
        return None, {"reason": "no_index"}

    src_dur = {}
    for vi, v in enumerate(videos):
        d = float((indexes.get(v) or {}).get("duration") or 0.0)
        if d <= 0:
            d = probe_duration(v, "") or 0.0
        src_dur[vi] = d
    interval = float((indexes.get(videos[0]) or {}).get("interval") or DEFAULT_INTERVAL)
    gap = max(8.0, interval * 1.3)

    used = {vi: [] for vi in range(len(videos))}
    cursor = {vi: None for vi in range(len(videos))}
    shot_bounds = {vi: ((indexes.get(v) or {}).get("shots") or [])
                   for vi, v in enumerate(videos)}
    plan, trace = [], []
    fallback_hits = 0

    for i, (p, need) in enumerate(zip(paras, durs)):
        best = None
        for (vi, t, d) in cands:
            if src_dur.get(vi, 0) <= t + 0.5:
                continue
            sc = score_pair(p, d)
            if cursor[vi] is not None and abs(t - cursor[vi]) <= gap:
                sc += 1.2                     # 接着上一句继续播，画面连续
            ov = _overlap_ratio(used[vi], t, max(need, 1.0))
            if ov > 0.6:
                continue                       # 这段画面刚用过，别重复
            sc *= (1.0 - ov)
            if best is None or sc > best[0]:
                best = (sc, vi, t, d)
        if best is None:
            # 全被「用过了」挡掉：挑当前游标继续往下走（至少保持时间前进）
            for vi in range(len(videos)):
                if src_dur.get(vi, 0) > 1.0:
                    t = cursor[vi] if cursor[vi] is not None else main_start.get(vi, 0.0)
                    best = (0.0, vi, min(t, max(0.0, src_dur[vi] - need - 0.2)), "")
                    break
        if best is None:
            return None, {"reason": "no_usable_point"}

        sc, vi, t0, desc = best
        if sc < 2.0:
            fallback_hits += 1
            # 语义太弱时的兜底（2026-12-13 真机实测教训）：
            # 弱相关句原本会挑「所有素材里分最高的那一帧」，结果从 A 集贫苦农家
            # 一下跳到 B 集大殿百官 —— 画面和上一句完全不是一回事，正是用户说的
            # 「对不上」。所以弱相关时**优先留在上一句所在素材里顺着往下播**，
            # 只有强相关（≥2.0）才允许跨素材换场景。
            prev_vi = trace[-1]["vidx"] if trace else None
            if prev_vi is None:
                # 第一句就弱相关：别去挑「跨素材里分最高」的那帧（实测会挑到
                # 「牌匾上刻着朱元璋」这种画面）。回到素材顺序的起点——用户按
                # 集数给的素材，第一条就是剧情开头，弱相关时顺着走最不容易错。
                if src_dur.get(0, 0.0) > need + 1.0:
                    vi, t0 = 0, main_start.get(0, 0.0)
            elif prev_vi != vi and src_dur.get(prev_vi, 0.0) > need + 1.0:
                c = cursor.get(prev_vi)
                if c is None:
                    c = main_start.get(prev_vi, 0.0)
                elif src_dur[prev_vi] - c < need:
                    c = max(0.0, src_dur[prev_vi] - need - 0.2)
                vi, t0 = prev_vi, c
            elif cursor.get(vi) is not None:
                t0 = min(cursor[vi], max(0.0, src_dur.get(vi, 0.0) - 0.5))
        trace.append({"i": i, "score": round(sc, 2), "vidx": vi, "t": round(t0, 1),
                      "desc": desc[:60], "vo": p[:24]})

        # 落地：一句旁白可能跨到素材末尾，自动续到下一素材
        # 有镜头边界时每段只在一个镜头内取，绝不让一帧带出的几秒滑进下一个镜头。
        left, start = float(need), float(t0)
        while left > 1e-6:
            if vi >= len(videos):
                break
            bounds = shot_bounds.get(vi) or []
            if bounds:
                s0, e0 = _shot_at(bounds, start)
                if start < s0 or start >= e0 - 0.05:
                    start = s0
                room = min(e0, float(src_dur.get(vi, 0))) - start
            else:
                room = float(src_dur.get(vi, 0)) - start
            if room <= 0.6:
                if bounds:
                    _s, e0 = _shot_at(bounds, start)
                    start = e0
                    if start >= float(src_dur.get(vi, 0)) - 0.6:
                        vi += 1
                        start = main_start.get(vi, 0.0) if vi < len(videos) else 0.0
                else:
                    vi += 1
                    start = main_start.get(vi, 0.0) if vi < len(videos) else 0.0
                continue
            take = min(left, room)
            plan.append((vi, round(start, 3), round(take, 3)))
            used.setdefault(vi, []).append((start, start + take))
            cursor[vi] = start + take
            start += take
            left -= take
    return plan, {"frames": len(cands), "sentences": len(paras),
                  "fallback_sentences": fallback_hits, "trace": trace}


def flat_frames(videos: list, indexes: dict, max_frames: int = 120,
                dialogues: dict | None = None) -> list:
    """把所有素材的抽帧拍平成一维候选表（按时间顺序，超长时等距抽样）。

    dialogues 给定时，给每帧附带「该时间点前后窗口的原剧台词」(字段 s)，
    配画面时模型同时看画面描述(d) + 台词(s) 两个信号，由「对上场景」升级到「对上事件」。
    台词为空时 s="" —— 纯画面行为与原来完全一致，互不影响。
    """
    flat = []
    for vi, v in enumerate(videos):
        has_d = bool((dialogues or {}).get(v))
        idx_v = indexes.get(v) or {}
        # 2026-12-16 正片过滤：片头片尾帧不进模型候选
        for fr in _usable_frames(idx_v.get("frames") or [], idx_v.get("duration") or 0.0):
            t = float(fr.get("t") or 0.0)
            item = {"vi": vi, "t": t, "d": str(fr.get("d") or "").strip(), "s": ""}
            if has_d:
                try:
                    import story_asr as _sa
                    item["s"] = _sa.dialogue_window(dialogues, v, t)
                except Exception:  # noqa: BLE001 - 台词附件失败不影响画面
                    pass
            flat.append(item)
    if len(flat) > max_frames > 0:
        step = len(flat) / float(max_frames)
        flat = [flat[int(i * step)] for i in range(max_frames)]
    return flat


def _json_picks(text: str) -> list:
    """从模型输出里取 picks 数组，尽量宽容。"""
    if not text:
        return []
    t = text.strip()
    if t.startswith("```"):
        t = "\n".join(t.splitlines()[1:])
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    try:
        data = json.loads(t)
    except Exception:  # noqa: BLE001
        a, b = t.find("{"), t.rfind("}")
        if a < 0 or b <= a:
            return []
        try:
            data = json.loads(t[a:b + 1])
        except Exception:  # noqa: BLE001
            return []
    if isinstance(data, dict):
        data = data.get("picks") or data.get("list") or []
    return data if isinstance(data, list) else []


def _build_shot_candidates(videos: list, indexes: dict, flat: list) -> tuple:
    """把配画面候选从「帧」升级成「镜头段」。

    用索引里的关键帧边界铺出全部镜头（含**没有抽到描述帧的尾部镜头**，否则
    最后一句旁白会铺不满），再把有描述的帧贴回它所在的镜头。片头片尾、主题曲
    MV 的帧已被前面的过滤剔掉，因此那些镜头没有描述，只做兜底不做首选。
    返回 (shots, fidx_to_g)。
    """
    shots, by_video, gmap = [], {}, {}
    for vi, v in enumerate(videos):
        idx = indexes.get(v) or {}
        bounds = [float(x) for x in (idx.get("shots") or [])]
        starts = []
        if len(bounds) >= 2:
            for k in range(len(bounds) - 1):
                s, e = bounds[k], bounds[k + 1]
                if e - s < 0.5:
                    continue
                starts.append(s)
                gmap[(vi, s)] = len(shots)
                shots.append({"g": len(shots), "vi": vi, "s": s, "e": e, "d": ""})
        by_video[vi] = starts

    fidx_to_g = {}
    for k, fr in enumerate(flat or []):
        vi, t = int(fr.get("vi") or 0), float(fr.get("t") or 0.0)
        starts = by_video.get(vi) or []
        if starts:
            i = max(0, min(bisect.bisect_right(starts, t) - 1, len(starts) - 1))
            g = gmap.get((vi, starts[i]))
            if g is not None:
                fidx_to_g[k] = g
                desc = str(fr.get("d") or "").strip()
                if desc and not shots[g]["d"]:
                    shots[g]["d"] = desc
                continue
        s, e = _shot_at((), t)   # 没有镜头缓存：退化成每帧一个短镜头
        g = len(shots)
        shots.append({"g": g, "vi": vi, "s": s, "e": e,
                      "d": str(fr.get("d") or "").strip()})
        fidx_to_g[k] = g
    return shots, fidx_to_g


def _cover_with_shots(shots: list, start: int, need: float) -> tuple | None:
    """从 start 号镜头开始铺满 need 秒，返回 (segments, next_state)。

    每段都落在单个镜头内 —— 这正是「一帧撑整段」滑进下一个镜头的根治点。
    """
    left, segs, cur = float(need), [], int(start)
    while left > 1e-6 and cur < len(shots):
        sh = shots[cur]
        room = max(0.5, float(sh["e"]) - float(sh["s"]))
        take = min(left, room)
        segs.append((int(sh["vi"]), round(float(sh["s"]), 3), round(take, 3)))
        left -= take
        cur += 1
    if left > 1e-6:
        return None
    return segs, cur


def _layout_shots(paras: list, durs: list, videos: list, indexes: dict,
                  picks: dict, flat: list, max_frames: int) -> tuple | None:
    """镜头级 + 全篇 beam DP 排布；失败返回 None，调用方保留原来的逐句落地。

    与旧逻辑的差别：
      1. 选中的是镜头段，播放 take 不超过该镜头长度（不跨镜）；
      2. 逐句独立挑 → 全篇联合优化：语义、时间前进、跨集跳跃、画面重复一起算；
      3. 不增加任何模型调用，只多一次极轻的 ffprobe 关键帧扫描（已落盘缓存）。
    """
    if not any((indexes.get(v) or {}).get("shots") for v in videos):
        return None
    shots, fidx_to_g = _build_shot_candidates(videos, indexes, flat)
    if not shots:
        return None
    preferred = {}
    for i, f in (picks or {}).items():
        if 0 <= int(f) < len(flat) and int(f) in fidx_to_g:
            preferred[int(i)] = fidx_to_g[int(f)]

    def cand(i: int, state: int) -> list:
        out = []
        pref = preferred.get(i)
        if pref is not None:
            seq = [pref, pref + 1, pref - 1, pref + 2, pref - 2]
        else:
            seq = [state, state + 1, state + 2, state + 3, state + 4]
        for g in seq:
            if state <= g < len(shots) and g not in out:
                out.append(g)
            if len(out) >= SHOT_CAND_PER_PARA:
                break
        return out

    # state = (end_g 独占) -> (cost, plan_segments, used_shots, starts)
    states = {0: (0.0, [], frozenset(), ())}
    for i, need in enumerate(durs):
        nxt = {}
        for state, (cost, segs, used, starts) in states.items():
            for g in cand(i, state):
                cov = _cover_with_shots(shots, g, need)
                if not cov:
                    continue
                segs2, end2 = cov
                used_here = frozenset(range(g, end2))
                c = cost + 0.03 * max(0, g - state)   # 跳过的镜头越多，越不连贯
                if g in used:
                    c += 3.0                            # 同一镜头别重复用
                prev_vi = shots[state - 1]["vi"] if state > 0 else -1
                if shots[g]["vi"] != prev_vi and prev_vi >= 0:
                    c += 1.5                            # 跨集要有明确理由
                pref = preferred.get(i)
                if pref is not None:
                    d = abs(g - pref)
                    c += -8.0 if d == 0 else (-4.0 if d == 1 else (-2.0 if d == 2 else 0.0))
                d = shots[g]["d"]
                if d:
                    c -= min(3.0, max(0.0, score_pair(str(paras[i] or ""), d)) * 0.3)
                else:
                    c += 2.0                            # 没有描述的填充镜头只兜底
                old = nxt.get(end2)
                if old is None or c < old[0]:
                    nxt[end2] = (c, segs + segs2, used | used_here, starts + (g,))
        if not nxt:
            return None
        states = dict(sorted(nxt.items(), key=lambda kv: kv[1][0])[:SHOT_BEAM])

    end = min(states, key=lambda k: states[k][0])
    _cost, plan, _used, starts = states[end]
    trace = []
    for i, g in enumerate(starts):
        sh = shots[g]
        trace.append({"i": i, "by": "llm-shot" if preferred.get(i) == g else "dp",
                      "vidx": sh["vi"], "t": round(float(sh["s"]), 1),
                      "take": round(float(durs[i]), 1),
                      "vo": str(paras[i] or "")[:24], "desc": sh["d"][:60]})
    return plan, trace, {"layout": "shot-dp", "shots": len(shots)}


def plan_by_llm(paras: list, durs: list, videos: list, indexes: dict, chat,
                chunk: int = 15, max_frames: int = 120, subject: str = "",
                dialogues: dict | None = None) -> tuple:
    """让模型看着「逐帧画面描述」给每句旁白挑画面（真正的语义配对）。

    🔴 为什么不靠打分：关键词打分只认字面重合。实测「朱五四这一辈日子没好到哪里去」
    与「官服众人站在地毯上」因为共享一个「官」字被打了 4.5 分（高相关），
    结果贫苦农家的旁白配到大殿百官。字面打分无法理解「佃农 = 茅屋破衣」这种等价，
    必须让读得懂画面的模型来选。

    返回 (plan, info)；chat 不可用 / 全句都选不出时返回 (None, info)。
    """
    flat = flat_frames(videos, indexes, max_frames, dialogues=dialogues)
    if not flat or not paras or len(paras) != len(durs) or chat is None:
        return None, {"reason": "no_llm_or_frames", "frames": len(flat)}
    # 每集正片起点（已从候选剔除片头片尾）：兜底/续接时不再回 t=0 取片头
    llm_main_start = {}
    for fr in flat:
        vi = fr.get("vi")
        if vi is not None and (vi not in llm_main_start or float(fr.get("t") or 0) < llm_main_start[vi]):
            llm_main_start[vi] = float(fr.get("t") or 0)

    has_dialogue = any((fr.get("s") or "").strip() for fr in flat)
    lines = []
    for k, fr in enumerate(flat):
        base = "%d | 素材%d %.0fs | 画面：%s" % (k, fr["vi"] + 1, fr["t"], fr["d"][:46])
        if has_dialogue:
            # 台词是第二信号：模型看「画面长这样 + 此刻剧里在说这句话」，配得更准。
            base += " | 台词：%s" % (fr.get("s") or "无")[:60]
        lines.append(base)
    cand_block = "\n".join(lines)

    picks = {}
    for s0 in range(0, len(paras), chunk):
        seg = list(range(s0, min(s0 + chunk, len(paras))))
        sents = "\n".join("%d. %s" % (i, (paras[i] or "").strip()[:90]) for i in seg)
        _hint = "（编号 | 素材 | 时间 | 画面描述 | 该时刻原剧台词）" if has_dialogue \
            else "（编号 | 素材 | 时间 | 画面描述）"
        prompt = (
            "你是历史纪录片剪辑师，正在给讲%s的解说片配画面。\n"
            "【画面候选】是从素材抽帧后由视觉模型写下的实际画面描述%s：\n"
            % (subject or "这位历史人物", _hint)
            + cand_block +
            "\n\n【旁白】\n" + sents +
            "\n\n给每句旁白挑一帧**真的对得上**的画面：名单句出现人物/身份就挑那个身份；"
            "说贫苦、种田、逃荒就挑茅屋、农田、破衣、荒年；说登基、朝会才挑龙椅、黄袍、百官；"
            "说打仗才挑盔甲、厮杀。"
            + ("台词是第二信号：旁白讲的事件若能在某帧的台词里找到对应的人名/事件（台词有同音错字，"
               "按读音和语义判断，别纠结字），优先挑那帧——即使画面描述看着普通。"
               if has_dialogue else "")
            + "**画面和台词都和这句话对不上的，宁可填 -1，也不要拿不相干的凑数。**\n"
            "另外：尽量顺着素材时间往后走（后一句的画面时间不要明显早于前一句），不要来回跳。\n"
            "只输出 JSON，不要解释：{\"picks\":[{\"i\":句子序号,\"f\":画面编号}]}，-1 表示没有合适画面。"
        )
        try:
            # 🔴 主模型是推理型（glm-5.x）：实测 1200 tokens 会被 thinking 全吃光、
            # 正文返回空串。所以给足预算，空返回时再加预算重试一次。
            txt, _usage = chat(prompt, max_tokens=2600, temperature=0.2)
            if not (txt or "").strip():
                txt, _usage = chat(prompt, max_tokens=4000, temperature=0.2)
        except Exception as e:  # noqa: BLE001
            return None, {"reason": "llm_error: %s" % str(e)[:120], "frames": len(flat)}
        for it in _json_picks(txt):
            try:
                i = int(it.get("i", it.get("index", -1)))
                f = int(it.get("f", it.get("frame", -1)))
            except Exception:  # noqa: BLE001
                continue
            if i in seg and 0 <= f < len(flat):
                picks[i] = f

    if not picks:
        return None, {"reason": "llm_no_pick", "frames": len(flat)}

    # 🔴 镜头级 + 全篇 DP：有镜头边界时走新排布；没有（ffmpeg 失败/短视频）
    # 就沿用下面原来的逐句落地，绝不因为新逻辑把出片卡住。
    shot = _layout_shots(paras, durs, videos, indexes, picks, flat, max_frames)
    if shot:
        plan, trace, extra = shot
        info = {"frames": len(flat), "sentences": len(paras),
                "by_llm": len(picks), "trace": trace, "picks": picks}
        info.update(extra)
        return plan, info

    # 落地：从选中的帧开始铺，必要时续到下一素材；同一素材里撞车的往后让一拍
    src_dur = {}
    for vi, v in enumerate(videos):
        d = float((indexes.get(v) or {}).get("duration") or 0.0)
        src_dur[vi] = d if d > 0 else (probe_duration(v, "") or 0.0)
    interval = float(((indexes.get(videos[0]) or {}).get("interval")) or DEFAULT_INTERVAL)

    plan, trace = [], []
    used = {vi: [] for vi in range(len(videos))}
    for i, need in enumerate(durs):
        f = picks.get(i)
        if f is None:
            # 模型没给（或给了 -1）：这句不硬配，留给后续「看点连续性」处理
            vi, t0 = None, 0.0
        else:
            vi, t0 = flat[f]["vi"], flat[f]["t"]
            guard = 0
            while guard < 8 and _overlap_ratio(used[vi], t0, max(need, 1.0)) > 0.6:
                t0 += max(2.0, interval * 0.5)
                if src_dur.get(vi, 0.0) - t0 < need:
                    break
                guard += 1
        if vi is None or src_dur.get(vi, 0.0) - t0 < min(need, 1.0):
            # 回落到上一句所在素材的游标位置，保证时间前进
            prev = trace[-1] if trace else None
            if prev is not None and src_dur.get(prev["vidx"], 0.0) > need + 1.0:
                vi = prev["vidx"]
                t0 = float(prev["t"]) + float(prev["take"])
                if src_dur[vi] - t0 < need:
                    t0 = max(0.0, src_dur[vi] - need - 0.2)
            else:
                vi = 0 if src_dur.get(0, 0.0) > 1.0 else 0
                t0 = llm_main_start.get(vi, 0.0)
        if src_dur.get(vi, 0.0) - t0 < 0.6:
            t0 = max(0.0, src_dur.get(vi, 0.0) - 0.6)

        left, start = float(need), float(t0)
        while left > 1e-6 and vi < len(videos):
            room = float(src_dur.get(vi, 0.0)) - start
            if room <= 0.6:
                vi += 1
                start = llm_main_start.get(vi, 0.0) if vi < len(videos) else 0.0
                continue
            take = min(left, room)
            plan.append((vi, round(start, 3), round(take, 3)))
            used.setdefault(vi, []).append((start, start + take))
            start += take
            left -= take
        trace.append({"i": i, "by": "llm" if picks.get(i) is not None else "seq",
                      "vidx": vi, "t": round(t0, 1), "take": round(need, 1),
                      "vo": (paras[i] or "")[:24],
                      "desc": (flat[picks[i]]["d"][:60] if picks.get(i) is not None else "")})
    return plan, {"frames": len(flat), "sentences": len(paras),
                  "by_llm": len(picks), "trace": trace, "picks": picks}


def estimate_prepare_seconds(durations: list, interval: float = 0.0,
                             max_frames: int = 0, n_paras: int = 0,
                             with_dialogue: bool = False) -> int:
    """粗估「读画面 + 读台词 + 配画面」耗时（秒），给前端显示用。

    依据 2026-12-14 实测：
      - 画面：单集 47 分钟抽 35 帧 + 逐帧描述共 45.6 秒（视觉请求 4 路并发）；
        95 帧约按帧数线性放大。旧公式不分并发会算慢 3~5 倍，这里按并发校正。
      - 台词：单集 47 分钟 faster-whisper base(int8) 转写约 205 秒（6 路并发摊到全剧）。
      - 画面与台词**并行**跑，取两者较大值；配画面在最后串行执行。
    """
    iv = float(interval or DEFAULT_INTERVAL)
    ds = [max(1.0, float(d or 0)) for d in (durations or [])]
    n = max(1, len(ds))
    if max_frames:
        frames = n * int(max_frames)
    else:
        frames = sum(d / max(1.0, iv) for d in ds)
    # 抽帧：每集实际间隔 = max(用户选的, 时长/帧数)；够稀就走逐点 seek（每集约 7 秒），
    # 密读才整片解码（按 1/20 实时速度估）。
    extract = 0.0
    for d in ds:
        iv_v = max(iv, (d / float(max_frames))) if max_frames else iv
        extract += 8.0 if iv_v >= 15 else min(180.0, d / 20.0)
    workers = float(_workers())
    vision_sec = frames * 1.3 / workers + extract
    # 台词：实测 47 分钟/集约 205 秒单路；并发数跟内存走（8GB 机 3 路，
    # 6 路整段并发会把后端打死）；画面/台词并行，故与画面取 max。
    try:
        import story_asr as _sa
        dlg_workers = max(1, _sa._safe_workers(6))
    except Exception:  # noqa: BLE001
        dlg_workers = 3
    dialogue_sec = (sum(ds) * (205.0 / 2815.0) / dlg_workers) if with_dialogue else 0.0
    read_sec = max(vision_sec, dialogue_sec)
    plan_sec = (n_paras / 15.0) * 12.0 if n_paras else 0.0
    return int(max(20.0, read_sec + plan_sec))
