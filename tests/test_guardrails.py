"""禁令真实行为测试：本地 SQLite，不发送供应商请求。"""
import asyncio
from decimal import Decimal

import pytest

from botheart.config import settings
from botheart.guardrails import GuardrailBlocked, GuardrailService, get_guardrails, is_pro_model


PROVIDER = "https://provider.example/v1"


def price(*, provider=PROVIDER, model="small", operation="chat", fixed=None, **rates):
    return {
        "provider": provider,
        "model": model,
        "operation": operation,
        "currency": "CNY",
        "cny_per_unit": "1",
        "input_per_million": "0",
        "output_per_million": "0",
        "cached_input_per_million": "0",
        "per_request": fixed,
        **rates,
    }


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "llm_block_pro", False)
    return GuardrailService(tmp_path)

async def test_cost_switch_persists_and_preserves_pro_and_incidents(service, tmp_path, monkeypatch):
    service.set_cost_enabled(False)
    restarted = GuardrailService(tmp_path)
    assert restarted.snapshot()["cost_enabled"] is False
    async with restarted.request(PROVIDER, "small"):
        pass
    monkeypatch.setattr(settings, "llm_block_pro", True)
    with pytest.raises(GuardrailBlocked, match="pro"):
        async with restarted.request(PROVIDER, "model-pro"):
            pass
    restarted.set_cost_enabled(True)
    with pytest.raises(GuardrailBlocked, match="价格"):
        async with restarted.request(PROVIDER, "small"):
            pass
    restarted.set_prices([price(fixed="1.01")])
    with pytest.raises(GuardrailBlocked):
        async with restarted.request(PROVIDER, "small"):
            pass
    incident = restarted.snapshot()["incident"]["id"]
    restarted.set_cost_enabled(False)
    restarted.check_open()
    assert restarted.snapshot()["paused"] is False
    restarted.set_cost_enabled(True)
    assert restarted.snapshot()["incident"]["id"] == incident
    with pytest.raises(GuardrailBlocked):
        restarted.check_open()

async def test_disabling_cost_during_request_does_not_pause(service):
    service.set_prices([price(fixed="1.01")])
    async with service.request(PROVIDER, "small"):
        service.set_cost_enabled(False)
    assert service.snapshot()["incident"] is None


@pytest.mark.parametrize("amount,blocked", [("0.99", False), ("1.00", False), ("1.01", True), ("1.00000000000000000000000000001", True)])
async def test_strict_decimal_per_request_threshold(service, amount, blocked):
    service.set_prices([price(fixed=amount)])
    if blocked:
        with pytest.raises(GuardrailBlocked):
            async with service.request(PROVIDER, "small"):
                pass
        incident = service.snapshot()["incident"]
        assert Decimal(incident["cost_cny"]) == Decimal(amount)
        assert incident["basis"] == "calculated"
    else:
        async with service.request(PROVIDER, "small"):
            pass
    assert service.snapshot()["paused"] is blocked


async def test_lock_prices_and_audit_survive_restart_and_price_changes(service, tmp_path):
    service.set_prices([price(fixed="1.01")])
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small"):
            pass
    incident_id = service.snapshot()["incident"]["id"]
    service.set_prices([price(fixed="0.01")])
    restarted = GuardrailService(tmp_path / "guardrails.sqlite3")
    with pytest.raises(GuardrailBlocked):
        restarted.check_open()
    assert restarted.snapshot()["incident"]["id"] == incident_id
    assert restarted.snapshot()["prices"][0]["per_request"] == "0.01"
    with pytest.raises(ValueError):
        restarted.resume("stale", "checked", "admin")
    with pytest.raises(ValueError):
        restarted.resume(incident_id, "  ", "admin")
    assert restarted.snapshot()["paused"] is True
    restarted.resume(incident_id, "管理员核实后恢复", "web-admin")
    GuardrailService(tmp_path).check_open()
    audit = restarted.snapshot()["incidents"][0]
    assert audit["id"] == incident_id
    assert audit["resumed_by"] == "web-admin"
    assert audit["resume_note"] == "管理员核实后恢复"
    with pytest.raises(ValueError):
        restarted.resume(incident_id, "again", "admin")


