"""管理员门禁管理：鉴权、持久锁、价格修改不解锁、过时恢复拒绝。"""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from botheart.config import settings
from botheart.web.api import WebDeps, create_api_router


def _client(tmp_path):
    deps = WebDeps(db=None, llm=None, settings=settings.model_copy(update={"admin_token": "guard-test", "data_dir": tmp_path}))
    app = FastAPI()
    app.include_router(create_api_router(deps))
    return TestClient(app), deps


def test_guardrail_controls_require_admin_token(tmp_path):
    client, _ = _client(tmp_path)
    assert client.get("/api/guardrails").status_code == 401
    assert client.put("/api/guardrails/prices", json={"prices": []}).status_code == 401
    assert client.post("/api/guardrails/resume", json={"incident_id": "x", "note": "reviewed"}).status_code == 401
    assert client.put("/api/guardrails/cost", json={"enabled": False}).status_code == 401


def test_guardrail_price_validation_does_not_replace_saved_prices(tmp_path):
    client, _ = _client(tmp_path)
    client.headers["Authorization"] = "Bearer guard-test"
    price = {"provider": "https://example.test/v1", "model": "small", "operation": "chat", "currency": "CNY", "cny_per_unit": "1", "input_per_million": "1", "output_per_million": "2", "cached_input_per_million": "0.5", "per_request": None}
    assert client.put("/api/guardrails/prices", json={"prices": [price]}).status_code == 200
    bad = {**price, "input_per_million": "NaN"}
    assert client.put("/api/guardrails/prices", json={"prices": [bad]}).status_code == 422
    result = client.get("/api/guardrails")
    assert result.status_code == 200
    assert result.json()["prices"][0]["model"] == "small"
    assert result.json()["prices"][0]["input_per_million"] == "1"


def test_stale_or_empty_manual_resume_is_rejected(tmp_path):
    client, _ = _client(tmp_path)
    client.headers["Authorization"] = "Bearer guard-test"
    assert client.post("/api/guardrails/resume", json={"incident_id": "old", "note": "checked"}).status_code == 409
    assert client.post("/api/guardrails/resume", json={"incident_id": "old", "note": ""}).status_code == 422


def test_price_changes_do_not_unlock_and_only_current_incident_can_resume(tmp_path):
    import asyncio
    import pytest
    from botheart.guardrails import GuardrailBlocked

    client, deps = _client(tmp_path)
    client.headers["Authorization"] = "Bearer guard-test"
    price = {"provider": "https://example.test/v1", "model": "small", "operation": "chat", "currency": "CNY", "cny_per_unit": "1", "input_per_million": "1.01", "output_per_million": "0", "cached_input_per_million": "0", "per_request": None}
    assert client.put("/api/guardrails/prices", json={"prices": [price]}).status_code == 200

    async def incur_cost():
        with pytest.raises(GuardrailBlocked):
            async with deps.guardrails.request("https://example.test/v1", model="small", operation="chat") as call:
                call.record_usage({"prompt_tokens": 1000000, "completion_tokens": 0})

    asyncio.run(incur_cost())
    incident = client.get("/api/guardrails").json()["incident"]
    assert client.put("/api/guardrails/prices", json={"prices": []}).json()["paused"] is True
    assert client.post("/api/guardrails/resume", json={"incident_id": "old", "note": "checked"}).status_code == 409
    assert client.get("/api/guardrails").json()["paused"] is True
    restored = client.post("/api/guardrails/resume", json={"incident_id": incident["id"], "note": "核对价格后恢复"})
    assert restored.status_code == 200
    assert restored.json()["paused"] is False
    assert restored.json()["block_pro"] is True
    assert client.post("/api/guardrails/resume", json={"incident_id": incident["id"], "note": "重复旧操作"}).status_code == 409

def test_cost_switch_updates_real_gate_and_survives_restart(tmp_path):
    from botheart.guardrails import GuardrailService
    client, deps = _client(tmp_path)
    client.headers["Authorization"] = "Bearer guard-test"
    result = client.put("/api/guardrails/cost", json={"enabled": False})
    assert result.status_code == 200
    assert result.json()["cost_enabled"] is False
    assert GuardrailService(tmp_path).snapshot()["cost_enabled"] is False
    assert client.put("/api/guardrails/cost", json={"enabled": True}).json()["cost_enabled"] is True

def test_official_price_preview_keeps_saved_prices_until_explicit_save(tmp_path, monkeypatch):
    import botheart.guardrails.pricing as pricing
    client, deps = _client(tmp_path)
    client.headers["Authorization"] = "Bearer guard-test"
    async def fetched(provider, models, fx):
        return [{"provider": provider, "model": "new", "operation": "chat", "currency": "CNY", "cny_per_unit": "1", "input_per_million": "2", "output_per_million": "8", "cached_input_per_million": "0.04", "per_request": None}], []
    monkeypatch.setattr(pricing, "fetch_prices", fetched)
    original = client.get("/api/guardrails").json()["prices"]
    result = client.post("/api/guardrails/prices/preview", json={})
    assert result.status_code == 200
    assert result.json()["imported"] > 0
    assert client.get("/api/guardrails").json()["prices"] == original
    client.put("/api/guardrails/prices", json={"prices": result.json()["prices"]})
    assert client.get("/api/guardrails").json()["prices"][0]["model"] == "new"


