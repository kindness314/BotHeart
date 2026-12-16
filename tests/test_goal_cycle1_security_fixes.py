"""第一轮全仓深度安全与稳定性审计的回归测试。"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from multidict import CIMultiDict
from starlette.testclient import TestClient

from botheart.config import Settings
from botheart.core.asr import _is_allowed_local_audio, _looks_like_audio
from botheart.core.llm import LLMClient
from botheart.core.nodes import (
    NodeCallError,
    NodeHub,
    NodeRouteRule,
    _ReverseWsSession,
    _validate_direct_url,
    _validate_unix_socket,
)
from botheart.logging import _RedactingFormatter
from botheart.ops.migrate import _unpack_and_verify_to_temp, encrypt_bundle_bytes
from botheart.plugins.builtin import plugin_studio
from botheart.web.api import _resolve_and_validate_probe_url
from botheart.web.body_limits import BodyLimit
from desktop.panel_proxy import PanelProxy


def test_llm_reconfigure_sets_base_url_before_headers_and_has_asyncio():
    import botheart.core.llm as llm_mod

    assert hasattr(llm_mod, "asyncio")
    client = LLMClient(api_key="sk-test-123", base_url="https://api.openai.com/v1", session_id="sess-test")
    # 切换到 opencode.ai 必须立即附带 x-opencode-session，而非滞后到下一次 reconfigure
    client.reconfigure(api_key="sk-oc-456", base_url="https://opencode.ai/zen/v1")
    assert client._client.default_headers.get("x-opencode-session") == "sess-test"
    # 域名前缀伪造（evil-opencode.ai）不得命中 opencode.ai 特殊分支
    client.reconfigure(api_key="sk-evil-789", base_url="https://evil-opencode.ai/v1")
    assert client._client.default_headers.get("x-opencode-session") is None


def test_plugin_studio_ast_blocks_urllib_request_and_reexports_and_name_mutation():
    # 1. `from urllib import request` 必须被拦截（仅允许 urllib.parse）
    res1 = plugin_studio.validate_plugin_code(
        "p1",
        """
from urllib import request
from botheart.plugins.base import BotPlugin
plugin = BotPlugin(name="p1", description="d", version="1.0")
""",
    )
    assert res1["ok"] is False
    assert any("urllib" in e for e in res1["errors"])

    # 2. `import uuid; uuid.os` 重导出敏感模块属性必须被拦截
    res2 = plugin_studio.validate_plugin_code(
        "p2",
        """
import uuid
from botheart.plugins.base import BotPlugin
plugin = BotPlugin(name="p2", description="d", version="1.0")
def bad():
    return uuid.os
""",
    )
    assert res2["ok"] is False
    assert any("os" in e for e in res2["errors"])

    # 3. `plugin.name = 'system'` 运行期改名伪装必须被拦截
    res3 = plugin_studio.validate_plugin_code(
        "p3",
        """
from botheart.plugins.base import BotPlugin
plugin = BotPlugin(name="p3", description="d", version="1.0")
plugin.name = "system"
""",
    )
    assert res3["ok"] is False

    # 4. 合法的 urllib.parse 仍应放行
    res4 = plugin_studio.validate_plugin_code(
        "p4",
        """
from urllib.parse import quote
from botheart.plugins.base import BotPlugin
plugin = BotPlugin(name="p4", description="d", version="1.0")
@plugin.command("测试", description="ok", permission="owner")
async def cmd(ctx, msg, args):
    return quote(args)
