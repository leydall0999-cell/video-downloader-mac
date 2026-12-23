"""授权中心 /healthz 运行时级联自检（红队 2026-12-23）。

原 /healthz 只回 status:ok，掩盖「进程活着但已失明/半瘫」的状态。
本测试锁定 `_self_check` 的各级探测分支与 healthz 路由接线：
  · error 级（secret 缺失 / 数据损坏 / 目录不可写 / 订单文件缺失）→ degraded
  · warn 级（grant 分权未落地 / 提示词包缺失）→ 不降级、仅告警
  · 全部就绪 → ok
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

_here = Path(__file__).resolve().parent
# 🔴 用独立模块名加载：test_license_server.py / test_cloud_hardening_r4.py 都往
#    sys.modules 注入 "license_server" 单例并依赖其模块级常量状态。若本文件复用同一
#    名字，monkeypatch 改动会在全量回归时与它们互相污染（顺序不同结果不同，flaky）。
#    独立名 → 各自持有独立的模块副本，自检测试的 setattr 不会波及他人。
_spec = importlib.util.spec_from_file_location(
    "license_server_healthz_selfcheck", _here.parent / "deploy" / "license_server.py")
license_server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(license_server)


def _check(name: str) -> dict:
    """取某探针项。"""
    for c in license_server._self_check()["checks"]:
        if c["name"] == name:
            return c
    raise AssertionError(f"missing check: {name}")


def test_secret_missing_is_error(monkeypatch):
    monkeypatch.setattr(license_server, "SECRET", "")
    c = _check("secret")
    assert c["level"] == "error" and not c["ok"]


def test_secret_configured_is_ok(monkeypatch):
    monkeypatch.setattr(license_server, "SECRET", "unit-test-secret")
    c = _check("secret")
    assert c["level"] == "ok" and c["ok"]


def test_data_corrupt_is_error(monkeypatch, tmp_path):
    bad = tmp_path / "cards.json"
    bad.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setattr(license_server, "DATA_PATH", bad)
    c = _check("data_load")
    # 深挖：坏 JSON 必须被判为 error（而非静默当空表），否则下一次写会覆盖损坏文件。
    assert c["level"] == "error" and not c["ok"], c
    assert "损坏" in c["detail"]


def test_corrupt_state_blocks_save(monkeypatch, tmp_path):
    """损坏守卫：文件损坏后 _save_state 必须拒绝覆盖，保住原文件。

    否则 _load_state 把坏 JSON 吞成 {}，业务写回空表 → 账号表永久丢失。
    """
    bad = tmp_path / "cards.json"
    bad.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(license_server, "DATA_PATH", bad)
    license_server._STATE_CORRUPT.clear()      # 复位，模拟服务启动
    assert license_server._load_state() == {}   # 读路径仍返回空表（不崩）
    import pytest
    with pytest.raises(RuntimeError):
        license_server._save_state({"users": {"a@b.c": {}}})
    # 原坏文件必须原样保留
    assert bad.read_text(encoding="utf-8") == "{broken"
    license_server._STATE_CORRUPT.clear()      # 清理，避免污染后续用例


def test_fresh_start_not_corrupt(monkeypatch, tmp_path):
    """首启（文件不存在）不算损坏，应能正常写盘。"""
    fresh = tmp_path / "nope" / "cards.json"
    monkeypatch.setattr(license_server, "DATA_PATH", fresh)
    license_server._STATE_CORRUPT.clear()
    assert license_server._load_state() == {}
    # 首启写盘不应抛
    license_server._save_state({"users": {}})
    assert fresh.exists()
    license_server._STATE_CORRUPT.clear()


def test_data_writable_probe(monkeypatch, tmp_path):
    # 目录不存在 → 自检应能自动创建并判可写（与 main() 一致）。
    d = tmp_path / "nested" / "data" / "cards.json"
    monkeypatch.setattr(license_server, "DATA_PATH", d)
    monkeypatch.setattr(license_server, "EVENT_LOG_PATH", d.parent / "events.jsonl")
    c = _check("data_writable")
    assert c["level"] == "ok" and c["ok"], c


def test_data_writable_readonly_is_error(monkeypatch, tmp_path):
    # 用一个「路径是文件而非目录」的非法 DATA_PATH 触发不可写。
    f = tmp_path / "not-a-dir"
    f.write_text("x", encoding="utf-8")
    monkeypatch.setattr(license_server, "DATA_PATH", f / "cards.json")
    c = _check("data_writable")
    assert c["level"] == "error" and not c["ok"], c


def test_pay_orders_missing_is_error(monkeypatch, tmp_path):
    missing = tmp_path / "no_such_pay_orders.json"
    monkeypatch.setattr(license_server, "PAY_ORDERS_PATH", missing)
    c = _check("pay_orders")
    assert c["level"] == "error" and not c["ok"]


def test_pay_orders_present_is_ok(monkeypatch, tmp_path):
    p = tmp_path / "pay_orders.json"
    p.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(license_server, "PAY_ORDERS_PATH", p)
    c = _check("pay_orders")
    assert c["level"] == "ok" and c["ok"]


def test_grant_isolation_unconfigured_is_warn(monkeypatch):
    monkeypatch.setattr(license_server, "GRANT_TOKEN", "")
    c = _check("grant_isolation")
    assert c["level"] == "warn" and not c["ok"]


def test_grant_isolation_same_as_admin_is_warn(monkeypatch):
    monkeypatch.setattr(license_server, "GRANT_TOKEN", "same-token")
    monkeypatch.setattr(license_server, "ADMIN_TOKEN", "same-token")
    c = _check("grant_isolation")
    assert c["level"] == "warn" and not c["ok"]


def test_grant_isolation_independent_is_ok(monkeypatch):
    monkeypatch.setattr(license_server, "GRANT_TOKEN", "grant-tok")
    monkeypatch.setattr(license_server, "ADMIN_TOKEN", "admin-tok")
    c = _check("grant_isolation")
    assert c["level"] == "ok" and c["ok"]


def test_overall_ok_when_all_ready(monkeypatch, tmp_path):
    d = tmp_path / "cards.json"
    d.write_text('{"users": {}, "cards": {}}', encoding="utf-8")
    po = tmp_path / "pay_orders.json"
    po.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(license_server, "SECRET", "unit-test-secret")
    monkeypatch.setattr(license_server, "ADMIN_TOKEN", "admin-tok")
    monkeypatch.setattr(license_server, "GRANT_TOKEN", "grant-tok")
    monkeypatch.setattr(license_server, "DATA_PATH", d)
    monkeypatch.setattr(license_server, "EVENT_LOG_PATH", tmp_path / "events.jsonl")
    monkeypatch.setattr(license_server, "PAY_ORDERS_PATH", po)
    report = license_server._self_check()
    # prompts 包在测试环境可能缺失 → 只会是 warn，不影响 status=ok。
    assert report["status"] == "ok", report
    assert report["error_count"] == 0


def test_overall_degraded_on_any_error(monkeypatch, tmp_path):
    monkeypatch.setattr(license_server, "SECRET", "")  # 制造一个 error 级项
    report = license_server._self_check()
    assert report["status"] == "degraded"
    assert report["error_count"] >= 1


def test_source_healthz_routes_to_self_check():
    """源码守卫：healthz 分支必须调用 _self_check，且 error 级 → 503。"""
    src = (_here.parent / "deploy" / "license_server.py").read_text(encoding="utf-8")
    assert 'report = _self_check()' in src
    assert 'code = 200 if report["status"] == "ok" else 503' in src
    # 自检函数存在且返回 checks 列表。
    assert 'def _self_check()' in src
    assert '"checks"' in src


def test_self_check_never_raises(monkeypatch, tmp_path):
    """自检绝不能把 healthz 打死：即便各种路径非法，也应吞异常返回报告。"""
    monkeypatch.setattr(license_server, "DATA_PATH", tmp_path / "x" / "y" / "z.json")
    monkeypatch.setattr(license_server, "EVENT_LOG_PATH", tmp_path / "x" / "y" / "ev.jsonl")
    monkeypatch.setattr(license_server, "PAY_ORDERS_PATH", tmp_path / "x" / "po.json")
    report = license_server._self_check()
    assert isinstance(report, dict)
    assert "checks" in report and "status" in report
