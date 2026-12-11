"""server/routers/story.py — AI 讲史（2026-12-11）

给一个历史人物名字 → 分集方案 → 单集逐段文稿（可逐段让模型精修）。

设计要点（都是实测踩出来的，别改回去）：
1. **必须传 `reasoning_effort=low`**。受管模型 glm-5.3-flashx「始终思考」，
   传 `thinking:{type:disabled}` 会 400（code 1210）；不传 low 时思考 token 会把
   max_tokens 吃光，`content` 返回空串（实测 1500 / 4000 都空，4000 里 3998 是思考）。
2. **max_tokens 给足**。单集 12 段建议 ≥3000，分集方案 ≥1200。
3. **base_url 拼接口要防重复版本段**。受管 base_url 形如
   `https://open.bigmodel.cn/api/paas/v4`，已带版本段就直接拼 `/chat/completions`，
   否则会拼成 `/v4/v1/chat/completions` 而 404。
4. 文稿落盘到 `~/WorkBuddy/创作/讲史/<名字>/draft_ep<N>.json`，与讲史 skill 的目录约定一致。
"""
import json
import os
import re
import time
import urllib.error
import urllib.request

import app
from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter()

STORY_ROOT = os.path.join(os.path.expanduser("~"), "WorkBuddy", "创作", "讲史")


class StoryDraftRequest(BaseModel):
    name: str = ""
    episode: int = 1
    paragraphs: int = 12
    episodes: int = 3


class StoryPolishRequest(BaseModel):
    name: str = ""
    text: str = ""
    instruction: str = ""


def _llm_config():
    cfg = app.get_llm_config() or {}
    base = (cfg.get("base_url") or "").strip().rstrip("/")
    key = (cfg.get("api_key") or "").strip()
    model = (cfg.get("model") or "").strip()
    if not base or not key:
        raise app.HTTPException(status_code=503, detail="云端模型未就绪（管理员受管配置缺失）")
    return base, key, model


def _chat_url(base: str) -> str:
    tail = base.rsplit("/", 1)[-1].lower()
    if tail in ("v1", "v2", "v3", "v4"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _chat(prompt: str, max_tokens: int = 3000, temperature: float = 0.7, timeout: int = 240):
    """单次对话调用。返回 (正文, usage)。"""
    base, key, model = _llm_config()
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "reasoning_effort": "low",
    }
    req = urllib.request.Request(
        _chat_url(base),
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # noqa: PERF203
        body = ""
        try:
            body = exc.read().decode("utf-8", "ignore")[:200]
        except Exception:  # noqa: BLE001
            pass
        raise app.HTTPException(status_code=502, detail="模型调用失败（HTTP %s）：%s" % (exc.code, body))
    except Exception as exc:  # noqa: BLE001
        raise app.HTTPException(status_code=502, detail="模型调用失败：%s" % exc)
    try:
        content = (data["choices"][0]["message"].get("content") or "").strip()
    except (KeyError, IndexError, TypeError):
        content = ""
    return content, data.get("usage") or {}


def _strip_fence(text: str) -> str:
    text = text.strip()
    m = re.match(r"^```[a-zA-Z]*\n(.*?)\n```$", text, re.S)
    return m.group(1).strip() if m else text


def _plan_prompt(name: str, episodes: int) -> str:
    return (
        "你是严谨的历史解说总编。请为「%s」规划 %d 集纪录片式的解说分集方案。\n"
        "硬性要求：\n"
        "1. 只依据正史（如《史记》《汉书》《三国志》《后汉书》等）与可靠学术研究，不得采用演义、小说、影视剧情。\n"
        "2. 集数由故事线自然节点决定，标题要具体（不要「第一集」这种空标题）。\n"
        "3. 每集给一句话主旨 + 3 个必须讲到的关键事件。\n"
        "4. 只输出 JSON，不要任何解释、不要代码围栏。格式：\n"
        '{"episodes":[{"no":1,"title":"...","summary":"...","key_points":["...","...","..."]}]}\n'
    ) % (name, episodes)


def _draft_prompt(name: str, ep_title: str, ep_summary: str, key_points, paragraphs: int) -> str:
    pts = "；".join(key_points or []) or "按故事线自然展开"
    return (
        "你是历史解说撰稿人，正在为「%s」写第 %s 集的解说词。\n"
        "本集主旨：%s\n本集必须讲到的关键事件：%s\n\n"
        "硬性要求：\n"
        "1. 只写正史可考的内容（史书原文口径），不得出现演义情节、不得虚构对白和心理活动。\n"
        "2. 共写 %d 段，每段 45-90 字，口语化、能直接拿去配音。\n"
        "3. 每段单独一行，不要编号、不要「第X段」、不要空行、不要任何解释或标题。\n"
        "4. 写完后另起一行输出「===出处===」，然后用一行列出本集引用的 3-6 条史料出处"
        "（形如《史记·白起王翦列传》），用「、」分隔。\n"
    ) % (name, ep_title, ep_summary, pts, paragraphs)


def _split_draft(text: str):
    text = _strip_fence(text)
    body, sources = text, ""
    if "===出处===" in text:
        body, sources = text.split("===出处===", 1)
    lines = []
    for raw in body.splitlines():
        s = raw.strip()
        if not s:
            continue
        s = re.sub(r"^\s*\d+[.、)）]\s*", "", s)          # 去掉模型自作主张的编号
        s = re.sub(r"^第[一二三四五六七八九十百\d]+段[：:]\s*", "", s)
        if s:
            lines.append(s)
    src_list = [x.strip() for x in re.split(r"[、,，;；]", sources.strip()) if x.strip()]
    return lines, src_list


def _save(name: str, payload: dict) -> str:
    safe = re.sub(r"[\\/:*?\"<>|]", "_", name).strip() or "未命名"
    d = os.path.join(STORY_ROOT, safe)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "draft_ep%s.json" % payload.get("episode", 1))
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    return path