async def test_old_resume_cannot_clear_new_incident(service):
    service.set_prices([price(fixed="2")])
    ids = []
    for _ in range(2):
        with pytest.raises(GuardrailBlocked):
            async with service.request(PROVIDER, "small"):
                pass
        ids.append(service.snapshot()["incident"]["id"])
        if len(ids) == 1:
            service.resume(ids[0], "checked", "admin")
    assert ids[0] != ids[1]
    with pytest.raises(ValueError):
        service.resume(ids[0], "old action", "admin")
    assert service.snapshot()["incident"]["id"] == ids[1]


async def test_unknown_price_blocks_before_send_without_global_incident(service):
    sent = []
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "unknown"):
            sent.append(True)
    assert sent == []
    assert service.snapshot()["paused"] is False
    assert service.snapshot()["incidents"] == []


@pytest.mark.parametrize("usage", [None, {}, {"cost": "0"}, {"prompt_tokens": 10}, {"prompt_tokens": -1, "completion_tokens": 0}, {"prompt_tokens": 10, "completion_tokens": "NaN"}])
async def test_successful_unknown_usage_audits_without_locking_by_default_and_locks_when_strict(service, monkeypatch, usage):
    service.set_prices([price(input_per_million="10")])
    # Default: audit unknown usage with warning without locking the whole bot.
    async with service.request(PROVIDER, "small") as call:
        call.record_usage(usage)
    snap = service.snapshot()
    assert snap["paused"] is False
    assert snap["calls"][0]["basis"] == "unknown"
    assert snap["calls"][0].get("warning") == "unknown_usage"

    # Strict opt-in: still locks with unknown_usage incident.
    monkeypatch.setattr(settings, "guardrail_lock_on_unknown_usage", True, raising=False)
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small") as call:
            call.record_usage(usage)
    incident = service.snapshot()["incident"]
    assert incident["reason"] == "unknown_usage"
    assert incident["cost_cny"] is None
    assert incident["basis"] == "unknown"


async def test_error_without_usage_is_audited_as_unknown_without_fake_charge(service):
    service.set_prices([price(fixed="2")])
    with pytest.raises(RuntimeError, match="HTTP failed"):
        async with service.request(PROVIDER, "small"):
            raise RuntimeError("HTTP failed")
    snapshot = service.snapshot()
    assert snapshot["paused"] is False
    assert snapshot["calls"][0]["status"] == "error"
    assert snapshot["calls"][0]["cost_cny"] is None
    assert snapshot["calls"][0]["basis"] == "unknown"


async def test_price_snapshot_frozen_until_request_settles(service):
    service.set_prices([price(input_per_million="2")])
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small") as call:
            service.set_prices([price(input_per_million="0")])
            call.record_usage({"prompt_tokens": 600000, "completion_tokens": 0})
    assert Decimal(service.snapshot()["incident"]["cost_cny"]) == Decimal("1.2")
    assert service.snapshot()["incident"]["price"]["input_per_million"] == "2"


async def test_provider_and_operation_are_isolated_and_url_is_normalized(service):
    service.set_prices([price(provider="https://PROVIDER.example:443/v1/", fixed="0.01")])
    async with service.request(PROVIDER, "small"):
        pass
    for provider, operation in [("https://other.example/v1", "chat"), (PROVIDER, "embed"), ("https://provider.example/v2", "chat")]:
        with pytest.raises(GuardrailBlocked):
            async with service.request(provider, "small", operation):
                pytest.fail("unpriced request was sent")
    assert service.snapshot()["paused"] is False


