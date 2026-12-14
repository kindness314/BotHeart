"""Phase 4 认证加密迁移包（.bhpack）与原机离线异机恢复演练测试。"""
from __future__ import annotations

import io
import shutil
import tarfile
from pathlib import Path

import pytest

from botheart.core.db import DB
from botheart.core.nodes import NodeHub
from botheart.ops.migrate import (
    check_bundle,
    encrypt_bundle_bytes,
    export_bundle,
    import_bundle,
)


@pytest.mark.asyncio
async def test_full_isolated_cross_machine_recovery_drill_with_source_deleted(tmp_path):
    """完整异机恢复演练：导出 .bhpack -> 彻底删除原机目录 -> 预检 -> 隔离恢复 -> 校验业务数据与节点凭据。"""
    src_root = tmp_path / "machine_old"
    src_data = src_root / "data"
    src_data.mkdir(parents=True)
    (src_root / "docker").mkdir()

    # 构造源机全量状态：WAL SQLite + nodes.json + 双 .env + 扩展目录 + secrets
    (src_root / ".env").write_text(
        "BOTHEART_ADMIN_TOKEN=prod-super-strong-admin-token-001\n"
        "BOTHEART_OWNER_BINDING=qq:10086\n",
        encoding="utf-8",
    )
    (src_root / "docker" / ".env").write_text("NAPCAT_QQ=10086\n", encoding="utf-8")

    ext_file = src_data / "extensions" / "custom_ext" / "plugin.py"
    ext_file.parent.mkdir(parents=True)
    ext_file.write_text("# private extension fixture\nVERSION = '1.2.3'\n", encoding="utf-8")

    sec_file = src_data / "secrets" / "ext.token"
    sec_file.parent.mkdir(parents=True)
    sec_file.write_text("secret-ext-payload", encoding="utf-8")

    hub = NodeHub(src_data / "nodes.json")
    _, node_tok = hub.register_node(
        node_id="win-main",
        title="主力 Windows",
        transport_mode="reverse_ws",
    )

    db = DB(src_data / "botheart.db")
    await db.init()
    await db.kv_set("migration_probe", "survived_cross_host_v2")
    await db.execute("INSERT INTO persons(id, name) VALUES('p1', '主人')")
    await db.execute("INSERT INTO memories(id, person_id, kind, content) VALUES('m1', 'p1', 'core', '完整迁移验收记忆')")

    bundle_path = tmp_path / "transfer" / "botheart-20261214.bhpack"
    passphrase = "VeryStrongMigrationPassphrase!2026"

    # 1. 在原库保持 WAL 打开状态下导出认证加密迁移包
    summary = export_bundle(
        repo_root=src_root,
        data_dir=src_data,
        output_file=bundle_path,
        passphrase=passphrase,
    )
    await db.close()
    assert bundle_path.is_file()
    assert summary.file_count >= 5
    assert "custom_ext" in summary.extensions_included

    # 2. 彻底销毁原机目录（证明恢复过程 100% 不依赖原机在线）
    shutil.rmtree(src_root)
    assert not src_root.exists()

    # 3. 错误口令或单字节篡改必须被 AES-GCM 拦截
    with pytest.raises(ValueError, match="解密或认证校验失败"):
        check_bundle(bundle_path, "WrongPassphrase123")

    tampered = tmp_path / "transfer" / "tampered.bhpack"
    raw = bytearray(bundle_path.read_bytes())
    raw[-1] ^= 0x01
    tampered.write_bytes(bytes(raw))
    with pytest.raises(ValueError, match="解密或认证校验失败"):
        check_bundle(tampered, passphrase)

    # 4. 离线预检通过
    checked = check_bundle(bundle_path, passphrase)
    assert checked["ok"] is True
    assert checked["extensions"] == ["custom_ext"]

    # 5. 非空目录默认拒绝覆盖
    busy_dir = tmp_path / "machine_busy"
    busy_dir.mkdir()
    (busy_dir / "existing.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        import_bundle(bundle_path=bundle_path, target_root=busy_dir, passphrase=passphrase)

    # 6. 隔离恢复到全新目标机目录，自动跑 post-import doctor 验收
    dst_root = tmp_path / "machine_new"
    res = import_bundle(bundle_path=bundle_path, target_root=dst_root, passphrase=passphrase)
    assert res["ok"] is True
    assert res["doctor_overall"] in ("PASS", "WARN")
    assert res["extensions_restored"] == ["custom_ext"]

    # 7. 验证业务数据库、节点凭据哈希、扩展文件、双 .env 100% 完整恢复
    restored_db = DB(dst_root / "data" / "botheart.db")
    await restored_db.init()
    try:
        assert await restored_db.kv_get("migration_probe") == "survived_cross_host_v2"
        mem = await restored_db.query_one("SELECT content FROM memories WHERE id='m1'")
        assert mem == {"content": "完整迁移验收记忆"}
    finally:
        await restored_db.close()

    restored_hub = NodeHub(dst_root / "data" / "nodes.json")
    assert restored_hub.authenticate_token(node_tok).node_id == "win-main"
    assert (dst_root / "data" / "extensions" / "custom_ext" / "plugin.py").read_text(encoding="utf-8").endswith("VERSION = '1.2.3'\n")
    assert (dst_root / "data" / "secrets" / "ext.token").read_text(encoding="utf-8") == "secret-ext-payload"
    assert "prod-super-strong-admin-token-001" in (dst_root / ".env").read_text(encoding="utf-8")


def test_import_rejects_path_traversal_and_symlinks(tmp_path):
    """安全解包必须拒绝归档中的路径穿越（..）和符号链接。"""
    passphrase = "SecurityCheckPass123"

    # 构造含路径穿越成员的恶意包
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        ti = tarfile.TarInfo(name="../evil.txt")
        data = b"pwned"
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    evil_pack = tmp_path / "evil_traversal.bhpack"
    evil_pack.write_bytes(encrypt_bundle_bytes(buf.getvalue(), passphrase))
    with pytest.raises(ValueError, match="非法归档成员路径|路径穿越"):
        check_bundle(evil_pack, passphrase)

    # 构造含符号链接的恶意包
    buf2 = io.BytesIO()
    with tarfile.open(fileobj=buf2, mode="w:gz") as tf:
        ti = tarfile.TarInfo(name="state/link")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "/etc/passwd"
        tf.addfile(ti)
    evil_sym = tmp_path / "evil_symlink.bhpack"
    evil_sym.write_bytes(encrypt_bundle_bytes(buf2.getvalue(), passphrase))
    with pytest.raises(ValueError, match="不安全的归档成员类型"):
        check_bundle(evil_sym, passphrase)
