"""Phase 0 运维基线单测：state_inventory、doctor、sqlite_backup。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from botheart.core.db import DB
from botheart.ops.doctor import format_doctor_text, main as doctor_main, run_doctor
from botheart.ops.sqlite_backup import create_verified_backup, main as backup_main, verify_sqlite_backup
from botheart.ops.state_inventory import inspect_env_sources


@pytest.mark.asyncio
async def test_doctor_and_env_inventory_never_leak_secrets(tmp_path):
    """验证 doctor 和 env_sources 检出配置冲突，且输出文本与 JSON 绝不包含任何密钥明文。"""
    secret_admin = "SUPER_SECRET_ADMIN_TOKEN_99887766"
    secret_llm = "sk-live-secret-key-should-never-appear"
    (tmp_path / ".env").write_text(
        f"BOTHEART_ADMIN_TOKEN={secret_admin}\n"
        f"BOTHEART_LLM_API_KEY={secret_llm}\n"
        "BOTHEART_OWNER_BINDING=qq:123456\n"
        "SHARED_KEY=from_root\n",
        encoding="utf-8",
    )
    (tmp_path / "docker").mkdir()
    (tmp_path / "docker" / ".env").write_text(
        "SHARED_KEY=from_docker\n"
        "NAPCAT_QUICK_PASSWORD_MD5=deadbeefcafebabe\n",
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db = DB(data_dir / "botheart.db")
    await db.init()
    await db.kv_set("phase0", "ready")
    await db.close()

    env_info = inspect_env_sources(tmp_path)
    assert any(c["key"] == "SHARED_KEY" for c in env_info["conflicts"])
    assert "BOTHEART_ADMIN_TOKEN" in env_info["secret_keys_configured"]

    report = run_doctor(repo_root=tmp_path, data_dir=data_dir)
    serialized = json.dumps(report.to_dict(), ensure_ascii=False)
    rendered = format_doctor_text(report)
    for secret in (secret_admin, secret_llm, "deadbeefcafebabe"):
        assert secret not in serialized
        assert secret not in rendered

    codes = {c.code: c.level for c in report.checks}
    assert codes["STORAGE_SQLITE_HEALTH"] == "PASS"
    assert codes["CONFIG_ADMIN_TOKEN"] == "PASS"
    assert codes["CONFIG_ENV_CONFLICT"] == "WARN"


def test_doctor_pre_export_fails_on_missing_or_corrupt_db(tmp_path):
    """--pre-export 模式下数据库缺失或损坏必须返回 FAIL（CLI 退出码 1）。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    # 缺失 DB
    rep_missing = run_doctor(repo_root=tmp_path, data_dir=data_dir, pre_export=True)
    assert rep_missing.overall == "FAIL"
    assert doctor_main(["--json", "--pre-export", "--root", str(tmp_path), "--data-dir", str(data_dir)]) == 1

    # 损坏 DB
    (data_dir / "botheart.db").write_bytes(b"not a valid sqlite file at all")
    rep_corrupt = run_doctor(repo_root=tmp_path, data_dir=data_dir, pre_export=True)
    assert rep_corrupt.overall == "FAIL"
    sql_check = [c for c in rep_corrupt.checks if c.code == "STORAGE_SQLITE_HEALTH"][0]
    assert sql_check.level == "FAIL"


@pytest.mark.asyncio
async def test_sqlite_verified_hot_backup_wal_and_tamper_detection(tmp_path):
    """WAL 在线热备应完整包含未 checkpoint 的写入，且篡改备份后 SHA-256 校验必须失败。"""
    db_path = tmp_path / "botheart.db"
    db = DB(db_path)
    await db.init()
    try:
        # 故意保持连接打开（WAL 未 checkpoint），验证在线热备一致性
        await db.kv_set("wal_key", "wal_value_v1")
        receipt = create_verified_backup(db_path, tmp_path / "backups", filename="snap.sqlite3")
        assert receipt.integrity_ok is True
        assert receipt.foreign_key_violations == 0
        assert Path(receipt.backup_file).is_file()
        assert Path(receipt.manifest_file).is_file()

        # 离线校验通过
        verified = verify_sqlite_backup(Path(receipt.backup_file), require_manifest=True)
        assert verified.sha256 == receipt.sha256

        # 验证备份副本里确实拿到了 WAL 中的新写入
        restored = DB(Path(receipt.backup_file))
        await restored.init()
        try:
            assert await restored.kv_get("wal_key") == "wal_value_v1"
        finally:
            await restored.close()

        # 模拟文件被篡改 -> SHA-256 校验必须失败
        bp = Path(receipt.backup_file)
        with bp.open("r+b") as f:
            f.seek(0)
            b0 = f.read(1)
            f.seek(0)
            f.write(bytes([b0[0] ^ 0xFF]))
        with pytest.raises(RuntimeError, match="SHA-256"):
            verify_sqlite_backup(bp, require_manifest=True)
    finally:
        await db.close()


def test_sqlite_backup_cli_roundtrip(tmp_path, capsys):
    db_path = tmp_path / "demo.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items(name) VALUES('hello')")
    conn.commit()
    conn.close()

    assert backup_main(["backup", str(db_path), str(tmp_path / "out"), "--filename", "demo-bak.sqlite3"]) == 0
    out_bak = json.loads(capsys.readouterr().out)
    assert out_bak["ok"] is True

    assert backup_main(["verify", str(tmp_path / "out" / "demo-bak.sqlite3"), "--require-manifest"]) == 0
    out_ver = json.loads(capsys.readouterr().out)
    assert out_ver["ok"] is True and out_ver["sha256"] == out_bak["sha256"]
