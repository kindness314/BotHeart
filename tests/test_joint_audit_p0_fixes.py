"""联合审计 Batch 1（4 项 P0 发布阻断问题）回归测试。"""
from __future__ import annotations

import concurrent.futures
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import ImageFont

from botheart.core.db import DB
from botheart.schemas.message import ChannelType, ChatChannel, Platform
from botheart.ops import migrate as migrate_mod
from botheart.ops.migrate import export_bundle, import_bundle
from botheart.ops.state_inventory import collect_state_inventory
from botheart.plugins.builtin import agentmeter as agentmeter_mod
from botheart.plugins.builtin import github_watch as github_watch_mod
from botheart.tasks import image as task_image_mod


def test_p0_1_task_board_font_cache_isolated_per_thread(tmp_path):
    """P0-1: 并发线程必须持有各自独立的 FreeTypeFont (FT_Face) 实例，禁止跨线程共享。"""
    font_path = tmp_path / "board.ttf"
    font_path.write_bytes(ImageFont.load_default().path.getvalue())
    st = font_path.stat()
    key = (str(font_path.resolve()), st.st_mtime_ns, st.st_size, 28)

    seen_font_ids: list[int] = []
    barrier = __import__("threading").Barrier(2)

    def _worker() -> bytes:
        font = task_image_mod._load_font_for_thread(key)
        seen_font_ids.append(id(font))
        barrier.wait(timeout=5)
        tasks = [
            {
                "id": "T-1",
                "title": "Concurrent render check " * 4,
                "status": "todo",
                "priority": "normal",
                "assignee_name": "Alice",
                "tags": ["模块1"],
                "due_at": 0,
            }
        ]
        stats = {"total": 1, "counts": {"todo": 1}, "assigned": 1, "unassigned": 0, "overdue": 0}
        return task_image_mod.render_task_group(
            stats, tasks, project="BotHeart", title="Concurrent", font_path=font_path
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker)
        f2 = pool.submit(_worker)
        p1, p2 = f1.result(timeout=15), f2.result(timeout=15)

    assert p1.startswith(b"\x89PNG\r\n\x1a\n")
    assert p2.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(set(seen_font_ids)) == 2


def test_p0_2_deploy_sync_covers_ysu_and_canonical_fedora_services():
    """P0-2: deploy_sync.ps1 必须同步 botheart/ysu/、检查 git diff 退出码并使用规范服务名。"""
    repo_root = Path(__file__).resolve().parents[1]
    script = (repo_root / "scripts" / "deploy_sync.ps1").read_text(encoding="utf-8")
    assert "^botheart/ysu/" in script
    assert "botheart-douyin-recovery.service" in script
    assert "botheart-douyin-relay.service|botheart-douyin-recovery.service" in script
    assert "botheart-ysu-relay.service" in script
    assert "--diff-filter=D" in script
    assert "git diff (AM) failed" in script
    assert (repo_root / "deploy" / "fedora" / "botheart-ysu-relay.service").is_file()


