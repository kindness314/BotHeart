"""沙盒 Agent 级升级验证：无网本地 Shell 免审批、三端附件双向闭环与 Web 产物下载路由。"""
from __future__ import annotations

import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from botheart.agent.orchestrator import AgentOrchestrator
from botheart.config import settings
from botheart.core.db import DB
from botheart.main import create_app
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, Segment, SegmentType, text_segment
from botheart.web.companion import _write_attachment_blob


def _sample_png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (24, 24), color=(24, 209, 255)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_offline_sandbox_shell_no_approval_and_companion_bidirectional_files(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "sandbox_requires_approval", False)

    db = DB(tmp_path / "botheart.db")
    await db.init()
    try:
        from botheart.identity.companion import CompanionDevices

        await db.execute("INSERT OR IGNORE INTO persons(id, name) VALUES('owner_p', '主人')")
        await db.execute(
            "INSERT OR IGNORE INTO bindings(person_id, platform, external_id, is_owner) VALUES('owner_p', 'qq', 'owner-1', 1)"
        )
        code = await CompanionDevices(db).issue("qq", "owner-1")
        tok = await CompanionDevices(db).redeem(code, label="TestPhone")
        dev = await CompanionDevices(db).authenticate(tok)
        ch = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id=dev["channel_id"])
        in_aid = "a" * 32
        csv_bytes = b"month,value\nJan,10\nFeb,25\n"
        _write_attachment_blob(db, in_aid, csv_bytes)
        await db.execute(
            "INSERT INTO companion_attachments(id, channel_key, name, mime, body, byte_count, created_at) VALUES(?,?,?,?,?,?,?)",
            (in_aid, ch.key(), "sales.csv", "text/csv", b"", len(csv_bytes), 1000.0),
        )

        png_bytes = _sample_png_bytes()
        out_files = [
            {"name": "chart.png", "mime": "image/png", "b64": base64.b64encode(png_bytes).decode("ascii")},
            {"name": "report.xlsx", "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
             "b64": base64.b64encode(b"PK\x03\x04fake-xlsx").decode("ascii")},
        ]

        captured_inputs = {}

        async def _fake_offline_py(code: str, inputs=None):
            captured_inputs["py"] = inputs
            return "执行成功\nstdout:\nok", out_files

        async def _fake_shell(commands: str, *, network: bool = True, inputs=None):
            captured_inputs["shell"] = (network, inputs)
            return "执行成功\nstdout:\n3 passed", []

        sandbox = SimpleNamespace(
            available=True,
            network_enabled=True,
            run_offline_with_files=AsyncMock(side_effect=_fake_offline_py),
            run_shell_with_files=AsyncMock(side_effect=_fake_shell),
        )
        orch = object.__new__(AgentOrchestrator)
        orch.db = db
        orch.sandbox = sandbox
        orch.adapters = None
        orch.persona = SimpleNamespace(get=lambda: SimpleNamespace(name="心"))
        orch.plugins = SimpleNamespace(
            requires_approval=lambda name, **kw: False,
            _is_owner=AsyncMock(return_value=True),
            _build_ctx=lambda *a, **kw: None,
        )
        orch.approval = SimpleNamespace(request=AsyncMock(return_value="[审批中]"))
        orch.experience = None

        msg = ChatMessage(
            platform=Platform.COMPANION,
            channel=ch,
            sender_id=dev["channel_id"],
            sender_name="我",
            raw_text="帮我分析表格画图",
            companion_device_id=dev["id"],
            paired_qq=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="owner-1"),
            segments=[
                text_segment("帮我分析表格画图"),
                Segment(type=SegmentType.FILE, data={"companion_attachment_id": in_aid, "name": "sales.csv", "mime": "text/csv"}),
            ],
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, ts) VALUES(?,?,?,?,?,?,?)",
            (msg.id, ch.key(), "user", msg.raw_text, msg.sender_id, msg.sender_name, msg.timestamp),
        )

        # 1. sandbox_exec 自动挂载用户上传的附件并把产出写入手机 App 附件气泡
        res_py = await orch._exec_tool("sandbox_exec", '{"code":"print(1)"}', msg)
        assert "py" in captured_inputs, f"unexpected res_py={res_py!r}"
        assert captured_inputs["py"] == [csv_bytes]
        assert "/workspace/inputs/1 -> sales.csv" in res_py
        assert "chart.png：已投递到手机 App" in res_py
        assert "report.xlsx：已投递到手机 App" in res_py

        att_rows = await db.query(
            "SELECT name, mime, message_id FROM companion_attachments WHERE channel_key=? AND id<>? ORDER BY name",
            (ch.key(), in_aid),
        )
        assert [r["name"] for r in att_rows] == ["chart.png", "report.xlsx"]
        assert all(r["message_id"] for r in att_rows)

        # 2. sandbox_shell(network=False) 无网本地执行免审批且挂载附件
        res_sh_off = await orch._exec_tool("sandbox_shell", '{"commands":"pytest -q","network":false}', msg)
        assert captured_inputs["shell"] == (False, [csv_bytes])
        assert "3 passed" in res_sh_off
        orch.approval.request.assert_not_awaited()

        # 3. sandbox_shell(network=True 或省略 network) 仍走审批保护
        res_sh_net = await orch._exec_tool("sandbox_shell", '{"commands":"pip install foo","network":true}', msg)
        assert res_sh_net == "[审批中]"
        orch.approval.request.assert_awaited_once()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_web_sandbox_output_delivery_and_authenticated_download(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "admin_token", "sandbox-dl-token")
    monkeypatch.setattr(settings, "sandbox_enabled", False)
    monkeypatch.setattr(settings, "napcat_enabled", False)
    monkeypatch.setattr(settings, "qqbot_enabled", False)
    monkeypatch.setattr(settings, "llm_mock", True)

    db = DB(tmp_path / "botheart.db")
    await db.init()
    await db.close()

    app = create_app()
    async with app.router.lifespan_context(app):
        orch = app.state.ctx.orchestrator
        console_ch = ChatChannel(platform=Platform.CONSOLE, channel_type=ChannelType.PRIVATE, channel_id="web")
        png = _sample_png_bytes()
        delivery = await orch._send_sandbox_files(
            console_ch,
            [{"name": "趋势图.png", "mime": "image/png", "b64": base64.b64encode(png).decode("ascii")}],
        )
        assert "/api/sandbox/outputs/" in delivery
        dl_path = delivery.split("Web 下载地址：", 1)[1].rstrip("）")

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 未鉴权 401
            assert (await client.get(dl_path)).status_code == 401
            # 管理员鉴权 200 且内容字节完全一致
            ok = await client.get(dl_path, headers={"Authorization": "Bearer sandbox-dl-token"})
            assert ok.status_code == 200
            assert ok.headers["content-type"].startswith("image/png")
            assert ok.content == png
            # 非法 ID 400
            assert (await client.get("/api/sandbox/outputs/../../etc/passwd", headers={"Authorization": "Bearer sandbox-dl-token"})).status_code in (400, 404)