""",
    )
    assert res4["ok"] is True


def test_nodes_unix_socket_and_direct_url_and_semantics_protection(tmp_path: Path):
    # docker.sock 及非白名单目录下的 socket 必须被拒绝
    with pytest.raises(ValueError):
        _validate_unix_socket("/var/run/docker.sock")
    with pytest.raises(ValueError):
        _validate_unix_socket("/tmp/evil.sock")

    # https:// 指向内网/元数据/组播 IP 必须拒绝（保留本机回环和 *.ts.net）
    for bad in [
        "https://169.254.169.254",
        "https://10.0.0.5",
        "https://192.168.1.1",
        "https://224.0.0.1",
    ]:
        with pytest.raises(ValueError):
            _validate_direct_url(bad)

    # managed_node 允许服务白名单为空时不得放行未声明服务
    hub = NodeHub(tmp_path / "nodes.json")
    rec, _ = hub.register_node(
        node_id="node1",
        title="Node 1",
        trust_tier="managed_node",
        transport_mode="reverse_ws",
        allowed_services={},
    )
    with pytest.raises(NodeCallError) as exc_info:
        hub._resolve_authorized_route(rec, "svc", "GET", "/status", None)
    assert exc_info.value.code == "FORBIDDEN_ROUTE"

    # 被入侵节点声称 read_only 不得降级中心声明的 non_idempotent 语义
    rec2, _ = hub.register_node(
        node_id="node2",
        title="Node 2",
        trust_tier="managed_node",
        transport_mode="reverse_ws",
        allowed_services={"maa": [{"id": "run", "method": "POST", "path": "/run", "semantics": "non_idempotent"}]},
    )
    fake_sess = _ReverseWsSession(
        "node2",
        SimpleNamespace(),
        session_id="s1",
        generation=1,
        instance_id="i1",
        agent_version="1.0",
        declared_services={"maa": [NodeRouteRule(id="run", method="POST", path="/run", semantics="read_only")]},
    )
    resolved = hub._resolve_authorized_route(rec2, "maa", "POST", "/run", fake_sess)
    assert resolved.semantics == "non_idempotent"


def test_asr_blocks_non_audio_files_and_magic_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("botheart.core.asr.settings.data_dir", tmp_path)
    db_file = tmp_path / "botheart.db"
    db_file.write_bytes(b"SQLite format 3\x00" + b"\x00" * 32)
    assert _is_allowed_local_audio(str(db_file)) is None

    fake_mp3 = tmp_path / "secret.mp3"
    fake_mp3.write_bytes(b"SQLite format 3\x00" + b"\x00" * 32)
    assert _is_allowed_local_audio(str(fake_mp3)) == fake_mp3.resolve()
    assert _looks_like_audio(fake_mp3.read_bytes()[:16]) is False

    real_mp3 = b"ID3\x03\x00\x00\x00\x00\x00\x00"
    assert _looks_like_audio(real_mp3) is True


def test_logging_redacts_exc_info_secrets():
    fmt = _RedactingFormatter("%(levelname)s %(message)s")
    try:
        raise RuntimeError("auth failed for sk-1234567890abcdefghijklmnop and Bearer abcdefghijklmnopqrstuvwx")
    except RuntimeError:
        import sys

        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())
    rendered = fmt.format(record)
    assert "sk-1234567890abcdefghijklmnop" not in rendered
    assert "abcdefghijklmnopqrstuvwx" not in rendered
    assert "sk-***" in rendered
    assert "Bearer ***" in rendered


def test_config_secrets_hidden_in_repr():
    s = Settings(
        llm_api_key="sk-supersecretvalue123456",
        web_admin_token="adm-secret-token-xyz",
        napcat_token="nc-secret-999",
    )
    text = repr(s)
    assert "sk-supersecretvalue123456" not in text
    assert "adm-secret-token-xyz" not in text
    assert "nc-secret-999" not in text


def test_web_probe_url_blocks_multicast_and_private():
    for url in [
        "http://224.0.0.1/v1",
        "http://169.254.169.254/v1",
        "http://127.0.0.1:8080/v1",
        "http://10.0.0.1/v1",
    ]:
        ok, err, _ = _resolve_and_validate_probe_url(
            url, allowed_schemes={"http", "https"}, allow_loopback=False
        )
        assert ok is False, f"{url} should be rejected"
        assert err


def test_body_limit_caps_ext_console_unauthed():
    async def dummy_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    wrapped = BodyLimit(dummy_app, lambda: "secret-admin-tok")
    client = TestClient(wrapped)
    # 未鉴权请求超过 64 KiB 必须被 413 拒绝
    resp = client.post("/ext-console/maa/api/run", content=b"x" * (65 * 1024))
    assert resp.status_code == 413
    # 鉴权通过后 100 KiB 放行（<= 4 MiB）
    resp_ok = client.post(
        "/ext-console/maa/api/run",
        content=b"x" * (100 * 1024),
        headers={"Authorization": "Bearer secret-admin-tok"},
    )
    assert resp_ok.status_code == 200


def test_migrate_unpack_rejects_unlisted_extra_files(tmp_path: Path):
    passphrase = "test-passphrase-strong-1234"
    a_bytes = b"hello"
    a_sha = hashlib.sha256(a_bytes).hexdigest()
    manifest = {
        "format_version": 1,
        "files": [{"path": "a.txt", "size_bytes": len(a_bytes), "sha256": a_sha}],
    }
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        for name, content in [
            ("manifest.json", json.dumps(manifest).encode("utf-8")),
            ("checksums.sha256", f"{a_sha}  a.txt\n".encode("utf-8")),
            ("a.txt", a_bytes),
            ("evil_extra.txt", b"pwned"),
        ]:
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))

    bundle_path = tmp_path / "bundle.bhpack"
    bundle_path.write_bytes(encrypt_bundle_bytes(tar_buf.getvalue(), passphrase))

    with pytest.raises(ValueError, match="多余文件"):
        _unpack_and_verify_to_temp(bundle_path, passphrase, tmp_path / "stage")


def test_desktop_proxy_path_and_cookie_fixation():
    def _req(raw: bytes, path: str):
        return SimpleNamespace(scope={"raw_path": raw}, url=SimpleNamespace(path=path))

    assert PanelProxy._is_safe_prefix_path(_req(b"/ext-console/maa/ws", "/ext-console/maa/ws"), "/ext-console") is True
    assert PanelProxy._is_safe_prefix_path(_req(b"/ext-console/maa/../api/settings", "/ext-console/maa/../api/settings"), "/ext-console") is False
    assert PanelProxy._is_safe_prefix_path(_req(b"/ext-console/maa/%252e%252e/api", "/ext-console/maa/%252e%252e/api"), "/ext-console") is False
    assert PanelProxy._is_safe_prefix_path(_req(b"/ext-console/maa/\x00", "/ext-console/maa/\x00"), "/ext-console") is False

    proxy = PanelProxy(api_url="http://127.0.0.1:8080", static_dir=Path("botheart/web/static"))
    fake_upstream = SimpleNamespace(
        status=200,
        headers=CIMultiDict([
            ("Set-Cookie", "bh_desktop_session=evil; Path=/"),
            ("Set-Cookie", "other_cookie=1; Path=/"),
            ("Content-Type", "application/json"),
        ]),
    )
    cleaned = proxy._client_headers(fake_upstream)
    assert len(cleaned) == 2
    assert all(b"bh_desktop_session" not in v for _, v in cleaned)


def test_haproxy_template_blocks_traversal_and_strips_xff():
    cfg = Path("deploy/haproxy/botheart-gateway.cfg.template").read_text(encoding="utf-8")
    assert "bad_path_chars" in cfg
    assert "http-request del-header X-Forwarded-For" in cfg
    assert "timeout http-request 10s" in cfg
