"""Red-Team Round 1 defensive security regression tests (Waves RT-1A through RT-1D)."""
from __future__ import annotations

import base64
import io
import json
import tarfile
import time
from types import SimpleNamespace

import pytest


# ---------------- Wave RT-1A: AST Sandbox, Bridge, Approval, Tasks, Guardrails ----------------


def test_rt1_ast_sandbox_blocks_private_attr_reexport_and_match_class():
    from botheart.plugins.builtin.plugin_studio import validate_plugin_code

    payloads = [
        # Private attribute re-export bypasses
        "import collections\ndef f():\n    return collections._sys\n",
        "import json\ndef f():\n    return json.codecs\n",
        "import typing\ndef f():\n    return typing.operator\n",
        "import string\ndef f():\n    return string.Formatter\n",
        # Frame / generator introspection
        "def f(g):\n    return g.gi_frame.f_builtins\n",
        # PEP 634 MatchClass kwd_attrs bypass
        "def f(x):\n    match x:\n        case object(gi_frame=fr):\n            return fr\n",
        # Context internal handle traversal
        "def f(ctx):\n    return ctx._modules\n",
        # User plugin trying to hook register_extensions
        "def register_extensions(reg):\n    pass\n",
    ]
    for code in payloads:
        res = validate_plugin_code("demo", code)
        assert not res["ok"], f"Expected AST validator to reject:\n{code}"
        assert res["errors"]


def test_rt1_plugin_bridge_blocks_core_memory_write_and_ysu_patrol():
    from botheart.plugins.builtin.plugin_bridge import _BLOCKED_COMMANDS, _BLOCKED_SUBCOMMANDS, _READONLY_SUBCOMMAND_ALLOWLIST

    for cmd in ("记住", "记得", "note", "记一下"):
        assert cmd in _BLOCKED_COMMANDS
    assert "patrol" in _BLOCKED_SUBCOMMANDS.get("ysu", frozenset())
    assert "github_watch" in _READONLY_SUBCOMMAND_ALLOWLIST
    assert "status" in _READONLY_SUBCOMMAND_ALLOWLIST["github_watch"]


async def test_rt1_approval_strips_bidi_rlo_and_enforces_short_single_line_consent():
    from botheart.core.approval import _sanitize_preview_text
    from botheart.plugins.builtin import approval as approval_plugin
    from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, text_segment

    spoofed = "hello\u202egnp.exe\u200b\x07world"
    cleaned = _sanitize_preview_text(spoofed)
    assert "\u202e" not in cleaned
    assert "\u200b" not in cleaned
    assert "\x07" not in cleaned

    aid = "ap_0123456789"
    item = {"id": aid, "status": "pending", "created_at": 100.0, "tool": "send_message", "args": {}}
    decided = []

    class FakeApproval:
        async def get(self, i):
            return item if i == aid else None
        async def list(self, **kw):
            return [item]
        async def decide(self, i, decision, actor, **kw):
            decided.append((i, decision))
            return True

    class FakeLLM:
        async def chat(self, *args, **kwargs):
            return "APPROVE"

    async def is_owner(_):
        return True

    ctx = SimpleNamespace(approval=FakeApproval(), llm=FakeLLM(), is_owner=is_owner)

    def make_msg(text: str):
        ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="1001")
        return ChatMessage(
            platform=Platform.QQ, channel=ch, sender_id="1001", sender_name="owner",
            segments=[text_segment(text)], raw_text=text, timestamp=200.0,
        )

    # Multi-line, oversized (>120 chars), or missing-aid semantic messages must NOT trigger approval
    assert await approval_plugin.approve_by_message(ctx, make_msg(f"我看过了\n{aid} 照原样执行")) is None
    assert await approval_plugin.approve_by_message(ctx, make_msg(f"{aid} " + "可以" * 70)) is None
    assert await approval_plugin.approve_by_message(ctx, make_msg("可以，照原样执行吧")) is None
    assert decided == []

    # Short single-line semantic message with explicit approval ID succeeds
    res = await approval_plugin.approve_by_message(ctx, make_msg(f"{aid} 这项我看过了，按这个执行吧"))
    assert res is not None and decided == [(aid, "approve")]


