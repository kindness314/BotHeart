"""Red-Team Round 2 defensive security regression tests (Waves RT-2A through RT-2C)."""
from __future__ import annotations

import base64
import io
import time
from types import SimpleNamespace

import pytest


# ---------------- Wave RT-2A: AST Sandbox, Plugin Immutability, Approval, Tasks, Guardrails ----------------


def test_rt2_ast_sandbox_blocks_annotation_eval_wraps_submodules_and_ctx_handles():
    from botheart.plugins.builtin.plugin_studio import validate_plugin_code

    payloads = [
        # String annotation eval via typing.get_type_hints / dataclasses.annotationlib
        "import typing\ndef f(x: '1+1'):\n    return typing.get_type_hints(f)\n",
        "import dataclasses\ndef f():\n    return dataclasses.annotationlib\n",
        # functools.update_wrapper / wraps arbitrary getattr+setattr
        "import functools\ndef f(a, b):\n    return functools.update_wrapper(a, b)\n",
        "class C:\n    def __setattr__(self, k, v):\n        pass\n",
        # Unlisted stdlib submodules (json.tool -> argparse -> open)
        "import json.tool\n",
        "from json.tool import argparse\n",
        # Internal module symbol escape (botheart.plugins.base -> get_guardrails)
        "from botheart.plugins.base import get_guardrails\n",
        # PluginContext dangerous handles
        "def f(ctx):\n    return ctx.bus\n",
        "def f(ctx):\n    return ctx.guardrails\n",
        "def f(ctx):\n    return ctx.llm\n",
        # __annotations__ dunder access removed
        "def f(x):\n    return x.__annotations__\n",
    ]
    for code in payloads:
        res = validate_plugin_code("demo", code)
        assert not res["ok"], f"Expected AST validator to reject:\n{code}"
        assert res["errors"]


def test_rt2_botplugin_name_is_readonly():
    from botheart.plugins.base import BotPlugin

    p = BotPlugin(name="user_demo")
    assert p.name == "user_demo"
    with pytest.raises(AttributeError):
        p.name = "calc"  # type: ignore[misc]


def test_rt2_guardrails_preserves_higher_cost_and_blocks_pro_numeric_suffix():
    from decimal import Decimal
    from botheart.guardrails.service import UsageCall, is_pro_model

    for name in ("gemini-2.5-pro0528", "gpt-4-pro2", "o3-pro2026"):
        assert is_pro_model(name), f"Expected pro model match for {name!r}"
    for safe in ("prompt-v1", "profile-model", "production-mini", "progress-2"):
        assert not is_pro_model(safe), f"Unexpected false positive on {safe!r}"

    price = {
        "provider": "https://api.example.com/v1",
        "model": "m",
        "operation": "chat",
        "currency": "CNY",
        "cny_per_unit": "1",
        "input_per_million": "1000",
        "output_per_million": "1000",
        "cached_input_per_million": "0",
        "per_request": None,
    }
    call = UsageCall("https://api.example.com/v1", "m", "chat", True, price, 1, None)
    call.record_usage({"prompt_tokens": 1000, "completion_tokens": 500})
    first_cost = call.cost()
    assert first_cost is not None and first_cost > Decimal("0")

    # Malformed trailing chunk must NOT erase previously recorded usage/cost
    call.record_usage({"prompt_tokens": -999, "completion_tokens": "bad"})
    assert call.cost() == first_cost

    # Partial/smaller trailing chunk must NOT downgrade previously recorded cost
    call.record_usage({"total_tokens": 0})
    assert call.cost() == first_cost
    call.record_usage({"prompt_tokens": 1, "completion_tokens": 1})
    assert call.cost() == first_cost


