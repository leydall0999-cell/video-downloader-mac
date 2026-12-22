"""server/tests/test_story_credit_gate.py — 讲史 AI 积分门禁守卫（2026-12-22）。

契约（与解说同口径，但讲史是独立功能，不串台）：
  1. 三个独立计费项 story_write / story_polish / story_render，单价走后台 plans.json 覆盖层；
  2. 入口 `_story_precheck` **只读**：余额不足抛 402 MEMBER_QUOTA|，不扣分、不烧试用名额；
  3. 产出成功落盘/出片后才 `_story_charge_on_success` 真扣，失败根本不调用；
  4. 讲史渲染复用 app._commentary_charge_on_success 落账口，但 `story=True` 走独立扣费，
     **不消耗解说 cloud_commentary 每日次数**，且 `billing["charged"]` 幂等；
  5. story_render 按成片时长「50 积分/半小时，不足半小时按半小时」向上取整。

运行：
    cd server && python -m pytest tests/test_story_credit_gate.py -v
    cd server && python tests/test_story_credit_gate.py
"""
import os
import pathlib
import sys
import tempfile

_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

import app as server_app  # noqa: E402  先完成 app 初始化，避免 routers 循环导入
import membership as mem  # noqa: E402
import user_membership as umem  # noqa: E402
from routers import story as story_router  # noqa: E402

_TMPS: list[str] = []
_PASS = 0
_FAILS: list[str] = []


def check(label: str, ok: bool, hint: str = "") -> None:
    global _PASS
    if ok:
        _PASS += 1
        print(f"  ✅ {label}")
    else:
        _FAILS.append(label)
        print(f"  ❌ {label}" + (f" — {hint}" if hint else ""))


def _new_store(credits: int = 0) -> "mem.MembershipStore":
    d = tempfile.mkdtemp(prefix="vdl_story_gate_")
    _TMPS.append(d)
    st = mem.MembershipStore(path=pathlib.Path(d) / "member.json")
    if credits > 0:
        st.add_credits(credits, reason="test_seed")
    return st


def _balance(st: "mem.MembershipStore") -> int:
    bal = st.credits_balance() or {}
    return int(bal.get("perm", 0)) + int(bal.get("gift", 0)) + int(bal.get("total", 0))


class _Patch:
    """把 store 解析换成临时账本替身，绝不碰用户真实 ~/.video-downloader 积分。"""

    def __init__(self, store):
        self.store = store
        self._old = {}

    def __enter__(self):
        self._old["current_member_store"] = umem.current_member_store
        self._old["store_for_owner"] = umem.store_for_owner
        umem.current_member_store = lambda request=None: self.store
        umem.store_for_owner = lambda owner="": self.store
        return self

    def __exit__(self, *_exc):
        umem.current_member_store = self._old["current_member_store"]
        umem.store_for_owner = self._old["store_for_owner"]


class _Req:
    """最小 request 替身：不登录、无设备标识 → owner 为空，供 _task_owner 读取。"""

    headers = {}
    query_params = {}


def test_a_price_table() -> None:
    print("\n[A] 讲史计费项登记与默认价")
    for op, want in (("story_write", 50), ("story_polish", 5), ("story_render", 50)):
        check(f"{op} 单价={want}", mem.credit_cost(op) == want,
              f"实际={mem.credit_cost(op)}")
        check(f"{op} 在 ALLOWED_CREDIT_OPS", op in mem.ALLOWED_CREDIT_OPS)
        row = mem.AI_CREDIT_COSTS[op]
        check(f"{op} 有 where/name/note", all(row.get(k) for k in ("where", "name", "note")))


def test_b_render_units() -> None:
    print("\n[B] 渲染按半小时向上取整（写稿/润色恒 1 次）")
    for dur, want in ((0, 1), (900, 1), (1800, 1), (1801, 2), (3600, 2), (5401, 4)):
        b = story_router._story_bill("story_render", dur)
        check(f"story_render {dur}s → {want} 单位 / {want * 50} 积分",
              b["units"] == want and b["cost"] == want * 50 and b["story"] is True,
              f"实际 units={b['units']} cost={b['cost']}")
    check("story_write 不按时长乘单位",
          story_router._story_bill("story_write", 7200)["cost"] == 50)
    check("story_polish 不按时长乘单位",
          story_router._story_bill("story_polish", 7200)["cost"] == 5)


