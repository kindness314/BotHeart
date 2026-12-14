"""Phase 0 回归基线：冻结 Android Companion v0.4.62 依赖的 /companion/v1/* 契约。

任何未来在 Phase 1~4 的服务端升级，都不得破坏此处锁定的路由路径、HTTP 状态码、
鉴权语义、Cache-Control: no-store 以及 JSON 字段结构。
"""
from __future__ import annotations

from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from botheart.config import settings
from botheart.core.db import DB
from botheart.core.extensions import CompanionCardSpec, extensions
from botheart.identity.companion import CompanionDevices
from botheart.main import create_app


@pytest.fixture
async def companion_v1_app(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "admin_token", "contract-test-admin-token")
    monkeypatch.setattr(settings, "sandbox_enabled", False)
    monkeypatch.setattr(settings, "napcat_enabled", False)
    monkeypatch.setattr(settings, "qqbot_enabled", False)
    monkeypatch.setattr(settings, "llm_mock", True)
    monkeypatch.setattr(settings, "owner_binding", "qq:owner-001")

    db = DB(tmp_path / "botheart.db")
    await db.init()
    await db.close()

    app = create_app()
    async with app.router.lifespan_context(app):
        yield app


async def _pair_device(client: AsyncClient, db: DB, platform: str, account: str, label: str = "Pixel") -> tuple[str, str]:
    code = await CompanionDevices(db).issue(platform, account)
    resp = await client.post("/companion/v1/pair", json={"code": code, "label": label})
    assert resp.status_code == 200, resp.text
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert isinstance(body.get("token"), str) and body["token"]
    return body["token"], str(body.get("device_id") or "")


@pytest.mark.asyncio
async def test_companion_v1_extensions_card_and_action_contract_frozen(companion_v1_app):
    """锁定 Android v0.4.62 功能中心依赖的 /companion/v1/extensions/* 全部契约。"""
    ext_id = "contract_probe"
    captured: list[tuple[str, dict]] = []

    async def _get_card(_db, _device, _channel):
        return {
            "reachable": True,
            "active_running": False,
            "summary_lines": ["服务正常", "今日状态稳定"],
            "metrics": [
                {"label": "在线节点", "value": "2", "tone": "ok"},
                {"label": "错误", "value": "0", "tone": "neutral"},
            ],
            "rows_title": "节点明细",
            "rows": [
                {"title": "win-pc", "detail": "心跳 3s 前", "badge": "在线", "tone": "ok"},
            ],
            "banner": {"tone": "info", "lines": ["一切正常"]},
            "chip_groups": [
                {
                    "title": "时间范围",
                    "action": "set_window",
                    "param_key": "window",
                    "selected": "today",
                    "enabled": True,
                    "items": [
                        {"value": "today", "label": "今日"},
                        {"value": "7d", "label": "7天"},
                    ],
                }
            ],
            "action_rows": [
                [
                    {
                        "id": "ping",
                        "label": "刷新检测",
                        "style": "primary",
                        "enabled": True,
                        "payload": {"force": True},
                        "confirm": {
                            "title": "确认检测",
                            "message": "立即执行一次探测？",
                            "ok_label": "确定",
                        },
                    }
                ]
            ],
        }

    async def _run_action(_db, _device, _channel, action_id: str, payload: dict):
        captured.append((action_id, payload))
        return {"ok": True, "message": f"executed:{action_id}"}

    extensions.register_companion_card(
        CompanionCardSpec(
            id=ext_id,
            title="契约探针",
            subtitle="冻结 Android v0.4.62 结构",
            get_card_fn=_get_card,
            run_action_fn=_run_action,
            owner_only=True,
            order=10,
        )
    )
    try:
        db = companion_v1_app.state.ctx.db
        async with AsyncClient(transport=ASGITransport(app=companion_v1_app), base_url="http://test") as client:
            # 1. 未认证一律 401
            assert (await client.get("/companion/v1/extensions/cards")).status_code == 401
            assert (await client.get(f"/companion/v1/extensions/{ext_id}/card")).status_code == 401
            assert (await client.post(f"/companion/v1/extensions/{ext_id}/actions/ping")).status_code == 401

            owner_tok, _ = await _pair_device(client, db, "qq", "owner-001", "OwnerPhone")
            owner_hdr = {"Authorization": f"Bearer {owner_tok}"}

            # 2. 非拥有者不允许签发配对码（冻结配对安全边界）
            await db.execute("INSERT OR IGNORE INTO persons(id, name) VALUES('guest_person', '访客')")
            await db.execute(
                "INSERT OR IGNORE INTO bindings(person_id, platform, external_id, is_owner) VALUES('guest_person', 'qq', 'guest-999', 0)"
            )
            with pytest.raises(ValueError):
                await CompanionDevices(db).issue("qq", "guest-999")

            # 3. 主人可见列表，且每项严格含 id / title / subtitle
            owner_list = await client.get("/companion/v1/extensions/cards", headers=owner_hdr)
            assert owner_list.status_code == 200
            assert owner_list.headers.get("cache-control") == "no-store"
            found = [c for c in owner_list.json()["cards"] if c["id"] == ext_id]
            assert found == [{"id": ext_id, "title": "契约探针", "subtitle": "冻结 Android v0.4.62 结构"}]

            # 4. 详情接口字段与类型完整匹配 CompanionExtensionCards.kt
            detail = await client.get(f"/companion/v1/extensions/{ext_id}/card", headers=owner_hdr)
            assert detail.status_code == 200
            assert detail.headers.get("cache-control") == "no-store"
            body = detail.json()
            assert body["reachable"] is True
            assert body["active_running"] is False
            assert isinstance(body["summary_lines"], list)
            assert body["metrics"][0] == {"label": "在线节点", "value": "2", "tone": "ok"}
            assert body["rows_title"] == "节点明细"
            assert body["rows"][0]["title"] == "win-pc"
            assert body["banner"] == {"tone": "info", "lines": ["一切正常"]}
            assert body["chip_groups"][0]["param_key"] == "window"
            assert body["action_rows"][0][0]["id"] == "ping"
            assert body["action_rows"][0][0]["confirm"]["ok_label"] == "确定"

            # 5. 动作接口：空体/JSON 对象正常；非法 JSON 或非对象 400；未知扩展 404
            act_ok = await client.post(
                f"/companion/v1/extensions/{ext_id}/actions/ping",
                headers=owner_hdr,
                json={"force": True},
            )
            assert act_ok.status_code == 200
            assert act_ok.headers.get("cache-control") == "no-store"
            assert act_ok.json() == {"ok": True, "message": "executed:ping"}
            assert captured == [("ping", {"force": True})]

            bad_json = await client.post(
                f"/companion/v1/extensions/{ext_id}/actions/ping",
                headers={**owner_hdr, "Content-Type": "application/json"},
                content=b"[1, 2, 3]",
            )
            assert bad_json.status_code == 400
            assert (await client.get("/companion/v1/extensions/nonexistent/card", headers=owner_hdr)).status_code == 404
            assert (await client.post("/companion/v1/extensions/nonexistent/actions/x", headers=owner_hdr)).status_code == 404

            # 6. 设备自助解绑后，原 token 立即失效
            rev = await client.delete("/companion/v1/device", headers=owner_hdr)
            assert rev.status_code in (200, 204)
            assert (await client.get("/companion/v1/extensions/cards", headers=owner_hdr)).status_code == 401
    finally:
        extensions.unregister(ext_id)


