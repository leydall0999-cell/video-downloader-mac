"""server/story_filters.py — 讲史素材的「整集长片」判定（2026-12-12）

单独成模块是为了能脱离 app 依赖直接测试：`routers.story` 会 `import app`，
而 app 又会反向注册 routers.story，测试里直接导入会撞上循环导入。

为什么需要这个判定：
出片管线是「一条参考视频按段数均分」。实测翻车——
《【大明风云】之朱元璋  P11 脏掉小明王！朱元璋称帝！》1548 秒，标题里没有任何
二创词（没有「解说/一口气/盘点」），被判成「干净画面」并自动选中，整条均分给
12 段旁白：解说讲「17 岁大旱全家饿死」，画面是登基大典，屏幕上还滚着原 UP 主
的字幕和 bilibili 水印。讲史要的是「与文稿同期」的画面，不是别人一整集成品。
"""
import re

# 15 分钟以上：单段旁白均分到这么长的画面，内容不可能对上。
LONGFORM_SEC = 900.0

_LONGFORM_RE = re.compile(
    r"(?:^|[\s\-_（(【\[])(?:P|EP|E)\s*\d{1,3}(?![\d.])"   # P11 / EP05
    r"|第\s*\d{1,3}\s*[集话期回]"                            # 第 11 集
    r"|全\s*\d{1,3}\s*集|合集|全集|完整版|未删减",            # 全集 / 合集
    re.I,
)


def is_longform(title: str, duration: float = 0.0) -> bool:
    """整集剧集 / 别人的完整长片：均分给多段旁白必然画面与内容错位。"""
    if duration and duration >= LONGFORM_SEC:
        return True
    return bool(_LONGFORM_RE.search(title or ""))


# ---------- 候选排序：原始素材优先（2026-12-12） ----------
# Mixkit / Pexels / Pixabay 是正版空镜库，画面本身没有二次加工（无原字幕、
# 无 UP 主水印、无别人的解说配音），铺在讲史旁白下最干净；百度是聚合入口、
# B站是二创高发地，只当原始素材不够时的补充。
ORIGINAL_SOURCES = frozenset({"mixkit", "pexels", "pixabay"})
SOURCE_ORDER = ("mixkit", "pexels", "pixabay", "baidu", "bilibili")
# 第一轮原始素材每源取几个（只为了三家空镜库之间也有多样性，不是总量上限）。
ORIGINAL_FIRST_ROUND = 3


def is_original(item: dict) -> bool:
    """这条候选是不是「没有经过二次加工」的原始素材。"""
    return bool(item.get("original")) or (item.get("source") or "") in ORIGINAL_SOURCES


def rotate_candidates(items: list, limit: int = 10) -> list:
    """按来源轮流取候选，原始素材严格优先占满坑位。

    为什么不是直接 `items[:limit]`：实测百度一次返回 5 个、Mixkit 3 个就把 8 个
    坑占满，Pexels/Pixabay 明明抓到了却被整段截掉。轮流取能保证每个来源都有位置，
    某个源失败时它的位置自动让给其他源，不会白留空位。

    三段式（2026-12-12 用户「素材尽量优先找没有经过二次加工的」）：
      ① 原始素材各 3 个 —— 三家空镜库之间先轮一遍，避免全被 Mixkit 占满；
      ② 还有坑就继续吃原始素材，**不设上限** —— 原始素材够就一个中文站都不放；
      ③ 原始素材真不够，才让百度/B站补位（各 1 个起，仍保持来源多样）。
    """
    buckets: dict = {}
    for it in items:
        buckets.setdefault(it.get("source") or "", []).append(it)
    picked: list = []
    taken: dict = {}

    def _take(src: str, cap: int) -> None:
        while buckets.get(src) and taken.get(src, 0) < cap and len(picked) < limit:
            picked.append(buckets[src].pop(0))
            taken[src] = taken.get(src, 0) + 1

    for src in SOURCE_ORDER:
        if src in ORIGINAL_SOURCES:
            _take(src, ORIGINAL_FIRST_ROUND)
    if len(picked) < limit:
        for src in SOURCE_ORDER:
            if src in ORIGINAL_SOURCES:
                _take(src, limit)
    for cap in (1, 2, limit):
        if len(picked) >= limit:
            break
        for src in SOURCE_ORDER:
            if src not in ORIGINAL_SOURCES:
                _take(src, cap)
    # 兜底：未知来源（新加的平台没进 SOURCE_ORDER）不能被静默丢掉，还有空位就补上。
    if len(picked) < limit:
        for src in list(buckets):
            if src in SOURCE_ORDER:
                continue
            while buckets[src] and len(picked) < limit:
                picked.append(buckets[src].pop(0))
    return picked
