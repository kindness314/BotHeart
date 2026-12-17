"""A5 doctor 注册化与新增检查域测试（PASS + FAIL 负控）。"""
from __future__ import annotations

from pathlib import Path

from botheart.core.extensions import PanelSpec, extensions
from botheart.core.nodes import node_hub
from botheart.core.sync_bus import sync_bus
from botheart.ops import doctor


def _by_code(report: doctor.DoctorReport) -> dict[str, doctor.CheckResult]:
    return {c.code: c for c in report.checks}


def test_doctor_registry_and_new_domains_pass(tmp_path):
    names = doctor.list_registered_checks()
    for expected in ("runtime.python", "storage.core", "nodes.registry", "sync.bus", "extensions.health", "static.release"):
        assert expected in names

    rep = doctor.run_doctor(repo_root=Path.cwd(), data_dir=tmp_path)
    by = _by_code(rep)
    assert by["SYNC_BUS_CAPACITY"].level == "PASS"
    assert by["STATIC_RELEASE_ASSETS"].level == "PASS"
    assert by["EXTENSIONS_MANIFEST_HEALTH"].level == "PASS"
    assert by["NODES_RUNTIME_HEALTH"].level in ("PASS", "SKIP", "WARN")


def test_doctor_new_domains_negative_controls(tmp_path, monkeypatch):
    # 1. sync_bus 饱和 -> FAIL
    monkeypatch.setattr(sync_bus, "_max_subscribers", 1)
    q = sync_bus.subscribe()
    try:
        by = _by_code(doctor.run_doctor(repo_root=Path.cwd(), data_dir=tmp_path))
        assert by["SYNC_BUS_CAPACITY"].level == "FAIL"
    finally:
        sync_bus.unsubscribe(q)

    # 2. 扩展面板缺少脚本文件 -> FAIL
    extensions.register_panel(PanelSpec(id="doc_broken_test", title="缺失测试", script_asset="missing.js"))
    try:
        by = _by_code(doctor.run_doctor(repo_root=Path.cwd(), data_dir=tmp_path))
        assert by["EXTENSIONS_MANIFEST_HEALTH"].level == "FAIL"
        assert "doc_broken_test:missing.js" in by["EXTENSIONS_MANIFEST_HEALTH"].details["missing_assets"]
    finally:
        extensions.unregister("doc_broken_test")

    # 3. 节点 generation 异常 -> FAIL
    monkeypatch.setattr(
        node_hub,
        "list_nodes_with_status",
        lambda: [{"node_id": "n-bad", "runtime": {"transport_status": "connected", "generation": -1}}],
    )
    by = _by_code(doctor.run_doctor(repo_root=Path.cwd(), data_dir=tmp_path))
    assert by["NODES_RUNTIME_HEALTH"].level == "FAIL"


def test_doctor_config_accepts_admin_token_file(tmp_path, monkeypatch):
    from botheart.ops.doctor import run_doctor

    monkeypatch.delenv("BOTHEART_ADMIN_TOKEN", raising=False)
    (tmp_path / "admin_token.txt").write_text("a" * 32, encoding="utf-8")
    report = run_doctor(repo_root=tmp_path, data_dir=tmp_path)
    by = {c.code: c for c in report.checks}
    assert by["CONFIG_ADMIN_TOKEN"].level == "PASS"
    assert by["CONFIG_ADMIN_TOKEN"].details.get("source") == "admin_token.txt"

