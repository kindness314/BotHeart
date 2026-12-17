"""Round 2 联合审计 Batch 5C（部署安全与灾备可靠性：P0-4 / P1-2 / P1-4 / P1-5）真实行为回归测试。"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from botheart.ops import doctor as doctor_mod
from botheart.ops import migrate

ROOT = Path(__file__).resolve().parent.parent


def _make_min_db(db_path: Path, marker: str) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO kv VALUES ('marker', ?)", (marker,))
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()


def test_decrypt_failure_leaves_zero_partial_plaintext_or_temp_files(tmp_path, monkeypatch):
    """P1-5：v2 分块解密中途认证失败时，目标路径不得残留半截明文或临时文件。"""
    monkeypatch.setattr(migrate, "_CHUNK_SIZE", 512)
    src = tmp_path / "plain.bin"
    src.write_bytes(b"SECRET-DATA-BLOCK-" * 120)
    enc = tmp_path / "bundle.bhpack"
    migrate.encrypt_stream_to_file(src, enc, "StrongPass#5C")

    # 篡改最后一个字节，使前序块解密成功、尾块认证失败
    raw = bytearray(enc.read_bytes())
    raw[-1] ^= 0xFF
    bad = tmp_path / "bad.bhpack"
    bad.write_bytes(bytes(raw))

    out_dir = tmp_path / "out"
    dst = out_dir / "decrypted.bin"
    with pytest.raises(ValueError, match="解密或认证校验失败"):
        migrate.decrypt_file_to_stream(bad, dst, "StrongPass#5C")

    assert not dst.exists(), "解密中途失败绝不可残留半截明文文件"
    leftovers = list(out_dir.glob(".bh-dec-tmp-*")) if out_dir.exists() else []
    assert leftovers == [], f"发现残留解密临时文件: {leftovers}"


def test_migrate_roundtrip_preserves_reading_library_archives_and_weixin(tmp_path):
    """P1-2：整机迁移往返必须完整覆盖 data/reading/、data/reading-full-round1/ 与可选 data/weixin/。"""
    src_repo = tmp_path / "src"
    dd = src_repo / "data"
    _make_min_db(dd / "botheart.db", "src-v1")
    (dd / "reading").mkdir(parents=True)
    (dd / "reading" / "book1.txt").write_text("第一章 正文内容", encoding="utf-8")
    (dd / "reading-full-round1").mkdir(parents=True)
    (dd / "reading-full-round1" / "seg01.md").write_text("归档片段", encoding="utf-8")
    (dd / "weixin").mkdir(parents=True)
    (dd / "weixin" / "session.json").write_text('{"ok":true}', encoding="utf-8")

    bundle = tmp_path / "full.bhpack"
    migrate.export_bundle(
        repo_root=src_repo,
        data_dir=dd,
        output_file=bundle,
        passphrase="FullMigrate#5C",
        include_weixin_state=True,
    )

    dst_repo = tmp_path / "dst"
    res = migrate.import_bundle(bundle_path=bundle, target_root=dst_repo, passphrase="FullMigrate#5C")
    assert res["ok"] is True
    assert (dst_repo / "data" / "reading" / "book1.txt").read_text(encoding="utf-8") == "第一章 正文内容"
    assert (dst_repo / "data" / "reading-full-round1" / "seg01.md").read_text(encoding="utf-8") == "归档片段"
    assert (dst_repo / "data" / "weixin" / "session.json").read_text(encoding="utf-8") == '{"ok":true}'


def test_import_bundle_rolls_back_original_data_and_env_when_post_doctor_fails(tmp_path, monkeypatch):
    """P1-5：恢复后体检 FAIL 时，必须完整回滚原 data/ 与 .env，不得提前删除旧实例。"""
    src_repo = tmp_path / "src"
    _make_min_db(src_repo / "data" / "botheart.db", "NEW-DATA")
    (src_repo / ".env").write_text("BOTHEART_ADMIN_TOKEN=new-token\n", encoding="utf-8")
    bundle = tmp_path / "new.bhpack"
    migrate.export_bundle(
        repo_root=src_repo,
        data_dir=src_repo / "data",
        output_file=bundle,
        passphrase="RollbackPass#5C",
    )

    # 目标已有原生产数据与 .env
    target = tmp_path / "prod"
    _make_min_db(target / "data" / "botheart.db", "ORIGINAL-PROD")
    (target / "data" / "keep.txt").write_text("original-keep", encoding="utf-8")
    (target / ".env").write_text("BOTHEART_ADMIN_TOKEN=original-token\n", encoding="utf-8")

    # 故障注入：模拟恢复后 doctor 返回 FAIL
    monkeypatch.setattr(
        doctor_mod,
        "run_doctor",
        lambda **kwargs: SimpleNamespace(overall="FAIL", counts={"PASS": 0, "WARN": 0, "FAIL": 1}),
    )

    res = migrate.import_bundle(
        bundle_path=bundle,
        target_root=target,
        passphrase="RollbackPass#5C",
        force_overwrite=True,
    )
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert (target / "data" / "keep.txt").read_text(encoding="utf-8") == "original-keep"
    assert (target / ".env").read_text(encoding="utf-8") == "BOTHEART_ADMIN_TOKEN=original-token\n"
    conn = sqlite3.connect(target / "data" / "botheart.db")
    try:
        val = conn.execute("SELECT v FROM kv WHERE k='marker'").fetchone()[0]
    finally:
        conn.close()
    assert val == "ORIGINAL-PROD"


def test_deploy_sync_preserves_isolated_rebuild_and_uses_positional_deletion_check():
    """P0-4 / P1-4：deploy_sync.ps1 支持 -Isolated、拒绝无提示特权退化，且删除校验改用位置参数。"""
    ps1 = (ROOT / "scripts" / "deploy_sync.ps1").read_text(encoding="utf-8")
    assert "[switch]$Isolated" in ps1
    assert "docker-compose.isolated.yml" in ps1
    assert "HostConfig.Privileged" in ps1
    assert '$diffPaths += "docker/"' in ps1
    # 确认已消除旧版单引号嵌套的删除校验
    assert "for p in $delCheck" not in ps1
    assert 'for p in "$@"; do [ ! -e "$p" ] || exit 1; done' in ps1
