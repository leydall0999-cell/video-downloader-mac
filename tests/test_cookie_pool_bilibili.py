#!/usr/bin/env python3
"""验证 bilibili.com 被纳入公共 Cookie 池白名单。"""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

# 隔离 cookie 池目录到临时目录，避免真实池/其他测试残留数据污染断言
os.environ["VDL_COOKIE_POOL_DIR"] = tempfile.mkdtemp(prefix="vdl_pool_test_")
os.environ["VDL_COOKIE_ENC_KEY"] = "test-key-1234567890"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))

import cookie_pool


def test_bilibili_in_root_domains():
    roots = cookie_pool._root_domains()
    assert "bilibili.com" in roots, f"bilibili.com 不在白名单：{roots}"


def test_bilibili_allowed_with_www():
    assert cookie_pool.is_allowed("www.bilibili.com") is True
    assert cookie_pool.is_allowed("bilibili.com") is True


def test_bilibili_subdomain_fallback():
    # www.bilibili.com 不在白名单，但 get_cookie 会按候选域回退到 bilibili.com 池文件
    # 🔴 入池会先验真（add_cookie → verify_cookie 真打 B 站 nav）。本用例要验的是
    #    「子域回退」这条路径，跟网络无关；真打会让它在有网时被拒（假 Cookie 判无效）。
    #    这里把验真钉成「验真通过（True）」—— 注意不能钉 None：
    #    红队 2026-12-23 起入池是 **fail-closed**（只有 True 才收，None/False 一律拒），
    #    钉 None 会让本用例恒失败。验真本身由 test_cookie_pool_identity.py 覆盖。
    header = "SESSDATA=subdomain"
    with patch.object(cookie_pool, "verify_cookie", lambda d, h: True):
        assert cookie_pool.add_cookie("bilibili.com", header) is True
        got = cookie_pool.get_cookie("www.bilibili.com")
    assert got == header, f"www.bilibili.com 未回退到 bilibili.com 池: {got}"
    f = cookie_pool._pool_file("bilibili.com")
    if f.exists():
        f.unlink()


def test_bilibili_add_and_get_cookie():
    header = "SESSDATA=testvalue; bili_jct=another"
    with patch.object(cookie_pool, "verify_cookie", lambda d, h: True):
        assert cookie_pool.add_cookie("www.bilibili.com", header) is True
        got = cookie_pool.get_cookie("www.bilibili.com")
    assert got == header, f"get_cookie 返回不一致: {got}"
    # 清理
    f = cookie_pool._pool_file("bilibili.com")
    if f.exists():
        f.unlink()


def test_bilibili_add_rejects_unverifiable_cookie():
    """入池 fail-closed 守卫：验真「验不了（None）」时**不得**入池。

    红队 2026-12-23：原实现只有明确 False 才拒，None（网络抖动/无法判定）
    会被当成通过 —— 于是「随便塞一段假 Cookie」也能进公共池，再下发给所有用户。
    """
    header = "SESSDATA=unverifiable"
    with patch.object(cookie_pool, "verify_cookie", lambda d, h: None):
        assert cookie_pool.add_cookie("bilibili.com", header) is False
    assert cookie_pool.get_cookie("bilibili.com") is None


if __name__ == "__main__":
    test_bilibili_in_root_domains()
    test_bilibili_allowed_with_www()
    test_bilibili_subdomain_fallback()
    test_bilibili_add_and_get_cookie()
    test_bilibili_add_rejects_unverifiable_cookie()
    print("✅ B站 Cookie 池白名单测试通过")