@pytest.mark.asyncio
async def test_p0_3_sync_send_permission_works_for_agentmeter_and_github_watch(tmp_path):
    """P0-3: Loader 注入的同步 send_permission 回调必须正常生效（允许时 True，拒绝时 False）。"""
    db = DB(tmp_path / "botheart.db")
    await db.init()
    try:
        ch = ChatChannel(platform=Platform.CONSOLE, channel_type=ChannelType.PRIVATE, channel_id="owner")
        await db.kv_set(ch.key(), "0")

        allow_ctx = SimpleNamespace(db=db, send_permission=lambda channel: True)
        deny_ctx = SimpleNamespace(db=db, send_permission=lambda channel: False)

        assert await agentmeter_mod._bg_channel_allowed(allow_ctx, db, ch) is True
        assert await agentmeter_mod._bg_channel_allowed(deny_ctx, db, ch) is False
        assert await github_watch_mod._bg_channel_enabled(allow_ctx, ch) is True
        assert await github_watch_mod._bg_channel_enabled(deny_ctx, ch) is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p0_4_migrate_preserves_guardrails_attachments_persona_plugins_and_rolls_back(tmp_path):
    """P0-4: 迁移包必须完整保留护栏库、阅读语料库、伴侣附件、persona、插件及令牌，覆盖失败时回滚原实例。"""
    src_root = tmp_path / "src_inst"
    src_data = src_root / "data"
    src_data.mkdir(parents=True)
    (src_root / ".env").write_text("BOTHEART_ADMIN_TOKEN=tok-1234567890abcdef\n", encoding="utf-8")

    # 主库
    db = DB(src_data / "botheart.db")
    await db.init()
    await db.kv_set("probe", "ok")
    await db.close()

    # 护栏库（含模拟暂停事故锁）
    gr = sqlite3.connect(src_data / "guardrails.sqlite3")
    gr.execute("CREATE TABLE incidents(id TEXT PRIMARY KEY, active INTEGER)")
    gr.execute("INSERT INTO incidents VALUES('inc-1', 1)")
    gr.commit()
    gr.close()

    # 阅读语料库
    rc = sqlite3.connect(src_data / "reading_corpus.sqlite3")
    rc.execute("CREATE TABLE articles(id TEXT PRIMARY KEY, title TEXT)")
    rc.execute("INSERT INTO articles VALUES('a1', 'Test Article')")
    rc.commit()
    rc.close()

    # 伴侣附件、persona、用户插件、本地令牌
    att_dir = src_data / "companion_attachments"
    att_dir.mkdir()
    (att_dir / "att001.bin").write_bytes(b"\x89PNG-binary-attachment-payload")
    (src_data / "persona.yaml").write_text("name: 心\nstyle: warm\n", encoding="utf-8")
    plug_dir = src_data / "plugins" / "my_plug"
    plug_dir.mkdir(parents=True)
    (plug_dir / "plugin.py").write_text("PLUGIN = 'ok'\n", encoding="utf-8")
    (src_data / "admin_token.txt").write_text("local-admin-token-xyz\n", encoding="utf-8")

    # state_inventory 必须列出上述持久化项
    inv_ids = {item.id for item in collect_state_inventory(src_root, src_data)}
    assert {"guardrails_db", "reading_corpus_db", "companion_attachments", "persona_yaml", "user_plugins", "admin_token_file"} <= inv_ids

    bundle = tmp_path / "full.bhpack"
    pw = "StrongMigrationPass2026!"
    export_bundle(repo_root=src_root, data_dir=src_data, output_file=bundle, passphrase=pw)

    dst_root = tmp_path / "dst_inst"
    res = import_bundle(bundle_path=bundle, target_root=dst_root, passphrase=pw)
    assert res["ok"] is True

    # 校验全部文件与子 SQLite 完整恢复
    gr_dst = sqlite3.connect(dst_root / "data" / "guardrails.sqlite3")
    assert gr_dst.execute("SELECT active FROM incidents WHERE id='inc-1'").fetchone() == (1,)
    gr_dst.close()

    rc_dst = sqlite3.connect(dst_root / "data" / "reading_corpus.sqlite3")
    assert rc_dst.execute("SELECT title FROM articles WHERE id='a1'").fetchone() == ("Test Article",)
    rc_dst.close()

    assert (dst_root / "data" / "companion_attachments" / "att001.bin").read_bytes() == b"\x89PNG-binary-attachment-payload"
    assert (dst_root / "data" / "persona.yaml").read_text(encoding="utf-8") == "name: 心\nstyle: warm\n"
    assert (dst_root / "data" / "plugins" / "my_plug" / "plugin.py").read_text(encoding="utf-8") == "PLUGIN = 'ok'\n"
    assert (dst_root / "data" / "admin_token.txt").read_text(encoding="utf-8") == "local-admin-token-xyz\n"

    # 测试 --exclude-admin-token (include_admin_token=False)
    bundle_no_tok = tmp_path / "no_tok.bhpack"
    export_bundle(
        repo_root=src_root, data_dir=src_data, output_file=bundle_no_tok, passphrase=pw, include_admin_token=False
    )
    dst_no_tok = tmp_path / "dst_no_tok"
    import_bundle(bundle_path=bundle_no_tok, target_root=dst_no_tok, passphrase=pw)
    assert not (dst_no_tok / "data" / "admin_token.txt").exists()

    # 测试 --force-overwrite 中途写 .env 失败时完整回滚原实例
    old_root = tmp_path / "existing_inst"
    (old_root / "data").mkdir(parents=True)
    (old_root / "data" / "sentinel.txt").write_text("KEEP_ME", encoding="utf-8")
    (old_root / ".env").write_text("OLD_ENV=1\n", encoding="utf-8")

    real_replace = migrate_mod.os.replace

    def _boom_on_env(src, dst):
        if Path(dst).name == ".env":
            raise OSError("simulated disk error on .env")
        return real_replace(src, dst)

    with patch.object(migrate_mod.os, "replace", side_effect=_boom_on_env):
        with pytest.raises(OSError, match="simulated disk error"):
            import_bundle(bundle_path=bundle, target_root=old_root, passphrase=pw, force_overwrite=True)

    assert (old_root / "data" / "sentinel.txt").read_text(encoding="utf-8") == "KEEP_ME"
    assert (old_root / ".env").read_text(encoding="utf-8") == "OLD_ENV=1\n"
