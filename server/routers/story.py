"""server/routers/story.py — AI 讲史（2026-12-11）

给一个历史人物名字 → 分集方案 → 单集逐段文稿（可逐段让模型精修）。

设计要点（都是实测踩出来的，别改回去）：
1. **必须传通用参数 `reasoning_effort=low`**（写死在 payload，勿删）。2026-12-16 起主模型
   glm-4.7-flash 的思考走独立 `reasoning_content` 字段、`content` 天然干净，故主配置
   `extra_body` 只留 low、不放任何模型专属关思考参数——**切模型无需改该配置文件**。
   历史教训：早期受管模型「始终思考」，传 `thinking:{type:disabled}` 会 400（code 1210）；
   不传 low 时思考 token 曾把 max_tokens 吃光、`content` 返回空串（1500/4000 实测都空）。
2. **max_tokens 给足**。单集 12 段建议 ≥3000，分集方案 ≥1200。
3. **base_url 拼接口要防重复版本段**。受管 base_url 形如
   `https://open.bigmodel.cn/api/paas/v4`，已带版本段就直接拼 `/chat/completions`，
   否则会拼成 `/v4/v1/chat/completions` 而 404。
4. 文稿落盘到 `~/WorkBuddy/创作/讲史/<名字>/draft_ep<N>.json`，与讲史 skill 的目录约定一致。
"""
import datetime as _dt
import glob
import html as ihtml
import json
import logging
import math
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

_log = logging.getLogger(__name__)

import app
import platforms
from fastapi import APIRouter, Request
from pydantic import BaseModel

# 整集长片判定放在独立模块里（story_filters），免得测试导入本模块时
# 因为 `import app` 的循环依赖炸掉。
from story_filters import is_longform, rotate_candidates, filter_consistent_videos
from reel_builder import (
    InsufficientMaterial, build_material_reel, reel_durations,
    ensure_image_clips, is_image_clip,
)

router = APIRouter()

STORY_ROOT = os.path.join(os.path.expanduser("~"), "WorkBuddy", "创作", "讲史")


def _story_safe_name(name: str) -> str:
    """人物名 → 安全目录名（安全审计 2026-12-22 P2）。

    此前只替换 `\\/:*?"<>|`，`name=".."` 会原样保留并越出 STORY_ROOT 写到上一级目录。
    这里同时消除连续点号与首尾点/空格，空结果回落「未命名」。
    """
    s = re.sub(r"[\\/:*?\"<>|]", "_", str(name or "")).strip()
    while ".." in s:
        s = s.replace("..", "_")
    s = s.strip(". ")
    return s or "未命名"

# 同人物同集防重登记："人物|集数" → job_id（1.1.84）
_STORY_ACTIVE: dict = {}

def _ffprobe_bin() -> str:
    """找 ffprobe：先看 ffmpeg 同目录（打包版就在旁边），再 PATH，最后解说运行环境。

    2026-12-12：原来只查 PATH 与 COMMENTARY_RT.ffmpeg_dir。分发版 App 里 ffprobe
    就躺在 FFMPEG_BIN 同级（Contents/MacOS/bin/ffprobe），但 PATH 里没有、ffmpeg_dir
    又依赖运行时探测，一旦拿不到空串就导致素材带拼不出来 —— 而错误被上层吞掉后
    变成一句跟真实原因无关的长度提示。同目录直查最稳，也不依赖任何运行时状态。
    """
    try:
        d = os.path.dirname(os.path.abspath(getattr(app, "FFMPEG_BIN", "") or ""))
        if d:
            p = os.path.join(d, "ffprobe")
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
    except Exception:
        pass
    path = os.environ.get("PATH", "") or ""
    p = shutil.which("ffprobe", path=path) or ""
    if p:
        return p
    try:
        d = getattr(app.COMMENTARY_RT, "ffmpeg_dir", "") or ""
        if d:
            return shutil.which("ffprobe", path=d + os.pathsep + path) or ""
    except Exception:
        pass
    return ""


def _build_material_reel(videos: list, durs: list, out_path: str, plan: list = None,
                         intro_sec: float = 0.0, outro_sec: float = 0.0) -> str:
    """多素材拼素材带（实现见 reel_builder，单独成模块是为了能脱离 app 测试）。

    plan 给定时按「语义计划」铺（读懂画面后的逐句配画面），否则按顺序均分。
    intro_sec/outro_sec 为用户手填的片头片尾跳过（覆盖自动检测）。
    """
    return build_material_reel(videos, durs, out_path, app.FFMPEG_BIN, _ffprobe_bin(),
                               plan=plan, intro_sec=intro_sec, outro_sec=outro_sec)


def _plan_by_vision(videos: list, paras: list, durs: list, interval: float = 0.0,
                    out_path: str = "", subject: str = "",
                    intro_sec: float = 0.0, outro_sec: float = 0.0) -> tuple:
    """读懂画面：取/建素材画面索引 → 按语义给每句旁白挑画面。

    返回 (plan, info)。plan 为 None 表示不可用（视觉未配置 / 端点全挂 / 索引为空），
    出片自动退回原来的「按顺序均分」—— 绝不因为看图失败就出不了片。
    """
    try:
        import story_vision as sv
    except Exception as e:  # noqa: BLE001
        return None, {"ok": False, "reason": "模块导入失败：%s" % e}
    try:
        iv = max(6.0, min(30.0, float(interval or sv.DEFAULT_INTERVAL)))
        # 抽帧预算按素材条数摊（单集 420，整部剧 42 集约 35/集）：
        # 不摊的话「整部剧全读」要几小时，摊完十几分钟能读完且候选帧仍够用。
        _iv, mf = sv.index_budget(len(videos), iv)
        indexes = sv.ensure_indexes(videos, app.FFMPEG_BIN, _ffprobe_bin(),
                                    interval=iv, max_frames=mf)
        if not indexes:
            return None, {"ok": False,
                          "reason": "视觉模型未配置或全部端点失败（已退回按顺序均分）"}
        # 自动剔除主题曲MV/回忆歌词大字区（含描述不清的相邻帧）——不改抽帧/缓存键。
        # 预读/出片都走这里 ⇒ 帧集合一致，vidx 不漂。
        indexes = sv.drop_recollection_mv_frames(indexes)
        # 手动片头/片尾跳过：在索引层裁掉落在该区间的帧（不改抽帧/缓存键）。
        # 每集片头片尾时长一致，填一次套用到所有集；预读/出片都走这里 ⇒ 帧集合一致，vidx 不漂。
        if intro_sec > 0 or outro_sec > 0:
            indexes = sv.trim_index_edges(indexes, intro_sec, outro_sec)
        plan, info = sv.plan_by_vision(videos, paras, durs, indexes)
        # 语义复选（2026-12-13）：字面打分只负责粗筛，最终由模型**看着逐帧画面描述**
        # 挑一句一帧。字面打分认不出「佃农 = 茅屋破衣」，会把「红色官服」判成相关
        # 配到大殿百官；模型能。模型不可用时保留打分结果，不影响出片。
        # 2026-12-14 双信号：再读预读时已落盘的台词缓存，画面描述 + 此刻台词一起喂模型。
        _dialogues = {}
        try:
            import story_asr as _sa
            for v in videos:
                _ln = _sa.load_dialogue(v)
                if _ln:
                    _dialogues[v] = _ln
        except Exception:  # noqa: BLE001 - 台词不可用就退回纯画面，不影响出片
            _dialogues = {}
        try:
            # 候选帧上限跟着索引规模走：整部剧 42 集默认只取 120 帧（≈每集 3 帧）
            # 会让「按内容配」退化成瞎配，所以多集时放宽到 600 帧（纯文本，不吃图）。
            _tot = sum(len((x or {}).get("frames") or []) for x in indexes.values())
            _llm_max = 120 if len(videos) <= 3 else max(120, min(600, _tot))
            plan_llm, info_llm = sv.plan_by_llm(paras, durs, videos, indexes, chat=_chat,
                                                max_frames=_llm_max, subject=subject,
                                                dialogues=_dialogues or None)
            if plan_llm:
                plan, info = plan_llm, info_llm
                info["pick"] = "llm"
            else:
                info = dict(info or {})
                info["pick"] = "score"
                info["llm_reason"] = (info_llm or {}).get("reason", "")
        except Exception as e:  # noqa: BLE001
            info = dict(info or {})
            info["pick"] = "score"
            info["llm_reason"] = str(e)[:120]
        if not plan:
            return None, {"ok": False, "reason": "没有可用的画面点（已退回按顺序均分）",
                          "info": info}
        info = dict(info or {})
        info.update({"ok": True, "indexed": len(indexes), "interval": iv,
                     "max_frames": mf,
                     "model": (indexes.get(videos[0]) or {}).get("model", "")})
        if out_path:
            # 逐句选择落盘：用户/我事后核对「这句为什么配这个画面」的唯一凭据
            try:
                with open(out_path, "w", encoding="utf-8") as fh:
                    json.dump({"info": {k: v for k, v in info.items() if k != "trace"},
                               "list": [{"vidx": vi, "start": s, "take": t}
                                        for vi, s, t in plan],
                               "trace": info.get("trace") or []},
                              fh, ensure_ascii=False, indent=1)
            except Exception:
                pass
        return plan, info
    except Exception as e:  # noqa: BLE001
        _log.warning("[story] 读懂画面异常，退回均分：%s", e)
        return None, {"ok": False, "reason": "异常：%s" % str(e)[:160]}


class StoryDraftRequest(BaseModel):
    name: str = ""
    episode: int = 1
    paragraphs: int = 12
    episodes: int = 3


class StoryPolishRequest(BaseModel):
    name: str = ""
    text: str = ""
    texts: list[str] = []      # 全文润色：整篇段落一次发来，分批改写，段数守恒
    instruction: str = ""


class StoryFullRequest(BaseModel):
    """按章节分批生成，避免单次调用撑不住 8000 字。
    scope=episode：老行为，只写第 episode 集；
    scope=life：一次写完整个人一生（不分集），落 full.json，审完再由 /split 决定分集。
    """
    name: str = ""
    episode: int = 1
    episodes: int = 3
    sections: int = 8
    paragraphs_per_section: int = 25
    scope: str = "episode"   # episode | life


class StorySplitRequest(BaseModel):
    """审完整本大稿后决定分集：按章节边界把段落切成 N 集，各写 draft_ep<N>.json。"""
    name: str = ""
    title: str = ""
    paragraphs: list[str] = []
    section_breaks: list[dict] = []   # 每章 {no,title,start,end}（段落索引区间）
    sources: list[str] = []
    episodes: int = 3                 # 想切成几集
    mode: str = "even"                # even=章节尽量均分 | manual=按 cuts 指定
    cuts: list[int] = []              # manual 模式：每集结束的章节号


class StorySaveRequest(BaseModel):
    """审核区回写：用户改完字点「只保存修改」时提交的段落。

    scope=life 时写回 full.json（未分集大稿），不要拿整本正文覆盖 draft_ep1.json。
    """
    name: str = ""
    episode: int = 1
    title: str = ""
    paragraphs: list[str] = []
    scope: str = ""
    # 2026-12-20「总框粘回归位」：整篇改稿后章节边界可能变了（段数增减/换章），
    # 前端解析【第N章 标题】后随保存一起回写，避免 full.json 留着旧下标导致下轮分集串位。
    section_breaks: list[dict] = []   # 每章 {no,title,start,end}
    sections: list[str] = []


class StoryRenderRequest(BaseModel):
    """定稿出片：用本地参考视频当画面，审核后的文稿当解说词。"""
    name: str = ""
    episode: int = 1
    video: str = ""          # 桌面壳选文件拿到的本机绝对路径，不上传
    # 多素材出片（2026-12-12）：传一组干净素材，后端按段落时长拼成一条素材带。
    # 单条 video 撑不满旁白（空镜往往十几秒）时，靠它把画面补齐；
    # 为空则退回老行为（video 一条均分到底）。
    videos: list[str] = []
    # 静态强调图片（2026-12-17）：可以是漫画/插画图，不受动态视频题材一致限制。
    # 后端把每张图定格成 3 秒 mp4 放进素材带，由语义配画面放到相关旁白处插几秒强调。
    images: list[str] = []
    limit: int = 0           # 0 = 全部段落；>0 = 只出前 N 段（先看味道）
    voice: str = ""
    # 配音引擎（2026-12-18）：与解说模块共用同一套「配音与音量」设置。
    # 空 = edge（系统音色）；qwen3tts = 本地语音克隆（用「我的音色」样本）。
    tts_provider: str = ""
    # 原字幕羽化（2026-12-12）：讲史素材多是别人的成片，画面底部常烧着原字幕，
    # 配我们的旁白字幕前必须先擦掉。传法与解说模块完全一致（JSON 字符串，
    # 字段 mode/strength/dynamic/band_*_ratio/dy_ratio/dh_ratio），
    # 空 = 用讲史默认值（fade + 逐段自适应），见 story_render。
    feather: str = ""
    # 读懂画面再配画面（2026-12-13，用户「素材全部过一遍，文案要对应画面」）：
    # True = 先用视觉模型把素材读成「时间轴画面索引」，再按每句旁白的语义挑画面；
    # 索引缺失或视觉链全挂时自动退回「按顺序均分」，不会因此出不了片。
    use_vision: bool = False
    # 抽帧间隔（秒）。0 = 默认 12；越小越准也越慢（8 = 细读 / 20 = 粗读）。
    vision_interval: float = 0.0
    # 预读任务 id（2026-12-14 整部剧）：/api/story/vision/prepare 已把「读画面 + 按内容
    # 配画面」算好，这里凭它直接取用，出片请求不再同步等十几分钟。
    # 传了但任务过期/正文对不上时自动退回自己算，行为不变。
    vision_task: str = ""
    # 手动片头/片尾跳过秒数（2026-12-17 用户「加个手动输入片头片尾，多个一样的选择项」）：
    # 整部剧每集片头片尾时长一致，填一次套用到所有集。0 = 不手动，沿用自动检测/不跳。
    # 必须与预读接口传同样的值，否则 plan 的帧过滤和素材带裁剪对不上。
    intro_sec: float = 0.0
    outro_sec: float = 0.0


class StoryMaterialsRequest(BaseModel):
    """自动找素材：按人物/标题关键词在本机视频里挑参考画面。"""
    name: str = ""
    episode: int = 1
    limit: int = 12
    # 只扫本机、不联网。前端「下载完一个素材」后用它刷新本机候选：
    # 下载完成的文件此时已经落在 DOWNLOAD_DIR 里，扫一次就能识别到，
    # 没必要为此再跑一遍 Mixkit/百度/B站/浏览器空镜（那要 10~20 秒）。
    local_only: bool = False
    # 用户显式指定的本机文件夹（桌面壳 choose_folder 桥给的路径）：只扫这个目录
    # 下的视频，不再套「名字要含人物/段标题关键词」的过滤——用户既然亲手选了目录，
    # 里面的视频就都要列出来。为空时走原来的默认目录 + 联网逻辑，行为不变。
    folder: str = ""


# job_id -> 进度字典。进程内共享，够用（单机桌面应用，无多副本）
STORY_JOBS = {}


def _llm_config():
    cfg = app.get_llm_config() or {}
    base = (cfg.get("base_url") or "").strip().rstrip("/")
    key = (cfg.get("api_key") or "").strip()
    model = (cfg.get("model") or "").strip()
    if not base or not key:
        raise app.HTTPException(status_code=503, detail="云端模型未就绪（管理员受管配置缺失）")
    try:
        from gateway_config import replace_shared_token as _replace_shared_token
        key = _replace_shared_token(key)
    except Exception:  # noqa: BLE001
        pass
    return base, key, model


def _llm_profiles():
    """返回主备模型配置列表：[{base,key,model,extra}, ...]。

    🔴 2026-12-15：智谱免费档「跑得稳的写不全（glm-4-flash 每章只写6段），
    写得全的跑不稳（glm-4.5-flash 超时/限流）」。故主用魔搭 Qwen3.8-Flash
    （关思考后 6~19s/章、24~25段/25），备用智谱 glm-4-flash；主失败自动切备。
    - 主仍走 _llm_config()（保持既有测试 mock 兼容）。
    - extra（每家自己的 reasoning_effort / 关思考参数）与 fallback 从受管配置读，
      互不干扰：payload 先写通用 low，再用 extra 覆盖（魔搭需 none + enable_thinking=false）。
    """
    base, key, model = _llm_config()
    cfg = app.get_llm_config() or {}
    # 主备细节放在 story 专用配置里，不污染全局 llm_managed.json（那个是所有
    # LLM 功能共用的）。文件缺失或字段为空时自动退化为单主配置，与旧版行为一致，
    # 测试环境无此文件 ⇒ 既有 9 项测试断言不变。回滚=删掉这个文件即可。
    raw = {}
    try:
        with open(os.path.expanduser("~/.video-downloader/llm_story_profiles.json"),
                  encoding="utf-8") as _f:
            raw = json.load(_f) or {}
    except Exception:  # noqa: BLE001
        raw = {}
    primary_extra = raw.get("extra_body") or cfg.get("extra_body")
    profiles = [{
        "base": base, "key": key, "model": model,
        "extra": dict(primary_extra) if isinstance(primary_extra, dict) else {},
    }]
    # 备用可配多个：优先读 fallbacks 列表（新格式，支持主+N备），
    # 没有则退回单个 fallback（老格式/既有测试，保持兼容）。
    fb_list = raw.get("fallbacks") or cfg.get("fallbacks")
    if not isinstance(fb_list, list):
        fb_one = raw.get("fallback") or cfg.get("fallback")
        fb_list = [fb_one] if isinstance(fb_one, dict) else []
    for fb in fb_list:
        if not isinstance(fb, dict):
            continue
        fb_base = str(fb.get("base_url") or "").strip().rstrip("/")
        fb_key = str(fb.get("api_key") or "").strip()
        fb_model = str(fb.get("model") or "").strip()
        try:
            from gateway_config import replace_shared_token as _replace_shared_token
            fb_key = _replace_shared_token(fb_key)
        except Exception:  # noqa: BLE001
            pass
        if fb_base and fb_key and fb_model:
            fb_extra = fb.get("extra_body")
            profiles.append({
                "base": fb_base, "key": fb_key, "model": fb_model,
                "extra": dict(fb_extra) if isinstance(fb_extra, dict) else {},
            })
    return profiles


# ─────────────────────────────────────────────────────────────────────
# 2026-12-18 豆包每日软上限（用户要求：190 万/天）
#   意图：豆包走协作奖励，当日采集量 ≤ 返还上限时≈免费；超过上限的部分次日不返还、
#   等于真花钱。故当天用到软上限后，把豆包从主位挪到主备链**末尾**：
#     · 未到上限 → 豆包排第一（免费额度先用满）
#     · 到上限   → 智谱/魔搭等免费模型顶到前面，豆包只在它们全挂时才兜底（这一步才花钱）
#   关键：**每次 _chat 都重新算**，所以当天内随时可逆——只要豆包当日用量回落到上限内
#   （跨天归零），豆包立刻回主位；同一天再次使用即使刚才走过付费兜底，仍先试免费模型。
#   计数口径：与火山「今日采集」一致 = pt + ct（pt 已含缓存命中，ct 已含推理，勿重复相加）。
# ─────────────────────────────────────────────────────────────────────
_DOUBAO_DAILY_CAP_DEFAULT = 1_900_000
_DAILY_CAP_STATE = {"deferred": False}   # 仅用于状态翻转时打一条日志，不影响决策


def _doubao_daily_cap() -> int:
    """豆包每日软上限。优先级：环境变量 > story 配置 > 默认 190 万。"""
    env = os.environ.get("VDL_DOUBAO_DAILY_CAP")
    if env:
        try:
            v = int(env)
            if v > 0:
                return v
        except (TypeError, ValueError):
            pass
    try:
        with open(os.path.expanduser("~/.video-downloader/llm_story_profiles.json"),
                  encoding="utf-8") as _f:
            v = int((json.load(_f) or {}).get("doubao_daily_cap") or 0)
            if v > 0:
                return v
    except Exception:  # noqa: BLE001
        pass
    return _DOUBAO_DAILY_CAP_DEFAULT


def _is_doubao_profile(prof: dict) -> bool:
    """是否火山豆包（花钱/返还侧）：model 名含 doubao 或 base 是火山域名。"""
    model = str(prof.get("model") or "").lower()
    base = str(prof.get("base") or "").lower()
    return ("doubao" in model
            or "volces.com" in base or "volcengine" in base or "ark.cn-beijing" in base)


def _doubao_used_today() -> int:
    """从本地账本统计「今天」豆包已用 token（pt+ct，对齐火山采集口径）。
    账本缺失/单行损坏都容错为 0，绝不影响写稿主流程。"""
    ledger = os.environ.get("VDL_USAGE_LEDGER") or os.path.expanduser(
        "~/.video-downloader/story_usage_local.jsonl")
    today = _dt.date.today()
    total = 0
    try:
        with open(ledger, encoding="utf-8") as _f:
            for line in _f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    ts = rec.get("ts")
                    if ts is None:
                        continue
                    if _dt.datetime.fromtimestamp(float(ts)).date() != today:
                        continue
                    if "doubao" not in str(rec.get("model") or "").lower():
                        continue
                    total += int(rec.get("pt") or 0) + int(rec.get("ct") or 0)
                except Exception:  # noqa: BLE001 - 单行脏数据跳过
                    continue
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001
        pass
    return total


def _apply_daily_cap(profiles: list) -> list:
    """按当日豆包用量重排主备链。每次调用都调用本函数 → 当天内可逆。"""
    if len(profiles) < 2:
        return profiles
    doubao = [p for p in profiles if _is_doubao_profile(p)]
    if not doubao or len(doubao) == len(profiles):
        return profiles  # 没有豆包、或全是豆包 → 无可让位
    cap = _doubao_daily_cap()
    used = _doubao_used_today()
    defer = used >= cap
    if defer != _DAILY_CAP_STATE["deferred"]:
        _log.warning("story 豆包每日软上限：今日已用 %d / 上限 %d token，%s",
                     used, cap,
                     "豆包让位到链尾，先用免费模型（都失败才回豆包付费）" if defer
                     else "豆包回到主位（免费额度重新可用）")
        _DAILY_CAP_STATE["deferred"] = defer
    if not defer:
        return profiles
    # 豆包挪到末尾，其余保持原有相对顺序；豆包之间也保持顺序
    return [p for p in profiles if not _is_doubao_profile(p)] + doubao