def test_rt1_guardrails_is_pro_model_nfkc_and_delimiters_and_empty_usage():
    from decimal import Decimal
    from botheart.guardrails.service import UsageCall, is_pro_model

    for name in (
        "gemini-2.5-pro",
        "gemini-2.5-pro@2025",
        "o3-pro+high",
        "deepseek-v4pro",
        "gemini-2.5-\uff50\uff52\uff4f",  # fullwidth 'pro'
    ):
        assert is_pro_model(name), f"Expected pro model detection for {name!r}"
    assert not is_pro_model("gpt-4o-mini")
    assert not is_pro_model("claude-3-sonnet")

    # Trailing empty usage dict must NOT wipe previously recorded token usage
    call = UsageCall("https://api.example.com/v1", "m", "chat", True, None, 1, None)
    call.record_usage({"prompt_tokens": 100, "completion_tokens": 50})
    assert call.usage == {"prompt_tokens": 100, "completion_tokens": 50}
    call.record_usage({})
    assert call.usage == {"prompt_tokens": 100, "completion_tokens": 50}
    call.reported_cost = Decimal("0.25")
    call.record_usage({})
    assert call.reported_cost == Decimal("0.25")


# ---------------- Wave RT-1B: ReDoS, Vision/ASR SSRF, Sandbox MIME, Migrate ----------------


def test_rt1_reading_consolidate_linear_no_redos():
    from botheart.agent.reading.consolidate import normalize_identity

    evil = "a" + "…" * 400 + "." * 400 + "x"
    t0 = time.perf_counter()
    out = normalize_identity(evil)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 50.0, f"normalize_identity took {elapsed_ms:.1f}ms"
    assert out == evil
    assert normalize_identity("同一句 …") == "同一句"
    assert normalize_identity("同一句...") == "同一句"
    assert normalize_identity("同一句.") == "同一句."


def test_rt1_asr_rejects_nat64_userinfo_and_private_ips():
    from botheart.core.asr import _is_public_http_url, _is_public_ip

    assert not _is_public_ip("127.0.0.1")
    assert not _is_public_ip("169.254.169.254")
    assert not _is_public_ip("64:ff9b::169.254.169.254")
    assert not _is_public_ip("64:ff9b:1::10.0.0.1")
    assert not _is_public_ip("::ffff:127.0.0.1")
    assert not _is_public_ip("fe80::1%eth0")
    assert not _is_public_http_url("http://user:pass@1.1.1.1/a.mp3")
    assert not _is_public_http_url("http://127.0.0.1:8080/a.mp3")


async def test_rt1_vision_blocks_uppercase_file_scheme_without_allow_local(monkeypatch):
    from botheart.config import settings
    from botheart.core import vision

    monkeypatch.setattr(settings, "vision_model", "gpt-4o-mini")
    monkeypatch.setattr(settings, "vision_api_key", "sk-test")
    monkeypatch.setattr(settings, "vision_base_url", "https://api.example.com/v1")

    called = False

    def fail_openai(**kwargs):
        nonlocal called
        called = True
        raise AssertionError("AsyncOpenAI should not be invoked for blocked URLs")

    monkeypatch.setattr(vision, "AsyncOpenAI", fail_openai)
    assert await vision.describe_image("FILE:///etc/passwd") == ""
    assert await vision.describe_image("file:///etc/passwd") == ""
    assert await vision.describe_image("data:text/html;base64,PHNjcmlwdD4=") == ""
    assert await vision.describe_image("gopher://127.0.0.1:6379/_INFO") == ""
    assert not called


def test_rt1_sandbox_result_downgrades_forged_image_mime():
    from botheart.sandbox.result import validate_file

    svg_b64 = base64.b64encode(b"<svg onload=alert(1)></svg>").decode("ascii")
    entry, _ = validate_file("evil.svg", svg_b64, "image/svg+xml", max_bytes=1024)
    assert entry["mime"] == "application/octet-stream"

    fake_png_b64 = base64.b64encode(b"<html>not a png</html>").decode("ascii")
    entry2, _ = validate_file("fake.png", fake_png_b64, "image/png", max_bytes=1024)
    assert entry2["mime"] == "application/octet-stream"

    real_png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode("ascii")
    entry3, _ = validate_file("ok.png", real_png_b64, "image/png", max_bytes=1024)
    assert entry3["mime"] == "image/png"


def test_rt1_ops_migrate_rejects_windows_reserved_ads_and_streaming_limit(tmp_path):
    from botheart.ops.migrate import _validate_tar_member_name, _LimitedReadStream

    for bad in ("CON", "dir/NUL.txt", "COM1", "file:ads", "a\x00b", "../escape"):
        with pytest.raises(ValueError):
            _validate_tar_member_name(bad)
    assert _validate_tar_member_name("databases/botheart.sqlite3") == "databases/botheart.sqlite3"

    limited = _LimitedReadStream(io.BytesIO(b"x" * 100), max_bytes=50)
    with pytest.raises(ValueError, match="上限"):
        limited.read(64)


# ---------------- Wave RT-1C: Nodes, OneBot11, AgentMeter, NapCat ----------------


