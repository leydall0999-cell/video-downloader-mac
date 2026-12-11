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


class StoryFullRequest(BaseModel):
    """完整一集：按章节分批生成，避免单次调用撑不住 8000 字。"""
    name: str = ""
    episode: int = 1
    episodes: int = 3
    sections: int = 8
    paragraphs_per_section: int = 25


# job_id -> 进度字典。进程内共享，够用（单机桌面应用，无多副本）
STORY_JOBS = {}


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
    usage = data.get("usage") or {}
    try:
        usage["finish_reason"] = data["choices"][0].get("finish_reason") or ""
    except (KeyError, IndexError, TypeError):
        usage["finish_reason"] = ""
    try:
        content = (data["choices"][0]["message"].get("content") or "").strip()
    except (KeyError, IndexError, TypeError):
        content = ""
    return content, usage


def _strip_fence(text: str) -> str:
    text = text.strip()
    m = re.match(r"^```[a-zA-Z]*\n(.*?)\n```$", text, re.S)
    return m.group(1).strip() if m else text


def _extract_json(text: str):
    """从模型输出里尽力捞出 JSON：先直接解析，再按括号配平截取。

    实测两种失败：① 前面夹一句「好的，方案如下」；② 被 max_tokens 截断（此时无法救，
    由调用方看 finish_reason=length 后加大预算重试）。
    """
    if not text:
        return None
    t = _strip_fence(text)
    try:
        return json.loads(t)
    except Exception:  # noqa: BLE001
        pass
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


# 模型爱在正文里塞「本章盘点/本节小结」这类元叙述，以及夹带英文单词。
# 实测两处都出现过（"neighbours 之类的事"、"according to 《明史》"、"本章盘点的重点：…"），
# 光靠提示词压不住，所以在切段时做确定性清理。
_META_PAT = re.compile(
    r"^(本章|本节|本集)\s*(盘点|小结|总结|要点|回顾|梳理)"
    r"|^(以上|综上|总之)|^总结一下|^小\s*结"
)
_LATIN_PAT = re.compile(r"(?<![A-Za-z])[A-Za-z]{2,}(?![A-Za-z])")
_CJK_PAT = re.compile(r"[\u4e00-\u9fff]")


def _clean_latin(s: str) -> str:
    """中文段落里夹带的英文单词直接摘掉（中文占比足够时才动手，避免误伤专名）。"""
    if len(_CJK_PAT.findall(s)) < 10:
        return s
    s2 = _LATIN_PAT.sub("", s)
    s2 = re.sub(r"\s{2,}", " ", s2).strip()
    s2 = re.sub(r"([，。；：、])\s+", r"\1", s2)   # 「， 之类」→「，之类」
    s2 = re.sub(r"\s+([，。；：、])", r"\1", s2)
    s2 = re.sub(r"^[，、,;；:：]\s*", "", s2)
    return s2 or s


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
        if not s:
            continue
        if _META_PAT.search(s):                        # 元叙述不是解说词，丢掉
            continue
        s = _clean_latin(s)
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


# ─────────────────────── 完整一集：分批生成 ───────────────────────
# 单次调用写不出 8000 字（上下文与一致性都会崩），所以先让模型把一集拆成 N 个章节，
# 再逐章生成：每章带上「全片章节顺序 + 上一章结尾原文」，避免重复与断裂。


def _outline_prompt(name: str, ep_no: int, ep_title: str, ep_summary: str, key_points, sections: int,
                    per_sec: int) -> str:
    pts = "；".join(key_points or []) or "按故事线自然展开"
    return (
        "你是严谨的历史解说总编。正在为「%s」制作第 %d 集《%s》。\n"
        "本集主旨：%s\n本集必须讲到的关键事件：%s\n\n"
        "请把这一集拆成 %d 个**连续**章节，每章大约 %d 段解说（每段 45-90 字）。\n"
        "硬性要求：\n"
        "1. 章节按时间/因果顺序推进，从开场到收尾，**不得重复同一事件**。\n"
        "2. 每章标题要具体（不要「第一部分」这种空标题）。\n"
        "3. 每章给 3 个必须讲到的要点，**每条不超过 30 字**，要带制度、数字、人物关系这类硬信息。\n"
        "4. 只输出 JSON，不要解释、不要代码围栏。格式：\n"
        '{"sections":[{"no":1,"title":"...","points":["...","...","..."]}]}\n'
    ) % (name, ep_no, ep_title, ep_summary, pts, sections, per_sec)