async def test_cached_tokens_and_reasoning_not_double_counted(service):
    service.set_prices([price(input_per_million="2", cached_input_per_million="0.5", output_per_million="4")])

    class SDKUsage:
        def model_dump(self):
            return {"prompt_tokens": 400000, "completion_tokens": 100000, "prompt_tokens_details": {"cached_tokens": 200000}, "completion_tokens_details": {"reasoning_tokens": 90000}}

    async with service.request(PROVIDER, "small") as call:
        call.record_usage(SDKUsage())
    assert Decimal(service.snapshot()["calls"][0]["cost_cny"]) == Decimal("0.9")
    assert service.snapshot()["paused"] is False


async def test_cache_hit_alias_and_input_output_aliases(service):
    service.set_prices([price(input_per_million="2", cached_input_per_million="0.5", output_per_million="4")])
    async with service.request(PROVIDER, "small") as call:
        call.record_usage({"input_tokens": 400000, "output_tokens": 100000, "prompt_cache_hit_tokens": 200000})
    assert Decimal(service.snapshot()["calls"][0]["cost_cny"]) == Decimal("0.9")


async def test_embedding_total_tokens_are_billed(service):
    service.set_prices([price(operation="embed", input_per_million="2")])
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small", "embed") as call:
            call.record_usage({"total_tokens": 600000})
    assert Decimal(service.snapshot()["incident"]["cost_cny"]) == Decimal("1.2")


async def test_usd_requires_explicit_conversion_and_calculates_cny(service):
    row = price(fixed="0.2", currency="USD", cny_per_unit="7.1")
    service.set_prices([row])
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small"):
            pass
    assert Decimal(service.snapshot()["incident"]["cost_cny"]) == Decimal("1.42")


@pytest.mark.parametrize("changes", [
    {"per_request": "-1"}, {"per_request": "NaN"}, {"per_request": "Infinity"},
    {"input_per_million": "-1"}, {"currency": "USD", "cny_per_unit": "0"},
    {"currency": "USD", "cny_per_unit": None}, {"currency": "CNY", "cny_per_unit": "7"},
    {"currency": "EUR"}, {"per_request": "1", "input_per_million": "1"},
])
def test_invalid_price_replacement_is_atomic(service, changes):
    service.set_prices([price(fixed="0.1")])
    with pytest.raises(ValueError):
        service.set_prices([price(**changes)])
    assert service.snapshot()["prices"][0]["per_request"] == "0.1"


def test_duplicate_normalized_provider_price_rejected(service):
    with pytest.raises(ValueError):
        service.set_prices([price(fixed="0.1"), price(provider=PROVIDER + "/", fixed="0.2")])
    assert service.snapshot()["prices"] == []


@pytest.mark.parametrize("model,expected", [("deepseek-v4-pro", True), ("vendor/PRO:latest", True), ("prompt", False), ("provider", False), ("deepseek-reasoner", False)])
def test_pro_name_uses_tokens(model, expected):
    assert is_pro_model(model) is expected


@pytest.mark.parametrize("operation", ["chat", "embed", "asr", "search"])
async def test_pro_gate_covers_every_operation_and_nonbillable(service, monkeypatch, operation):
    monkeypatch.setattr(settings, "llm_block_pro", True)
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "family-pro", operation, billable=False):
            pytest.fail("pro request was sent")
    service.check_model("family-pro", block_pro=False)
    monkeypatch.setattr(settings, "llm_block_pro", False)
    service.check_model("family-pro")
    with pytest.raises(GuardrailBlocked):
        service.check_model("family-pro", block_pro=True)


async def test_incident_cancels_other_task_and_no_new_request_sends(service):
    service.set_prices([price(fixed="1.01")])
    entered = asyncio.Event()
    never = asyncio.Event()

    async def in_flight():
        async with service.request(PROVIDER, "small"):
            entered.set()
            await never.wait()

    other = asyncio.create_task(in_flight())
    await entered.wait()
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small"):
            pass
    first_id = service.snapshot()["incident"]["id"]
    with pytest.raises(GuardrailBlocked):
        await other
    for _ in range(3):
        with pytest.raises(GuardrailBlocked):
            async with service.request(PROVIDER, "small"):
                pytest.fail("request sent after global lock")
    snap = service.snapshot()
    assert snap["incident"]["id"] == first_id
    assert len(snap["incidents"]) == 1
    cancelled = next(row for row in snap["calls"] if row["status"] == "cancelled")
    assert cancelled["cancel_requested"] is True
    assert cancelled["incident_id"] == first_id
    assert cancelled["cost_cny"] is None
    assert not asyncio.current_task().cancelling()