@pytest.mark.asyncio
async def test_companion_v1_core_endpoints_contract_frozen(companion_v1_app):
    """锁定 Android v0.4.62 核心聊天、历史、日程、学习与睡前偏好契约。"""
    db = companion_v1_app.state.ctx.db
    async with AsyncClient(transport=ASGITransport(app=companion_v1_app), base_url="http://test") as client:
        tok, _ = await _pair_device(client, db, "qq", "owner-001", "CorePhone")
        hdr = {"Authorization": f"Bearer {tok}"}

        # 聊天 + 幂等回执
        req_id = str(uuid4())
        chat1 = await client.post("/companion/v1/chat", headers=hdr, json={"text": "契约测试消息", "request_id": req_id})
        assert chat1.status_code == 200
        assert isinstance(chat1.json().get("reply"), str) and chat1.json()["reply"]

        # 历史消息列表
        msgs = await client.get("/companion/v1/messages", headers=hdr)
        assert msgs.status_code == 200
        assert msgs.headers.get("cache-control") == "no-store"
        assert isinstance(msgs.json().get("messages"), list)

        # 日程、学习与睡前偏好接口保持 200 JSON 契约
        agenda = await client.get("/companion/v1/agenda", headers=hdr)
        assert agenda.status_code == 200 and isinstance(agenda.json(), dict)

        study = await client.get("/companion/v1/study", headers=hdr)
        assert study.status_code == 200 and isinstance(study.json(), dict)

        bedtime = await client.get("/companion/v1/bedtime-presence", headers=hdr)
        assert bedtime.status_code == 200 and isinstance(bedtime.json(), dict)
        assert bedtime.headers.get("cache-control") == "no-store"


@pytest.mark.asyncio
async def test_companion_v1_slash_command_dispatch_and_fallback(companion_v1_app, monkeypatch):
    """App 端允许发送 / 开头消息：命中插件命令则执行并回显结果，未命中则作为普通私聊交给模型。"""
    monkeypatch.setattr(settings, "rate_cool_down_s", 0.0)
    db = companion_v1_app.state.ctx.db
    async with AsyncClient(transport=ASGITransport(app=companion_v1_app), base_url="http://test") as client:
        tok, _ = await _pair_device(client, db, "qq", "owner-001", "OwnerSlash")
        hdr = {"Authorization": f"Bearer {tok}"}

        # 1. 空消息无附件仍返回 422
        empty = await client.post("/companion/v1/chat", headers=hdr, json={"text": "   "})
        assert empty.status_code == 422

        # 2. 命中内置 /help 命令（通过插件命令分发并直接返回帮助内容）
        help_resp = await client.post("/companion/v1/chat", headers=hdr, json={"text": "/help"})
        assert help_resp.status_code == 200
        help_reply = help_resp.json().get("reply") or ""
        assert help_reply and ("/" in help_reply or "命令" in help_reply or "帮助" in help_reply)

        # 3. 未命中任何命令的 / 开头普通文本（例如路径）回落到正常聊天而不报 422
        path_resp = await client.post("/companion/v1/chat", headers=hdr, json={"text": "/etc/hosts 里有什么"})
        assert path_resp.status_code == 200
        assert isinstance(path_resp.json().get("reply"), str) and path_resp.json()["reply"]