def _section_prompt(name: str, ep_no: int, ep_title: str, ep_summary: str, all_titles, sec, k: int,
                    total: int, prev_tail: str, per_sec: int) -> str:
    order = " → ".join(all_titles) if all_titles else ""
    pts = "；".join(sec.get("points") or [])
    tail = ("上一章结尾是：「%s」——本章开头要自然接上，不要重复上一章讲过的事。\n" % prev_tail) if prev_tail else ""
    return (
        "你在为「%s」第 %d 集《%s》写解说词，本集主旨：%s\n"
        "全片章节顺序：%s\n\n"
        "现在写第 %d/%d 章《%s》，本章必须讲到：%s\n"
        "%s\n"
        "硬性要求：\n"
        "1. 写 %d 段，每段 45-90 字，口语化、可直接拿去配音。\n"
        "2. 只写正史可考内容（如《明史》《明太祖实录》《国榷》等），不得采用演义、野史、影视剧情，"
        "不得虚构对白与心理活动。\n"
        "3. 要讲制度、数字、人物关系这类硬信息，不要只写「很惨」「很厉害」这种空话。\n"
        "4. **全文必须是中文**，禁止夹带任何英文单词（实测模型会冒出 neighbors、actually 这类词），"
        "外来词用中文表述。\n"
        "5. **不要写「本章盘点」「本节小结」「以上就是」这类元叙述**，每一段都必须是能直接配音的正文。\n"
        "6. 每段单独一行，不要编号、不要小标题、不要解释、不要空行。\n"
    ) % (name, ep_no, ep_title, ep_summary, order, k, total, sec.get("title", ""), pts, tail, per_sec)


def _sources_prompt(name: str, ep_title: str) -> str:
    return (
        "「%s」第《%s》集的解说稿刚写完。请列出该稿依据的主要史料 5-8 条，"
        "只要书名/篇名（形如《明史·太祖本纪》），用「、」分隔，一行输出，不要任何解释。"
    ) % (name, ep_title)


