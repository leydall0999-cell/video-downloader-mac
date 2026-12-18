"""tests/test_launcher_save_token_fallback.py —— 桌面保存桥接 token 兜底守卫。

背景（2026-12-18 复发第 2 次）：成片列表「保存」按钮漏传 token ⇒
save_commentary_file_dialog 裸请求 /api/commentary/{cid}/file 无 Authorization
⇒ 登录门禁 401 ⇒ 面板选好位置、文件零字节落盘，用户「保存了却看不到」。

前端已在三仓库补齐 token + 源码守卫（test_commentary_save_token.py）。
本守卫是最后一道：桌面桥接层 `_local_save_token()` 在 token 缺失/无效时，
从本机 active 账号自签合法 token，令「前端再漏传」也永不 401。

只测纯函数 + 接线在位（棘轮），不 import launcher（会拉 pyobjc / 起 WebView）。
"""
import ast
import json
import os
import pathlib
import sys

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(SERVER_DIR)
LAUNCHER = os.path.join(REPO, "desktop", "desktop_launcher.py")
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

FAILS = 0
CHECKS = 0


def check(desc, cond, extra=""):
    global FAILS, CHECKS
    CHECKS += 1
    if cond:
        print(f"  ✅ {desc}")
    else:
        FAILS += 1
        print(f"  ❌ {desc} | {extra}")


SRC = pathlib.Path(LAUNCHER).read_text(encoding="utf-8")


def _extract_func(name):
    tree = ast.parse(SRC)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            ns = {}
            exec(compile(ast.Module([node], []), LAUNCHER, "exec"), ns)  # noqa: S102
            return ns[name]
    return None


def test_fallback_function():
    fn = _extract_func("_local_save_token")
    check("兜底函数存在", fn is not None)
    if fn is None:
        return
    check("有 token 时原样返回", fn("abc123") == "abc123")
    t = fn("")
    check("无 token 时签出合法格式(token 三段)", isinstance(t, str) and t.count(".") == 2, repr(t))
    if t and t.count(".") == 2:
        import auth_store
        uid = auth_store.verify_token(t)
        check("签出的 token 能被 verify_token 认可", bool(uid), str(uid))
        # 签发者必须是 active 账号（未禁用/未注销）
        users_file = pathlib.Path.home() / ".video-downloader" / "users.json"
        if users_file.exists() and uid:
            data = json.loads(users_file.read_text(encoding="utf-8"))
            users = data.get("users", data) if isinstance(data, dict) else data
            acct = None
            if isinstance(users, list):
                acct = next((u for u in users if u.get("user_id") == uid), None)
            elif isinstance(users, dict):
                acct = users.get(uid)
            check("签给 active 账号", bool(acct) and not acct.get("disabled") and not acct.get("deleted_at"))


def test_wiring():
    # 5 个保存类桥接必须走兜底；2 个非保存类保持原样
    n_fallback = SRC.count("_local_save_token(token)")
    check("保存桥接走兜底(≥5 处)", n_fallback >= 5, f"实得 {n_fallback}")
    # 系统更新/讲史代理仍是 str(token)——不该被兜底影响
    check("非保存类 token 用法保留", SRC.count('"Bearer " + str(token)') >= 2)
    # 兜底函数可读本机 users.json 与 auth_store
    check("兜底读 users.json", "users.json" in SRC)
    check("兜底调 auth_store.issue_token", "auth_store.issue_token" in SRC)


if __name__ == "__main__":
    print("== test_launcher_save_token_fallback ==")
    test_fallback_function()
    test_wiring()
    print(f"\n结果: {CHECKS - FAILS}/{CHECKS} 通过")
    sys.exit(1 if FAILS else 0)
