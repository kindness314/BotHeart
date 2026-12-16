"""Wave 2 security & data-integrity audit regression tests (R6-01..06, R7-01/05, R8-01, R9-01/05/08/09)."""
from __future__ import annotations

import io
import json
import sqlite3
import struct
import zipfile

import pytest

from botheart.core.chat_attachments import _check_office_archive
from botheart.core.db import DB
from botheart.core.nodes import NodeHub
from botheart.core.tool_policy import repair_tool_arguments
from botheart.ops.migrate import export_bundle, import_bundle
from botheart.plugins.builtin.github_watch import _REPO_RE
from botheart.plugins.builtin.plugin_studio import validate_plugin_code
from botheart.tasks.store import TaskStore
from botheart.web.extensions_routes import _console_authorized, _console_cookie_value


def test_node_hub_blocks_direct_url_bypass_and_arbitrary_token_env(tmp_path):
    hub = NodeHub(tmp_path / "nodes.json")
    with pytest.raises(ValueError):
        hub.register_node(node_id="n1", transport_mode="direct", direct_url="http://localhost.evil.com:8080")
    with pytest.raises(ValueError):
        hub.register_node(node_id="n2", transport_mode="direct", direct_url="http://evil.com/x?.ts.net")
    with pytest.raises(ValueError):
        hub.register_node(node_id="n3", transport_mode="direct", direct_url="http://127.0.0.1:8080", direct_token_env="BOTHEART_ADMIN_TOKEN")
    with pytest.raises(ValueError):
        hub.register_node(node_id="n4", transport_mode="unix_socket", unix_socket="/etc/passwd")

    rec, _ = hub.register_node(
        node_id="n_ok",
        transport_mode="direct",
        direct_url="http://127.0.0.1:46619/",
        direct_token_env="BOTHEART_NODE_METER_TOKEN",
    )
    assert rec.direct_url == "http://127.0.0.1:46619"


def test_extension_console_cookie_scoped_and_expiring():
    tok = "secret-admin-token"
    val = _console_cookie_value(tok, "ext_a", exp=9_999_999_999)
    scope = {"type": "http", "headers": [], "client": ("10.0.0.2", 12345)}
    assert _console_authorized(scope, {"bh_ext_console": val}, tok, "ext_a") is True
    assert _console_authorized(scope, {"bh_ext_console": val}, tok, "ext_b") is False
    expired = _console_cookie_value(tok, "ext_a", exp=1)
    assert _console_authorized(scope, {"bh_ext_console": expired}, tok, "ext_a") is False
    # Empty admin_token must fail closed even on loopback
    loopback = {"type": "http", "headers": [], "client": ("127.0.0.1", 12345)}
    assert _console_authorized(loopback, {}, "", "ext_a") is False


def test_plugin_studio_blocks_alias_globals_and_unlisted_modules():
    for bad_code in (
        "from botheart.plugins.base import BotPlugin\nplugin = BotPlugin(name='demo')\nf = open\n",
        "from botheart.plugins.base import BotPlugin\nplugin = BotPlugin(name='demo')\nx = globals()['__builtins__']\n",
        "import asyncio\nfrom botheart.plugins.base import BotPlugin\nplugin = BotPlugin(name='demo')\n",
        "from botheart.config import settings\nfrom botheart.plugins.base import BotPlugin\nplugin = BotPlugin(name='demo')\n",
        "from botheart.plugins.base import BotPlugin\nname_var = 'demo'\nplugin = BotPlugin(name=name_var)\n",
    ):
        res = validate_plugin_code("demo", bad_code)
        assert res["ok"] is False, bad_code

    good_code = (
        "from __future__ import annotations\n"
        "import json, time\n"
        "from botheart.plugins.base import BotPlugin, PluginContext\n"
        "plugin = BotPlugin(name='demo', description='ok')\n"
    )
    assert validate_plugin_code("demo", good_code)["ok"] is True