def _run_full(job_id: str) -> None:
    job = STORY_JOBS.get(job_id)
    if not job:
        return
    t0 = time.time()
    try:
        name = job["name"]
        ep_no = job["episode"]
        plan_raw, _ = _chat(_plan_prompt(name, job["episodes"]), max_tokens=2400, temperature=0.5)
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
        cur = cur or {"no": ep_no, "title": "第 %d 集" % ep_no, "summary": "按正史故事线展开", "key_points": []}
        job["title"] = cur.get("title", "")
        job["summary"] = cur.get("summary", "")

        # 大纲这一步实测会因 max_tokens 不够被截断（8 章 × 3 要点 ≈ 950 tokens，
        # 给 2000 时 finish_reason=length，JSON 断在半截）。所以：预算给足 + 失败重试一次。
        out_prompt = _outline_prompt(name, ep_no, cur.get("title", ""), cur.get("summary", ""),
                                     cur.get("key_points"), job["sections"], job["per_sec"])
        out_raw, out_usage = _chat(out_prompt, max_tokens=5000, temperature=0.5)
        outline = _extract_json(out_raw)
        secs = (outline or {}).get("sections") or []
        if not secs:
            why = "被截断" if (out_usage or {}).get("finish_reason") == "length" else "不是 JSON"
            job["current"] = "章节大纲%s，加大预算重试…" % why
            out_raw2, out_usage2 = _chat(
                out_prompt + "\n再次强调：只输出 JSON 对象本身，不要任何解释文字、不要代码围栏。",
                max_tokens=6000, temperature=0.2,
            )
            outline = _extract_json(out_raw2)
            secs = (outline or {}).get("sections") or []
            if not secs:
                raise RuntimeError(
                    "章节大纲解析失败（两次都失败，第一次%s）。模型原始输出开头：%s"
                    % (why, (out_raw2 or out_raw)[:160])
                )
        secs = sorted(secs, key=lambda s: int(s.get("no") or 0))
        job["total"] = len(secs)
        job["section_titles"] = [s.get("title", "") for s in secs]

        prev_tail = ""
        for idx, sec in enumerate(secs, 1):
            job["current"] = "第 %d/%d 章《%s》" % (idx, len(secs), sec.get("title", ""))
            lines, _ = _chat(
                _section_prompt(name, ep_no, cur.get("title", ""), cur.get("summary", ""),
                                job["section_titles"], sec, idx, len(secs), prev_tail, job["per_sec"]),
                max_tokens=max(4000, job["per_sec"] * 220),
                temperature=0.8,
            )
            ps, _ = _split_draft(lines)
            if not ps:  # 空返回（思考 token 吃满）→ 重试一次
                lines, _ = _chat(
                    _section_prompt(name, ep_no, cur.get("title", ""), cur.get("summary", ""),
                                    job["section_titles"], sec, idx, len(secs), prev_tail, job["per_sec"]),
                    max_tokens=max(5000, job["per_sec"] * 260),
                    temperature=0.8,
                )
                ps, _ = _split_draft(lines)
            if ps:
                job["paragraphs"].extend(ps)
                prev_tail = " ".join(ps[-2:])
            job["done"] = idx
            job["words"] = sum(len(p) for p in job["paragraphs"])

        src_raw, _ = _chat(_sources_prompt(name, cur.get("title", "")), max_tokens=800, temperature=0.3)
        srcs = [x.strip() for x in re.split(r"[、,，;；\n]", _strip_fence(src_raw)) if x.strip()]
        job["sources"] = [s for s in srcs if s.startswith("《") or "·" in s][:8]

        payload = {
            "name": name, "episode": ep_no, "title": cur.get("title", ""),
            "summary": cur.get("summary", ""), "plan": eps,
            "paragraphs": job["paragraphs"], "sources": job["sources"],
            "words": job["words"], "sections": job.get("section_titles"),
            "elapsed_ms": int((time.time() - t0) * 1000),
        }
        job["saved_path"] = _save(name, payload)
        job["status"] = "done"
        job["elapsed_ms"] = payload["elapsed_ms"]
    except Exception as exc:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = str(exc)[:300]
        job["elapsed_ms"] = int((time.time() - t0) * 1000)


@router.post("/api/story/full/start")
def story_full_start(payload: StoryFullRequest) -> dict:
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

    job_id = app.uuid.uuid4().hex[:12]
    STORY_JOBS[job_id] = {
        "status": "running", "name": name,
        "episode": max(1, min(int(payload.episode or 1), 12)),
        "episodes": max(1, min(int(payload.episodes or 3), 8)),
        "sections": max(2, min(int(payload.sections or 8), 14)),
        "per_sec": max(8, min(int(payload.paragraphs_per_section or 25), 40)),
        "done": 0, "total": 0, "current": "规划章节…",
        "paragraphs": [], "sources": [], "title": "", "summary": "",
        "words": 0, "error": "", "saved_path": "", "started": now,
    }
    app.executor.submit(_run_full, job_id)
    return {"job_id": job_id}


@router.get("/api/story/full/{job_id}")
def story_full_status(job_id: str) -> dict:
    job = STORY_JOBS.get(job_id)
    if not job:
        raise app.HTTPException(status_code=404, detail="任务不存在或已过期")
    return {
        "status": job["status"], "name": job["name"], "episode": job["episode"],
        "title": job.get("title", ""), "done": job["done"], "total": job["total"],
        "current": job.get("current", ""), "section_titles": job.get("section_titles") or [],
        "paragraphs": job["paragraphs"], "sources": job["sources"], "words": job.get("words", 0),
        "error": job.get("error", ""), "saved_path": job.get("saved_path", ""),
        "elapsed_ms": job.get("elapsed_ms") or int((time.time() - (job.get("started") or time.time())) * 1000),
    }