def _inject_tuning_token() -> None:
    """把当前云端账号 token 注入 server 侧 tuning 取数层（仅供出片/预读入口调用）。

    延迟注入避免 story_vision / reel_builder 在模块导入期触发 app 初始化；
    无 token 时静默回落本地内置系数，绝不阻断出片。
    """
    try:
        import tuning_cloud as _tc
        tok = ""
        try:
            from routers.quota import _cloud_token
            tok = str(_cloud_token(None) or "")
        except Exception:  # noqa: BLE001
            pass
        if not tok:
            tok = str(os.environ.get("VDL_CLOUD_TOKEN") or "")
        if tok:
            _tc.inject_token(tok)
    except Exception:  # noqa: BLE001
        pass


def _story_recipe_token() -> str:
    """讲史配方服务的鉴权 token（安全审计 2026-12-22 P1）。

    此前复用受管 LLM 配置里的共享网关 key（所有客户端同一把），
    任意装包者都能拿它把服务端 8 段真配方整本导出。现改为**云端账号登录
    token**（按用户校验，storyd 走 license /whoami；兼容脚本 scriptd 同口径），
    不再把共享网关 key 发去配方服务。
    """
    try:
        g = getattr(app, "member_store", None)
        if g is not None:
            if hasattr(g, "_ensure_loaded"):
                g._ensure_loaded()
            tok = str(g._cloud_token() or "").strip()
            if tok:
                return tok
    except Exception:  # noqa: BLE001
        pass
    return ""


def _story_cloud_prompt(action: str, **kwargs):
    """向服务端取讲史真配方与编排；不可用直接报错，绝不回落包内旧配方。

    服务端 = ECS /opt/vdl-storyd（同 scriptd 模式，仅发参数、不传文稿正文），
    配方（悬念开头、正史口径、集间衔接、章数编排）只留在服务器。
    鉴权 = 云端账号登录 token（按用户）；断网 / 无 token / 空配方 ⇒ 503，
    写稿终止并提示联网，不再用本地旧配方顶替。
    """
    def _unavailable(reason: str):
        return app.HTTPException(
            status_code=503,
            detail="讲史配方服务不可用（%s），请联网后重试" % reason,
        )

    tok = _story_recipe_token()
    if not tok:
        raise _unavailable("未登录云端账号")
    url = (os.environ.get("VDL_STORY_AI_URL") or "https://hanyuxz.top/api/story/ai").strip()
    req = urllib.request.Request(
        url,
        data=json.dumps({"token": tok, "action": action, "args": kwargs},
                        ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "User-Agent": "VideoDownloader/story-ai"},
    )
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with op.open(req, timeout=3) as resp:
            d = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise _unavailable("连接失败: %s" % exc) from exc
    p = d.get("prompt") if d.get("ok") else None
    if not (isinstance(p, str) and p.strip()):
        raise _unavailable("返回空配方")
    return p