def test_repair_tool_arguments_preserves_commas_inside_strings():
    raw = '```json\n{"code": "x = [1, 2, ]; r = \'[,}]\'"}\n```'
    repaired = repair_tool_arguments(raw)
    assert json.loads(repaired) == {"code": "x = [1, 2, ]; r = '[,}]'"}

    raw_trailing = '```json\n{"code": "a = [1,]",}\n```'
    assert json.loads(repair_tool_arguments(raw_trailing)) == {"code": "a = [1,]"}


def test_office_zip_bomb_spoofed_header_rejected():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", b"A" * (17 * 1024 * 1024))
    raw = bytearray(buf.getvalue())
    # Tamper local & central directory uncompressed size to 10 bytes
    big_le = struct.pack("<I", 17 * 1024 * 1024)
    small_le = struct.pack("<I", 10)
    assert raw.count(big_le) >= 2
    spoofed = bytes(raw).replace(big_le, small_le)
    # Streaming verification must reject spoofed archive (ValueError on overflow or BadZipFile on size/CRC mismatch)
    with pytest.raises((ValueError, zipfile.BadZipFile)):
        _check_office_archive(spoofed)


async def test_db_execute_many_rolls_back_on_partial_failure(tmp_path):
    db = DB(tmp_path / "rb.db")
    await db.init()
    try:
        await db.execute("CREATE TABLE t_rb (id INTEGER PRIMARY KEY)")
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute_many("INSERT INTO t_rb(id) VALUES(?)", [(1,), (1,)])
        assert db.conn.in_transaction is False
        await db.execute("INSERT INTO t_rb(id) VALUES(?)", (2,))
        rows = await db.query("SELECT id FROM t_rb ORDER BY id")
        assert [r["id"] for r in rows] == [2]
    finally:
        await db.close()


async def test_task_store_never_leaks_private_tasks_into_group_chat(tmp_path):
    db = DB(tmp_path / "tasks.db")
    await db.init()
    try:
        store = TaskStore(db)
        await store.init()
        await store.create(
            title="私密待办",
            created_by="person_a",
            created_by_name="A",
            source_channel="qq:private:1001",
        )
        await store.create(
            title="群公有待办",
            created_by="person_a",
            created_by_name="A",
            source_channel="qq:group:9999",
        )
        group_tasks = await store.list_tasks(visible_for=("qq:group:9999", "person_a"))
        assert [t["title"] for t in group_tasks] == ["群公有待办"]
        priv_tasks = await store.list_tasks(visible_for=("qq:private:1001", "person_a"))
        assert len(priv_tasks) == 2
    finally:
        await db.close()


def test_github_repo_regex_rejects_dot_segments():
    assert _REPO_RE.match("kindness314/BotHeart") is not None
    assert _REPO_RE.match("../secret") is None
    assert _REPO_RE.match("owner/..") is None
    assert _REPO_RE.match("./repo") is None


def test_migrate_import_cleans_stale_wal_before_overwrite(tmp_path):
    src = tmp_path / "src"
    (src / "data").mkdir(parents=True)
    db_src = src / "data" / "botheart.db"
    conn = sqlite3.connect(db_src)
    conn.execute("CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO kv VALUES('from','backup')")
    conn.commit()
    conn.close()

    bundle = tmp_path / "out.bhpack"
    export_bundle(repo_root=src, data_dir=src / "data", output_file=bundle, passphrase="strong-passphrase-123")

    dst = tmp_path / "dst"
    (dst / "data").mkdir(parents=True)
    (dst / "data" / "botheart.db").write_bytes(b"old")
    (dst / "data" / "botheart.db-wal").write_bytes(b"corrupt-stale-wal")
    (dst / "data" / "botheart.db-shm").write_bytes(b"corrupt-stale-shm")

    import_bundle(bundle_path=bundle, target_root=dst, passphrase="strong-passphrase-123", force_overwrite=True)
    assert not (dst / "data" / "botheart.db-wal").exists()
    assert not (dst / "data" / "botheart.db-shm").exists()
    c2 = sqlite3.connect(dst / "data" / "botheart.db")
    assert c2.execute("SELECT value FROM kv WHERE key='from'").fetchone() == ("backup",)
    c2.close()
