# -*- coding: utf-8 -*-
"""守卫：新片场专用解析器必须补齐 media API 的四个鉴权参数。

2026-12-18 事故复盘：yt-dlp 内置 XinpianchangIE 只传 appKey 一个参数请求
`mod-api.xinpianchang.com/.../media/{vid}`，站点升级鉴权后恒返回
`{"status":10031,"message":"invalid play token"}`。一度据此误判为
「API 签名墙 / 受限不入库」并写进清单。真实前端请求带四个 query 参数
（appKey + token + expiredAt + extend），全在网页 __NEXT_DATA__ 里。

2026-12-18 晚本机端到端验证通过：probe() 解析出 720p/360p 两个 mp4，
format 自带 Range/Referer/UA 头，Range 拉流返回 206 + 256KB。

这个 bug 的教训是「拿旧解析器的一次 403 当平台不可解」。故源码级守卫：
钉死四参数 + Range 头 + probe 分支 + 三仓库同步，任何人回退到只传 appKey
都会让离线套件立刻红。

覆盖范围：桌面版 / 网页版 / Windows 版三个活跃仓库的 server/downloader.py。
"""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]          # video-downloader-app
WS = ROOT.parent                                    # WorkBuddy
DOWNLOADERS = [
    ROOT / "server" / "downloader.py",              # 桌面版（主仓）
    WS / "video-downloader" / "server" / "downloader.py",     # 网页版
    WS / "video-downloader-win" / "server" / "downloader.py", # Windows 版
]


def _func_body(src: str) -> str:
    """截取 _xinpianchang_info 函数体（从 def 到下一个顶层 def）。"""
    i = src.find("def _xinpianchang_info(")
    if i < 0:
        return ""
    j = src.find("\ndef ", i + 1)
    return src[i:j if j > 0 else len(src)]


@pytest.mark.parametrize("path", DOWNLOADERS, ids=["app", "web", "win"])
def test_xinpianchang_parser_present(path):
    assert path.exists(), f"缺少 {path}"
    assert "def _xinpianchang_info(" in path.read_text(encoding="utf-8"), \
        f"{path.name} 缺少新片场专用解析器"


@pytest.mark.parametrize("path", DOWNLOADERS, ids=["app", "web", "win"])
def test_media_api_four_params(path):
    """media API 必须带 appKey/token/expiredAt/extend 四参数，缺一即红。"""
    body = _func_body(path.read_text(encoding="utf-8"))
    assert body, f"{path.name} 无函数体"
    for key in ("appKey", "token", "expiredAt", "extend"):
        assert key in body, f"{path.name} 缺少鉴权参数 {key}"
    assert "userInfo,userStatus" in body, f"{path.name} extend 值不对"
    assert "mod-api.xinpianchang.com" in body


@pytest.mark.parametrize("path", DOWNLOADERS, ids=["app", "web", "win"])
def test_no_appkey_only_regression(path):
    """禁止回退到「只传 appKey」（这正是恒 403 的旧 bug）。"""
    body = _func_body(path.read_text(encoding="utf-8"))
    # api_params 字典必须同时含四键；不允许出现只构造 appKey 的形态
    assert '"appKey": appkey' in body or "'appKey': appkey" in body
    assert "expired" in body and "token" in body, \
        f"{path.name} 疑似回退到只传 appKey"


@pytest.mark.parametrize("path", DOWNLOADERS, ids=["app", "web", "win"])
def test_progressive_range_header(path):
    """progressive mp4 必带 Range: bytes=0-（不带 CDN 403，yt-dlp 源码亦注明）。"""
    body = _func_body(path.read_text(encoding="utf-8"))
    assert "progressive" in body, f"{path.name} 未解析 progressive"
    assert "bytes=0-" in body, f"{path.name} 缺少 Range 头"


@pytest.mark.parametrize("path", DOWNLOADERS, ids=["app", "web", "win"])
def test_probe_dispatches_xinpianchang(path):
    """probe 必须把 xinpianchang.com 分发到专用解析器。"""
    src = path.read_text(encoding="utf-8")
    assert '"xinpianchang.com" in (host or "")' in src, \
        f"{path.name} probe 未接入新片场分支"
    assert "return _xinpianchang_info(" in src


def test_three_repos_in_sync():
    """三仓库的关键实现要素必须一致（防止只改一处）。"""
    bodies = [_func_body(p.read_text(encoding="utf-8")) for p in DOWNLOADERS]
    key_lines = [
        'api_params = {"appKey": appkey, "token": token, "expiredAt": expired,',
        '"extend": "userInfo,userStatus"}',
        '"Range": "bytes=0-"',
    ]
    for line in key_lines:
        hits = [line in b for b in bodies]
        assert all(hits) or not any(hits), \
            f"三仓库不一致：{line!r} -> {hits}"