async def test_rt2_tasks_blocks_private_tasks_in_group_for_both_owner_and_member(tmp_path):
    from botheart.core.db import DB
    from botheart.plugins.builtin.tasks import _is_task_visible_in_context, _MemberRead
    from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, text_segment
    from botheart.tasks.store import TaskStore

    db = DB(tmp_path / "tasks.db")
    await db.init()
    try:
        store = TaskStore(db)
        await store.init()
        priv = await store.create(
            "私密待办",
            created_by="p1",
            assignee="p1",
            source_channel="qq:private:owner1",
        )
        shared = await store.create(
            "群看板任务",
            created_by="p1",
            source_channel="qq:group:g1",
        )
        # In group context, even the creator/assignee must NOT see *:private:* tasks in list_tasks
        listed = await store.list_tasks(visible_for=("qq:group:g1", "p1"))
        ids = {t["id"] for t in listed}
        assert shared["id"] in ids
        assert priv["id"] not in ids

        group_msg = ChatMessage(
            platform=Platform.QQ,
            channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="g1"),
            sender_id="owner1",
            sender_name="owner",
            segments=[text_segment("hi")],
            raw_text="hi",
        )
        # Even for owner (reader=None) and for member creator, private tasks are blocked in group chats
        assert not _is_task_visible_in_context(priv, group_msg, None)
        assert not _is_task_visible_in_context(priv, group_msg, _MemberRead("p1", "qq:group:g1"))
        assert _is_task_visible_in_context(shared, group_msg, None)
    finally:
        await db.close()


# ---------------- Wave RT-2B: Public Reader, Vision, ASR, Migrate, Nodes, OneBot11, QQBot ----------------


def test_rt2_public_reader_rejects_empty_username_password_url():
    from botheart.plugins.builtin.public_reader import _url

    for bad in ("https://:secret@example.com/a", "https://@example.com/a", "https://u:p@example.com/a"):
        with pytest.raises(ValueError):
            _url(bad)


def test_rt2_vision_and_asr_block_unc_nonstandard_ip_nat64_and_forged_data_url():
    from botheart.core.asr import _is_allowed_local_audio
    from botheart.core.vision import _is_local_or_private_endpoint, _is_safe_http_image_syntax, _validate_data_image_url

    # Windows UNC paths rejected before touching SMB/filesystem
    assert _is_allowed_local_audio(r"\\evil.example\share\a.mp3") is None
    assert _is_allowed_local_audio("//evil.example/share/a.mp3") is None

    # NAT64 & non-standard IP checks in vision
    assert _is_local_or_private_endpoint("http://[64:ff9b::127.0.0.1]:11434/v1")
    assert not _is_safe_http_image_syntax("http://2130706433/a.png")
    assert not _is_safe_http_image_syntax("http://0x7f.0.0.1/a.png")
    assert not _is_safe_http_image_syntax("http://[64:ff9b::169.254.169.254]/a.png")
    assert not _is_safe_http_image_syntax("https://user:pass@example.com/a.png")

    # Data URL magic-byte check
    fake_png = "data:image/png;base64," + base64.b64encode(b"<html>not png</html>").decode("ascii")
    assert not _validate_data_image_url(fake_png)
    real_png = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode("ascii")
    assert _validate_data_image_url(real_png)


def test_rt2_ops_migrate_rejects_trailing_dots_and_clamps_limited_stream():
    from botheart.ops.migrate import _LimitedReadStream, _validate_tar_member_name

    for bad in ("databases/botheart.sqlite3.", "extensions/foo ", "extensions/a./b.py"):
        with pytest.raises(ValueError):
            _validate_tar_member_name(bad)

    # _LimitedReadStream clamps read(-1) instead of unbounded underlying read
    src = io.BytesIO(b"A" * 1000)
    lim = _LimitedReadStream(src, max_bytes=16)
    with pytest.raises(ValueError, match="上限"):
        lim.read(-1)
    assert src.tell() <= 17


def test_rt2_nodes_semantics_default_and_dotted_hex_ip_block(tmp_path):
    from botheart.core.nodes import NodeHub, NodeRouteRule

    post_rule = NodeRouteRule.from_dict({"id": "write", "method": "POST", "path": "/api/write"})
    assert post_rule.semantics == "non_idempotent"
    get_rule = NodeRouteRule.from_dict({"id": "read", "method": "GET", "path": "/api/read"})
    assert get_rule.semantics == "read_only"

    hub = NodeHub(tmp_path / "nodes.json")
    for bad in ("https://0x7f.0.0.1", "https://0x7f.1", "https://[64:ff9b::127.0.0.1]"):
        with pytest.raises(ValueError):
            hub.register_node(node_id="n-hex", transport_mode="direct", direct_url=bad)


