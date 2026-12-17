"""联合总体审计 Batch 4.2-4.5 架构与专项升级回归测试。"""
from __future__ import annotations

import ast
import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_agent_layer_has_no_reverse_imports_to_web_or_plugins():
    """架构门禁：botheart/agent/** 不得反向导入 botheart.web，且不得新增 botheart.plugins 反向依赖。"""
    agent_dir = ROOT / "botheart" / "agent"
    # 唯一历史允许项：orchestrator 调用 public_reader（受大量单测 monkeypatch 绑定）
    allowed_legacy = {("botheart/agent/orchestrator.py", "botheart.plugins.builtin.public_reader")}
    violations: list[str] = []
    for py_file in agent_dir.rglob("*.py"):
        rel = py_file.relative_to(ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("botheart.web"):
                        violations.append(f"{rel}:{node.lineno} import {alias.name}")
                    elif alias.name.startswith("botheart.plugins") and (rel, alias.name) not in allowed_legacy:
                        violations.append(f"{rel}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.startswith("botheart.web"):
                    violations.append(f"{rel}:{node.lineno} from {mod}")
                elif mod.startswith("botheart.plugins") and (rel, mod) not in allowed_legacy:
                    violations.append(f"{rel}:{node.lineno} from {mod}")
    assert violations == [], f"发现 agent 层反向依赖: {violations}"


def test_settings_typed_domain_config_views():
    """config.py 提供冻结只读的领域配置视图，与原字段值完全一致。"""
    from botheart.config import (
        GuardrailConfigView,
        LLMConfigView,
        SandboxConfigView,
        Settings,
    )

    cfg = Settings()
    llm_v = cfg.llm_config
    sb_v = cfg.sandbox_config
    gr_v = cfg.guardrail_config

    assert isinstance(llm_v, LLMConfigView)
    assert isinstance(sb_v, SandboxConfigView)
    assert isinstance(gr_v, GuardrailConfigView)
    assert llm_v.chat_model == cfg.llm_chat_model
    assert llm_v.think_model == cfg.llm_think_model
    assert sb_v.enabled == cfg.sandbox_enabled
    assert gr_v.block_pro == cfg.llm_block_pro
    with pytest.raises(Exception):
        llm_v.chat_model = "mutated"  # type: ignore[misc]


def test_migrate_v2_streaming_roundtrip_and_tamper_resistance(tmp_path, monkeypatch):
    """migrate.py v2 分块流式加密应支持多块无损加解密，并拦截篡改、截断、重排与尾部垃圾。"""
    from botheart.ops import migrate

    monkeypatch.setattr(migrate, "_CHUNK_SIZE", 1024)
    src = tmp_path / "plain.bin"
    payload = (b"BotHeart-v2-streaming-block-" * 180) + b"\x00\xffEND"
    src.write_bytes(payload)

    enc = tmp_path / "bundle.bhpack"
    dec = tmp_path / "out.bin"
    migrate.encrypt_stream_to_file(src, enc, "StrongPass#2026")

    raw = enc.read_bytes()
    assert raw.startswith(migrate._MAGIC_V2)

    migrate.decrypt_file_to_stream(enc, dec, "StrongPass#2026")
    assert dec.read_bytes() == payload

    # 1. 错误口令
    with pytest.raises(ValueError, match="解密或认证校验失败"):
        migrate.decrypt_file_to_stream(enc, tmp_path / "bad_pw.bin", "WrongPass#2026")

    # 2. 尾部追加垃圾字节
    trailing = tmp_path / "trailing.bhpack"
    trailing.write_bytes(raw + b"X")
    with pytest.raises(ValueError, match="多余尾部字节"):
        migrate.decrypt_file_to_stream(trailing, tmp_path / "trailing.out", "StrongPass#2026")

    # 3. 截断最后一个分块
    truncated = tmp_path / "truncated.bhpack"
    header_len = len(migrate._MAGIC_V2) + migrate._SALT_LEN + migrate._NONCE_PREFIX_LEN
    first_chunk_len = int.from_bytes(raw[header_len : header_len + 4], "big")
    truncated.write_bytes(raw[: header_len + 5 + first_chunk_len])
    with pytest.raises(ValueError, match="流被截断"):
        migrate.decrypt_file_to_stream(truncated, tmp_path / "truncated.out", "StrongPass#2026")

    # 4. 密文比特篡改
    flipped = bytearray(raw)
    flipped[-1] ^= 0x01
    tampered = tmp_path / "tampered.bhpack"
    tampered.write_bytes(bytes(flipped))
    with pytest.raises(ValueError, match="解密或认证校验失败"):
        migrate.decrypt_file_to_stream(tampered, tmp_path / "tampered.out", "StrongPass#2026")

    # 5. 超大密文上限拦截（流式读取前即拒绝）
    monkeypatch.setattr(migrate, "_MAX_CIPHERTEXT_BYTES", 64)
    with pytest.raises(ValueError, match="密文大小超出安全上限"):
        migrate.decrypt_file_to_stream(enc, tmp_path / "oversize.out", "StrongPass#2026")


def test_migrate_v2_decrypt_keeps_v1_backward_compatibility(tmp_path):
    """decrypt_file_to_stream 必须继续兼容旧版 BHPK\\x01 整包格式。"""
    from botheart.ops import migrate

    payload = b"legacy-v1-bundle-content" * 30
    v1_blob = migrate.encrypt_bundle_bytes(payload, "LegacyPass#1")
    assert v1_blob.startswith(migrate._MAGIC)

    v1_file = tmp_path / "legacy.bhpack"
    v1_file.write_bytes(v1_blob)
    out = tmp_path / "legacy.out"
    migrate.decrypt_file_to_stream(v1_file, out, "LegacyPass#1")
    assert out.read_bytes() == payload


def test_migrate_export_import_end_to_end_uses_v2_format(tmp_path):
    """export_bundle 写出 BHPK\\x02 流式包，import_bundle 可无损还原。"""
    from botheart.ops import migrate

    repo = tmp_path / "src_repo"
    src_data = repo / "data"
    src_data.mkdir(parents=True)
    conn = sqlite3.connect(src_data / "botheart.db")
    try:
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO kv VALUES ('hello', 'v2')")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()
    (src_data / "persona.yaml").write_text("name: 心\n", encoding="utf-8")
    (src_data / "admin_token.txt").write_text("tok-123456\n", encoding="utf-8")

    bundle = tmp_path / "backup.bhpack"
    summary = migrate.export_bundle(
        repo_root=repo,
        data_dir=src_data,
        output_file=bundle,
        passphrase="EndToEndPass#9",
    )
    assert summary.file_count >= 3
    assert bundle.read_bytes().startswith(migrate._MAGIC_V2)

    dst_repo = tmp_path / "dst_repo"
    imp = migrate.import_bundle(
        bundle_path=bundle,
        target_root=dst_repo,
        passphrase="EndToEndPass#9",
    )
    assert imp["ok"] is True
    assert (dst_repo / "data" / "persona.yaml").read_text(encoding="utf-8") == "name: 心\n"
    assert (dst_repo / "data" / "admin_token.txt").read_text(encoding="utf-8") == "tok-123456\n"


@pytest.mark.asyncio
async def test_node_hub_http_session_pool_reuse_and_close(tmp_path):
    """NodeHub Direct/UnixSocket HTTP 会话应按 pool_key 复用并在 close() 时释放。"""
    from botheart.core.nodes import NodeHub

    hub = NodeHub(store_path=tmp_path / "nodes.json")
    s1 = hub._get_pooled_session(("tcp", "127.0.0.1:8080"), lambda: None)
    s2 = hub._get_pooled_session(("tcp", "127.0.0.1:8080"), lambda: None)
    assert s1 is s2
    assert not s1.closed

    await hub.close()
    assert s1.closed
    assert hub._http_sessions == {}


def test_android_unpair_offloads_recursive_delete_off_main_thread():
    """ChatSession.java unpair() 应先原子重命名清理目录，再在 worker 后台线程异步 deleteTree。"""
    src = (ROOT / "client" / "src" / "org" / "botheart" / "companion" / "ChatSession.java").read_text(
        encoding="utf-8"
    )
    unpair_idx = src.index("private void unpair()")
    unpair_body = src[unpair_idx : unpair_idx + 2200]
    assert "renameTo(" in unpair_body
    assert "worker.execute(" in unpair_body
    assert "deleteTree(" in unpair_body
    # 不应在 unpair 同步块中调用会阻塞 UI 主线程的 commit()
    assert ".commit()" not in unpair_body


def test_isolated_compose_and_entrypoint_security_contract():
    """非特权隔离部署覆写与 entrypoint.sh 必须保持安全边界契约。"""
    compose_iso = (ROOT / "docker" / "docker-compose.isolated.yml").read_text(encoding="utf-8")
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")

    assert "privileged: false" in compose_iso
    assert "no-new-privileges:true" in compose_iso
    assert 'BOTHEART_EMBEDDED_DIND: "0"' in compose_iso
    assert "DOCKER_HOST: tcp://sandbox-dind:2375" in compose_iso
    assert "sandbox-dind:" in compose_iso
    assert "sandbox-dind-data:/var/lib/docker" in compose_iso
    assert "internal: true" in compose_iso
    # sandbox-dind 非注释配置行严禁挂载业务 data 或 .env
    dind_section = compose_iso[compose_iso.index("sandbox-dind:") :]
    active_lines = [line for line in dind_section.splitlines() if not line.lstrip().startswith("#")]
    active_text = "\n".join(active_lines)
    assert "../data" not in active_text
    assert "../.env" not in active_text

    assert "BOTHEART_EMBEDDED_DIND" in entrypoint
    assert "DOCKER_HOST" in entrypoint