async def test_late_expensive_response_does_not_replace_current_incident(service):
    service.set_prices([price(fixed="2")])
    entered = asyncio.Event()
    release = asyncio.Event()

    async def survives_cancellation():
        async with service.request(PROVIDER, "small") as call:
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass
            call.record_usage({})

    other = asyncio.create_task(survives_cancellation())
    await entered.wait()
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small"):
            pass
    first = service.snapshot()["incident"]["id"]
    with pytest.raises(GuardrailBlocked):
        await other
    assert service.snapshot()["incident"]["id"] == first
    assert len(service.snapshot()["incidents"]) == 1


async def test_reported_usage_on_error_is_still_settled(service):
    service.set_prices([price(input_per_million="2")])
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small") as call:
            call.record_usage({"prompt_tokens": 600000, "completion_tokens": 0})
            raise RuntimeError("connection lost after usage")
    assert Decimal(service.snapshot()["incident"]["cost_cny"]) == Decimal("1.2")


def test_singleton_follows_data_directory_and_isolates_profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path / "a")
    first = get_guardrails()
    assert get_guardrails() is first
    monkeypatch.setattr(settings, "data_dir", tmp_path / "b")
    second = get_guardrails()
    assert second is not first
    assert get_guardrails(tmp_path / "a") is first
    assert get_guardrails(str(tmp_path / "b")) is second
    assert settings.data_dir == tmp_path / "b"
    monkeypatch.setattr(settings, "data_dir", tmp_path / "a")
    assert get_guardrails() is first


async def test_snapshot_excludes_sensitive_usage_payload(service):
    service.set_prices([price(input_per_million="1")])
    async with service.request(PROVIDER, "small") as call:
        call.record_usage({"prompt_tokens": 1, "completion_tokens": 0, "messages": ["private"], "api_key": "secret"})
    snapshot = str(service.snapshot())
    assert "private" not in snapshot
    assert "secret" not in snapshot


async def test_old_in_flight_cannot_relock_after_manual_resume(service):
    service.set_prices([price(fixed="2")])
    entered, release = asyncio.Event(), asyncio.Event()

    async def late_response():
        async with service.request(PROVIDER, "small"):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()

    old = asyncio.create_task(late_response())
    await entered.wait()
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small"):
            pass
    incident = service.snapshot()["incident"]
    service.resume(incident["id"], "人工核实", "admin")
    release.set()
    with pytest.raises(GuardrailBlocked):
        await old
    assert service.snapshot()["paused"] is False
    assert len(service.snapshot()["incidents"]) == 1
    assert any(row.get("stale_after_resume") for row in service.snapshot()["calls"])


async def test_nonbillable_request_still_obeys_global_lock(service):
    async with service.request(PROVIDER, operation="models", billable=False):
        pass
    service.set_prices([price(fixed="2")])
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small"):
            pass
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, operation="models", billable=False):
            pytest.fail("nonbillable API bypassed global lock")


async def test_search_requires_fixed_price_before_sending(service):
    service.set_prices([price(model="", operation="search", input_per_million="1")])
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, operation="search"):
            pytest.fail("search sent with unusable token price")
    assert service.snapshot()["paused"] is False


async def test_settlement_disk_error_keeps_memory_locked(service, monkeypatch):
    import sqlite3
    from contextlib import contextmanager

    service.set_prices([price(fixed="2")])

    @contextmanager
    def disk_failed():
        raise sqlite3.OperationalError("disk full")
        yield

    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small"):
            monkeypatch.setattr(service._store, "transaction", disk_failed)
    with pytest.raises(GuardrailBlocked):
        service.check_open()
    assert service.snapshot()["paused"] is True