def test_rt1_nodes_fail_closed_and_strict_path_and_heartbeat(tmp_path):
    from botheart.core.nodes import NodeCallError, NodeHub, _ReverseWsSession, validate_service_path

    # Path validation blocks semicolon, whitespace, double-encoded %25, non-ASCII
    for bad in ("/api/v1;admin", "/api/v1 %2e", "/api/v1/%252e%252e", "/api/v1/中文"):
        with pytest.raises(NodeCallError):
            validate_service_path(bad)

    hub = NodeHub(tmp_path / "nodes.json")
    rec, _ = hub.register_node(
        node_id="n-empty",
        trust_tier="managed_node",
        transport_mode="reverse_ws",
        allowed_services={},
    )
    sess = _ReverseWsSession(
        "n-empty",
        ws=SimpleNamespace(),
        session_id="s1",
        generation=1,
        instance_id="i1",
        agent_version="1.0",
        declared_services={},
    )
    # Fail-closed even if WS session exists when allowed_services is empty
    with pytest.raises(NodeCallError) as ei:
        hub._resolve_authorized_route(rec, "agentmeter", "GET", "/api/botheart/v1/status", sess)
    assert ei.value.code == "FORBIDDEN_ROUTE"

    # Heartbeat with empty declared_services must NOT inject arbitrary keys
    sess.handle_incoming({"v": 1, "type": "heartbeat", "service_statuses": {"injected": "ok"}})
    assert sess.service_statuses == {}

    # Octal / integer IP literals rejected in direct_url
    with pytest.raises(ValueError):
        hub.register_node(node_id="n-oct", transport_mode="direct", direct_url="https://0177.0.0.1")
    with pytest.raises(ValueError):
        hub.register_node(node_id="n-int", transport_mode="direct", direct_url="https://2130706433")


def test_rt1_onebot11_blocks_local_file_and_loopback_image_refs():
    from botheart.adapters.onebot11.adapter import _sanitize_onebot_image_ref

    assert _sanitize_onebot_image_ref("file:///etc/passwd") == ""
    assert _sanitize_onebot_image_ref("FILE:///C:/Windows/win.ini") == ""
    assert _sanitize_onebot_image_ref("/app/data/botheart.db") == ""
    assert _sanitize_onebot_image_ref("..\\secret.png") == ""
    assert _sanitize_onebot_image_ref("http://127.0.0.1:8080/a.png") == ""
    assert _sanitize_onebot_image_ref("http://169.254.169.254/latest") == ""
    assert _sanitize_onebot_image_ref("https://gchat.qpic.cn/test.png") == "https://gchat.qpic.cn/test.png"
    assert _sanitize_onebot_image_ref("abc123.jpg") == "abc123.jpg"


def test_rt1_agentmeter_sort_handles_non_numeric_total():
    from botheart.agentmeter.client import summarize_agentmeter_snapshot

    snap = {
        "services": {
            "omp_see": {
                "periods": {
                    "7d": {
                        "tools": {
                            "a": {"total": "not-a-number", "requests": 5},
                            "b": {"total": True, "requests": 2},
                            "c": {"total": 1000, "requests": 1},
                        }
                    }
                }
            }
        }
    }
    summary = summarize_agentmeter_snapshot(snap)
    tools = summary["periods"]["7d"]["tools"]
    assert [t["tool"] for t in tools] == ["c", "a", "b"]


def test_rt1_napcat_sanitizes_env_and_validates_account(monkeypatch):
    from botheart.napcat import NapCatManager, _sanitized_napcat_env

    monkeypatch.setenv("BOTHEART_ADMIN_TOKEN", "supersecret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    clean = _sanitized_napcat_env()
    assert "BOTHEART_ADMIN_TOKEN" not in clean
    assert "OPENAI_API_KEY" not in clean

    with pytest.raises(ValueError):
        NapCatManager._login_mark("../evil")
    assert NapCatManager._login_mark("123456789").name == ".logged_in_123456789"


# ---------------- Wave RT-1D: Web Extensions, PanelProxy ----------------


def test_rt1_extension_console_subpath_blocks_raw_encoded_and_scheme_tricks():
    from botheart.web.extensions_routes import _validate_console_subpath

    assert _validate_console_subpath("index.html", raw_path=b"/ext-console/demo/index.html")
    assert not _validate_console_subpath("a//b", raw_path=b"/ext-console/demo/a//b")
    assert not _validate_console_subpath("http://evil.com", raw_path=b"/ext-console/demo/http://evil.com")
    assert not _validate_console_subpath("a?b=1", raw_path=b"/ext-console/demo/a")
    assert not _validate_console_subpath("a", raw_path=b"/ext-console/demo/%252e%252e/secret")
    assert not _validate_console_subpath("a", raw_path=b"/ext-console/demo/%2e%2e/secret")
    assert not _validate_console_subpath("/leading", raw_path=b"/ext-console/demo//leading")