def test_rt2_onebot11_blocks_nonstandard_ip_nat64_and_untrusted_domains():
    from botheart.adapters.onebot11.adapter import _sanitize_onebot_image_ref

    for bad in (
        "http://2130706433:6099/api",
        "http://0x7f000001:6099/api",
        "http://0177.0.0.1/a.png",
        "http://[64:ff9b::169.254.169.254]/latest",
        "http://127.0.0.1.nip.io/a.png",
        "https://evil.example.com/redirect.png",
        "https://user:pass@gchat.qpic.cn/a.png",
        "https://gchat.qpic.cn:8443/a.png",
    ):
        assert _sanitize_onebot_image_ref(bad, require_cdn=True) == "", f"Should reject {bad!r}"

    assert _sanitize_onebot_image_ref("https://gchat.qpic.cn/gchatpic_new/test.png", require_cdn=True) != ""
    assert _sanitize_onebot_image_ref("https://multimedia.nt.qq.com.cn/download?appid=1", require_cdn=True) != ""


async def test_rt2_qqbot_5th_attachment_never_stores_unvalidated_url():
    from botheart.adapters.qqbot.adapter import QQBotAdapter
    from botheart.core.bus import EventBus

    adapter = QQBotAdapter(EventBus())
    attachments = [
        {"content_type": "image/png", "url": "https://evil.example.com/ssrf.png", "filename": f"img{i}.png"}
        for i in range(6)
    ]
    segs = await adapter._attachment_segments(attachments, analyze=True)
    # Only the first 4 analyzed error segments are emitted; 5th/6th with unapproved URLs must not store raw URL
    for seg in segs:
        assert "evil.example.com" not in seg.data.get("url", "")
        assert "attachment_context" in seg.data


# ---------------- Wave RT-3: Final Convergence Regression Tests ----------------


def test_rt3_ast_sandbox_blocks_dotted_imports_dataclasses_inspect_and_forward_ref_eval():
    from botheart.plugins.builtin.plugin_studio import validate_plugin_code

    payloads = [
        "import botheart.plugins.base\n",
        "import botheart.plugins.base as b\n",
        "import urllib.parse\n",
        "import dataclasses\ndef f():\n    return dataclasses.inspect\n",
        "from dataclasses import inspect\n",
        "import typing\ndef f():\n    return typing.evaluate_forward_ref\n",
        "from typing import evaluate_forward_ref\n",
        "def f(r):\n    return r.evaluate()\n",
    ]
    for code in payloads:
        res = validate_plugin_code("demo", code)
        assert not res["ok"], f"Expected AST validator to reject:\n{code}"
        assert res["errors"]


def test_rt3_onebot11_require_cdn_rejects_public_ip_literals():
    from botheart.adapters.onebot11.adapter import _sanitize_onebot_image_ref

    assert _sanitize_onebot_image_ref("http://1.1.1.1/redir", require_cdn=True) == ""
    assert _sanitize_onebot_image_ref("https://[2606:4700:4700::1111]/redir", require_cdn=True) == ""
    assert _sanitize_onebot_image_ref("https://gchat.qpic.cn/pic.png", require_cdn=True) != ""


def test_rt3_sqlite_backup_require_manifest_rejects_empty_sha256(tmp_path):
    import json
    import sqlite3
    from botheart.ops.sqlite_backup import create_verified_backup, manifest_path_for, verify_sqlite_backup

    src = tmp_path / "src.db"
    with sqlite3.connect(src) as conn:
        conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY)")
        conn.commit()
    receipt = create_verified_backup(src, tmp_path / "backups", filename="bak.sqlite3")
    from pathlib import Path
    bp = Path(receipt.backup_file)
    mpath = manifest_path_for(bp)
    mpath.write_text(json.dumps({"sha256": ""}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="SHA-256"):
        verify_sqlite_backup(bp, require_manifest=True)