def _chat_url(base: str) -> str:
    tail = base.rsplit("/", 1)[-1].lower()
    if tail in ("v1", "v2", "v3", "v4"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


_SAFE_RETRY_HINT = (
    "\n\n请注意：这是一份正史故事解说稿。可以保持口语、幽默、悬念的讲故事口吻，"
    "但涉及暴力、刑罚、流血的内容只作一句带过、不做细节渲染，不要用血腥或煽动性措辞。"
)
_SAFE_RETRY_HINT2 = (
    "\n\n再次强调：保持讲故事的口吻（可以幽默、可以设悬念），"
    "但避开杀戮、刑罚、冲突的具体场景描写，用轻松克制的说法带过去。"
)


def _is_filter_error(code, body: str) -> bool:
    """内容安全拦截：HTTP 400 + contentFilter / code 1301（智谱等平台）。"""
    if int(code or 0) != 400:
        return False
    low = (body or "").lower()
    return ("contentfilter" in low or "1301" in low
            or "敏感内容" in body or "不安全" in body)


def _chat(prompt: str, max_tokens: int = 3000, temperature: float = 0.7, timeout: int = 240,
          profile_start: int = 0):
    """单次对话调用。返回 (正文, usage)。

    内容安全拦截（HTTP 400 / code 1301）自动重试 2 次：逐次降温度 + 追加中性措辞要求。
    2026-12-14 实测：智谱 GLM 偶发把讲史章节判为敏感（role=assistant，输出侧拦截），
    同一提示重试即过；不重试则整本 24 章因一章失败全部作废。

    🔴 2026-12-21 `profile_start`：从主备链第 N 家开始尝试（0=主位，1=首选备用）。
    仅用于「大纲章数不足」的内容层回落——那种情况主模型 HTTP 是成功的（finish=stop），
    _chat 现有的「HTTP 失败才切备用」不会触发，需由调用方显式指定从备用重来。
    默认 0 ⇒ 既有调用/测试行为完全不变。
    """
    profiles = _apply_daily_cap(_llm_profiles())
    if profile_start and profile_start > 0:
        profiles = profiles[profile_start:]
        if not profiles:
            raise app.HTTPException(status_code=502, detail="大纲章数不足且没有可用的备用模型")
    last_err = None
    data = None
    for pi, prof in enumerate(profiles):
        url = _chat_url(prof["base"])
        for attempt in range(3):
            cur_prompt = prompt
            cur_temp = temperature
            if attempt == 1:
                cur_prompt = prompt + _SAFE_RETRY_HINT
                cur_temp = max(0.2, temperature - 0.25)
            elif attempt == 2:
                cur_prompt = prompt + _SAFE_RETRY_HINT + _SAFE_RETRY_HINT2
                cur_temp = 0.2
            payload = {
                "model": prof["model"],
                "messages": [{"role": "user", "content": cur_prompt}],
                "max_tokens": max_tokens,
                "temperature": cur_temp,
                "reasoning_effort": "low",
            }
            # 每家模型自带参数覆盖（魔搭：reasoning_effort=none + 关思考 thinking）；
            # 无 extra 时 payload 与旧版完全一致（reasoning_effort=low）。
            if prof.get("extra"):
                payload.update(prof["extra"])
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": "Bearer " + prof["key"], "Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:  # noqa: PERF203
                body = ""
                try:
                    body = exc.read().decode("utf-8", "ignore")[:300]
                except Exception:  # noqa: BLE001
                    pass
                if _is_filter_error(exc.code, body) and attempt < 2:
                    _log.warning("story _chat 命中内容过滤，第 %d 次失败（temp=%.2f），中性化重试：%s",
                                 attempt + 1, cur_temp, body[:160])
                    time.sleep(1 + attempt)
                    continue
                # 非过滤错误（429 限流 / 402 欠费 / 5xx / 400 参数冲突）：本家失败。
                # 有备用就切下一家重试；无备用则按旧行为抛 502。
                last_err = app.HTTPException(status_code=502,
                                             detail="模型调用失败（HTTP %s）：%s" % (exc.code, body))
                if pi + 1 < len(profiles):
                    _log.warning("story _chat 主模型失败（HTTP %s），切备用模型重试：%s",
                                 exc.code, body[:120])
                break
            except Exception as exc:  # noqa: BLE001
                last_err = app.HTTPException(status_code=502, detail="模型调用失败：%s" % exc)
                if pi + 1 < len(profiles):
                    _log.warning("story _chat 主模型异常，切备用模型重试：%s", str(exc)[:120])
                break
        if data is not None:
            if pi > 0:
                _log.warning("story _chat 已切到备用模型（第 %d 家）并成功", pi + 1)
            break
    if data is None:
        raise last_err or app.HTTPException(status_code=502, detail="模型调用失败：所有模型均不可用")
    usage = data.get("usage") or {}
    try:
        usage["finish_reason"] = data["choices"][0].get("finish_reason") or ""
    except (KeyError, IndexError, TypeError):
        usage["finish_reason"] = ""
    # 🔴 2026-12-17 每日 token 账本：把本次调用的真实用量落盘，供每日自动汇总。
    #    写失败绝不影响写稿主流程；不含任何提示词正文，只记用量数字。
    try:
        import time as _ltime
        _ledger = os.path.expanduser("~/.video-downloader/story_usage_local.jsonl")
        _detail = usage.get("completion_tokens_details") or {}
        _pdetail = usage.get("prompt_tokens_details") or {}
        _prompt_head = (prompt or "")[:400]
        _kind = ("outline" if ("总编" in _prompt_head or "章节大纲" in _prompt_head)
                 else "section" if ("解说" in _prompt_head or "配音" in _prompt_head)
                 else "plan" if ("拆成" in _prompt_head or "分集" in _prompt_head)
                 else "other")
        _rec = {
            "ts": int(_ltime.time()),
            "kind": _kind,
            "model": prof.get("model", ""),
            "pt": int(usage.get("prompt_tokens") or 0),
            "ct": int(usage.get("completion_tokens") or 0),
            "rt": int(_detail.get("reasoning_tokens") or 0),
            "cached": int(_pdetail.get("cached_tokens") or 0),
            "finish": usage.get("finish_reason", ""),
        }
        with open(_ledger, "a", encoding="utf-8") as _lf:
            _lf.write(json.dumps(_rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass
    try:
        content = (data["choices"][0]["message"].get("content") or "").strip()
    except (KeyError, IndexError, TypeError):
        content = ""
    return content, usage


def _strip_fence(text: str) -> str:
    text = text.strip()
    m = re.match(r"^```[a-zA-Z]*\n(.*?)\n```$", text, re.S)
    return m.group(1).strip() if m else text


def _fix_key_quotes(text: str) -> str:
    """修模型偶发的「键少一个引号」：`{"no:6,` → `{"no":6,`。

    2026-12-14 实测：模型输出 24 章大纲时有一处写成 `"no:6`（缺闭合引号），
    整串 JSON 直接解析失败，_repair_json 只能回退到出错点之前，
    结果 24 章只剩 5 章——大纲被腰斩，后面章节全部丢失。
    """
    return re.sub(r'"(no|title|points|sections|episodes|summary|key_points)\s*:', r'"\1":', text or "")


def _salvage_sections(text: str) -> list[dict]:
    """从坏掉的 JSON 里逐章抢救章节：只认 {no,title,points} 这种扁平结构。

    用在「整串解析失败、但章节对象本身基本完整」的场景（上面的缺引号就是典型）。
    只要每章能捞出标题和要点，就能继续写稿，不至于因为一个字符废掉整本大纲。
    """
    out: list[dict] = []
    seen = set()
    for m in re.finditer(
            r'"no"?\s*:?\s*(\d+)\s*,\s*"?title"?\s*:?\s*"(.*?)"\s*,\s*"?points"?\s*:\s*\[(.*?)\]',
            text or "", re.S):
        no = int(m.group(1))
        if no in seen:
            continue
        seen.add(no)
        pts = [p.replace('\\"', '"').strip() for p in re.findall(r'"(.*?)"', m.group(3))]
        pts = [p for p in pts if p]
        if not pts:
            continue
        out.append({"no": no, "title": m.group(2).replace('\\"', '"').strip(), "points": pts})
    out.sort(key=lambda s: s["no"])
    return out


def _extract_json(text: str):
    """从模型输出里尽力捞出 JSON：先直接解析，再按括号配平截取。

    实测两种失败：① 前面夹一句「好的，方案如下」；② 被 max_tokens 截断（此时无法救，
    由调用方看 finish_reason=length 后加大预算重试）。
    """
    if not text:
        return None
    t = _strip_fence(text)
    # 先直解；再试「修键引号」后的文本（模型偶尔写成 "no:6）
    for cand in (t, _fix_key_quotes(t)):
        try:
            return json.loads(cand)
        except Exception:  # noqa: BLE001
            pass
    t = _fix_key_quotes(t)
    fixed = _repair_json(t)
    if fixed is not None:
        return fixed
    starts = [i for i in (t.find("{"), t.find("[")) if i >= 0]
    if not starts:
        return None
    start = min(starts)
    open_ch = t[start]
    close_ch = "}" if open_ch == "{" else "]"
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(t)):
        ch = t[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(t[start:i + 1])
                except Exception:  # noqa: BLE001
                    return _repair_json(t[start:i + 1])
    # 最后兜底：整串救不回来时，逐章把 {no,title,points} 捞出来（宁可少几章，不要只剩前几章）
    salv = _salvage_sections(t)
    if salv:
        return {"sections": salv}
    return None


def _repair_json(text: str):
    """修复被截断的 JSON：按括号栈补全，或回退到最后一个完整分隔点。

    实测：模型输出偶尔在 JSON 中途停住（finish_reason 还报 stop），
    表现为 `Expecting ',' delimiter: ... column N`（N 正好等于长度）。
    这时按括号栈把缺的 `}` / `]` 补上，最多丢掉最后一个没写完的条目。
    """
    t = (text or "").strip()
    if not t:
        return None
    stack = []
    in_str = False
    esc = False
    marks = []
    for i, ch in enumerate(t):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack:
                stack.pop()
            marks.append((i, list(stack)))
        elif ch == ",":
            marks.append((i, list(stack)))
    for idx, st in reversed(marks):
        head = t[:idx] if t[idx] == "," else t[:idx + 1]
        cand = head + "".join(reversed(st))
        try:
            return json.loads(cand)
        except Exception:  # noqa: BLE001
            continue
    return None




def _plan_prompt(name: str, episodes: int) -> str:
    return _story_cloud_prompt("_plan_prompt", name=name, episodes=episodes)


def _draft_prompt(name: str, ep_title: str, ep_summary: str, key_points, paragraphs: int,
                  ep_no: int = 1, total_eps: int = 1, prev_title: str = "", next_title: str = "") -> str:
    return _story_cloud_prompt("_draft_prompt", name=name, ep_title=ep_title,
                               ep_summary=ep_summary, key_points=key_points,
                               paragraphs=paragraphs, ep_no=ep_no, total_eps=total_eps,
                               prev_title=prev_title, next_title=next_title)


# 模型爱在正文里塞元叙述、写作指令、字数标注，以及夹带英文单词。
# 2026-12-16 实测「单集生成」模式整段吐「（这里继续写，确保每段符合要求…）」
# 「现在检查是否符合要求：25段…」「"朱元璋…"（约50字）」，339 段里 14 段是指令、
# 69 段是重复，全进了正文。提示词压不住，必须在切段时做确定性清理。
_META_PAT = re.compile(
    r"^(本章|本节|本集)\s*(盘点|小结|总结|要点|回顾|梳理)"
    r"|^(以上|综上|总之)|^总结一下|^小\s*结"
)
# 纯指令 / 自我提示段：模型把「继续写/检查是否符合要求」当正文吐出
_PROSE_INSTR_PAT = re.compile(
    r"继续写|续写|继续生成|补全剩余|继续补全|确保\s*\d+\s*段|确保每段|避免编号|逐段撰写|"
    r"思路展开|把所有\s*\d+\s*段|现在呈现|检查是否符合|现在检查|需要补充完整|"
    r"完成前\s*\d+\s*段|后面的\s*\d+\s*段|剩余\s*\d+\s*段|注：以上内容|现在输出|"
    r"全中文，无英文|无英文单词|再调整"
)
# 正文里夹带的括号指令（"...借助（这里可能需要补充...）"）→ 剥掉括号内容
_PROSE_INLINE_PAREN = re.compile(r"（[^）]*(继续|确保|检查|补充|段|要求|需要|调整)[^）]*）")
_LATIN_PAT = re.compile(r"(?<![A-Za-z])[A-Za-z]{2,}(?![A-Za-z])")
_CJK_PAT = re.compile(r"[\u4e00-\u9fff]")


def _clean_latin(s: str) -> str:
    """中文段落里夹带的英文单词直接摘掉（中文占比足够时才动手，避免误伤专有名词）。"""
    if len(_CJK_PAT.findall(s)) < 10:
        return s
    s2 = _LATIN_PAT.sub("", s)
    s2 = re.sub(r"\s{2,}", " ", s2).strip()
    s2 = re.sub(r"([，。；：、])\s+", r"\1", s2)   # 「， 之类」→「，之类」
    s2 = re.sub(r"\s+([，。；：、])", r"\1", s2)
    # 2026-12-19：模型夹带英文被摘掉后会在汉字间留下空格（「那位 在南京」「朱元璋 去守和州」），
    # 中文之间不留空格，直接并回去。
    s2 = re.sub(r"(?<=[\u4e00-\u9fff]) (?=[\u4e00-\u9fff])", "", s2)
    s2 = re.sub(r"^[，、,;；:：]\s*", "", s2)
    return s2 or s


def _clean_prose_line(s: str):
    """把一行原始模型输出清成可直接配音的正文；不可用返回 None。"""
    s = s.strip()
    if not s:
        return None
    # 编号 / 段号前缀
    s = re.sub(r"^\s*\d+[.、)）]\s*", "", s)
    s = re.sub(r"^第[一二三四五六七八九十百\d]+段[：:]\s*", "", s)
    s = re.sub(r"^第[一二三四五六七八九十百\d]+段[（(][^）)]*[）)]\s*[：:]?\s*", "", s)
    if not s:
        return None
    # "正文"（约50字）→ 正文；剥引号
    s = re.sub(r"\s*[（(]\s*约\s*\d+\s*字\s*[）)]\s*$", "", s).strip().strip("“”\"' ").strip()
    # 正文夹带的括号指令
    s = _PROSE_INLINE_PAREN.sub("", s).strip()
    # "现在输出…：""第一章…："前缀
    s = re.sub(r"^(现在|下面|以上是|以下是)[^，。]{0,20}[：:]\s*", "", s).strip()
    # 正文后跟"等等/再调整/需要确保每段…" → 在句号处切断，保留正文
    s = re.split(r"。\s*(?:等等|再调整|需要确保每段|需要确认|现在把|检查是否|现在输出)", s)[0]
    if s and not s.endswith(("。", "！", "？")):
        s = s.rstrip("，、 ") + "。"
    s = s.strip()
    # 纯指令 / 过短残句 / 介词悬空残句 → 丢
    if not s or len(s) < 15:
        return None
    if _META_PAT.search(s) or _PROSE_INSTR_PAT.search(s):
        return None
    if re.match(r"^\d+\s*段[，,]\s*每段", s):
        return None
    if re.search(r"(借助|通过|利用|关于|对于|以及|并且|但是|由于)\s*[。！？]$", s):
        return None
    return _clean_latin(s) or None


def _dedup_keep_first(lines):
    """全文去重：同一段正文只保留第一次出现（模型逐章重开时会重复整段）。"""
    seen, out = set(), []
    for s in lines:
        if s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def _split_draft(text: str):
    text = _strip_fence(text)
    body, sources = text, ""
    if "===出处===" in text:
        body, sources = text.split("===出处===", 1)
    lines = []
    for raw in body.splitlines():
        clean = _clean_prose_line(raw)
        if clean:
            lines.append(clean)
    # 同一批内的重复也去掉（跨章重复在 _run_full 里对全文再做一次）
    lines = _dedup_keep_first(lines)
    src_raw = [x.strip() for x in re.split(r"[、,，;；]", sources.strip()) if x.strip()]
    src_list = []
    for s in src_raw:
        s = re.sub(r"[（(][^）)]*(了解|背景|参考)[^）)]*[）)]", "", s).strip()
        s = re.split(r"[？?]", s)[0].strip()
        s = re.sub(r"^《([^》]+)》。*$", r"《\1》", s)
        if s and "更直接" not in s and s not in src_list:
            src_list.append(s)
    return lines, src_list


def _para_tri(s: str) -> set:
    s = re.sub(r"[^\u4e00-\u9fff]", "", s or "")
    return {s[i:i + 3] for i in range(max(0, len(s) - 2))}


def _dedup_similar_paras(ps, thr: float = 0.55):
    """章内近似重复段剔除：模型收尾时偶发把前文整段改写重讲一遍（实测第20章 25→33 段）。
    3-gram Jaccard ≥ thr 视为重复，保留首次出现。"""
    out, sigs = [], []
    for p in ps or []:
        sg = _para_tri(p)
        if sg and any(len(sg & q) / max(1, len(sg | q)) >= thr for q in sigs):
            continue
        out.append(p)
        if sg:
            sigs.append(sg)
    return out


def _save(name: str, payload: dict) -> str:
    safe = _story_safe_name(name)
    d = os.path.join(STORY_ROOT, safe)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "draft_ep%s.json" % payload.get("episode", 1))
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    _schedule_pronounce(name, payload.get("paragraphs") or [])
    return path


def _save_full(name: str, payload: dict) -> str:
    """完整一生大稿落盘：写 <名字>/full.json（未分集），与 draft_ep<N>.json 分开存放。"""
    safe = _story_safe_name(name)
    d = os.path.join(STORY_ROOT, safe)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "full.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    _schedule_pronounce(name, payload.get("paragraphs") or [])
    return path


# ===== 讲史 AI 积分门禁（2026-12-22）=====
# 与解说同口径但完全独立：入口只读 can_afford（不足 402 MEMBER_QUOTA|），
# 产出成功落盘/出片后才 gate_message 真扣（失败不扣），且不消耗解说每日次数。
def _story_bill(op: str, duration_sec: float = 0.0, owner: str = "") -> dict:
    import membership as _mem
    unit = max(0, int(_mem.credit_cost(op)))
    units = (max(1, int(math.ceil(max(0.0, float(duration_sec or 0.0)) / 1800.0)))
             if op == "story_render" else 1)
    return {"op": op, "units": units, "cost": unit * units, "owner": owner, "story": True}


def _story_owner(request: Request) -> str:
    try:
        return app._task_owner(request) or ""
    except Exception:
        return ""


def _story_precheck(request: Request, op: str, duration_sec: float = 0.0) -> dict:
    """只读余额校验：不足抛 402 MEMBER_QUOTA|，不扣分、不烧试用名额。"""
    import membership as _mem
    from user_membership import current_member_store
    bill = _story_bill(op, duration_sec, _story_owner(request))
    # 无 HTTP 请求上下文（如既有单测直接调函数）→ 无法判定归属，跳过门禁与落账，
    # 绝不误碰真实用户积分账本。生产 FastAPI 一定注入 request。
    if request is None:
        bill["skip_charge"] = True
        return bill
    if bill["cost"] <= 0:
        return bill
    try:
        store = current_member_store(request)
    except Exception as exc:  # noqa: BLE001
        # 安全审计 2026-12-22 P2：此前 fail-open 直接放行（异常时不扣费）。
        # 改为 fail-closed：无法确认余额时拒绝产出，避免白嫖积分。
        raise app.HTTPException(
            status_code=503,
            detail="积分校验暂不可用，请稍后重试（未扣费）",
        ) from exc
    msg = _mem.can_afford(store, bill["op"], total=bill["cost"])
    if msg:
        raise app.HTTPException(status_code=402, detail="MEMBER_QUOTA|" + msg)
    return bill


def _story_charge_on_success(bill: dict) -> dict:
    """产出成功落账口：失败绝不调用；记账异常吞掉，不影响已产出文稿/成片。"""
    bill = dict(bill or {})
    if bill.get("skip_charge"):
        return {"ok": True, "charged": []}
    op = str(bill.get("op") or "")
    cost = int(bill.get("cost") or 0)
    if not op or cost <= 0:
        return {"ok": True, "charged": []}
    try:
        import membership as _mem
        from user_membership import store_for_owner
        store = store_for_owner(str(bill.get("owner") or ""))
        msg = _mem.gate_message(store, op, reason="story:" + op, cost=cost)
        if msg:
            _log.warning("[story] 产出后扣费未成功（余额不足，文稿/成片照常交付）op=%s cost=%s: %s",
                         op, cost, msg)
            return {"ok": True, "charged": []}
        return {"ok": True, "charged": [op], "cost": cost}
    except Exception:
        _log.exception("[story] 产出后扣费异常（不影响已产出内容）op=%s", op)
        return {"ok": False, "charged": []}


# ===== 多音字读音根除（2026-12-16）=====
# 背景：TTS 全是纯文本输入（edge/qwen3tts/siliconflow），不接受拼音/音素；词典没配的
#      多音字/人名一律读错，人工逐条补词是打补丁。根治=写稿时让 LLM 通读全文，自动产出
#      「字面词→同音替代字」修正表并入词典，出片时 edit_ffmpeg::_apply_pron 读它生效。
#      字幕永远用原文，只有配音文本被替换——现有架构天然保证，不动。
# 铁律：定音在后台线程做，失败只记日志、绝不让写稿/保存失败；用户手配的词优先不被覆盖。
_PRON_DICT_PATH = os.path.join(os.path.expanduser("~"), ".video-downloader", "tts_pronunciation.json")

# 读音校对清单（2026-12-17）：AI 自动定音是黑盒，用户看不到它改了什么。
# 这里给词典加下划线元数据 _meta（auto/manual 两列来源），下划线 key 不会被
# TTS 的 _load_pron_dict 加载（那里过滤 startswith("_")），也不影响替换。
# 并发：后台定音线程与「保存校对」接口可能同时写文件 —— 全程持锁 + 原子替换。
_PRON_LOCK = threading.Lock()


def _pron_load_raw() -> tuple:
    """持锁读取词典 → (mappings, notes)。notes 含下划线说明行与 _meta。"""
    mappings, notes = {}, {}
    try:
        if os.path.isfile(_PRON_DICT_PATH):
            with open(_PRON_DICT_PATH, encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                for k, v in raw.items():
                    sk = str(k)
                    if sk.startswith("_"):
                        notes[sk] = v
                    elif sk.strip():
                        mappings[sk] = str(v)
    except Exception as exc:  # noqa: BLE001
        _log.warning("[读音] 读词典失败（忽略）：%s", exc)
    return mappings, notes


def _pron_dump_raw(mappings: dict, notes: dict):
    """原子写回词典；调用方须持 _PRON_LOCK。下划线说明行原样保留。"""
    os.makedirs(os.path.dirname(_PRON_DICT_PATH), exist_ok=True)
    merged = dict(notes)
    merged.update(mappings)
    tmp = _PRON_DICT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(merged, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, _PRON_DICT_PATH)


def _pron_meta(notes: dict) -> dict:
    m = notes.get("_meta")
    return dict(m) if isinstance(m, dict) else {}


def _pron_source(key: str, notes: dict) -> str:
    m = _pron_meta(notes)
    if key in (m.get("manual") or []):
        return "manual"
    if key in (m.get("auto") or []):
        return "auto"
    return "base"


def _pron_prompt(name: str, paragraphs: list) -> str:
    return _story_cloud_prompt("_pron_prompt", name=name, paragraphs=paragraphs)


def _merge_pron_dict(new: dict) -> int:
    """把自动读音表并入用户词典：保留下划线说明行、用户手配的词优先。
    兼容两种格式：旧 {"重八":"崇八"}；新 {"重八":{"v":"崇八","q":"...","r":"..."}}。
    新格式把 q(原句)/r(理由) 存进 _meta.ctx 供校对清单展示。返回真正新增条数。
    任何异常都吞掉（定音是增强，绝不影响出片）。"""
    if not isinstance(new, dict) or not new:
        return 0
    clean = {}   # k -> v（替换字）
    ctx = {}     # k -> {"q":..., "r":...}
    for k, raw in new.items():
        k = str(k).strip()
        v, q, r = "", "", ""
        if isinstance(raw, dict):
            v = str(raw.get("v") or "").strip()
            q = str(raw.get("q") or "").strip()
            r = str(raw.get("r") or "").strip()
        else:
            v = str(raw or "").strip()
        # 🔴 只收「多字词」：单字多音字（曾/重/单/朝…）全局替换会误伤正常词
        #    （「曾经」→「增经」、「重要」→「崇要」）。模型爱吐单字（实测曾→增），
        #    len>=2 才收，专有名词至少两字；字数必须一致，避免替换后音色/时长错乱。
        if (k and v and k != v and not k.startswith("_")
                and 2 <= len(k) <= 12 and len(k) == len(v)):
            clean[k] = v
            if q or r:
                ctx[k] = {"q": q[:200], "r": r[:200]}
    if not clean:
        return 0
    try:
        with _PRON_LOCK:
            old, notes = _pron_load_raw()
            meta = _pron_meta(notes)
            auto_set = set(meta.get("auto") or [])
            ctx_map = dict(meta.get("ctx") or {})
            added = 0
            for k, v in clean.items():
                if k not in old:          # 已有条目（含用户占位/手配）绝不覆盖
                    old[k] = v
                    auto_set.add(k)       # 标记为 AI 自动定音来源，供校对清单展示
                    added += 1
                if k in ctx and k not in ctx_map:   # 语境只补一次，用户改过的理由不被冲掉
                    ctx_map[k] = ctx[k]
            if added or ctx:
                meta["auto"] = sorted(auto_set)
                if ctx_map:
                    meta["ctx"] = ctx_map
                notes["_meta"] = meta
                _pron_dump_raw(old, notes)
            if added:
                _log.warning("[读音根除] 词典新增 %d 条：%s", added,
                             ", ".join("%s→%s" % (k, clean[k]) for k in clean if k in old and old[k] == clean[k]))
            return added
    except Exception as exc:  # noqa: BLE001
        _log.warning("[读音根除] 合并词典失败（忽略，不影响出片）：%s", exc)
        return 0


def _auto_pronounce_async(name: str, paragraphs: list):
    """后台：通读全文 → LLM 定音 → 并入词典。失败只记日志，绝不影响写稿。"""
    paras = [str(p).strip() for p in (paragraphs or []) if str(p).strip()]
    if not paras:
        return
    try:
        content, _ = _chat(_pron_prompt(name, paras), max_tokens=700, temperature=0.2)
        table = _extract_json(content)
        if not isinstance(table, dict):
            return
        _merge_pron_dict(table)
    except Exception as exc:  # noqa: BLE001
        _log.warning("[读音根除] 自动定音失败（忽略，不影响出片）：%s", str(exc)[:200])


def _schedule_pronounce(name: str, paragraphs: list):
    """触发后台定音；线程池跑，不阻塞保存接口。"""
    try:
        app.executor.submit(_auto_pronounce_async, name, paragraphs)
    except Exception:
        pass


@router.post("/api/story/save")
def story_save(payload: StorySaveRequest) -> dict:
    """把审核区里改过的段落**真回写**到 draft_ep<N>.json。

    2026-12-11 用户实测反馈：「只保存修改」点了只弹一句提示、文件根本没变。
    这里做真回写，并刻意只覆盖 paragraphs / words / saved_at，
    其余字段（分集方案、章节标题、史料出处）原样保留 ——
    否则「改一段话把分集方案弄丢」比不保存更糟。
    """
    name = (payload.name or "").strip()
    if not name:
        raise app.HTTPException(status_code=400, detail="缺少人物名字，无法定位文稿目录")
    paras = [(p or "").strip() for p in (payload.paragraphs or [])]
    paras = [p for p in paras if p]
    if not paras:
        raise app.HTTPException(status_code=400, detail="文稿是空的，没有可保存的内容")
    episode = max(1, min(int(payload.episode or 1), 12))
    safe = _story_safe_name(name)
    d = os.path.join(STORY_ROOT, safe)
    # 完整一生：整本正文属于 full.json，回写时绝不能落进某一集文件（会覆盖分集结果）
    life = (payload.scope or "") == "life"
    path = os.path.join(d, "full.json" if life else ("draft_ep%s.json" % episode))

    old = {}
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as fh:
                old = json.load(fh)
        except Exception:
            old = {}
    if not isinstance(old, dict):
        old = {}

    words = sum(len(re.sub(r"\s+", "", p)) for p in paras)
    old.update({
        "name": old.get("name") or name,
        "episode": episode,
        "paragraphs": paras,
        "words": words,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    if (payload.title or "").strip():
        old["title"] = payload.title.strip()

    # 2026-12-20：总框整篇改稿可能增删/挪动段落，章节区间随这次保存一起更新；
    # 校验通过才写（越界/空章一律丢弃），失败保留旧值，绝不把全文切丢。
    _kb = payload.section_breaks or []
    if _kb:
        _clean = []
        _prev = 0
        _ok = True
        for _i, _b in enumerate(_kb):
            if not isinstance(_b, dict):
                _ok = False
                break
            try:
                _s = int(_b.get("start"))
                _e = int(_b.get("end"))
            except Exception:
                _ok = False
                break
            if not (0 <= _prev <= _s < _e <= len(paras)):
                _ok = False
                break
            _clean.append({
                "no": _i + 1,
                "title": str(_b.get("title") or "").strip() or ("第%d章" % (_i + 1)),
                "start": _s,
                "end": _e,
            })
            _prev = _e
        if _ok and _clean and _clean[-1]["end"] == len(paras):
            old["section_breaks"] = _clean
            old["sections"] = [x["title"] for x in _clean]

    os.makedirs(d, exist_ok=True)
    # 🔴 回写前留一份上一版：文稿是用户手改过的内容，一次误覆盖就找不回来。
    #    （2026-12-11 教训：测试回写时直接改了用户的真实草稿，没有备份就无法还原。）
    if os.path.isfile(path):
        try:
            with open(path, "rb") as src, open(path + ".bak", "wb") as dst:
                dst.write(src.read())
        except Exception:
            pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(old, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)   # 原子替换：中途崩了也不会留下半截 JSON
    return {"saved": True, "path": path, "paragraphs": len(paras), "words": words}


@router.get("/api/story/latest")
def story_latest(name: str = "") -> dict:
    """恢复最近一份讲史完整本（full.json，2026-12-20）。

    用途：App 重启/页面刷新后，讲史审核区自动把上次的整本稿读回来（此前页面一刷新
    就只能重新生成）。不传 name 取 mtime 最新的那份；读不到返回 {"found": False}。
    """
    cand = []
    nm = (name or "").strip()
    if nm:
        safe = _story_safe_name(nm)
        p = os.path.join(STORY_ROOT, safe, "full.json")
        if safe and os.path.isfile(p):
            cand.append((p, safe))
    else:
        try:
            for d in glob.glob(os.path.join(STORY_ROOT, "*")):
                p = os.path.join(d, "full.json")
                if os.path.isfile(p):
                    cand.append((p, os.path.basename(d)))
        except Exception:  # noqa: BLE001
            cand = []
    if not cand:
        return {"found": False}
    cand.sort(key=lambda x: os.path.getmtime(x[0]), reverse=True)
    p, nm_out = cand[0]
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as e:  # noqa: BLE001
        return {"found": False, "error": str(e)[:200]}
    if not isinstance(data, dict) or not data.get("paragraphs"):
        return {"found": False}
    paras = [str(x) for x in (data.get("paragraphs") or []) if str(x).strip()]
    if not paras:
        return {"found": False}
    breaks = [b for b in (data.get("section_breaks") or []) if isinstance(b, dict)]
    sections = [str(s) for s in (data.get("sections") or []) if str(s).strip()]
    titles = [str(b.get("title") or "") for b in breaks] or sections
    return {
        "found": True,
        "name": nm_out,
        "path": p,
        "scope": "life",
        "title": str(data.get("title") or (nm_out + "的一生")),
        "episode": int(data.get("episode") or 1),
        "paragraphs": paras,
        "words": sum(len(re.sub(r"\s+", "", x)) for x in paras),
        "section_breaks": breaks,
        "section_titles": titles,
        "sources": [str(s) for s in (data.get("sources") or []) if str(s).strip()],
        "saved_at": str(data.get("saved_at") or ""),
    }


# ===== 读音校对清单（2026-12-17）=====
# 用户诉求：AI 自动定音是黑盒，把「朱五四(sì)」误当「朱重四(chóng)」写成朱五崇，
# 字幕显示原文、配音念错音，用户事前看不到。清单把词典全部映射读出来给人审，
# 可删/可改/可加；保存后下次出片新文本自动重念（缓存 key 含 text）。
class StoryPronSaveRequest(BaseModel):
    items: list[dict] = []   # [{"key": "朱五四", "value": "朱五四", "enabled": True}, ...]


@router.post("/api/story/pron/list")
def story_pron_list() -> dict:
    """读取当前读音词典，逐条标注来源（auto=AI自动 / manual=用户手配 / base=出厂预置）。"""
    with _PRON_LOCK:
        mappings, notes = _pron_load_raw()
    meta = _pron_meta(notes)
    manual_set = set(meta.get("manual") or [])
    auto_set = set(meta.get("auto") or [])
    ctx_map = dict(meta.get("ctx") or {})
    items = []
    for k, v in mappings.items():
        # value==key 的占位 = 用户关掉的条目（恢复原音），不展示为生效映射，
        # 但仍回传，让前端能显示「已关闭」并支持重新打开。
        if k.startswith("_"):
            continue
        src = "manual" if k in manual_set else ("auto" if k in auto_set else "base")
        c = ctx_map.get(k) or {}
        items.append({
            "key": k, "value": v, "source": src,
            "enabled": (v != k),   # value==key 视为已关闭（按原字念）
            "quote": str(c.get("q") or ""),   # 出现该词的原文句子，供人工结合语境判断
            "reason": str(c.get("r") or ""),  # AI 判断理由
        })
    # AI 自动定音(auto)排最前 —— 这些正是最需要人工过目的；其次用户手配(manual)、出厂(base)。
    _order = {"auto": 0, "manual": 1, "base": 2}
    items.sort(key=lambda x: (_order.get(x["source"], 9), x["key"]))
    return {"ok": True, "items": items, "path": _PRON_DICT_PATH}


@router.post("/api/story/pron/save")
def story_pron_save(payload: StoryPronSaveRequest) -> dict:
    """保存用户校对结果：整表替换映射，保留下划线说明行与 _meta 来源。"""
    new_items = payload.items or []
    with _PRON_LOCK:
        old, notes = _pron_load_raw()
        meta = _pron_meta(notes)
        auto_set = set(meta.get("auto") or [])
        manual_set = set(meta.get("manual") or [])
        ctx_map = dict(meta.get("ctx") or {})
        new_map = {}
        for it in new_items:
            if not isinstance(it, dict):
                continue
            k = str(it.get("key") or "").strip()
            v = str(it.get("value") or "").strip()
            if not k or k.startswith("_") or len(k) > 40 or len(v) > 40:
                continue
            if not it.get("enabled", True):
                # 关闭 = 写 key:key 占位：既不改读音，又占住 key 让 AI 定音不会再写回
                v = k
            if not v:
                continue
            new_map[k] = v
            # 语境(q/r)随清单回写：用户可顺手改理由；改了读音但没带理由则清掉旧理由，
            # 免得理由和新读音对不上误导下次校对。
            q = str(it.get("quote") or "").strip()
            r = str(it.get("reason") or "").strip()
            if q or r:
                ctx_map[k] = {"q": q[:200], "r": r[:200]}
            else:
                ctx_map.pop(k, None)
            # 只有「用户真的改过值」或「新增」的条目才归为 manual；
            # 没动过的保留原来源，避免点一次保存就把 AI 自动标记全冲掉。
            changed = (k not in old) or (old.get(k) != v) or (not it.get("enabled", True))
            if changed:
                manual_set.add(k)
                auto_set.discard(k)
        # 用户从清单删掉的旧条目：写成 key:key 占位而不是真删。
        # 真删会让下次 AI 定音把它重新加回来 → 用户刚关掉的错误读音又复活。
        for k, oldv in old.items():
            if k not in new_map and oldv != k:
                new_map[k] = k
        meta["auto"] = sorted(auto_set)
        meta["manual"] = sorted(manual_set)
        if ctx_map:
            meta["ctx"] = ctx_map
        notes["_meta"] = meta
        _pron_dump_raw(new_map, notes)
    return {"ok": True, "count": len(new_map), "path": _PRON_DICT_PATH}


# 常见历史人物的关联词：标题里未必写朝代/政权，靠这些词才能在本机素材里命中。
_FIGURE_HINTS = {
    "朱元璋": ["明朝", "明太祖", "元末", "红巾", "濠州", "洪武"],
    "刘备": ["三国", "蜀汉", "桃园", "赤壁", "汉昭烈"],
    "曹操": ["三国", "魏", "东汉", "赤壁", "魏武帝"],
    "诸葛亮": ["三国", "蜀汉", "隆中", "北伐", "武侯"],
    "关羽": ["三国", "蜀汉", "桃园", "过五关"],
    "白起": ["战国", "秦国", "长平", "武安君"],
    "韩信": ["楚汉", "西汉", "淮阴", "垓下"],
    "秦始皇": ["秦朝", "嬴政", "统一六国", "焚书"],
    "岳飞": ["南宋", "抗金", "精忠", "风波亭"],
    "成吉思汗": ["蒙古", "元朝", "铁木真"],
}
_GENERIC_HINTS = ["历史", "解说", "王朝", "皇帝", "古代", "史记", "通史"]

# Mixkit（正版免费可商用空镜，无需 key）是英文站，需把中文人物/朝代映射到英文场景词。
# 找不到映射时用通用历史空镜词（castle/temple/king），保证任何人物都能给些干净画面。
# 词表经过实测：castle/temple/ancient/statue/army/battle/sword/horse/desert/
# mountain/snow/fog/smoke/night/architecture/museum/church/dragon/china/asian 均能返回视频；
# palace/ruins/warrior/heritage/east 实测 0 条，已剔除。
_MIXKIT_HINTS = {
    "朱元璋": ["castle", "architecture", "statue", "museum", "temple"],
    "刘备": ["temple", "china", "mountain", "architecture", "asian"],
    "曹操": ["castle", "army", "battle", "sword", "ancient"],
    "诸葛亮": ["temple", "mountain", "fog", "ancient", "night"],
    "关羽": ["sword", "horse", "statue", "temple", "army"],
    "白起": ["army", "battle", "sword", "desert", "ancient"],
    "韩信": ["army", "battle", "horse", "sword", "ancient"],
    "秦始皇": ["statue", "ancient", "museum", "architecture", "dragon"],
    "岳飞": ["snow", "battle", "army", "temple", "mountain"],
    "成吉思汗": ["desert", "horse", "mountain", "battle", "ancient"],
}
_MIXKIT_GENERIC = ["castle", "temple", "ancient", "statue", "architecture", "mountain"]

# ---------- Pexels / Pixabay：免 API key 的正版免费空镜 ----------
# 实测（2026-12-12）：两站的网页 / API / sitemap 用 urllib 一律 403（Cloudflare 拦
# 非浏览器流量），所以「申请 key」并不是唯一路——真实浏览器能直接看、也能直接拿到
# mp4 直链（用户说的「pexels 好像不用登录就能直接下载」是对的）。
# 做法：随包 Chrome + CDP 打开搜索页 → 滚动 2 次触发懒加载 → 在页面内跑正则取直链。
# 单次约 10 秒，故与 Mixkit/百度/B站并行执行（见 story_materials），不叠加等待。
#   Pexels：videos.pexels.com/video-files/<id>/<id>_<w>_<h>_<fps>fps.mp4（同 id 多档分辨率）
#   Pixabay：cdn.pixabay.com/video/<y>/<m>/<d>/<id>_tiny.mp4（_tiny→_medium 即高清档）
_STOCK_JS = {
    "pexels": ("(function(){var h=document.documentElement.innerHTML;"
               "var m=h.match(/https:\\/\\/videos\\.pexels\\.com\\/video-files\\/\\d+\\/"
               "[A-Za-z0-9_.-]+\\.mp4/g)||[];"
               "return JSON.stringify(Array.from(new Set(m)));})()"),
    "pixabay": ("(function(){var h=document.documentElement.innerHTML;"
                "var m=h.match(/https:\\/\\/cdn\\.pixabay\\.com\\/video\\/[A-Za-z0-9_\\/.-]+\\.mp4/g)||[];"
                "return JSON.stringify(Array.from(new Set(m)));})()"),
}
_STOCK_URL = {
    "pexels": "https://www.pexels.com/search/videos/%s/",
    "pixabay": "https://pixabay.com/videos/search/%s/",
}
# 搜索结果按 (站, 英文词) 缓存 6 小时：同一人物反复点「自动找素材」不再开浏览器。
_STOCK_CACHE: dict = {}
_STOCK_TTL = 6 * 3600
# 每个源最近一次的失败原因（诊断用，不返回给前端）。
_STOCK_LAST: dict = {}
# 某站这轮拿不到东西（被 Cloudflare 风控/限流）后，5 分钟内不再尝试，
# 否则每次点「找素材」都要为它白等十几秒。
_STOCK_COOL: dict = {}
_STOCK_COOL_SEC = 300
# 本机目录扫描的冷却（卡死的挂载点/休眠外接盘会让 os.stat 一直不返回）。
_SCAN_COOL: dict = {}
# 各站连续失败次数：达 3 次才判定浏览器档案已废并重建（保留 cf_clearance 通行证）。
_STOCK_FAIL: dict = {}
# 英文场景词给个中文注解，避免候选里出现光秃秃的 "空镜 · castle"。
_WORD_CN = {
    "castle": "城堡", "temple": "庙宇", "ancient": "古迹", "statue": "雕像",
    "architecture": "古建", "mountain": "山峦", "army": "军队", "battle": "战场",
    "sword": "刀剑", "horse": "骏马", "desert": "大漠", "snow": "风雪",
    "fog": "云雾", "smoke": "烽烟", "night": "夜色", "museum": "博物馆",
    "church": "教堂", "dragon": "龙纹", "china": "中国", "asian": "东方",
}


def _free_port(start: int, span: int = 40) -> int:
    """给 CDP 找一个可用端口（Pexels/Pixabay 各用一个，避免和主浏览器 9350 抢）。"""
    import socket
    for port in range(start, start + span):
        sock = socket.socket()
        try:
            sock.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            sock.close()
    return start


def _cdp_grab(url: str, js: str, site: str, scroll: int = 2,
              scroll_wait: float = 1.4, deadline: float = 14.0) -> list:
    """真实 Chrome 打开列表页 → 滚动触发懒加载 → 页面内正则取 mp4 直链。

    为什么不在 JS 里回传 outerHTML：douyin_cdp._WSClient 不处理分片帧，
    几 MB 的 HTML 会让 recv_msg 卡死；只回传几十条链接最稳。
    任何异常都返回 []（调用方静默降级），不把 CDP 细节抛给用户。
    """
    import browser_resolve as BR
    from douyin_cdp import _WSClient

    browser = BR._find_browser()
    if not browser:
        return []
    try:
        base = os.path.dirname(BR._profile_dir())
    except Exception:
        base = tempfile.gettempdir()
    profile = os.path.join(base, "stock-browser-profile-%s" % site)
    # profile 复用策略：默认沿用上次的浏览器档案（cf_clearance 通行证还在，
    # 复访基本不用再过挑战，也少给站方「每次都是新访客」的机器味）；
    # 一旦这轮拿不到任何链接，说明通行证已废（会永久停在「请稍候…」挑战页），
    # 那就把这个档案删掉，下次从干净状态重来——自愈，不长期失效。
    # 这个目录只是我们自己的临时浏览器缓存，删掉不影响用户任何数据。
    try:
        os.makedirs(profile, exist_ok=True)
    except Exception:
        profile = os.path.join(tempfile.gettempdir(), "stock-browser-profile-%s" % site)
        os.makedirs(profile, exist_ok=True)
    # 两站用互不重叠的端口段。实测：若只是各自「从不同起点往后找空闲端口」，
    # 一旦 9361 被残留 Chrome 占着，Pexels 会一路找到 Pixabay 那个 9362，
    # 两个线程抢同一个端口 → 后起的那个 Chrome 起不来调试口，_wait_cdp 超时，
    # 表现为「某一家静默空结果」。
    port = _free_port(BR._port() + (11 if site == "pexels" else 31), 20)
    proc = BR._launch(browser, port, profile)
    ws = None
    try:
        if not BR._wait_cdp(port, timeout=20):
            return []
        ws_url = ""
        for page in BR._http_json("http://127.0.0.1:%d/json/list" % port) or []:
            if page.get("type") == "page" and page.get("webSocketDebuggerUrl"):
                ws_url = page["webSocketDebuggerUrl"]
                break
        if not ws_url:
            return []
        ws = _WSClient(ws_url)
        mid = [0]
        end_at = time.time() + deadline

        def send(method: str, params: dict | None = None) -> int:
            mid[0] += 1
            payload = {"id": mid[0], "method": method}
            if params:
                payload["params"] = params
            ws.send_text(json.dumps(payload))
            return mid[0]

        def eval_js(expr: str, wait: float = 10.0):
            want = send("Runtime.evaluate", {
                "expression": expr, "returnByValue": True, "awaitPromise": True})
            stop = min(time.time() + wait, end_at)
            while time.time() < stop:
                try:
                    _op, raw = ws.recv_msg()
                except Exception:
                    return None
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if msg.get("id") != want:
                    continue
                res = msg.get("result") or {}
                if res.get("exceptionDetails"):
                    return None
                return (res.get("result") or {}).get("value")
            return None

        send("Page.enable")
        send("Runtime.enable")
        send("Page.navigate", {"url": url})
        # 不能固定 sleep 一次就取值：实测首次访问 Pixabay 会先落到 Cloudflare 的
        # 「请稍候…」挑战页（约 44KB、0 个视频），几秒后挑战通过才出真正的列表页。
        # 所以轮询「拿到链接没」，拿到后再滚动 2 次补懒加载，拿不到就继续等（有总时限）。
        time.sleep(2.0)
        links: list = []
        scrolls = 0
        diag: dict = {}
        while time.time() < end_at:
            raw_val = eval_js(js, wait=min(9.0, max(1.0, end_at - time.time())))
            try:
                cur = json.loads(raw_val or "[]")
            except Exception:
                cur = []
            if not cur:
                # 诊断：第一次拿不到就记一份页面快照（标题/地址/HTML 长度），
                # 用来区分「还停在 Cloudflare 挑战页」和「页面结构变了导致正则失配」。
                # 只取一次，避免把宝贵的时间预算花在诊断上。
                if "snap" not in diag:
                    diag["snap"] = eval_js(
                        "JSON.stringify({t:document.title,h:location.href,"
                        "l:document.documentElement.innerHTML.length})", wait=3.0)
                # 挑战未过 / 首屏还没渲染：稍等再看，别把空结果当结论。
                time.sleep(1.5)
                continue
            links = cur
            if scrolls >= scroll:
                break
            eval_js("window.scrollTo(0,document.body.scrollHeight);"
                    "String(document.body.scrollHeight)", wait=6.0)
            time.sleep(scroll_wait)
            scrolls += 1
        if links:
            _STOCK_FAIL.pop(site, None)
            return [str(u) for u in links if isinstance(u, str) and u.startswith("http")]
        _log.warning("[materials] %s 空结果 url=%s snap=%s", site, url, diag.get("snap"))
        # 🔴 不要一次失败就删 profile。实测 Cloudflare 的 cf_clearance 通行证就存在
        #    这个目录里，删掉等于每次都以「全新访客」重来，挑战难度反而更高 ——
        #    打包版里 Pixabay 曾因此陷入「失败→删→更难→再失败」的死循环，
        #    而同一个 profile 在源码环境 5.7 秒就能过。
        #    改成连续失败 3 次才判定档案已废并重建，兼顾「保留通行证」与「自愈」。
        _STOCK_FAIL[site] = _STOCK_FAIL.get(site, 0) + 1
        if _STOCK_FAIL[site] >= 3:
            _STOCK_FAIL[site] = 0
            try:
                import shutil
                shutil.rmtree(profile, ignore_errors=True)
            except Exception:
                pass
        return []
    finally:
        # _WSClient 没有 close()，靠关浏览器进程收尾（socket 随进程一起断）。
        BR._shutdown(proc)


def _pexels_pick(links: list) -> list:
    """同一条视频有多档分辨率，按 id 归并后取最接近 1080p 的那档。

    实测命名：12103425_2560_1440_30fps.mp4 / 13057897-hd_1920_1080_30fps.mp4，
    所以从文件名里抠出 w/h 再挑。优先 <=1920 里最大的；全都 >1920（只有 4K）时
    取最小的那档，避免给用户 4K 大文件。
    🔴 还要过滤竖屏：实测搜 desert 会混进 1440_2560 的手机竖拍，讲史视频是 16:9，
    竖屏素材贴进去只能裁掉大半，等于废片，所以只留 w > h 的横屏。
    """
    groups: dict = {}
    for u in links:
        m = re.search(r"/video-files/(\d+)/([^/]+)\.mp4", u)
        if not m:
            continue
        res = re.search(r"_(\d{3,4})_(\d{3,4})_", m.group(2))
        w = int(res.group(1)) if res else 0
        h = int(res.group(2)) if res else 0
        groups.setdefault(m.group(1), []).append((w, h, u))
    out = []
    for rows in groups.values():
        if not any(r[0] for r in rows):
            # 文件名里没有分辨率信息，判断不了横竖，保守放行第一条。
            out.append(rows[0][2])
            continue
        land = [r for r in rows if r[0] and r[1] and r[0] > r[1]]
        if not land:
            continue  # 只有竖屏档，跳过
        hd = [r for r in land if r[0] <= 1920]
        best = max(hd, key=lambda r: r[0]) if hd else min(land, key=lambda r: r[0])
        out.append(best[2])
    return out


def _pixabay_pick(links: list) -> list:
    """Pixabay 页面只暴露 _tiny 预览档（3MB 糊图），要自己改写成高清档。

    实测同一 id 的 _tiny/_small/_medium/_large 全部 HTTP 206 可下载，
    连 2016 年的老片子也有；_medium 约 23MB、画质够用、体积不夸张，故优先 medium。
    返回 [(高清直链, 保底 _tiny 直链)]：保底链接来自页面本身、必定存在，
    调用方探测高清档失败时退回它，不会给用户死链。
    这里不做网络探测——列表有上百条，逐条探测会把接口拖死。
    """
    groups: dict = {}
    for u in links:
        m = re.search(r"(https://cdn\.pixabay\.com/video/.+?)_(tiny|small|medium|large)\.mp4$", u)
        if not m:
            continue
        groups.setdefault(m.group(1), {})[m.group(2)] = u
    out = []
    for base, variants in groups.items():
        fallback = variants.get("tiny") or ""
        picked = ""
        for q in ("medium", "small", "large"):
            if q in variants:
                picked = variants[q]
                break
        out.append((picked or (base + "_medium.mp4"), fallback))
    return out


def _url_alive(url: str, timeout: float = 2.0) -> bool:
    """Range 探测一次，确认直链真的能下（防 404/403 死链）。

    🔴 必须放进带硬上限的线程里：urllib 的 timeout 只约束 socket 收发，
    **不含 DNS 解析**，走代理/DNS 慢的时候一次探测能拖到 3~4 秒，
    两个候选就是 7~8 秒，白白把「找素材」拖长。
    超时按「可用」处理——探测不出来时宁可给高清档，也不要无谓降级成糊图。
    """
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36",
        "Range": "bytes=0-64",
    })
    box: dict = {}

    def _run() -> None:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                box["ok"] = resp.status in (200, 206)
        except Exception:
            box["ok"] = False

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    th.join(timeout)
    return bool(box.get("ok", True))


_VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")


@router.post("/api/story/materials")
def story_materials(payload: StoryMaterialsRequest) -> dict:
    """在本机已下载/已有的视频里，按人物与标题关键词挑参考画面。

    只做本机只读扫描，不联网、不下载、不改动任何文件。
    实测：本机媒体库里 1088 条大多是测试残留的小文件，而真正能当素材的视频
    散在 ~/Downloads 与 ~/WorkBuddy 下，所以两处都扫，并按体积过滤掉残留。
    找不到就如实返回空列表 + 建议搜索词，由用户去下载页找——不编造素材。
    """
    name = (payload.name or "").strip()
    if not name:
        raise app.HTTPException(status_code=400, detail="请先输入人物名字")
    episode = max(1, min(int(payload.episode or 1), 12))
    safe = _story_safe_name(name)
    draft = os.path.join(STORY_ROOT, safe, "draft_ep%s.json" % episode)
    title, sec_titles, paras = "", [], []
    if os.path.isfile(draft):
        try:
            with open(draft, encoding="utf-8") as fh:
                d = json.load(fh) or {}
            title = str(d.get("title") or "")
            sec_titles = [str(x) for x in (d.get("sections") or []) if isinstance(x, str)]
            paras = [str(x) for x in (d.get("paragraphs") or [])]
        except Exception:
            pass

    keywords = {name}
    keywords.update(_FIGURE_HINTS.get(name, []))
    for token in re.split(r"[：:·，,。\s、（）()《》\[\]【】]+", title + " " + " ".join(sec_titles)):
        if 2 <= len(token) <= 6 and re.search(r"[\u4e00-\u9fff]", token):
            keywords.add(token)
    limit = max(1, min(int(payload.limit or 12), 500))
    if paras:
        paras = paras[:limit]
    need = sum(len(re.sub(r"\s+", "", p)) for p in paras) / 5.0

    # 整集长片判定用模块级的 is_longform（见文件头）——放这里只是给下面
    # _scan_local 一个局部别名，避免它在闭包里找不到模块级名字。
    _is_longform = is_longform

    # 🔴 本机扫描放进带时限的线程：实测本机 ~/Downloads 只有 80 个条目，
    #    但 `ls` 5 秒都跑不完（里面有卡死的挂载点/失效外接盘），而打包后
    #    DOWNLOAD_DIR 正是 ~/Downloads/VideoDownloader —— 直接在请求线程里扫，
    #    整个「自动找素材」会永久卡住（实测 200 秒无响应）。
    #    所以给本机扫描 6 秒预算，超时就用已扫到的部分（可能为空）继续联网找，
    #    绝不因为一个坏目录把接口拖死。
    _scan_box: dict = {}

    def _scan_local() -> None:
        seen = set()
        cands = []
        # ① 媒体库（下载历史）
        # 🔴 local_only 必须 force=True 跳过缓存：scan_library 在 TTL 内直接返回旧清单，
        #    而「下载完自动识别」恰恰要求看见刚落地的新文件 —— 用缓存就永远扫不到它。
        #    实测重扫 84 个文件只要 0.06 秒，这点开销完全值得。
        try:
            items = app.library_mod.scan_library(
                app.DOWNLOAD_DIR, force=bool(payload.local_only)) or []
        except Exception:
            items = []
        for it in items:
            if it.get("kind") not in (None, "video") or (it.get("size") or 0) < 5 * 1024 * 1024:
                continue
            try:
                path = app.library_mod._resolve_safe(app.DOWNLOAD_DIR, it.get("id") or "")
            except Exception:
                continue
            # 🔴 去重键统一用 str：媒体库这里拿到的是 pathlib.Path，下面 glob 分支拿到的是
            #    str（realpath）。两者放同一个 set 里永远不相等 —— 实测同一文件被收了两遍，
            #    「已下载到本机」里出现重复条目。
            path_key = str(path)
            if path_key in seen or not os.path.isfile(path):
                continue
            seen.add(path_key)
            cands.append((path, (it.get("title") or it.get("name") or os.path.basename(path)), it.get("size") or 0))

        # ② 本机常见视频目录（只读列出，不递归进系统目录）
        #    顺序有讲究：~/WorkBuddy 先扫，~/Downloads 放最后。实测这台机器
        #    ~/Downloads 只有 80 个条目却 `ls` 5 秒跑不完（失效挂载点/休眠外接盘），
        #    放最后最多损失它自己，不会连带把已经扫到的候选一起拖没。
        home = os.path.expanduser("~")
        for root, patterns in (
            (os.path.join(home, "WorkBuddy"), ("*/*.mp4", "*/*.mov", "*/*.mkv", "*/*/*.mp4", "*/*/*.mov")),
            (os.path.join(home, "Downloads"), ("*.mp4", "*.mov", "*.mkv", "*.webm", "*.avi", "*.m4v")),
        ):
            if not os.path.isdir(root):
                continue
            # 卡过一次的目录 10 分钟内直接跳过，不然每次「找素材」都要为它白等预算。
            if _SCAN_COOL.get(root, 0) > time.time():
                continue
            for pat in patterns:
                for path in glob.glob(os.path.join(root, pat)):
                    path = os.path.realpath(path)
                    path_key = str(path)
                    if path_key in seen or not os.path.isfile(path):
                        continue
                    try:
                        size = os.path.getsize(path)
                    except OSError:
                        continue
                    if size < 5 * 1024 * 1024:
                        continue
                    seen.add(path_key)
                    cands.append((path, os.path.splitext(os.path.basename(path))[0], size))

        # ③ 用户显式指定的文件夹：递归扫描其中的视频。
        #    用户亲手选定了目录，就把它里面的视频全列出来 —— 下面评分循环用
        #    folder_paths 让它们绕过「名字要含人物/段标题关键词」的过滤，
        #    否则选了文件夹却只看到一两条（甚至一条都没有），等于没实现。
        folder = (payload.folder or "").strip()
        folder_paths = set()
        if folder and os.path.isdir(folder):
            _vidext = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")
            for dirpath, dirnames, filenames in os.walk(folder):
                # 别钻进隐藏目录 / 依赖目录，避免把资源包里的示例片也扫进来
                dirnames[:] = [d for d in dirnames if not d.startswith(".")
                               and d not in ("node_modules", "venv", ".venv")]
                for fn in filenames:
                    if not fn.lower().endswith(_vidext):
                        continue
                    fp = os.path.realpath(os.path.join(dirpath, fn))
                    fk = str(fp)
                    if fk in seen or not os.path.isfile(fp):
                        continue
                    try:
                        fsz = os.path.getsize(fp)
                    except OSError:
                        continue
                    if fsz < 5 * 1024 * 1024:
                        continue
                    seen.add(fk)
                    folder_paths.add(fk)
                    cands.append((fp, os.path.splitext(fn)[0], fsz))

        # 同一素材可能被下载过多次（每次 /api/download 建一个独立任务目录），
        # 候选里会出现三四条一模一样的条目。按「文件名 + 大小」归并，只留最新那份。
        _uniq: dict = {}
        for path, label, size in cands:
            _k = (os.path.basename(str(path)), size)
            try:
                _mt = os.path.getmtime(str(path))
            except OSError:
                _mt = 0.0
            _prev = _uniq.get(_k)
            if _prev is None or _mt > _prev[0]:
                _uniq[_k] = (_mt, path, label, size)
        cands = [(p, l, sz) for _mt, p, l, sz in _uniq.values()]

        scored = []
        _fresh_n = 0
        for path, label, size in cands:
            # path 可能是 pathlib.Path（媒体库 _resolve_safe 返回 PosixPath），
            # 字符串 `in Path` 会抛 TypeError: argument of type 'PosixPath' is not iterable。
            # 实测本机媒体库有命中候选时必触发，故统一转 str 再做包含判断。
            path_s = str(path)
            # 自己刚渲染出来的「…解说完成.mp4」不是画面素材，别当参考片推荐（循环套娃）
            if "解说完成" in label or (os.sep + "output" + os.sep) in path_s:
                continue
            text = label + " " + os.path.basename(path_s)
            matched = [k for k in keywords if k and k in text]
            # 用户显式选的文件夹：里面的视频全都要，不按关键词过滤。
            # 否则常见的「第01集.mp4 / VID_2024.mp4」名字不含人物名会被全滤掉，
            # 用户明明选了目录却一条都看不到 —— 这正是他要的功能。
            _in_folder = path_s in folder_paths
            if _in_folder:
                matched = matched or ["指定文件夹"]
            _fresh = False
            if not matched:
                # 🔴 local_only 是「刚下载完刷新」用的：在线素材落地后文件名是
                #    「空镜 · 刀剑(sword)」这种，和人物名/段标题一个词都对不上，
                #    按原逻辑会被直接过滤 —— 用户刚点的素材反而识别不到。
                #    这里按「最近 30 分钟内修改」把它收进来（名字匹配照旧优先）。
                if payload.local_only and _fresh_n < 3:
                    try:
                        _age = time.time() - os.path.getmtime(path_s)
                    except OSError:
                        _age = 1e9
                    # 10 分钟 + 最多 3 条：既让刚下载的露头，又不会把半小时前
                    # 剪的其他片子全塞进来（实测放宽到 30 分钟时，8 个候选里
                    # 7 个都是无关旧素材，反而把真正的目标淹掉了）。
                    if _age > 600:
                        continue
                    matched = ["刚下载"]
                    _fresh = True
                    _fresh_n += 1
                else:
                    continue
            score = len(matched) * 10 + (25 if name in text else 0)
            if _fresh:
                score += 40   # 刚下载的排最前面，用户一眼就看到
            if _in_folder:
                score += 60   # 用户亲自选的文件夹排最前，别被默认目录的候选挤下去
            score += min(10, size // (50 * 1024 * 1024))
            scored.append((score, matched, path, label, size))
        scored.sort(key=lambda x: -x[0])

        out = []
        for score, matched, path, label, size in (scored[:200] if folder else scored[:30]):
            try:
                dur = float(app._probe_video_duration(path) or 0.0)
            except Exception:
                dur = 0.0
            if dur <= 0:
                continue
            out.append({
                # 🔴 必须是当前这一条的 path，不能复用上面那个循环里的 path_s：
                #    循环结束后 path_s 停在最后一条上，会让所有候选共用同一条路径
                #    （实测标题是「空镜 · 刀剑(sword)_t2」、path 却是另一个 webm），
                #    前端因此出现「重复条目」、点了也打开错文件。
                "path": str(path), "title": label, "duration": round(dur, 1),
                "size": size, "score": score,
                "matched": matched[:5],
                "fits": dur >= need * 0.9,
                # 本机文件没有标题来源，只能靠文件名 + 时长判：`P11 xxx.mp4`、
                # 「第 3 集」、「全集」或 ≥15 分钟，都当整集长片，排到干净素材后面。
                "longform": _is_longform(label, dur),
                "need_seconds": round(need),
                "from_folder": str(path) in folder_paths,
            })
            # 指定文件夹时全列（2026-12-14 用户「整部剧」，42 集必须一期不落），
            # 默认目录仍只列 8 条；上限 200 防病态目录把界面撑爆。
            if len(out) >= (200 if folder else 8):
                break
        # 排序：先按「是不是整集长片」再按「画面够不够」。
        # 反过来排会把 25 分钟的 P11（fits=True）顶到最前，而 20 秒空镜
        # （fits=False，出片会被 400 拦）沉底 —— 用户一眼看到的就是错片。
        out.sort(key=lambda x: (x.get("longform", False), not x["fits"], -x["score"]))
        _scan_box["cands"] = cands
        _scan_box["out"] = out

    _scan_th = threading.Thread(target=_scan_local, daemon=True)
    _scan_th.start()
    # 用户显式选的文件夹（常是外置盘上十几集/整部剧）要遍历+逐个 ffprobe，
    # 4 秒不够；实测 42 集外置盘逐个 ffprobe 约 6~10 秒，给 30 秒留足余量。
    _scan_th.join(30.0 if (payload.folder or "").strip() else 4.0)
    if _scan_th.is_alive():
        # 扫不完基本就是卡在某个坏目录（实测 ~/Downloads），记 10 分钟冷却，
        # 别让后面每次点「找素材」都再等一遍。
        _SCAN_COOL[os.path.join(os.path.expanduser("~"), "Downloads")] = time.time() + 600
    cands = _scan_box.get("cands", []) or []
    out = _scan_box.get("out", []) or []

    # ② 本机没合适的就联网找：B 站公开搜索接口（实测可直连，HTML 搜索页有验证码，
    #    但 x/web-interface/wbi/search/type 带 UA + Referer 能正常返回 JSON）。
    #    🔴 2026-12-11 修正：原来搜「{name} 历史 解说」，搜出来全是别人做好的解说二创
    #    （一口气看完/深度解读/抽象皇帝志…），拿去当参考画面自带别人的字幕与观点，
    #    和自己的文案严重对不上。改为优先搜「空镜/4K/古迹/影视剧片段」这类干净画面，
    #    二创候选打上 derivative 标记并默认排在最后，只在干净候选不足时才补充。
    #    这里只列候选、不自动下载：下载走应用已有的 /api/download，用户自己挑。
    # 二创标题特征：命中即说明这是别人已经解说/剪辑过的成品，不适合当参考画面。
    _DERIVATIVE_WORDS = (
        "解说", "解读", "一口气", "看完", "盘点", "深度", "抽象皇帝", "说历史",
        "讲历史", "history", "reaction", "吐槽", "杂谈", "闲聊", "分析", "详解",
        "rap", "电影解说", "影视解说", "三分钟", "十分钟", "万字", "大白话",
        "王者荣耀", "台词", "配音", "填词", "混剪", "燃向", "短视频",
    )
    # 原始素材来源（2026-12-12，用户「素材尽量优先找没有经过二次加工的」）：
    # Mixkit / Pexels / Pixabay 是正版空镜库，画面本身**没有二次加工** ——
    # 不带原字幕、不带 UP 主水印、不带别人的解说配音，直接铺在旁白下最干净。
    # 百度是聚合入口（落到 B站/爱奇艺/好看等），B站是二创高发地（整集解说、
    # 带字幕带水印），两者只当「原始素材不够」时的补充，不能占主力坑位。
    # 名单与配额统一放在 story_filters（ORIGINAL_SOURCES / rotate_candidates），
    # 那里能脱离 app 单测；这里每个候选只负责打上 original 标记。
    # 优先搜干净画面；人物关联词里挑适合当空镜的词（地点/朝代），不含"解说"。
    _scene_hints = [k for k in _FIGURE_HINTS.get(name, []) if k]
    queries = [
        "%s 空镜素材" % name,
        "%s 4K 空镜" % (name),
    ]
    # 关联朝代/地点/题材的空镜（如「明朝 4K 空镜」「明孝陵 空镜」），最干净。
    for h in _scene_hints[:4]:
        queries.append("%s 空镜" % h)
    queries.append("%s 电视剧 片段" % name)  # 正版剧集画面，兜底
    # 去重保序
    _seen_q, _uniq_q = set(), []
    for _q in queries:
        if _q not in _seen_q:
            _seen_q.add(_q)
            _uniq_q.append(_q)
    queries = _uniq_q

    query = queries[0]
    online, online_error, errors = [], "", []
    # 相关性判定：只认人物名 + 该人物的专属关联词/地点（如 明孝陵/洪武/明朝）。
    # 不能用「历史/皇帝/空镜/素材」这类通用词——实测会放进「毛泽东主席空镜」
    # 「保加利亚航拍」等无关的通用素材。
    _stop = {"历史", "解说", "王朝", "皇帝", "古代", "史记", "通史",
             "空镜", "素材", "片段", "电视剧", "影视", "超清", "高清"}
    strong = {name} | {k for k in _FIGURE_HINTS.get(name, []) if k not in _stop}

    def _relevant(t: str) -> bool:
        return any(k in t for k in strong if len(k) >= 2)

    def _is_derivative(t: str) -> bool:
        tl = t.lower()
        return any(w in tl for w in _DERIVATIVE_WORDS)

    # ---------- ① 百度聚合搜索（视频入口 + 移动 UA）：一次返回 B站/爱奇艺/AcFun/好看 等多网站 ----------
    # 实测：m.baidu.com/s 与桌面 www 搜索都会触发「安全验证码」；
    # 而 www.baidu.com/s?...&tn=baiduvideo + iPhone UA 稳定返回 90 万+字节、30+ 链接、无验证码。
    # 百度 HTML 结构多变，只取最稳的 `"url":"..."` 与 `mu` 字段里的真实视频链接，
    # 再用应用已有的 platforms.parse_source 识别平台；解析不到就静默跳过（降级 B 站）。
    _official_platform_keys = {p.key for p in platforms.SUPPORTED_PLATFORMS}

    def _baidu_search(q: str) -> list:
        burl = "https://www.baidu.com/s?wd=" + urllib.parse.quote(q) + "&tn=baiduvideo"
        breq = urllib.request.Request(burl, headers={
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) "
                          "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/15.0 Mobile/15E148 Safari/604.1",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        with urllib.request.urlopen(breq, timeout=10) as resp:
            body = resp.read().decode("utf-8", "ignore")
        if "安全验证码" in body or "wappass" in body:
            return []
        # 标题（h3）与链接在百度页面里是**两处独立排布**的：h3 在结果卡片头部，
        # 真实链接在后面的 JSON 字段里。原来按数组下标 titles[idx] 配对，实测
        # 10 个 h3 对 33 个 url 完全错位（出现过「哔哩哔哩标题 + 抖音链接」）。
        # 改为「取该链接之前最近的一个 h3」，并在距离过远时不认（避免张冠李戴）。
        h3_hits = []
        for m in re.finditer(r"<h3[^>]*>(.*?)</h3>", body, re.S):
            txt = re.sub(r"<[^>]+>", "", m.group(1)).replace("\xa0", " ")
            txt = re.sub(r"\s+", " ", ihtml.unescape(txt)).strip()
            if txt:
                h3_hits.append((m.start(), txt))
        url_hits = [(m.start(), m.group(1))
                    for m in re.finditer(r'"(?:url|mu)":"(https?://[^"]+)"', body)]
        results = []
        for pos, raw in url_hits:
            u = ihtml.unescape(raw)
            if not u.startswith(("http://", "https://")):
                continue
            try:
                _, plat = platforms.parse_source(u)
            except Exception:
                continue
            if plat is None or plat.key not in _official_platform_keys:
                continue  # 过滤掉起点中文网/百度图片等通用兜底站，只要真正的视频平台
            title, title_pos = "", -1
            for tpos, ttext in h3_hits:
                if tpos >= pos:
                    break
                title, title_pos = ttext, tpos
            if title_pos < 0 or pos - title_pos > 25000:
                title = ""
            title = re.sub(r"(百度图片|大家还在搜|相关搜索|百度搜索|扫码下载百度App)$",
                           "", title).strip()
            if not title or len(title) < 4:
                title = "%s视频" % plat.name
            results.append((u, plat, title))
        return results

    # ---------- ② Mixkit 正版免费空镜（无需 key）：JSON-LD 里直接给 name + contentUrl ----------
    # 实测：mixkit.co/free-stock-video/<英文词>/ 页面含 {"@type":"VideoObject", "name":...,
    # "contentUrl":"https://assets.mixkit.co/videos/<id>/<id>-720.mp4"}，直链实测 HTTP 200
    # 且 Content-Type=video/mp4，可下载。是真正无解说、无版权风险的干净画面。
    def _mixkit_search(q: str) -> list:
        murl = "https://mixkit.co/free-stock-video/" + urllib.parse.quote(q) + "/"
        mreq = urllib.request.Request(murl, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        })
        with urllib.request.urlopen(mreq, timeout=10) as resp:
            body = resp.read().decode("utf-8", "ignore")
        results = []
        # 按 "@type":"VideoObject" 分段（非贪婪会在嵌套 publisher 的 } 处截断，故用 split）。
        # 每段取 name 与 contentUrl（720p）。实测每段 5 个、约 4 个能拿到直链。
        for seg in body.split('"@type":"VideoObject"')[1:]:
            seg = seg[:1200]
            nm = re.search(r'"name":"([^"]+)"', seg)
            cu = re.search(r'"contentUrl":"(https://assets\.mixkit\.co/videos/[^"]+720\.mp4)"', seg)
            if not (nm and cu):
                continue
            results.append((cu.group(1), nm.group(1)))
        return results

    def _bili_search(q: str) -> list:
        url = ("https://api.bilibili.com/x/web-interface/wbi/search/type?search_type=video&page=1&keyword="
               + urllib.parse.quote(q))
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36",
            "Referer": "https://www.bilibili.com/",
        })
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("code") != 0:
            return []
        return [r for r in ((data.get("data") or {}).get("result") or [])
                if r.get("type") == "video" and r.get("bvid")]

    # 🔴 2026-12-17 根治「有一条短素材就整段跳过联网」：原来 `if not out` 只要本机
    #    扫到任意一条候选（哪怕只有 72.9 秒、远不够 need≈123 秒），联网搜索就整个跳过，
    #    用户看到「网上也没找到」其实是网络源根本没启动。改为按本机**干净候选总时长**判断：
    #    非整集(longform)、非二创(derivative)的时长累加，够 need 才跳过联网；不够就补网搜。
    #    指定文件夹/folder 模式 42 集总时长远超 need ⇒ 自动不联网，行为不变。
    _have = sum(float(c.get("duration") or 0) for c in out
                if not c.get("longform") and not c.get("derivative"))
    if _have < need and not payload.local_only:
        seen_url = set()
        # ⓪ Pexels / Pixabay 免 key 空镜：要开真实浏览器，单次约 10 秒，
        #    所以先起线程跟下面的 Mixkit/百度/B站并行跑，最后统一收集，
        #    否则接口会被拖成「10 秒 + 10 秒」两倍等待。
        _stock_box: dict = {}
        _stock_threads = []
        _stock_t0 = time.time()

        def _stock_worker(site: str, word: str) -> None:
            key = (site, word)
            hit = _STOCK_CACHE.get(key)
            if hit and time.time() - hit[0] < _STOCK_TTL:
                _stock_box[site] = (word, hit[1])
                return
            if _STOCK_COOL.get(site, 0) > time.time():
                _stock_box[site] = (word, [])
                _STOCK_LAST[site] = "cool"
                return
            try:
                links = _cdp_grab(_STOCK_URL[site] % urllib.parse.quote(word),
                                  _STOCK_JS[site], site)
                # 偶发失败基本都是 Cloudflare 挑战没在时限内通过（实测同一词
                # 前一次 0 条、下一次 5.7 秒就 100 条）。失败时 profile 已被清掉，
                # 所以只要预算还够就立刻用干净 profile 再试一次，别让用户等 15 分钟冷却。
                if not links and time.time() - _stock_t0 < 7.0:
                    links = _cdp_grab(_STOCK_URL[site] % urllib.parse.quote(word),
                                      _STOCK_JS[site], site,
                                      deadline=max(5.0, 12.0 - (time.time() - _stock_t0)))
            except Exception as exc:
                errors.append("%s:%s" % (site, str(exc)[:40]))
                _STOCK_LAST[site] = "exc:%s" % str(exc)[:60]
                links = []
            if links:
                _STOCK_CACHE[key] = (time.time(), links)
                _STOCK_COOL.pop(site, None)
            else:
                _STOCK_LAST[site] = "empty(%s)" % word
                _STOCK_COOL[site] = time.time() + _STOCK_COOL_SEC
            # 诊断：把每个源的真实结果打进日志。之前这些异常被静默吞掉，
            # 打包版里 Pixabay 一直拿不到东西却查不出原因（源码环境同样代码却正常）。
            _log.warning("[materials] %s word=%s -> %d 条 %.1fs (累计 %.1fs)",
                         site, word, len(links), time.time() - _stock_t0,
                         time.time() - _stock_t0)
            _stock_box[site] = (word, links)

        _stock_words = list(_MIXKIT_HINTS.get(name, _MIXKIT_GENERIC) or _MIXKIT_GENERIC)
        for _i, _site in enumerate(("pexels", "pixabay")):
            _w = _stock_words[_i % len(_stock_words)]
            _t = threading.Thread(target=_stock_worker, args=(_site, _w), daemon=True)
            _t.start()
            _stock_threads.append(_t)

        # ① Mixkit 干净空镜优先：中文人物映射成英文场景词，拿到即可直接当参考画面。
        #    每家最终由下面的「轮流取」分配 2 个坑，这里多备几个防止被噪声词筛掉。
        #    并过滤 "Lion king / king cookies" 之类词面命中但语义无关的画面。
        _mixkit_noise = ("cookie", "lion", "chess", "toy", "cartoon", "animation",
                         "cake", "kid", "child", "baby", "dog", "cat ", "flower",
                         "statue of liberty", "gallery", "photography", "boxing",
                         "boxer", "flag ", "waving in the wind", "highway", "traffic")
        mq = _MIXKIT_HINTS.get(name, _MIXKIT_GENERIC)
        mixkit_n = 0
        # 三家 HTTP 源（Mixkit / 百度 / B 站）也并行预取。
        # 实测串行时会互相叠加：Mixkit 偶尔单次就吃掉 10 秒超时，百度 5~8 秒，
        # B 站要跑好几个查询词，加起来能到 26 秒；并行后总耗时取最慢那家，
        # 而且任何一家变慢/超时都不再拖累其他源。
        _pre: dict = {}

        def _prefetch_many(prefix: str, fn, args) -> None:
            """一个源一个线程、源内按顺序跑，避免同一站点被并发打爆。"""
            for _i, _a in enumerate(args):
                try:
                    _pre[(prefix, _i)] = fn(_a) or []
                except Exception as exc:
                    errors.append("%s:%s" % (prefix, str(exc)[:40]))
                    _STOCK_LAST[prefix] = "exc:%s" % str(exc)[:60]
                    _pre[(prefix, _i)] = []

        # 🔴 每源只开一个线程：实测一口气起 9 个 HTTP 线程 + 2 个浏览器线程后，
        # Cloudflare 挑战因为抢不到 CPU 全部超时，Pexels/Pixabay/百度同时归零。
        _pre_threads = [
            threading.Thread(target=_prefetch_many, args=("mixkit", _mixkit_search, list(mq)[:2]), daemon=True),
            threading.Thread(target=_prefetch_many, args=("baidu", _baidu_search, queries[:2]), daemon=True),
            threading.Thread(target=_prefetch_many, args=("bili", _bili_search, queries[:3]), daemon=True),
        ]
        for _t in _pre_threads:
            _t.start()
        # 统一等一轮：两家浏览器空镜 + 三家 HTTP 源，总时限 15 秒，慢的直接放弃。
        _all_deadline = _stock_t0 + 12.0
        _all_threads = _pre_threads + _stock_threads
        # 不能用「按顺序 join(剩余时间)」：百度单次可能要 30 秒以上，一旦它先被 join，
        # 会把整段预算吃光，后面明明 8 秒就抓完的 Pexels 反而被丢掉。
        # 改成每 0.2 秒轮询一遍，谁先完成谁先算数，慢的到点就放弃。
        while time.time() < _all_deadline:
            if not any(_t.is_alive() for _t in _all_threads):
                break
            for _t in _all_threads:
                _t.join(0.2)

        for _qi, q in enumerate(mq):
            if mixkit_n >= 3:
                break
            try:
                for u, title in (_pre.get(("mixkit", _qi)) or []):
                    if mixkit_n >= 3:
                        break
                    tl = title.lower()
                    if any(w in tl for w in _mixkit_noise):
                        continue
                    if u in seen_url:
                        continue
                    seen_url.add(u)
                    online.append({
                        "title": "空镜·" + title, "author": "Mixkit",
                        "url": u, "platform": "mixkit", "source": "mixkit",
                        "duration": 0, "fits": True, "derivative": False,
                        "longform": False, "original": True,
                    })
                    mixkit_n += 1
            except Exception as exc:
                errors.append("Mixkit:%s" % str(exc)[:40])
                continue
        # ② 百度聚合：用前 2 个干净查询词，直接拿各网站视频链接。
        #    每源最终只留 2 个坑，所以拿够 3 个就停手——百度单次请求偶尔要 5~8 秒，
        #    跑满查询词只会让用户多等好几秒，换不来更多展示位。
        _baidu_n = 0
        for _qi, q in enumerate(queries[:2]):
            if _baidu_n >= 3:
                break
            baidu_rows = _pre.get(("baidu", _qi)) or []  # 失败即空，静默降级到 B 站
            # 百度结果里夹带游戏皮肤/广告等噪声，明确屏蔽。
            _ad_words = ("皮肤", "首发", "爆料", "手游", "游戏", "上新", "限时", "礼包", "攻略")
            for u, plat, title in baidu_rows:
                if u in seen_url:
                    continue
                if not _relevant(title) and not _relevant(u):
                    continue
                if _is_derivative(title):
                    continue
                if any(w in title for w in _ad_words):
                    continue
                seen_url.add(u)
                online.append({
                    "title": title, "author": plat.name,
                    "url": u, "platform": plat.key, "source": "baidu",
                    "duration": 0, "fits": True, "derivative": False,
                    "longform": _is_longform(title), "original": False,
                })
                _baidu_n += 1
                if _baidu_n >= 3:
                    break
        # ② B 站空镜补充（永远执行，既是来源之一，也是百度失败时的兜底）。
        # 同样只留 2 个坑，拿够 3 个就停，不再把 8 个查询词全跑一遍。
        _bili_n = 0
        for _qi, q in enumerate(queries):
            if _bili_n >= 3:
                break
            rows = _pre.get(("bili", _qi)) or []
            for r0 in rows:
                bvid = r0["bvid"]
                u = "https://www.bilibili.com/video/" + bvid
                if u in seen_url:
                    continue
                t = re.sub(r"<[^>]+>", "", str(r0.get("title") or ""))
                if not _relevant(t):
                    continue
                ds = str(r0.get("duration") or "0:0").split(":")
                try:
                    sec = 0.0
                    for part in ds:
                        sec = sec * 60 + float(part)
                except ValueError:
                    sec = 0.0
                seen_url.add(u)
                online.append({
                    "title": t, "author": str(r0.get("author") or ""),
                    "bvid": bvid, "url": u, "platform": "bilibili", "source": "bilibili",
                    "duration": round(sec, 1), "fits": sec >= need * 0.9,
                    "derivative": _is_derivative(t),
                    "longform": _is_longform(t, sec), "original": False,
                })
                _bili_n += 1
                if _bili_n >= 3:
                    break

        # ③ 收 Pexels / Pixabay 并行结果：各限 2 个。
        #    这里不再 join：上面统一等那一轮已经等过了，再等一次只会把超时预算
        #    往后拖（实测多等 1 秒以上），没跑完的线程就让它下次再说。
        for _site, _cap in (("pexels", 2), ("pixabay", 2)):
            _got = _stock_box.get(_site)
            if not _got:
                continue
            _word, _links = _got
            if not _links:
                continue
            if _site == "pexels":
                _picked = [(u, u) for u in _pexels_pick(_links)]
            else:
                _picked = _pixabay_pick(_links)
            _n = 0
            for _u, _fallback in _picked:
                if _n >= _cap:
                    break
                if _u in seen_url:
                    continue
                # Pixabay 的高清档是改写出来的，探测一次；失败退回页面自带的 _tiny。
                if _site == "pixabay" and _u != _fallback and not _url_alive(_u):
                    _u = _fallback or ""
                    if not _u:
                        continue
                if _u in seen_url:
                    continue
                seen_url.add(_u)
                _cn = _WORD_CN.get(_word, "")
                online.append({
                    "title": "空镜 · %s" % (("%s(%s)" % (_cn, _word)) if _cn else _word),
                    "author": "Pexels" if _site == "pexels" else "Pixabay",
                    "url": _u, "platform": _site, "source": _site,
                    "duration": 0, "fits": True, "derivative": False,
                    "longform": False, "original": True,
                })
                _n += 1
    # 干净画面优先，其次按时长短优先；百度候选时长未知(0)排在已知短片之后但不靠最后。
    # 2026-12-12：长片/整集（longform）夹在 derivative 与「画面不足」之间——
    # 它能出片，但一条整集均分给多段旁白必然错位，只能当兜底，不能排在空镜前面。
    # 同一档内再让「无二次加工」（original）排前面：空镜库的画面是纯画面，
    # 拿来当讲史底图不需要擦字幕、不用躲水印，成片观感最接近纪录片。
    online.sort(key=lambda x: (x.get("derivative", False), x.get("longform", False),
                               not x.get("original", False),
                               not x.get("fits"), x.get("duration") or 0))
    clean = [x for x in online if not x.get("derivative")]
    if len(clean) >= 4:
        online = clean
    # 🔴 各源轮流取，最多 10 个；原始素材（空镜库）优先占坑，中文站只补位。
    # 配额与轮转规则抽在 story_filters.rotate_candidates（可脱 app 单测），
    # 这里只传候选列表 —— 原来这段内联代码改一次配额就得靠人肉验，改错过一次。
    online = rotate_candidates(online, 10)
    # 静默降级：只要还有候选，就不把内部错误暴露给用户（用户选「静默降级到B站」）。
    if online:
        online_error = ""

    return {
        "candidates": out,
        "online": online,
        "online_error": online_error,
        "keywords": sorted(keywords)[:20],
        "query": query,
        "queries": queries,
        "need_seconds": round(need),
        "scanned": len(cands),
    }


@router.post("/api/story/render")
def story_render(payload: StoryRenderRequest, request: Request = None) -> dict:
    """定稿出片：把审核后的文稿变成解说管线能吃的 script.json，交给现成引擎渲染。

    不重写 TTS / 字幕 / 合成 —— 复用 commentary-pipeline 的 `--edit-only` 分支：
    它跳过转写和 LLM 写稿，直接拿我们的 narration 配音、上字幕、切画面出片。
    每个段落均分参考视频的一段画面；旁白比画面长时管线会定格最后一帧（管线既有行为）。

    返回的 job_id 用现有 `GET /api/commentary/{job_id}` 轮询进度与成片路径，
    所以进度、步骤、解说历史天然复用，不需要再建一套。
    """
    _inject_tuning_token()
    if not getattr(app, "COMMENTARY_ENABLED", False):
        raise app.HTTPException(status_code=503, detail="该实例未启用解说/出片功能")
    name = (payload.name or "").strip()
    if not name:
        raise app.HTTPException(status_code=400, detail="缺少人物名字，无法定位文稿")
    video = (payload.video or "").strip()
    # 多素材（2026-12-12）：把 video 和 videos 合起来去重，只留真实存在且格式支持的。
    # 前端会把「已下载到本机」里所有干净素材都传上来；一条都没有时退回单条老路。
    _ok_ext = {".mp4", ".mkv", ".mov", ".webm", ".avi"}
    vids: list = []
    for _v in ([video] + list(payload.videos or [])):
        _v = (_v or "").strip()
        if not _v or not os.path.isfile(_v):
            continue
        # 🔴 2026-12-14：外置盘（/Volumes）常见 macOS AppleDouble 垃圾 `._xxx.mp4`，
        #    它们是 0 字节占位，ffprobe 读不到时长会让整个出片报「读不到素材时长」。
        #    必须在建 vids 下标前剔掉，否则后面 plan 的 vidx 会错位。
        if os.path.basename(_v).startswith("._"):
            continue
        if os.path.splitext(_v)[1].lower() not in _ok_ext:
            continue
        if _v not in vids:
            vids.append(_v)
    if not vids:
        raise app.HTTPException(
            status_code=400,
            detail="请至少选一段视频主素材；图片只能作为强调画面插几秒，不能单独出片")
    # 2026-12-17 用户「所有能用的素材都不要限制，但题材要相同」：
    # 前端已把整部剧 + 本机候选 + 已下载素材 + 手动视频全量合并过来，这里再兜一道
    # 题材过滤：真人主片混进来的动漫视频一律剔掉。静态图片不在这里，单独转强调片段。
    vids = filter_consistent_videos(vids)
    if not vids:
        raise app.HTTPException(status_code=400, detail="没有与主素材题材一致的视频素材")
    # 🔴 2026-12-15 整部剧兜底：前端常只挑到整部剧的第 1 集（46 分钟），
    # 旁白 48 分钟就报「还差 103 秒」，可同目录 42 集有 32 小时。
    # 只要命名像「第N集」，就把同目录整部剧拉进来，与预读入口用同一函数，
    # 保证两边素材顺序一致、预读 plan 的 vidx 下标不错位。
    vids = _expand_series_from_dir(vids)
    # 强调图片转成 3 秒定格片段后**追加在动态素材之后**：路径由源图指纹决定，
    # 预读与出片两次调用得到同一路径 ⇒ vids_hash / plan 的 vidx 不漂移。
    try:
        for clip in ensure_image_clips(payload.images, app.FFMPEG_BIN):
            if clip not in vids:
                vids.append(clip)
    except Exception as e:  # noqa: BLE001 - 图片失败只跳过强调，不让主片出不了片
        _log.warning("[story] 强调图片转换失败，已跳过：%s", e)
    video = vids[0]

    episode = max(1, min(int(payload.episode or 1), 12))
    safe = _story_safe_name(name)
    draft = os.path.join(STORY_ROOT, safe, "draft_ep%s.json" % episode)
    if not os.path.isfile(draft):
        raise app.HTTPException(status_code=404, detail="找不到这一集文稿，请先创作并保存")
    try:
        with open(draft, encoding="utf-8") as fh:
            data = json.load(fh) or {}
    except Exception as e:
        raise app.HTTPException(status_code=500, detail="读取文稿失败：%s" % e)
    paras = [str(p).strip() for p in (data.get("paragraphs") or []) if str(p).strip()]
    if not paras:
        raise app.HTTPException(status_code=400, detail="文稿是空的，没有可出片的内容")
    limit = max(0, int(payload.limit or 0))
    if limit:
        paras = paras[:min(limit, len(paras))]

    dur = float(app._probe_video_duration(video) or 0.0)
    if dur <= 0:
        raise app.HTTPException(status_code=400, detail="读不到参考视频时长（ffprobe 探测失败）")
    # 前置闸门：中文旁白实测约 5 字/秒（51 字 → 10.4s）。视频装不下就会在渲染末尾
    # 被管线整段跳过（「超出片尾余量」），用户白等一场还拿不到片。这里提前说清楚。
    need = sum(len(re.sub(r"\s+", "", p)) for p in paras) / 5.0

    # 🔴 2026-12-17（1.1.84）：同人物同集防重。此前一次点击若被 WebKit/bridge 判超时，
    #    用户再点就会在后端并排再起一条「读画面 + 拼素材带 + 渲染」，实测连点叠出 9 个
    #    素材带拼接进程。只要同一 (人物, 集数) 还有任务在准备/渲染，就返回同一个 job_id
    #    让前端接着轮询，不再新起任务。
    _active_key = "%s|%d" % (safe, episode)
    _old_id = ""
    _old = None
    with app._commentary_lock:
        _old_id = _STORY_ACTIVE.get(_active_key) or ""
        _old = app.commentary_jobs.get(_old_id) if _old_id else None
        _old_alive = bool(
            _old and _old.get("status") in ("preparing", "running")
            and (time.time() - float(_old.get("started_at") or _old.get("prep_started_at") or 0)) < 4 * 3600
        )
        if not _old_alive and _old_id:
            _STORY_ACTIVE.pop(_active_key, None)
            _old_id = ""
    if _old_alive:
        _log.warning("[story] 同一集已有任务在跑，复用 job_id=%s（%s 第%d集）",
                     _old_id, name, episode)
        _old_story = _old.get("story") or {}
        return {"job_id": _old_id, "status": _old.get("status") or "running",
                "reused": True,
                "paragraphs": int(_old_story.get("paragraphs") or len(paras)),
                "video_duration": round(float(_old_story.get("video_duration") or dur), 1),
                "script_path": _old_story.get("script_path") or "",
                "vision": _old_story.get("vision") or {}}

    # 积分门禁：只读校验余额（不足 402，不让用户白等几分钟准备素材），
    # 账单随 job 落库，由 app._commentary_charge_on_success 在成片产出成功后真扣。
    _bill = _story_precheck(request, "story_render", min(dur, need))

    job_id = app.uuid.uuid4().hex[:12]
    title = (data.get("title") or ("%s 第%d集" % (name, episode))).strip()
    voice = (payload.voice or "").strip() or app.COMMENTARY_VOICE
    work = app._commentary_root("work")
    work.mkdir(parents=True, exist_ok=True)
    _dur_out = round(dur, 1)

    secs = data.get("sections") or []
    segments: list = []
    reel_path = ""
    durs: list = []
    vision_plan = None
    vision_info: dict = {}
    # 原字幕羽化（2026-12-12，用户「配字幕时原字幕得羽化，参考解说模块」）：
    # 解说模块走的是「前端面板 → feather_opt JSON → _parse_feather_opt → VDL_FEATHER_*」，
    # 讲史没有那个面板，这里直接给同一套默认值 —— 解说模块「勾了逐段自适应」时
    # 下发的就是 {"mode":"fade","strength":1,"dynamic":true}，讲史照抄这个口径：
    # 擦除几何逐段探测，没原字幕的段不擦（空镜库素材本来就干净，不会被无故糊一条）。
    # 前端要覆盖（换 mode / 手动带位置）就传 feather，走同一个解析器，不另开一套。
    feather_opt = (payload.feather or "").strip()
    if not feather_opt:
        feather_opt = json.dumps({"mode": "fade", "dynamic": True})

    # 🔴 2026-12-17（1.1.84，用户「提交失败：被 WebKit 拦截」）：提交异步化。
    #    以前「读懂画面选帧 + 拼几十条素材的素材带 + 写 script.json」全在请求里同步做，
    #    动辄好几分钟：前端 WebKit/bridge 先超时判成提交失败，用户再点一次后端又起一条
    #    （连点叠出 9 个素材带拼接）。现在先建 job 立刻返回 job_id，重活交给后台线程，
    #    前端继续用现有 /api/commentary/{job_id} 轮询；准备阶段的两个业务终态
    #    need_material / material_error 也随轮询结果回传（story_prep 字段）。
    with app._commentary_lock:
        _job = {
            "status": "preparing", "error": "", "output_path": "", "progress": [],
            "steps": [], "logs": [], "src_path": video, "title": title, "billing": _bill,
            "prep_started_at": time.time(),
            "story": {"name": name, "episode": episode, "paragraphs": len(paras),
                      "script_path": "", "video_duration": _dur_out,
                      "vision": {}},
        }
        app.commentary_jobs[job_id] = _job
        _steps = app._ensure_commentary_steps(_job)
        _steps[0]["status"] = "running"
        _steps[0]["detail"] = "正在准备素材（读懂画面 / 拼接素材带，约数分钟）"
        _steps[0]["updated_at"] = time.time()
        _STORY_ACTIVE[_active_key] = job_id

    def _story_prep_done(status: str, extra: dict) -> None:
        """准备阶段终态（need_material / material_error / failed）写回 job，供轮询读取。"""
        with app._commentary_lock:
            _jj = app.commentary_jobs.get(job_id)
            if _jj is None:
                return
            _jj["status"] = status
            _jj["story_prep"] = extra
            if status == "failed":
                _jj["error"] = str(extra.get("message") or "准备素材失败")[:800]
            for _s in (_jj.get("steps") or []):
                if _s.get("status") == "running":
                    _s["status"] = "error"
                    _s["detail"] = str(extra.get("message") or "")[:200]
                    _s["updated_at"] = time.time()
                    break

    def _story_prepare() -> None:
        """后台线程：读懂画面 → 拼素材带 → 写 script.json → 交给 _commentary_run 渲染。"""
        nonlocal dur, durs, video, vision_plan, vision_info, reel_path, feather_opt
        try:
            if payload.use_vision:
                durs = reel_durations(paras)
                if durs:
                    durs[-1] = durs[-1] * 1.15 + 0.5
                # 预读任务里已经配好了就直接用（整部剧几十上百段，自己重算要十几分钟）
                _vt = _VISION_TASKS.get((payload.vision_task or "").strip()) or {}
                _reuse = False
                _cur_vh = _vids_hash(vids)
                _plan_vh = str(_vt.get("vids_hash") or "")
                # 🔴 素材指纹必须一致才能复用：plan 的 vidx 是素材下标，补空镜/换素材后
                #    旧下标全错位。此前只比正文，导致补的素材被无视、缺口怎么补都不动。
                _material_same = bool(_plan_vh) and _plan_vh == _cur_vh
                # 片头片尾值变了 ⇒ 帧过滤集合变了 ⇒ 旧 plan 不能复用（否则用户改了不生效）。
                _edge_key = "%.1f/%.1f" % (float(payload.intro_sec or 0.0),
                                          float(payload.outro_sec or 0.0))
                _edge_same = str(_vt.get("edge_key") or "0.0/0.0") == _edge_key
                # 过滤算法升级（2026-12-17 主题曲MV自动剔除）⇒ 修复前算出的旧 plan 必须
                # 作废重算，否则用户以为改好了、其实还在复用带MV帧的旧计划。
                _filter_ver = "mv3"
                _filter_same = str(_vt.get("filter_ver") or "") == _filter_ver
                if (_vt.get("plan") and _vt.get("plan_hash") == _paras_hash(paras)
                        and _vt.get("durs") and _material_same and _edge_same and _filter_same):
                    if len(_vt.get("durs") or []) == len(paras):
                        vision_plan = [tuple(x) for x in _vt["plan"]]
                        vision_info = dict(_vt.get("plan_info") or {})
                        vision_info["reuse"] = "prepare"
                        durs = list(_vt["durs"])
                        _reuse = True
                        _log.warning("[story] 复用预读配画面：%d 段（%d 个画面点，素材指纹一致）",
                                     len(paras), len(vision_plan))
                elif _vt and not _material_same:
                    # 素材变了（尤其自动补了空镜）：不复用旧 plan，用完整素材列表重算，
                    # 新素材才会进入候选帧、缺口才真正消失。
                    _log.warning("[story] 素材集合变化（%s→%s，%d 条），重算配画面计划",
                                 _plan_vh or "无", _cur_vh, len(vids))
                if not _reuse:
                    vision_plan, vision_info = _plan_by_vision(
                        vids, paras, durs, payload.vision_interval,
                        out_path=str(work / ("story-%s.vision.json" % job_id)),
                        subject=name,
                        intro_sec=payload.intro_sec, outro_sec=payload.outro_sec)
                _log.warning("[story] 读懂画面：%s", json.dumps(
                    {k: v for k, v in (vision_info or {}).items() if k != "trace"},
                    ensure_ascii=False))
            # 多素材、读懂画面，或单条撑不满旁白 → 铺一条「素材带」。
            # 铺完之后管线拿到的是一条长度正好等于旁白总时长的视频，按段切画面天然对齐；
            # 单条本来就够长时不动它（省一次重编码，实测 25 分钟 1080p 要 1~2 分钟）。
            if vision_plan or len(vids) > 1 or need > dur * 0.95:
                if not durs:
                    durs = reel_durations(paras)
                    # 🔴 最后一段留余量：中文 TTS 实际比「5 字/秒」略慢。实测 3 段估算 31.0s、
                    #    实际配音 32.11s，按 31.0s 铺的素材带会把最后一句截掉 1.3 秒。
                    #    只给最后一段加（前面的段必须精确对齐，加余量会让画面晚切换）。
                    if durs:
                        durs[-1] = durs[-1] * 1.15 + 0.5
                try:
                    reel_path = _build_material_reel(
                        vids, durs, str(work / ("story-%s.reel.mp4" % job_id)), plan=vision_plan,
                        intro_sec=payload.intro_sec, outro_sec=payload.outro_sec)
                except InsufficientMaterial as e:
                    # 用户要求「素材不够就找」：不直接报错打发人，而是把缺口算清楚回给前端，
                    # 由前端自动去网上找素材补上、下完再重试出片（见 web/app.js autoFillMaterials）。
                    gap = max(0.0, e.need - e.have)
                    _log.warning("[story] 素材不足：现有 %.1fs / 需要 %.1fs / 缺口 %.1fs",
                                 e.have, e.need, gap)
                    _story_prep_done("need_material", {
                        "status": "need_material",
                        "need": round(e.need, 1),
                        "have": round(e.have, 1),
                        "gap": round(gap, 1),
                        # 空镜普遍 8~15 秒，按 10 秒估要补几条
                        "suggest": max(1, int(gap / 10.0) + 1),
                        "n_videos": len(vids),
                        # 🔴 说清「这次只用了几条素材」：曾有用户手握整部剧却被提示缺素材，
                        #    真相是只选进 1 条成片（画面索引也只读到那 1 条），不是素材总量不够。
                        "message": "这次只用了 %d 条素材、画面铺到 %.1f 秒，旁白要 %.1f 秒（还差 %.1f 秒）。"
                                   "请多选几段素材或下载空镜；只选一条成片是铺不满的。"
                                   % (len(vids), e.have, e.need, gap),
                    })
                    return
                except Exception as e:  # noqa: BLE001 — 拼不出来别把出片整个毁掉
                    _log.warning("[story] 素材带拼接失败，退回单条均分：%s", e)
                    reel_path = ""
                    # 🔴 2026-12-12 用户实测：点「开始出片」报「参考视频太短…请换更长的视频」，
                    #    可他明明已经下了素材。根因就是这里 —— 拼接抛了**别的**异常（不是
                    #    InsufficientMaterial），被静默吞掉后退回「单条均分」，紧接着被下面的
                    #    长度闸门拦成 400「视频太短」。用户看到的是句跟真实原因完全无关的话，
                    #    照它去换视频只会再撞一次。
                    #    素材本来就不够长时，退回单条必然失败，所以这里直接把真实原因回给前端。
                    if need > dur * 0.95:
                        _story_prep_done("material_error", {
                            "status": "material_error",
                            "message": "素材拼接失败：%s" % (str(e)[:200] or "未知原因"),
                            "need": round(need, 1), "have": round(dur, 1),
                        })
                        return

            if reel_path:
                video = reel_path
                # 2026-12-18：素材带在拼接时已把底部 150px 原字幕区裁掉并等比放大铺满
                # （reel_builder.REEL_CROP_BOTTOM_PX_1080），带里不再有原字幕 → 关闭羽化，
                # 绝不再探测/擦除（也就不会误糊画面或残留）；旁白字幕走无羽化默认底部落位。
                # 没走素材带的单条原生视频仍有原字幕，保持原 feather_opt 探测擦除不变。
                feather_opt = json.dumps({"mode": "off"})
                real = float(app._probe_video_duration(reel_path) or 0.0) or sum(durs)
                # 拼接每段有 ±0.05s 误差，按实际总长等比归一化，保证最后一段 end == 成片总长，
                # 否则管线末尾会「超出片尾余量」把最后几段旁白丢掉。
                k = real / max(1e-6, sum(durs))
                acc = 0.0
                for i, text in enumerate(paras):
                    d = durs[i] * k
                    seg = {"start": round(acc, 3), "end": round(acc + d, 3), "narration": text}
                    if i < len(secs) and isinstance(secs[i], str) and secs[i].strip():
                        seg["note"] = secs[i].strip()
                    segments.append(seg)
                    acc += d
                dur = real
                _log.warning("[story] 素材带就绪：%d 段 / %d 条素材 / %.1fs -> %s",
                             len(paras), len(vids), dur, reel_path)
            else:
                # 走到这里说明「单条素材本来就够长」（reel 分支没进，或拼接成功但为单条）。
                # 🔴 2026-12-12 起不再抛 400「参考视频太短」：素材不够是「缺素材」，不是
                #    「视频太短」—— 后者把人往「换更长的视频」上带，而真正该做的是补素材。
                #    统一回 need_material，由前端自动找素材补上再重试（与多素材分支同一套）。
                if need > dur * 0.95:
                    gap = max(0.0, need - dur)
                    _log.warning("[story] 单条素材不够：现有 %.1fs / 需要 %.1fs / 缺口 %.1fs",
                                 dur, need, gap)
                    _story_prep_done("need_material", {
                        "status": "need_material",
                        "need": round(need, 1), "have": round(dur, 1), "gap": round(gap, 1),
                        "suggest": max(1, int(gap / 10.0) + 1),
                        "n_videos": len(vids),
                        "message": "这次只用了 %d 条素材、画面铺到 %.1f 秒，旁白要 %.1f 秒（还差 %.1f 秒）。"
                                   "请多选几段素材或下载空镜；只选一条成片是铺不满的。"
                                   % (len(vids), dur, need, gap),
                    })
                    return
                step = dur / len(paras)
                for i, text in enumerate(paras):
                    seg = {
                        "start": round(i * step, 3),
                        "end": round(dur if i == len(paras) - 1 else (i + 1) * step, 3),
                        "narration": text,
                    }
                    if i < len(secs) and isinstance(secs[i], str) and secs[i].strip():
                        seg["note"] = secs[i].strip()
                    segments.append(seg)
            script_path = work / ("story-%s.script.json" % job_id)
            with open(script_path, "w", encoding="utf-8") as fh:
                json.dump({"title": title, "voice": voice, "segments": segments},
                          fh, ensure_ascii=False, indent=2)


            # 任务槽已提前建好：这里只把准备结果补进 story 字段，再交给解说管线渲染。
            with app._commentary_lock:
                _jj = app.commentary_jobs.get(job_id)
                if _jj is not None:
                    _jj["status"] = "running"
                    _jj["src_path"] = video
                    _jj.setdefault("story", {}).update({
                        "script_path": str(script_path),
                        "video_duration": round(dur, 1),
                        "vision": {k: v for k, v in (vision_info or {}).items() if k != "trace"},
                    })
            app.executor.submit(
                app._commentary_run, job_id, video, False, voice,
                edit_only=str(script_path), title=title, feather_opt=feather_opt,
                tts_provider=(payload.tts_provider or "").strip(),
            )
        except Exception as _exc:  # noqa: BLE001 — 准备失败要让轮询看到原因
            _log.warning("[story] 出片准备失败：%s", _exc)
            _story_prep_done("failed", {"message": str(_exc)[:500]})

    app.executor.submit(_story_prepare)
    return {"job_id": job_id, "status": "preparing", "paragraphs": len(paras),
            "video_duration": _dur_out, "script_path": "", "vision": {},
            # 2026-12-23：出片前就把按半小时取整后的实际计费金额回传，
            # 前端显示「本次预计扣 X 积分（成功出片后扣）」，与落账同源。
            "billing": {"op": _bill["op"], "units": _bill["units"], "cost": _bill["cost"]}}


@router.post("/api/story/draft")
def story_draft(payload: StoryDraftRequest, request: Request = None) -> dict:
    """生成分集方案 + 指定集文稿（真调模型，约十几秒）。"""
    name = (payload.name or "").strip()
    if not name:
        raise app.HTTPException(status_code=400, detail="请先输入一个历史人物名字")
    if len(name) > 20:
        raise app.HTTPException(status_code=400, detail="名字太长了")
    episode = max(1, min(int(payload.episode or 1), 12))
    paragraphs = max(4, min(int(payload.paragraphs or 12), 40))
    episodes = max(1, min(int(payload.episodes or 3), 8))
    _bill = _story_precheck(request, "story_write")

    t0 = time.time()
    plan_raw, plan_usage = _chat(_plan_prompt(name, episodes), max_tokens=1600, temperature=0.5)
    plan = {}
    plan = _extract_json(plan_raw)
    if not isinstance(plan, dict):
        plan = {"episodes": [], "raw": plan_raw[:800]}
    eps = plan.get("episodes") or []
    cur = None
    for e in eps:
        if int(e.get("no") or 0) == episode:
            cur = e
            break
    if cur is None and eps:
        cur = eps[min(episode - 1, len(eps) - 1)]
    cur = cur or {"no": episode, "title": "第 %d 集" % episode, "summary": "按正史故事线展开", "key_points": []}

    # 2026-12-20 22:48 集间衔接：从 plan 里取上一集/下一集标题（并发写集彼此不通气，靠标题弱衔接）
    prev_title = ""
    next_title = ""
    if len(eps) > 1:
        for e in eps:
            if int(e.get("no") or 0) == episode - 1:
                prev_title = str(e.get("title") or "")
            elif int(e.get("no") or 0) == episode + 1:
                next_title = str(e.get("title") or "")
    draft_raw, draft_usage = _chat(
        _draft_prompt(name, cur.get("title", ""), cur.get("summary", ""), cur.get("key_points"), paragraphs,
                     ep_no=episode, total_eps=len(eps) or episodes,
                     prev_title=prev_title, next_title=next_title),
        max_tokens=max(3000, paragraphs * 220),
        temperature=0.8,
    )
    lines, sources = _split_draft(draft_raw)

    out = {
        "name": name,
        "episode": episode,
        "title": cur.get("title", ""),
        "summary": cur.get("summary", ""),
        "plan": eps,
        "paragraphs": lines,
        "sources": sources,
        "usage": {"plan": plan_usage, "draft": draft_usage},
        "elapsed_ms": int((time.time() - t0) * 1000),
    }
    out["saved_path"] = _save(name, out)
    if not lines:
        raise app.HTTPException(
            status_code=502,
            detail="模型没有返回正文（多半是思考 token 吃满了 max_tokens），请重试一次",
        )
    _story_charge_on_success(_bill)
    out["billing"] = {"cost": _bill["cost"], "op": _bill["op"]}
    return out


@router.post("/api/story/polish")
def story_polish(payload: StoryPolishRequest, request: Request = None) -> dict:
    """按用户要求精修文稿：text=单段；texts=整篇分批润色（段数严格守恒）。"""
    instruction = (payload.instruction or "").strip() or "更口语、更有钩子，保持史实不变"
    name = (payload.name or "").strip()
    texts = [str(t).strip() for t in (payload.texts or []) if str(t).strip()]
    _bill = _story_precheck(request, "story_polish")

    if not texts:
        text = (payload.text or "").strip()
        if not text:
            raise app.HTTPException(status_code=400, detail="段落内容为空")
        prompt = _story_cloud_prompt("_polish_prompt_single", name=name,
                                     instruction=instruction, text=text)
        content, usage = _chat(prompt, max_tokens=1200, temperature=0.8)
        content = _strip_fence(content).strip().strip('"').strip()
        if not content:
            raise app.HTTPException(status_code=502, detail="模型没有返回内容，请重试")
        _story_charge_on_success(_bill)
        return {"text": content, "usage": usage,
                "billing": {"cost": _bill["cost"], "op": _bill["op"]}}

    # 全文润色：一次 10 段。实测单段 60~90 字，10 段输出约 900 字，
    # 一次给 24 章 500 段会撑爆 max_tokens 并被截断 → 段数守恒是硬指标，必须分批。
    if len(texts) > 400:
        raise app.HTTPException(status_code=400, detail="一次最多润色 400 段")
    out: list[str] = []
    usage_all: dict = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
    for s0 in range(0, len(texts), 10):
        batch = texts[s0:s0 + 10]
        block = "\n".join("%d. %s" % (i + 1, t) for i, t in enumerate(batch))
        prompt = _story_cloud_prompt("_polish_prompt_batch", name=name,
                                     instruction=instruction, s0=s0,
                                     batch=batch, total=len(texts))
        content, usage = _chat(prompt, max_tokens=2600, temperature=0.7)
        usage_all["calls"] = int(usage_all["calls"]) + 1
        for k in ("prompt_tokens", "completion_tokens"):
            try:
                usage_all[k] = int(usage_all[k]) + int((usage or {}).get(k) or 0)
            except (TypeError, ValueError):
                pass
        data = _extract_json(content)
        got = data.get("texts") if isinstance(data, dict) else None
        if not isinstance(got, list) or len(got) != len(batch):
            # 模型偶尔不按 JSON 出：按行抢救；再不行原样保留这一批，绝不丢段。
            got = [re.sub(r"^\s*\d+[.、)]\s*", "", str(x).strip())
                   for x in re.split(r"\n+", _strip_fence(content or "")) if str(x).strip()]
            if len(got) != len(batch):
                got = batch
        out.extend([str(x).strip() or batch[i] for i, x in enumerate(got)])
    _story_charge_on_success(_bill)
    return {"texts": out, "paragraphs": len(out), "usage": usage_all,
            "billing": {"cost": _bill["cost"], "op": _bill["op"]}}


# ─────────────────────── 完整一集：分批生成 ───────────────────────
# 单次调用写不出 8000 字（上下文与一致性都会崩），所以先让模型把一集拆成 N 个章节，
# 再逐章生成：每章带上「全片章节顺序 + 上一章结尾原文」，避免重复与断裂。


def _outline_prompt(name: str, ep_no: int, ep_title: str, ep_summary: str, key_points, sections: int,
                    per_sec: int, life: bool = False) -> str:
    return _story_cloud_prompt("_outline_prompt", name=name, ep_no=ep_no,
                               ep_title=ep_title, ep_summary=ep_summary,
                               key_points=key_points, sections=sections,
                               per_sec=per_sec, life=life)


def _section_prompt(name: str, ep_no: int, ep_title: str, ep_summary: str, all_titles, sec, k: int,
                    total: int, prev_tail: str, per_sec: int, life: bool = False) -> str:
    return _story_cloud_prompt("_section_prompt", name=name, ep_no=ep_no,
                               ep_title=ep_title, ep_summary=ep_summary,
                               all_titles=all_titles, sec=sec, k=k, total=total,
                               prev_tail=prev_tail, per_sec=per_sec, life=life)


def _outline_min_sections(want: int) -> int:
    """大纲章数下限（章数守卫共用，便于离线单测）。

    🔴 2026-12-21：目标 60% 为下限，给「模型略少给一两章」留余量；只拦腰斩到零头。
    """
    return max(2, int(max(1, int(want)) * 0.6))


def _pick_better_outline(cur_secs, cand_secs):
    """章数守卫重试后选「章数更多」的一版；候选无效/不更多则沿用当前版。纯函数便于单测。"""
    cur = cur_secs if isinstance(cur_secs, list) else []
    cand = cand_secs if isinstance(cand_secs, list) else []
    return cand if len(cand) > len(cur) else cur


def _sources_prompt(name: str, ep_title: str) -> str:
    return _story_cloud_prompt("_sources_prompt", name=name, ep_title=ep_title)


_STORY_NET_WAIT_MAX = int(os.environ.get("VDL_STORY_NET_WAIT", "1800") or 1800)


def _is_story_net_error(exc) -> bool:
    """只把「断网 / 连不上」视为可等待恢复；402/400/模型内容错误直接失败。"""
    if not isinstance(exc, app.HTTPException):
        return False
    detail = str(exc.detail or "")
    low = detail.lower()
    if exc.status_code == 503 and "讲史配方服务不可用" in detail:
        return True
    if exc.status_code == 502 and "模型调用失败" in detail:
        return any(w in low for w in (
            "urlerror", "getaddrinfo", "name or service not known", "timed out",
            "timeout", "connection", "remotedisconnected", "incomplete read",
            "network is unreachable", "ssl", "eof", "broken pipe", "无法连接",
            "网络", "断开", "max retries",
        ))
    return False


def _story_net_call(job: dict, fn, label: str = "", probe=None):
    """断网不作废进度：挂起等待，连上后从当前步骤继续，绝不用本地旧配方顶替。"""
    t0 = time.time()
    while True:
        try:
            out = fn()
            if job.get("status") == "waiting_network":
                job["status"] = "running"
            return out
        except Exception as exc:  # noqa: BLE001
            if not _is_story_net_error(exc):
                raise
            if time.time() - t0 >= _STORY_NET_WAIT_MAX:
                raise app.HTTPException(
                    status_code=503,
                    detail="网络中断超过 %d 分钟仍未恢复，任务已停止；请联网后重新创作"
                           % (_STORY_NET_WAIT_MAX // 60),
                ) from exc
            job["status"] = "waiting_network"
            job["current"] = "网络中断，等待连上后继续%s…" % ("（%s）" % label if label else "")
            _log.warning("story 网络中断，等待恢复后继续%s：%s", label, str(exc)[:140])
            while True:
                time.sleep(5)
                if time.time() - t0 >= _STORY_NET_WAIT_MAX:
                    raise app.HTTPException(
                        status_code=503,
                        detail="网络中断超过 %d 分钟仍未恢复，任务已停止；请联网后重新创作"
                               % (_STORY_NET_WAIT_MAX // 60),
                    ) from exc
                if probe is None:
                    break
                try:
                    probe()
                    break
                except Exception as _pe:  # noqa: BLE001
                    if not _is_story_net_error(_pe):
                        raise
                    job["current"] = "网络中断，等待连上后继续%s…" % ("（%s）" % label if label else "")


def _progress_path(name: str, scope: str, episode: int) -> str:
    safe = _story_safe_name(name)
    return os.path.join(STORY_ROOT, safe, ".progress-%s-ep%s.json" % (scope, episode))


def _progress_key(job: dict) -> dict:
    return {"name": job["name"], "scope": job.get("scope", "episode"),
            "episode": job.get("episode", 1), "episodes": job.get("episodes", 3),
            "sections": job.get("sections", 8), "per_sec": job.get("per_sec", 25)}


def _progress_load(job: dict) -> dict:
    """读取同参数 24h 内的断点进度；无/过期/参数不符返回空。"""
    try:
        p = _progress_path(job["name"], job.get("scope", "episode"), job.get("episode", 1))
        d = json.load(open(p, encoding="utf-8"))
        if not isinstance(d, dict) or d.get("key") != _progress_key(job):
            return {}
        if time.time() - float(d.get("updated") or 0) > 86400:
            return {}
        return d
    except Exception:  # noqa: BLE001
        return {}


def _progress_save(job: dict, state: dict) -> None:
    """每完成一章原子落盘，断网或 App 重启后可从断点续跑。"""
    try:
        p = _progress_path(job["name"], job.get("scope", "episode"), job.get("episode", 1))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = "%s.tmp.%s" % (p, id(threading.current_thread()))
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"key": _progress_key(job), "updated": time.time(), **state},
                      fh, ensure_ascii=False)
        os.replace(tmp, p)
    except Exception as exc:  # noqa: BLE001
        _log.warning("story 进度落盘失败（忽略，不影响写稿）：%s", str(exc)[:120])


def _progress_clear(job: dict) -> None:
    try:
        os.remove(_progress_path(job["name"], job.get("scope", "episode"), job.get("episode", 1)))
    except Exception:  # noqa: BLE001
        pass


def _run_full(job_id: str) -> None:
    job = STORY_JOBS.get(job_id)
    if not job:
        return
    t0 = time.time()
    _probe = lambda: _story_cloud_prompt("_plan_prompt", name=job["name"], episodes=1)
    # 断点续跑：从磁盘恢复同参数 24h 内已规划的大纲与已完成章节
    _prog = _progress_load(job)
    chapter_ps = {int(k): v for k, v in (_prog.get("chapter_ps") or {}).items() if str(k).isdigit()}
    secs = _prog.get("secs") or []
    eps = _prog.get("eps") or []
    cur = _prog.get("cur")
    if chapter_ps or secs:
        job["current"] = "从断点继续（已完成 %d 章）…" % len(chapter_ps)
    try:
        name = job["name"]
        ep_no = job["episode"]
        life = job.get("scope") == "life"
        if cur is None:
            if life:
                # 完整一生：不先规划分集方案，直接以「完整一生」为唯一主线
                eps = []
                cur = {"no": 1, "title": name + "的一生",
                       "summary": "覆盖此人从出生到去世的主要阶段，讲透完整生平",
                       "key_points": []}
            else:
                plan_raw, _ = _story_net_call(
                    job,
                    lambda: _chat(_plan_prompt(name, job["episodes"]), max_tokens=2400, temperature=0.5),
                    "分集规划", probe=_probe,
                )
                plan = _extract_json(plan_raw)
                if not isinstance(plan, dict):
                    plan = {"episodes": []}
                eps = plan.get("episodes") or []
                cur = None
                for e in eps:
                    if int(e.get("no") or 0) == ep_no:
                        cur = e
                        break
                if cur is None and eps:
                    cur = eps[min(ep_no - 1, len(eps) - 1)]
                cur = cur or {"no": ep_no, "title": "第 %d 集" % ep_no,
                              "summary": "按正史故事线展开", "key_points": []}
        job["title"] = cur.get("title", "")
        job["summary"] = cur.get("summary", "")

        if not secs:
            # 大纲这一步实测会因 max_tokens 不够被截断（8 章 × 3 要点 ≈ 950 tokens，
            # 给 2000 时 finish_reason=length，JSON 断在半截）。所以：预算给足 + 失败重试一次。
            out_prompt = _story_net_call(
                job,
                lambda: _outline_prompt(name, ep_no, cur.get("title", ""), cur.get("summary", ""),
                                        cur.get("key_points"), job["sections"], job["per_sec"], life=life),
                "章节大纲配方", probe=_probe,
            )
            out_raw, out_usage = _story_net_call(
                job, lambda: _chat(out_prompt, max_tokens=5000, temperature=0.5),
                "章节大纲", probe=_probe,
            )
            outline = _extract_json(out_raw)
            secs = (outline or {}).get("sections") or []
            if not secs:
                why = "被截断" if (out_usage or {}).get("finish_reason") == "length" else "不是 JSON"
                job["current"] = "章节大纲%s，加大预算重试…" % why
                out_raw2, out_usage2 = _story_net_call(
                    job,
                    lambda: _chat(
                        out_prompt + "\n再次强调：只输出 JSON 对象本身，不要任何解释文字、不要代码围栏。",
                        max_tokens=6000, temperature=0.2,
                    ),
                    "章节大纲重试", probe=_probe,
                )
                outline = _extract_json(out_raw2)
                secs = (outline or {}).get("sections") or []
                if not secs:
                    raise RuntimeError(
                        "章节大纲解析失败（两次都失败，第一次%s）。模型原始输出开头：%s"
                        % (why, (out_raw2 or out_raw)[:160])
                    )
            # 🔴 2026-12-21 章数守卫：主位深度推理模型（如 spark-x2.6）在「完整一生」大纲
            # 只给 4~5 章就主动 stop（JSON 合法、token 够用，只是章数不够），旧代码只校验
            # 「非空」⇒ 照单全收 ⇒ 24 章变 5 章/92 段，写到 25 岁就留钩子收尾。
            # 对策：章数 < 目标 60% 判不足 → 加大预算重试一次 → 仍不足则从备用模型重来。
            # 下限 0.6 是给「模型略少给一两章」留余量（豆包时代实测 24/25 章都算达标），
            # 只拦「腰斩到零头」这种明确异常，不误伤正常波动。
            _want_sec = max(1, int(job.get("sections") or 24))
            _min_sec = _outline_min_sections(_want_sec)
            _hard_hint = ("\n\n【硬性要求】必须输出恰好 %d 个章节（no=1..%d），"
                          "覆盖人物完整一生，从出生到终老；禁止只写前几章就收尾。"
                          % (_want_sec, _want_sec))
            if len(secs) < _min_sec:
                _log.warning("story 大纲章数不足：模型只给 %d 章（目标 %d，下限 %d），加大预算重试",
                             len(secs), _want_sec, _min_sec)
                job["current"] = "章节大纲章数不足（%d/%d），加大预算重试…" % (len(secs), _want_sec)
                _cr_raw, _cr_usage = _story_net_call(
                    job,
                    lambda: _chat(out_prompt + _hard_hint, max_tokens=8000, temperature=0.3),
                    "章节大纲补足", probe=_probe,
                )
                _cr_secs = (_extract_json(_cr_raw) or {}).get("sections") or []
                secs = _pick_better_outline(secs, _cr_secs)
                if len(secs) < _min_sec:
                    # 仍不足：主模型行为性少给章（HTTP 成功），切备用模型重来。
                    _log.warning("story 大纲章数仍不足（%d 章），切备用模型重试", len(secs))
                    job["current"] = "章节大纲章数不足，切备用模型重试…"
                    try:
                        _cr_raw2, _cr_usage2 = _chat(
                            out_prompt + _hard_hint, max_tokens=8000, temperature=0.3,
                            profile_start=1,
                        )
                        _cr_secs2 = (_extract_json(_cr_raw2) or {}).get("sections") or []
                        secs = _pick_better_outline(secs, _cr_secs2)
                    except Exception as _fb_exc:  # noqa: BLE001 —— 备用失败不阻断，用已拿到的最好版本
                        _log.warning("story 大纲备用模型重试失败（忽略，沿用现有章数）：%s", str(_fb_exc)[:160])
                if len(secs) < _min_sec:
                    _log.warning("story 大纲章数守卫：两轮重试后仍只有 %d 章（下限 %d），"
                                 "按现状继续（避免整本作废）", len(secs), _min_sec)
        secs = sorted(secs, key=lambda s: int(s.get("no") or 0))
        job["total"] = len(secs)
        job["section_titles"] = [s.get("title", "") for s in secs]
        _progress_save(job, {"cur": cur, "eps": eps, "secs": secs, "chapter_ps": chapter_ps})

        # 🔴 2026-12-17 并行写章提速：实测 4 路并发写 4 章仅 33.6s（串行需 104s），
        #    每章仍写满 25 段、不触发 429（4/6/8 路短请求均正常）。24 章从约10分钟压到约2.5分钟。
        #    并发拿不到上一章的"实际结尾"，改用大纲里上一章的标题+要点做弱衔接（生成前已知），
        #    避免整段重写；成稿后仍按章节序号做原有跨章去重，结果与串行一致。
        #    并发度可用环境变量 VDL_STORY_PARALLEL 调整（1=退回串行，上限8）。
        try:
            _par = int(os.environ.get("VDL_STORY_PARALLEL") or "4")
        except (ValueError, TypeError):
            _par = 4
        _par = max(1, min(8, _par))

        def _gen_section(_idx, _sec):
            # 上一章的大纲要点作弱衔接（串行版用的是上一章实际最后两段，并发下不可得）
            _prev = ""
            if _idx > 1:
                _psec = secs[_idx - 2]
                _prev = "上一章《%s》讲过：%s" % (
                    _psec.get("title", ""), "、".join((_psec.get("points") or [])[:3]))

            def _once():
                _prompt = _section_prompt(name, ep_no, cur.get("title", ""), cur.get("summary", ""),
                                          job["section_titles"], _sec, _idx, len(secs), _prev,
                                          job["per_sec"], life=life)
                _lines, _ = _chat(_prompt, max_tokens=max(4000, job["per_sec"] * 220), temperature=0.8)
                _ps, _ = _split_draft(_lines)
                # 段数守卫：实测偶发只写 10 段（要求 25 段）或把整章写两遍（71 段），
                # 会导致相邻章节区间错位、成片重复。段数明显偏离目标就重写一次，取更接近的一版。
                _want = max(1, int(job["per_sec"]))
                _lo, _hi = int(_want * 0.6), _want + max(3, _want // 5)
                for _retry in range(2):
                    if _ps and _lo <= len(_ps) <= _hi:
                        break
                    _lines, _ = _chat(
                        _prompt + "\n\n请注意：本章只写 %d 段，正好 %d 段，不要多写，也不要写成两遍。" % (_want, _want),
                        max_tokens=max(5000, job["per_sec"] * 260), temperature=0.8,
                    )
                    _ps2, _ = _split_draft(_lines)
                    if _ps2 and (not _ps or abs(len(_ps2) - _want) < abs(len(_ps) - _want)):
                        _ps = _ps2
                _ps = _dedup_similar_paras(_ps)
                if len(_ps) > _hi:
                    _ps = _ps[:_want]
                return _ps

            return _idx, _story_net_call(job, _once, "第 %d 章" % _idx, probe=_probe)

        # 只写断点里尚未完成的章节；每完成一章立即落盘
        todo = [(idx, sec) for idx, sec in enumerate(secs, 1) if idx not in chapter_ps]
        job["done"] = len(chapter_ps)
        if _par <= 1:
            for idx, sec in todo:
                job["current"] = "第 %d/%d 章《%s》" % (idx, len(secs), sec.get("title", ""))
                _, chapter_ps[idx] = _gen_section(idx, sec)
                job["done"] = len(chapter_ps)
                _progress_save(job, {"cur": cur, "eps": eps, "secs": secs, "chapter_ps": chapter_ps})
        elif todo:
            job["current"] = "并行写稿中（%d 路，已完成 %d/%d 章）…" % (_par, job["done"], len(secs))
            with ThreadPoolExecutor(max_workers=_par) as _ex:
                _futures = [_ex.submit(_gen_section, idx, sec) for idx, sec in todo]
                for _fut in as_completed(_futures):
                    _idx, _ps = _fut.result()   # 异常直接抛出 → 整篇标 error（与串行一致）
                    chapter_ps[_idx] = _ps
                    job["done"] = len(chapter_ps)
                    job["current"] = "已写完 %d/%d 章（并行）" % (len(chapter_ps), len(secs))
                    _progress_save(job, {"cur": cur, "eps": eps, "secs": secs, "chapter_ps": chapter_ps})

        # 按章节序号统一做跨章去重 + 组装（顺序与串行完全一致）。
        # 跨章去重：模型逐章重开时会把开头几段整段重写，全文只留首次出现。
        # pos = 段内容→新下标（判重）；old2new = 原下标→新下标（供边界修正）。
        section_breaks = []
        for idx, sec in enumerate(secs, 1):
            ps = chapter_ps.get(idx) or []
            if ps:
                pos, old2new, dedup_full = {}, {}, []
                for n, op in enumerate(job["paragraphs"]):
                    if op in pos:
                        old2new[n] = pos[op]          # 重复段映射到它首次出现处
                        continue
                    old2new[n] = pos[op] = len(dedup_full)
                    dedup_full.append(op)
                seg_start = len(dedup_full)           # 本章起点 = 去重后旧段落数
                for op in ps:
                    if op in pos:
                        continue
                    pos[op] = len(dedup_full)
                    dedup_full.append(op)
                if len(dedup_full) != len(job["paragraphs"]) + len(ps):
                    for b in section_breaks:
                        lo, hi = b["start"], b["end"]
                        news = [old2new[o] for o in range(lo, hi) if o in old2new]
                        if news:
                            b["start"], b["end"] = min(news), max(news) + 1
                    job["paragraphs"] = dedup_full
                else:
                    job["paragraphs"].extend(ps)
            else:
                seg_start = len(job["paragraphs"])
            section_breaks.append({"no": idx, "title": sec.get("title", ""),
                                   "start": seg_start, "end": len(job["paragraphs"])})
            job["section_breaks"] = section_breaks
            job["words"] = sum(len(p) for p in job["paragraphs"])

        src_raw, _ = _story_net_call(
            job,
            lambda: _chat(_sources_prompt(name, cur.get("title", "")), max_tokens=800, temperature=0.3),
            "史料来源", probe=_probe,
        )
        srcs = [x.strip() for x in re.split(r"[、,，;；\n]", _strip_fence(src_raw)) if x.strip()]
        job["sources"] = [s for s in srcs if s.startswith("《") or "·" in s][:8]

        payload = {
            "name": name, "episode": ep_no, "title": cur.get("title", ""),
            "summary": cur.get("summary", ""), "plan": eps,
            "paragraphs": job["paragraphs"], "sources": job["sources"],
            "words": job["words"], "sections": job.get("section_titles"),
            "section_breaks": section_breaks,
            "scope": "life" if life else "episode",
            "elapsed_ms": int((time.time() - t0) * 1000),
        }
        job["saved_path"] = _save_full(name, payload) if life else _save(name, payload)
        _progress_clear(job)
        job["status"] = "done"
        job["elapsed_ms"] = payload["elapsed_ms"]
        bill = job.get("billing")
        if isinstance(bill, dict) and not bill.get("charged"):
            _res = _story_charge_on_success(bill)
            bill["charged"] = True
            bill["charged_ops"] = list((_res or {}).get("charged") or [])
            if bill["charged_ops"]:
                _log.info("[story] 写稿完成，扣除 AI 积分（%s）", "、".join(bill["charged_ops"]))
    except Exception as exc:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = str(exc)[:300]
        job["elapsed_ms"] = int((time.time() - t0) * 1000)


@router.post("/api/story/full/start")
def story_full_start(payload: StoryFullRequest, request: Request = None) -> dict:
    """启动「完整一集」生成任务，返回 job_id 供前端轮询进度。"""
    name = (payload.name or "").strip()
    if not name:
        raise app.HTTPException(status_code=400, detail="请先输入一个历史人物名字")
    if len(name) > 20:
        raise app.HTTPException(status_code=400, detail="名字太长了")
    # 清理超过 2 小时的旧任务，避免常驻进程里越攒越多
    now = time.time()
    for k in [k for k, v in STORY_JOBS.items() if now - (v.get("started") or now) > 7200]:
        STORY_JOBS.pop(k, None)

    scope = payload.scope if payload.scope in ("episode", "life") else "episode"
    sec_cap = 40 if scope == "life" else 14   # 完整一生允许更多章节
    _bill = _story_precheck(request, "story_write")
    job_id = app.uuid.uuid4().hex[:12]
    STORY_JOBS[job_id] = {
        "status": "running", "name": name, "scope": scope, "billing": _bill,
        "episode": max(1, min(int(payload.episode or 1), 12)),
        "episodes": max(1, min(int(payload.episodes or 3), 8)),
        "sections": max(2, min(int(payload.sections or (30 if scope == "life" else 8)), sec_cap)),
        "per_sec": max(8, min(int(payload.paragraphs_per_section or 25), 40)),
        "done": 0, "total": 0, "current": "规划章节…",
        "paragraphs": [], "sources": [], "title": "", "summary": "",
        "section_titles": [], "section_breaks": [],
        "words": 0, "error": "", "saved_path": "", "started": now,
    }
    app.executor.submit(_run_full, job_id)
    return {"job_id": job_id}


@router.get("/api/story/full/{job_id}")
def story_full_status(job_id: str) -> dict:
    job = STORY_JOBS.get(job_id)
    if not job:
        raise app.HTTPException(status_code=404, detail="任务不存在或已过期")
    _bill = job.get("billing") or {}
    return {
        "status": job["status"], "name": job["name"], "episode": job["episode"],
        "scope": job.get("scope", "episode"),
        "title": job.get("title", ""), "done": job["done"], "total": job["total"],
        "current": job.get("current", ""), "section_titles": job.get("section_titles") or [],
        "section_breaks": job.get("section_breaks") or [],
        "paragraphs": job["paragraphs"], "sources": job["sources"], "words": job.get("words", 0),
        "error": job.get("error", ""), "saved_path": job.get("saved_path", ""),
        "elapsed_ms": job.get("elapsed_ms") or int((time.time() - (job.get("started") or time.time())) * 1000),
        # 2026-12-23：写稿完成回传账单（写稿 50 积分/次，成功落盘才扣、失败不扣）
        "billing": {"op": _bill.get("op"), "units": _bill.get("units"),
                    "cost": _bill.get("cost"),
                    "charged": bool(_bill.get("charged")),
                    "charged_ops": list(_bill.get("charged_ops") or [])},
    }


def _split_chapters(n_ch: int, n_ep: int, mode: str, cuts) -> list[list[int]]:
    """把 n_ch 个章节分成 n_ep 组，返回每组的章节号列表（章节号从 1 开始）。
    even：按章节尽量均分（余数摊到前面几集）；manual：按 cuts（每集结束的章节号）切。
    """
    n_ep = max(1, min(int(n_ep or 1), n_ch))
    groups: list[list[int]] = []
    if mode == "manual" and cuts:
        prev = 0
        for c in cuts:
            c = int(c or 0)
            if prev < c <= n_ch:
                groups.append(list(range(prev + 1, c + 1)))
                prev = c
        if prev < n_ch:
            groups.append(list(range(prev + 1, n_ch + 1)))
    if not groups:
        base, rem = divmod(n_ch, n_ep)
        start = 1
        for i in range(n_ep):
            cnt = base + (1 if i < rem else 0)
            if cnt <= 0:
                continue
            groups.append(list(range(start, start + cnt)))
            start += cnt
    return groups


@router.post("/api/story/split")
def story_split(payload: StorySplitRequest) -> dict:
    """审完整本大稿后决定分集：按章节边界切成 N 集，各写 draft_ep<N>.json。

    章节是叙事单元、集是审核后才决定的打包容器——按章节边界切，绝不把一章切两半。
    前端把审核后的最新段落 + 章节区间一起提交，保证「改过的字」进入分集结果。
    """
    name = (payload.name or "").strip()
    if not name:
        raise app.HTTPException(status_code=400, detail="缺少人物名字，无法定位文稿目录")
    paras = [(p or "").strip() for p in (payload.paragraphs or [])]
    paras = [p for p in paras if p]
    if not paras:
        raise app.HTTPException(status_code=400, detail="没有可分的正文，请先完成创作与审核")
    breaks = [b for b in (payload.section_breaks or []) if isinstance(b, dict)]
    breaks = sorted(breaks, key=lambda b: int(b.get("no") or 0))
    if not breaks:
        raise app.HTTPException(status_code=400, detail="缺少章节边界信息，无法按故事分集")

    # 审核时用户可能删/加了段落 → 原章节区间（段落下标）会失效。
    # 直接按旧下标切会串位、甚至把正文切丢，这里按比例重算一遍，保证正文守恒。
    total_now = len(paras)
    total_orig = int((breaks[-1] or {}).get("end") or total_now)
    if total_orig > 0 and total_orig != total_now:
        k = float(total_now) / float(total_orig)
        prev_end = 0
        for b in breaks:
            s0 = max(prev_end, int(round(int(b.get("start") or 0) * k)))
            e0 = max(s0, int(round(int(b.get("end") or 0) * k)))
            b["start"], b["end"] = min(s0, total_now), min(e0, total_now)
            prev_end = b["end"]

    groups = _split_chapters(len(breaks), payload.episodes, payload.mode, payload.cuts)
    if not groups:
        raise app.HTTPException(status_code=400, detail="分集失败：章节数不足")

    safe = _story_safe_name(name)
    d = os.path.join(STORY_ROOT, safe)
    os.makedirs(d, exist_ok=True)
    title = (payload.title or "").strip() or (name + "的一生")
    results = []
    for i, g in enumerate(groups, 1):
        first, last = g[0], g[-1]
        b0 = next((b for b in breaks if int(b.get("no") or 0) == first), None)
        b1 = next((b for b in breaks if int(b.get("no") or 0) == last), None)
        s = max(0, int((b0 or {}).get("start") or 0))
        e = min(len(paras), int((b1 or {}).get("end") or len(paras)))
        e = max(s, e)
        ep_paras = paras[s:e]
        if not ep_paras:
            continue
        ep_titles = [str((b or {}).get("title") or "") for b in breaks
                     if first <= int((b or {}).get("no") or 0) <= last]
        payload_ep = {
            "name": name, "episode": i,
            "title": ("%s·第%d集" % (title, i)) if len(groups) > 1 else title,
            "summary": "；".join([t for t in ep_titles if t][:3]),
            "plan": [], "paragraphs": ep_paras, "sources": payload.sources or [],
            "words": sum(len(re.sub(r"\s+", "", p)) for p in ep_paras),
            "sections": ep_titles,
            "section_range": [first, last],
            "elapsed_ms": 0,
        }
        path = os.path.join(d, "draft_ep%s.json" % i)
        # 🔴 分集会覆盖同名的旧集文件（用户可能已经手改过）——先留一份带时间戳的备份。
        if os.path.isfile(path):
            try:
                bak = path + ".bak-" + time.strftime("%Y%m%d-%H%M%S")
                with open(path, "rb") as src, open(bak, "wb") as dst:
                    dst.write(src.read())
            except Exception:  # noqa: BLE001
                pass
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload_ep, fh, ensure_ascii=False, indent=2)
        results.append({"episode": i, "title": payload_ep["title"],
                        "chapters": [first, last], "paragraphs": len(ep_paras),
                        "words": payload_ep["words"], "path": path})
    return {"name": name, "total_episodes": len(results), "episodes": results,
            "saved_dir": d}


# --------------------------------------------------------------------------- #
# 读懂画面：预读任务（勾了「读懂画面」时先跑这个，进度可见；索引落盘缓存）
# --------------------------------------------------------------------------- #
_VISION_TASKS: dict = {}
_VISION_LOCK = threading.Lock()


class StoryVisionPrepareRequest(BaseModel):
    """把选中的素材读成「时间轴画面索引」（落盘缓存，出片时秒级复用）。"""
    videos: list[str] = []
    # 与 /api/story/render 同源：强调图片也要进画面索引，否则出片时 plan 的 vidx 会错位。
    images: list[str] = []
    interval: float = 0.0     # 0 = 默认 12 秒；8 = 细读更准更慢；20 = 粗读更快
    force: bool = False       # True = 忽略缓存重读
    # 2026-12-14 整部剧：42 集读一遍要十几分钟，不能等出片请求里同步算
    # 「按内容配画面」（450 段要几十次模型调用，实测 10 分钟起步）。
    # 传了段落（或给了 name/episode 让后端自己读文稿）就在这里一起算完，
    # 出片接口凭 vision_task 直接取用 → 点「开始出片」秒提交。
    # 🔴 优先用 name+episode 从磁盘读稿：出片读的也是这份文件，正文天然一致；
    #    用前端传来的段落一旦用户刚改完没保存，指纹对不上，白算一遍。
    paragraphs: list[str] = []
    name: str = ""
    episode: int = 1
    limit: int = 0
    subject: str = ""
    # 与 /api/story/render 同源的手动片头/片尾跳过秒数（见 StoryRenderRequest 注释）。
    # 预读出片必须传同样的值，plan 才会过滤掉同样的帧。
    intro_sec: float = 0.0
    outro_sec: float = 0.0


def _vision_videos(payload) -> list:
    ok_ext = {".mp4", ".mkv", ".mov", ".webm", ".avi"}
    out: list = []
    for v in (payload.videos or []):
        v = (v or "").strip()
        if not v or not os.path.isfile(v):
            continue
        # macOS AppleDouble 垃圾（._xxx.mp4，外置盘常见）：读不到时长/抽不出帧，
        # 且在 vids 里占位会让 plan 的 vidx 错位，必须在建列表前剔掉。
        if os.path.basename(v).startswith("._"):
            continue
        if os.path.splitext(v)[1].lower() not in ok_ext:
            continue
        if v not in out:
            out.append(v)
    return out


def _paras_hash(paras: list) -> str:
    """段落指纹：出片时用来确认「预读算好的配画面」对的就是这份正文。"""
    import hashlib
    h = hashlib.sha1()
    for p in paras or []:
        h.update(str(p).encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:16]


def _vids_hash(vids: list) -> str:
    """素材集合指纹（2026-12-14）：配画面 plan 里的 vidx 是**素材下标**，
    换一条素材、补进空镜、删掉一条，旧 plan 的下标就全错位/失效。

    🔴 曾经只校验正文指纹就复用 plan：用户自动补了空镜，新素材进了 vids，
    但复用的旧 plan 仍全指向 vidx=0 那条老素材 → 补的素材一个画面都没用上，
    缺口 150→182 秒怎么补都不动。素材指纹一致才允许复用，否则必须重算。
    """
    import hashlib
    h = hashlib.sha1()
    for v in vids or []:
        h.update(str(v).encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:16]


def _expand_series_from_dir(vids: list) -> list:
    """整部剧兜底（2026-12-15）：只选到其中一集时，自动把同目录的兄弟集全部拉进来。

    用户实测：外置盘放了《朱元璋》42 集，出片时前端只传进来第 1 集（46 分钟），
    旁白 48 分钟就报「还差 103 秒」，可 42 集明明有 32 小时。根因是选片入口
    （自动扫本机 / 单条参考视频）只挑了一集，整部剧的「全用」按钮没被走到。
    这里在后端兜底：只要传入的素材是「第N集/话/回」这种剧集命名，就把同目录
    同类命名的视频按集号排序全部纳入，保证整部剧真正参与配画面与铺素材带。

    - 只在「传入至少有 1 集、且命名像剧集」时扩展，普通空镜/单条视频不碰；
    - 只认同一目录、同名前缀（去掉「第N集」后一致），不把隔壁剧混进来；
    - 按集号数字排序（否则 plan 的 vidx 顺序乱），去重，剔 ._ AppleDouble；
    - 扩展失败（目录读不到等）一律静默返回原 vids，绝不让出片崩掉。
    """
    ok_ext = {".mp4", ".mkv", ".mov", ".webm", ".avi"}
    ep_re = re.compile(r"(.*?)第\s*(\d+)\s*[集话回]")

    def _key(path):
        m = ep_re.search(os.path.basename(path))
        return (m.group(1).strip(), int(m.group(2))) if m else None

    try:
        keys = [_key(v) for v in vids]
        keys = [k for k in keys if k]
        if not keys:
            return vids
        # 只看第一集所在目录，且要求所有传入素材同一前缀（同一部剧）
        first_dir = os.path.dirname(os.path.abspath(vids[0]))
        prefix = keys[0][0]
        if not os.path.isdir(first_dir):
            return vids
        siblings = {}
        for fn in os.listdir(first_dir):
            if fn.startswith("._"):
                continue
            if os.path.splitext(fn)[1].lower() not in ok_ext:
                continue
            full = os.path.join(first_dir, fn)
            k = _key(full)
            if not k or k[0] != prefix:
                continue
            siblings[k[1]] = full          # 集号 -> 路径，天然去重
        if not siblings:
            return vids
        ordered = [siblings[n] for n in sorted(siblings)]
        # 已传入的排前面、顺序不变（保住调色/缓存预期），其余集补齐
        have = set(os.path.abspath(v) for v in vids)
        out = list(vids)
        for p in ordered:
            if os.path.abspath(p) not in have:
                out.append(p)
        if len(out) > len(vids):
            _log.warning("[story] 整部剧兜底：传入 %d 集，同目录扩展到 %d 集（前缀 %s）",
                         len(vids), len(out), prefix)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("[story] 整部剧兜底扩展失败，沿用原素材：%s", e)
        return vids


def _run_vision_prepare(tid: str, vids: list, iv: float, force: bool,
                        max_frames: int = 0, paras: list | None = None,
                        subject: str = "", intro_sec: float = 0.0,
                        outro_sec: float = 0.0) -> None:
    task = _VISION_TASKS.get(tid) or {}
    _paras = [str(p).strip() for p in (paras or []) if str(p).strip()]

    def _cb(i, n, title):
        # 画面阶段的进度；台词阶段在另一个线程里跑，用 dialogue_done 单列，互不覆盖。
        task["done"] = i
        task["total"] = max(int(n or 0), task.get("total") or 0)
        task["current"] = title or ""

    def _dlg_cb(i, n, title):
        task["dialogue_done"] = i
        task["dialogue_total"] = max(int(n or 0), task.get("dialogue_total") or 0)
        task["dialogue_current"] = title or ""

    try:
        import story_vision as sv
        try:
            import story_asr as _sa
        except Exception:  # noqa: BLE001
            _sa = None

        # 🔴🔴 台词双信号只对少量素材开：8GB 机器实测整部剧 42 集边读画面边转台词
        #    会把后端进程打死（哪怕切块+子进程隔离也会因持续高内存被系统回收）。
        #    整部剧默认只读画面（每集 88~100 帧，实测 15~25 分钟），配画面照常可用；
        #    想用台词双信号就先选 1~3 集再出片 —— 宁可少一个信号，也不能让出片整体崩。
        # 强调图片定格片段没有台词，不能拿去转写：既浪费也容易把整部剧的双信号开关误关。
        _dynamic_vids = [v for v in vids if not is_image_clip(v)]
        with_dlg = _sa is not None and len(_dynamic_vids) <= 3
        task["stage"] = "index"
        task["dialogue_total"] = len(_dynamic_vids) if with_dlg else 0
        task["dialogue_done"] = 0
        indexes, dialogues = {}, {}
        if with_dlg:
            futures = {}
            with ThreadPoolExecutor(max_workers=2) as top:
                futures["index"] = top.submit(sv.ensure_indexes, vids, app.FFMPEG_BIN,
                                              _ffprobe_bin(), iv, max_frames, force, _cb)
                futures["dialogue"] = top.submit(_sa.ensure_dialogues, _dynamic_vids,
                                                 app.FFMPEG_BIN, force, _dlg_cb, 6,
                                                 processes=True)
                for name, fu in futures.items():
                    try:
                        res = fu.result()
                    except Exception as e:  # noqa: BLE001
                        _log.warning("story vision prepare %s 失败: %s", name, e)
                        res = {}
                    if name == "index":
                        indexes = res or {}
                    else:
                        dialogues = res or {}
        else:
            try:
                indexes = sv.ensure_indexes(vids, app.FFMPEG_BIN, _ffprobe_bin(),
                                            iv, max_frames, force, _cb)
            except Exception as e:  # noqa: BLE001
                _log.warning("story vision prepare index 失败: %s", e)
                indexes = {}

        task["frames"] = sum(len((x or {}).get("frames") or []) for x in indexes.values())
        task["dialogue_lines"] = sum(len(x or []) for x in dialogues.values())
        task["model"] = next((str((x or {}).get("model") or "") for x in indexes.values()
                              if (x or {}).get("model")), "")
        task["done"] = len(indexes)
        # 🔴 还要配画面时必须保持 running：实测前端一见 done 就立刻出片，
        #    此时 plan 还没算完 → 出片请求自己重算十几分钟（这正是要避免的卡顿）。
        task["status"] = "failed" if not indexes else ("running" if _paras else "done")
        if not indexes:
            task["error"] = "视觉模型未配置，或所有端点的调用都失败了"
            return
        # 顺手把「按内容配画面」算好：整部剧 450 段要几十次模型调用，
        # 放在出片请求里同步算会把请求挂十几分钟（前端会等成假死）。
        if _paras:
            task["stage"] = "plan"
            task["current"] = "按内容给 %d 段旁白配画面…" % len(_paras)
            durs = reel_durations(_paras)
            if durs:
                durs[-1] = durs[-1] * 1.15 + 0.5
            out = ""
            try:
                work = app._commentary_root("work")
                work.mkdir(parents=True, exist_ok=True)
                out = str(work / ("story-vision-%s.vision.json" % tid))
            except Exception:  # noqa: BLE001
                out = ""
            plan, info = _plan_by_vision(vids, _paras, durs, iv,
                                         out_path=out, subject=subject,
                                         intro_sec=intro_sec, outro_sec=outro_sec)
            task["durs"] = durs
            task["plan"] = [list(x) for x in (plan or [])]
            task["plan_info"] = {k: v for k, v in (info or {}).items() if k != "trace"}
            task["plan_hash"] = _paras_hash(_paras)
            task["edge_key"] = "%.1f/%.1f" % (float(intro_sec or 0.0), float(outro_sec or 0.0))
            task["filter_ver"] = "mv3"  # 主题曲MV自动剔除版本：修复前的旧plan作废
            # 🔴 plan 里的 vidx 是素材下标：必须连素材集合一起钉死，
            #    否则补进空镜后复用旧 plan，新素材一个都不会被用上。
            task["vids_hash"] = _vids_hash(vids)
            task["plan_ok"] = bool(plan)
            task["plan_reason"] = "" if plan else str((info or {}).get("reason") or "")
            task["status"] = "done"
            task["current"] = ("配画面完成：%d 段" % len(_paras) if plan
                               else "没配上画面，将按顺序均分")
    except Exception as e:  # noqa: BLE001
        task["status"] = "failed"
        task["error"] = str(e)[:300]
    finally:
        task["elapsed_ms"] = int((time.time() - (task.get("started") or time.time())) * 1000)


@router.post("/api/story/vision/prepare")
def story_vision_prepare(payload: StoryVisionPrepareRequest) -> dict:
    """预读素材画面（顺便按内容配好画面）。全部命中缓存时线程秒回 done，不卡请求。"""
    _inject_tuning_token()
    # 整部剧兜底：前端只传 1 集时，自动把同目录整部剧拉进来（见 _expand_series_from_dir）
    vids = filter_consistent_videos(_vision_videos(payload))
    if not vids:
        raise app.HTTPException(status_code=400, detail="请至少选一段视频主素材；图片只能作为强调画面")
    vids = _expand_series_from_dir(vids)
    # 预读和出片必须拿到**同一串路径**（含强调图片定格片段），否则 plan 的 vidx 全错。
    try:
        for clip in ensure_image_clips(payload.images, app.FFMPEG_BIN):
            if clip not in vids:
                vids.append(clip)
    except Exception as e:  # noqa: BLE001 - 图片失败只跳过强调，不影响主片预读
        _log.warning("[story] 预读强调图片转换失败，已跳过：%s", e)
    if not vids:
        raise app.HTTPException(status_code=400, detail="没有可读的本地视频")
    try:
        import story_vision as sv
    except Exception as e:  # noqa: BLE001
        raise app.HTTPException(status_code=503, detail="画面理解模块不可用：%s" % e)
    iv = max(6.0, min(30.0, float(payload.interval or sv.DEFAULT_INTERVAL)))
    paras = [str(p).strip() for p in (payload.paragraphs or []) if str(p).strip()]
    # 没直接给段落时按「名字+集数」从磁盘读——和 story_render 读的是同一份文件，
    # 这样预读算出的配画面一定能被出片复用（指纹一致）。
    if not paras and (payload.name or "").strip():
        _safe = _story_safe_name(payload.name)
        _ep = max(1, min(int(payload.episode or 1), 12))
        _p = os.path.join(STORY_ROOT, _safe, "draft_ep%s.json" % _ep)
        if os.path.isfile(_p):
            try:
                with open(_p, encoding="utf-8") as fh:
                    paras = [str(x).strip() for x in ((json.load(fh) or {}).get("paragraphs") or [])
                             if str(x).strip()]
            except Exception:  # noqa: BLE001
                paras = []
    lim = max(0, int(payload.limit or 0))
    if lim:
        paras = paras[:lim]
    # 与出片接口同源：帧预算既按集数摊、也按旁白段数自适应（12 段就只读 240 帧）
    _iv, mf = sv.index_budget(len(vids), iv)
    tid = app.uuid.uuid4().hex[:12]
    task = {
        "status": "running",
        "total": len(vids), "done": 0, "current": "", "model": "", "frames": 0,
        "interval": iv, "max_frames": mf, "cached": 0, "error": "",
        "stage": "index", "sentences": len(paras),
        "dialogue_done": 0, "dialogue_total": len(vids), "dialogue_lines": 0,
        "started": time.time(), "elapsed_ms": 0,
    }
    with _VISION_LOCK:
        _VISION_TASKS[tid] = task
    threading.Thread(target=_run_vision_prepare,
                     args=(tid, vids, iv, bool(payload.force), mf, paras,
                           (payload.subject or "").strip(),
                           float(payload.intro_sec or 0.0), float(payload.outro_sec or 0.0)),
                     daemon=True).start()
    est = 0
    try:
        durs = [float(app._probe_video_duration(v) or 0.0) for v in vids]
        est = int(sv.estimate_prepare_seconds(durs, iv, mf, len(paras),
                                              with_dialogue=len(vids) <= 3))
    except Exception:  # noqa: BLE001
        est = 0
    return {"task_id": tid, "status": task["status"], "total": len(vids),
            "cached": 0, "frames": 0, "interval": iv, "max_frames": mf,
            "estimate_seconds": est}


@router.get("/api/story/vision/prepare/{tid}")
def story_vision_prepare_status(tid: str) -> dict:
    task = _VISION_TASKS.get(tid)
    if not task:
        raise app.HTTPException(status_code=404, detail="任务不存在或已过期")
    out = dict(task)
    # 配画面计划本身有几百项，轮询接口没必要每 2.5 秒回传一遍（出片直接从内存取）
    out.pop("plan", None)
    out.pop("durs", None)
    out["elapsed_ms"] = int((time.time() - (task.get("started") or time.time())) * 1000)
    return out