def test_c_precheck_readonly() -> None:
    print("\n[C] 入口预检只读：不足 402，不扣分、不烧试用名额")
    d = tempfile.mkdtemp(prefix="vdl_story_trial_")
    _TMPS.append(d)
    # 🔴 必须隔离 VDL_DATA_DIR（不是 VDL_HOME）：membership._base_dir() 只看
    #   VDL_DATA_DIR。跑全量套件时它被运行器固定成共用目录，这里一旦直接
    #   save_plan_overrides(free_trial.enabled=false) 就会把共用 plans.json 写脏，
    #   后面依赖「默认试用开」的套件全红（test_matting_credit_gate /
    #   test_commentary_precheck 实测被污染）。
    old_data_dir = os.environ.get("VDL_DATA_DIR")
    os.environ["VDL_DATA_DIR"] = d
    mem._PLAN_OVERRIDE_CACHE = None
    st = _new_store(0)
    try:
        mem.save_plan_overrides({"free_trial": {"enabled": False}})
        mem._PLAN_OVERRIDE_CACHE = None
        with _Patch(st):
            try:
                story_router._story_precheck(_Req(), "story_write")
                raised = ""
            except server_app.HTTPException as e:
                raised = str(e.detail)
            check("0 积分且无试用名额 → 402 MEMBER_QUOTA|", "MEMBER_QUOTA|" in raised, raised)
            check("预检后余额仍为 0", _balance(st) == 0)
            check("预检未消耗试用名额", not (st._state.get("trials") or {}))
            st.add_credits(50, reason="test_seed2")
            before = _balance(st)
            bill = story_router._story_precheck(_Req(), "story_write")
            check("50 积分放行并产出账单", bill["cost"] == 50 and bill["op"] == "story_write")
            check("放行预检余额不变（只读）", _balance(st) == before)
    finally:
        if old_data_dir is None:
            os.environ.pop("VDL_DATA_DIR", None)
        else:
            os.environ["VDL_DATA_DIR"] = old_data_dir
        mem._PLAN_OVERRIDE_CACHE = None


def test_d_charge_on_success() -> None:
    print("\n[D] 产出成功后真扣，且不消耗解说每日次数")
    st = _new_store(200)
    with _Patch(st):
        bill = story_router._story_bill("story_render", 1900, owner="u:test")
        check("成片 1900s → 2 单位 / 100 积分", bill["cost"] == 100 and bill["units"] == 2)
        before = _balance(st)
        res = story_router._story_charge_on_success(bill)
        check("扣费返回成功", res.get("ok") and res.get("charged") == ["story_render"])
        check("余额精确扣 100", _balance(st) == before - 100,
              f"before={before} after={_balance(st)}")
        daily = st.quota_state("cloud_commentary")
        check("未消耗解说 cloud_commentary 每日次数", int(daily.get("used", 0)) == 0,
              f"daily={daily}")

        # 通过 app 统一落账口（讲史渲染真实路径）：幂等 + story 分支
        job = {
            "billing": story_router._story_bill("story_write", owner="u:test"),
            "logs": [], "steps": [],
        }
        server_app.commentary_jobs["test_story_gate_job"] = job
        try:
            before2 = _balance(st)
            server_app._commentary_charge_on_success("test_story_gate_job")
            check("app 落账口按 story 分支扣 50", _balance(st) == before2 - 50,
                  f"before={before2} after={_balance(st)}")
            check("账单 charged 置位", job["billing"].get("charged") is True)
            server_app._commentary_charge_on_success("test_story_gate_job")
            check("重复调用幂等（不再扣）", _balance(st) == before2 - 50)
            check("未碰解说每日次数", int(st.quota_state("cloud_commentary").get("used", 0)) == 0)
        finally:
            server_app.commentary_jobs.pop("test_story_gate_job", None)


def test_e_override_layer() -> None:
    print("\n[E] 后台改价覆盖层对讲史生效（隔离 VDL_HOME）")
    d = tempfile.mkdtemp(prefix="vdl_story_ov_")
    _TMPS.append(d)
    old_home = os.environ.get("VDL_HOME")
    os.environ["VDL_HOME"] = d
    try:
        mem.save_plan_overrides({"credit_costs": {"story_write": 33}})
        mem._PLAN_OVERRIDE_CACHE = None
        check("story_write 覆盖为 33", mem.credit_cost("story_write") == 33)
        check("_story_bill 跟随覆盖价", story_router._story_bill("story_write")["cost"] == 33)
        mem.save_plan_overrides({"credit_costs": {"story_write": None}})
        mem._PLAN_OVERRIDE_CACHE = None
        check("移除覆盖后落回 50", mem.credit_cost("story_write") == 50)
    finally:
        if old_home is None:
            os.environ.pop("VDL_HOME", None)
        else:
            os.environ["VDL_HOME"] = old_home
        mem._PLAN_OVERRIDE_CACHE = None