def test_invalid_database_fails_closed_on_start(tmp_path):
    path = tmp_path / "guardrails.sqlite3"
    path.write_bytes(b"invalid sqlite database")
    import sqlite3

    with pytest.raises(sqlite3.DatabaseError):
        GuardrailService(path)


async def test_restart_with_unsettled_request_audits_by_default_and_locks_when_strict(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(settings, "llm_block_pro", False)
    service = GuardrailService(tmp_path)
    service.set_prices([price(fixed="0.01")])
    async with service.request(PROVIDER, "small"):
        pass
    # 模拟崩溃遗留的真实持久行，无需发送或遗留后台task。
    with sqlite3.connect(tmp_path / "guardrails.sqlite3") as conn:
        conn.execute("UPDATE calls SET payload=json_set(payload,'$.status','in_flight','$.cost_cny',NULL,'$.basis','unknown')")
    restarted = GuardrailService(tmp_path)
    restarted.check_open()
    snapshot = restarted.snapshot()
    assert snapshot["paused"] is False
    assert snapshot["calls"][0]["status"] == "interrupted"

    # Strict opt-in still locks on interrupted_requests.
    with sqlite3.connect(tmp_path / "guardrails.sqlite3") as conn:
        conn.execute("UPDATE calls SET payload=json_set(payload,'$.status','in_flight','$.cost_cny',NULL,'$.basis','unknown')")
    monkeypatch.setattr(settings, "guardrail_lock_on_interrupted", True, raising=False)
    strict = GuardrailService(tmp_path)
    with pytest.raises(GuardrailBlocked):
        strict.check_open()
    snap2 = strict.snapshot()
    assert snap2["incident"]["reason"] == "interrupted_requests"
    assert snap2["incident"]["cost_cny"] is None
    strict.resume(snap2["incident"]["id"], "核实崩溃请求", "admin")
    GuardrailService(tmp_path).check_open()


def test_store_prune_calls_keeps_recent_rows(tmp_path):
    from botheart.guardrails.store import GuardrailStore
    store = GuardrailStore(tmp_path / "g.sqlite3")
    with store.transaction() as conn:
        for i in range(250):
            store.put_call(conn, {
                "id": f"c{i:04d}",
                "created_at": f"2026-12-01T00:{i // 60:02d}:{i % 60:02d}+00:00",
                "status": "success",
                "billable": True,
            })
    deleted = store.prune_calls(max_rows=200)
    assert deleted == 50


async def test_ordinary_task_cancellation_preserves_cancelled_error(service):
    service.set_prices([price(fixed="2")])
    entered = asyncio.Event()

    async def request():
        async with service.request(PROVIDER, "small"):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(request())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert service.snapshot()["paused"] is False
    assert service.snapshot()["calls"][0]["cost_cny"] is None


async def test_old_response_cannot_replace_new_incident_after_resume(service):
    service.set_prices([price(fixed="2")])
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed():
        async with service.request(PROVIDER, "small"):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()

    old = asyncio.create_task(delayed())
    await entered.wait()
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small"):
            pass
    first_id = service.snapshot()["incident"]["id"]
    service.resume(first_id, "核实", "admin")
    with pytest.raises(GuardrailBlocked):
        async with service.request(PROVIDER, "small"):
            pass
    second_id = service.snapshot()["incident"]["id"]
    assert first_id != second_id
    release.set()
    with pytest.raises(GuardrailBlocked):
        await old
    assert service.snapshot()["incident"]["id"] == second_id
    assert len(service.snapshot()["incidents"]) == 2


@pytest.mark.parametrize("tokens,blocked", [(990000, False), (1000000, False), (1010000, True)])
async def test_token_cost_strict_threshold(service, tokens, blocked):
    service.set_prices([price(input_per_million="1")])

    async def send():
        async with service.request(PROVIDER, "small") as call:
            call.record_usage({"prompt_tokens": tokens, "completion_tokens": 0})

    if blocked:
        with pytest.raises(GuardrailBlocked):
            await send()
    else:
        await send()
    assert service.snapshot()["paused"] is blocked
