"""讲史「自动找素材没增加素材」回归（2026-12-12）。

用户原话：「这个素材不足我点击自动寻找素材也没有增加素材啊」+ 截图：
12 段文稿、参考视频 110 秒、旁白需 168 秒，点「开始出片」报
「参考视频太短…请换更长的视频，或把出片段数调到 7 段以内」。

三个叠加的缺陷（都实测过）：
1. 前端 findMaterials 里有一行 `downloadedItems = []` —— 它是「已下载到本机」
   的唯一数据源，每点一次「自动找素材」就把之前下好的素材从素材池里删掉，
   列表回到只剩本机那 3 条。文件还在磁盘，UI 忘了它 ⇒ 用户觉得「点了没反应」。
2. 「自动找素材」只把候选列出来，还要用户一条条点「下载这个」，缺口一秒都没补。
   联网 0 条时更是什么都不显示（online_error 只在两个列表都空时才展示）。
3. 后端 `_build_material_reel` 抛**非** InsufficientMaterial 异常时被静默吞掉，
   退回「单条均分」，紧接着被长度闸门拦成 400「参考视频太短」——
   用户照这句话去换更长的视频，只会再撞一次，真实原因（拼接失败）永远看不到。

这组用例钉死以上三条不许回归。
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("VDL_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("VDL_LOGIN_GATE", "0")

ROOT = Path(__file__).resolve().parents[2]
STORY_PY = ROOT / "server" / "routers" / "story.py"
APP_JS = ROOT / "web" / "app.js"


def _strip_comments(src: str, marker: str) -> str:
    """去掉整行注释再断言 —— 注释里会引用旧文案（「不许再出现 XX」），
    直接对全文断言等于把说明文字当成代码缺陷。"""
    out = []
    for line in src.splitlines():
        if line.lstrip().startswith(marker):
            continue
        out.append(line)
    return "\n".join(out)


def _story_src() -> str:
    return _story_src_raw()


def _story_src_raw() -> str:
    return STORY_PY.read_text(encoding="utf-8")


def _app_js() -> str:
    return _app_js_raw()


def _app_js_raw() -> str:
    return APP_JS.read_text(encoding="utf-8")


def _story_code() -> str:
    return _strip_comments(_story_src_raw(), "#")


def _js_code() -> str:
    return _strip_comments(_app_js_raw(), "//")


def test_no_misleading_video_too_short_error():
    """「参考视频太短…请换更长的视频」这句误导文案不许回归。

    素材不够是「缺素材」，不是「视频太短」；照前者去换视频是白跑。
    """
    code = _story_code()
    assert "参考视频太短" not in code
    assert "请换更长的视频" not in code


def test_single_short_material_returns_need_material():
    """单条素材撑不满时也必须回 need_material，交给前端自动补素材。"""
    src = _story_src()
    # 找到 else 分支（单条均分）里那段判定
    tail = src.split("    else:", 1)[-1]
    seg = tail.split("step = dur / len(paras)", 1)[0]
    assert "need > dur * 0.95" in seg
    assert '"status": "need_material"' in seg
    assert '"gap"' in seg and '"suggest"' in seg


def test_reel_failure_returns_real_reason():
    """拼接抛别的异常时要回 material_error + 真实原因，不能伪装成「视频太短」。"""
    src = _story_src()
    seg = src.split("素材带拼接失败，退回单条均分", 1)[1].split("if reel_path:", 1)[0]
    assert '"status": "material_error"' in seg
    assert "素材拼接失败：%s" in seg
    assert "need > dur * 0.95" in seg


def test_frontend_keeps_downloaded_items():
    """findMaterials 不许再清 downloadedItems（清了就等于丢掉已下素材）。"""
    js = _js_code()
    # 用「函数末尾的绑定语句」当边界：findMaterials 内部有大量匿名 function，
    # 按 "function " 切会切在 .then(function (r) 上，切出来的片段不足整函数。
    # 定位串只写到左括号「function findMaterials(」，兼容无参版 findMaterials()
    # 与加了 folder 参数的 findMaterials(folder)（本地文件夹找素材功能）两种签名。
    body = js.split("function findMaterials(", 1)[1].split("findBtn.addEventListener", 1)[0]
    assert "downloadedItems = []" not in body
    # 但必须重新画「已下载到本机」区块（DOM 已被 textContent='' 清掉）
    assert "renderDownloaded();" in body


def test_frontend_actually_downloads_on_find_materials():
    """「自动找素材」要真的下素材：有 ensureEnoughMaterial + autoGrabMaterials。"""
    js = _app_js()
    assert "function ensureEnoughMaterial(" in js
    assert "function autoGrabMaterials(" in js
    assert "function materialSeconds(" in js
    # 缺口判定按后端给的 need_seconds，不能自己拍脑袋
    assert "d && d.need_seconds" in js
    # 下完要自动选一条，用户不用再点
    assert "pickClean(downloadedItems) || pickClean(lastCandidates)" in js


def test_frontend_reports_empty_online():
    """联网 0 条/失败时必须给一句明确说明，不能静默什么都不加。"""
    js = _app_js()
    assert "联网查找失败（" in js
    assert "本机素材还差约 " in js


def test_frontend_handles_material_error():
    """后端新状态 material_error 必须有对应提示分支。"""
    js = _js_code()
    assert "d.status === 'material_error'" in js
    assert "素材拼接失败：" in js


def test_reel_never_hardcodes_libx264():
    """素材带编码器不能写死 libx264。

    分发版 ffmpeg 是 LGPL 构建（只有 h264_videotoolbox / libopenh264 / mpeg4），
    实测 `-c:v libx264 -preset veryfast` 直接报 `Unrecognized option 'preset'`（rc=8）。
    后果比报错更糟：异常被上层吞掉 → 退回单条均分 → 用户看到「参考视频太短」。
    开发机用 Homebrew ffmpeg（有 libx264）永远测不出来，所以必须用源码守卫钉死。
    """
    code = _strip_comments((ROOT / "server" / "reel_builder.py").read_text(encoding="utf-8"), "#")
    assert "libx264" not in code
    assert "h264_args" in code


def test_ffprobe_prefers_ffmpeg_sibling():
    """ffprobe 必须优先取 ffmpeg 同目录：打包版 ffprobe 就在 FFMPEG_BIN 旁边，
    但 PATH 里没有，靠运行时探测一旦落空就让素材带拼不出来。"""
    code = _strip_comments(_story_src_raw(), "#")
    seg = code.split("def _ffprobe_bin()", 1)[1].split("def ", 1)[0]
    # 同目录直查必须排在任何 PATH/which 之前
    assert seg.index('os.path.join(d, "ffprobe")') < seg.index("shutil.which")