@router.post("/api/story/draft")
def story_draft(payload: StoryDraftRequest) -> dict:
    """生成分集方案 + 指定集文稿（真调模型，约十几秒）。"""
    name = (payload.name or "").strip()
    if not name:
        raise app.HTTPException(status_code=400, detail="请先输入一个历史人物名字")
    if len(name) > 20:
        raise app.HTTPException(status_code=400, detail="名字太长了")
    episode = max(1, min(int(payload.episode or 1), 12))
    paragraphs = max(4, min(int(payload.paragraphs or 12), 40))
    episodes = max(1, min(int(payload.episodes or 3), 8))

    t0 = time.time()
    plan_raw, plan_usage = _chat(_plan_prompt(name, episodes), max_tokens=1600, temperature=0.5)
    plan = {}
    try:
        plan = json.loads(_strip_fence(plan_raw))
    except Exception:  # noqa: BLE001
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

    draft_raw, draft_usage = _chat(
        _draft_prompt(name, cur.get("title", ""), cur.get("summary", ""), cur.get("key_points"), paragraphs),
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
    return out


@router.post("/api/story/polish")
def story_polish(payload: StoryPolishRequest) -> dict:
    """按用户要求精修单段文稿。"""
    text = (payload.text or "").strip()
    if not text:
        raise app.HTTPException(status_code=400, detail="段落内容为空")
    instruction = (payload.instruction or "").strip() or "更口语、更有钩子，保持史实不变"
    name = (payload.name or "").strip()
    prompt = (
        "下面是一段历史解说词%s，请按这个要求改写：%s\n"
        "硬性要求：只改表达，不改史实；不得加入演义情节；只输出改写后的一段正文，"
        "不要解释、不要引号、不要编号。\n\n原文：\n%s"
        % ("（人物：%s）" % name if name else "", instruction, text)
    )
    content, usage = _chat(prompt, max_tokens=1200, temperature=0.8)
    content = _strip_fence(content).strip().strip('"').strip()
    if not content:
        raise app.HTTPException(status_code=502, detail="模型没有返回内容，请重试")
    return {"text": content, "usage": usage}