def test_f_usage_table_and_admin_gate() -> None:
    """2026-12-23：讲史必须在使用统计表、后台扣费点登记、状态账单里都看得见。"""
    print("\n[F] 讲史在使用统计 / 后台扣费登记 / 任务账单中可见")
    import membership as mem2
    st = _new_store(0)
    rows = {r["key"]: r for r in mem2.feature_usage_status(st)}
    for key, name, cost, unit in (
        ("credit_story_write", "AI 讲史 · 写稿", 50, None),
        ("credit_story_polish", "AI 讲史 · 润色", 5, None),
        ("credit_story_render", "AI 讲史 · 出片", 50, "半小时"),
    ):
        r = rows.get(key)
        check(f"[使用统计] {key} 行存在", r is not None)
        if r:
            check(f"[使用统计] {name} 名称正确", r.get("name") == name, str(r.get("name")))
            check(f"[使用统计] {name} 单价={cost}", int(r.get("credit_cost") or 0) == cost,
                  str(r.get("credit_cost")))
            check(f"[使用统计] {name} 计价单位={unit}", r.get("credit_unit") == unit,
                  str(r.get("credit_unit")))
            check(f"[使用统计] {name} 无日配额（体验剩余显示 —）", r.get("daily_limit") is None)

    # 后台成本表：三个讲史 op 都必须判为「已接入扣费」，不能误标未接入
    try:
        sys.path.insert(0, os.path.join(_SERVER_DIR, "routers"))
        import admin as admin_mod
        for op in ("story_write", "story_polish", "story_render"):
            check(f"[后台] {op} _has_cost_gate=True", admin_mod._has_cost_gate(op) is True)

        # 冻结包（正式 App）不随包分发 server/*.py ⇒ 读不到源码时必须退回信任
        # 登记表，否则后台把全部计费项（含讲史三项）误标「⚠ 未接入扣费」。
        _had_frozen = hasattr(sys, "frozen")
        _old_frozen = getattr(sys, "frozen", None)
        try:
            sys.frozen = True
            for op in ("story_write", "story_polish", "story_render", "commentary_llm"):
                check(f"[后台/冻结包] {op} 仍判已接入（信任登记表）",
                      admin_mod._has_cost_gate(op) is True)
            check("[后台/冻结包] 未登记项仍为 False（不多报）",
                  admin_mod._has_cost_gate("matting_cloud_enhance") is False)
        finally:
            if _had_frozen:
                sys.frozen = _old_frozen
            else:
                delattr(sys, "frozen")
    except Exception as exc:  # noqa: BLE001
        check("[后台] 可导入 admin 并校验扣费点", False, str(exc))

    # 任务状态接口回传脱敏账单（出片完成时前端才能显示本次扣费）
    fake_job = {
        "status": "completed", "error": "", "output_path": "/tmp/x.mp4",
        "progress": [], "steps": [], "logs": [],
        "billing": {"op": "story_render", "units": 2, "cost": 100,
                    "charged": True, "charged_ops": ["story_render"],
                    "owner": "u:secret-should-not-leak"},
    }
    server_app.commentary_jobs["test_story_bill_job"] = fake_job
    try:
        from routers import commentary as cmon_router
        st_res = cmon_router.commentary_status("test_story_bill_job")
        bill = (st_res or {}).get("billing") or {}
        check("[账单] commentary_status 回传 billing", bill.get("cost") == 100 and bill.get("op") == "story_render")
        check("[账单] charged_ops 回传", bill.get("charged_ops") == ["story_render"])
        check("[账单] 不泄漏 owner 等内部字段", "owner" not in bill)
    finally:
        server_app.commentary_jobs.pop("test_story_bill_job", None)

    # story_full_status 同样回传写稿账单
    story_router.STORY_JOBS["test_full_bill"] = {
        "status": "done", "name": "测试", "episode": 1, "done": 2, "total": 2,
        "paragraphs": ["a"], "sources": [], "words": 1, "saved_path": "",
        "billing": {"op": "story_write", "units": 1, "cost": 50,
                    "charged": True, "charged_ops": ["story_write"]},
    }
    try:
        fs = story_router.story_full_status("test_full_bill")
        b2 = fs.get("billing") or {}
        check("[账单] story_full_status 回传写稿账单 50", b2.get("cost") == 50 and b2.get("op") == "story_write")
        check("[账单] story_full_status charged 状态", b2.get("charged") is True and b2.get("charged_ops") == ["story_write"])
    finally:
        story_router.STORY_JOBS.pop("test_full_bill", None)

    # 前端静态守卫：流水 op 中文名 + 润色/查错 402 停止 + 实扣展示
    js = pathlib.Path(_SERVER_DIR).parent.joinpath("web", "app.js").read_text(encoding="utf-8")
    for op, label in (("story_write", "AI 讲史 · 写稿"), ("story_polish", "AI 讲史 · 润色"),
                      ("story_render", "AI 讲史 · 出片")):
        check(f"[流水] _CREDIT_OP_NAMES 映射 {op}", f"{op}: '{label}'" in js)
    check("[前端] 全文润色 402 会停止并提示", "积分不足，全文润色已停止" in js)
    check("[前端] 查错 402 会停止（abortedC）", "abortedC = true" in js and "未检查' + (abortedC" in js)
    check("[前端] 优化这段显示 5 积分/次", "5 积分/次 · 成功后扣" in js)
    check("[前端] 出片完成显示实扣积分", "已扣 ' + _cb.cost + ' 积分" in js)


if __name__ == "__main__":
    for fn in (test_a_price_table, test_b_render_units, test_c_precheck_readonly,
               test_d_charge_on_success, test_e_override_layer,
               test_f_usage_table_and_admin_gate):
        fn()
    for d in _TMPS:
        import shutil
        shutil.rmtree(d, ignore_errors=True)
    print()
    if _FAILS:
        print(f"❌ 失败 {len(_FAILS)} 项：")
        for f in _FAILS:
            print("   -", f)
        raise SystemExit(1)
    print(f"🎉 讲史积分门禁守卫全部通过（{_PASS} 项）")
