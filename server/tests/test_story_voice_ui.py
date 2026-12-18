"""讲史支持「配音与音量 + 音色选择 + 语音克隆」接线守卫（2026-12-18）。

纯源码断言，不启动服务、不联网。
背景：用户要求把解说模块的「配音与音量」搬到 AI 讲史 —— 同一张卡在两个视图间
复用同一份 DOM（切视图搬节点），讲史出片时把 音色(voice) / 引擎(tts_provider)
带给 /api/story/render，后端再透传给 _commentary_run。
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WEB = os.path.join(ROOT, "web")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_story_render_accepts_and_forwards_tts_provider():
    src = _read(os.path.join(ROOT, "server", "routers", "story.py"))
    assert "tts_provider: str = \"\"" in src, "StoryRenderRequest 缺 tts_provider 字段"
    assert "tts_provider=(payload.tts_provider or \"\").strip()" in src, \
        "story_render 没把 tts_provider 传给 _commentary_run（克隆引擎不会生效）"


def test_web_card_shared_between_commentary_and_story():
    html = _read(os.path.join(WEB, "index.html"))
    js = _read(os.path.join(WEB, "app.js"))
    css = _read(os.path.join(WEB, "styles.css"))
    assert 'id="comVolHome"' in html, "解说侧缺配音卡原位置锚点"
    assert 'id="storyVoiceHost"' in html, "讲史出片面板缺配音卡挂载点"
    assert "storyVoiceHost" in js and "comVolHome" in js, "切换视图未搬移配音卡"
    assert "isStory ? _volHost : _volHome" in js
    # 两个弹窗（录制/全部音色）挂到 body，否则讲史视图下父容器 hidden 打不开
    assert "comVoiceRecModal" in js and "document.body.appendChild(_d)" in js
    # 讲史出片把音色/引擎带给后端
    assert "voice: _svVoice" in js and "tts_provider: _svProv" in js
    assert "__my_voice__" in js, "讲史未识别「我的音色（克隆）」哨兵值"
    # 样式作用域放宽到讲史
    assert ":is(#commentaryView, #storyView) .com-myvoice-grid" in css
    assert ".story-voice-host" in css
