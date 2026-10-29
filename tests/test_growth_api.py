"""成长管理 API：列表分页、条目详情（证据/事件）与纠正。

覆盖要求：
- 未认证的读、写一律 401，且响应正文不出现任何证据原文；
- 列表用游标分页，翻完不遗漏、不重复；
- 纠正后提示词立即不再注入旧内容（同一进程内读到新状态）；
- 用旧 revision 二次纠正返回 409，不覆盖新状态；不存在的条目返回 404。
"""
import json
import time

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from botheart.agent.growth import GrowthService
from botheart.config import settings
from botheart.schemas.growth import GrowthContext
from botheart.web.api import WebDeps, create_api_router

PRIVATE = "qq:private:u1"
DAY = 86400.0


class ScriptedLLM:
    """管理接口是纯读写，不应调用模型；一旦调用就失败。"""

    mock = False
    base_url = "http://fake.local/v1"
    api_key = "test-key"

    async def chat(self, messages, model=None, temperature=None, session_id=None):
        raise AssertionError("成长管理接口不应调用模型")


def _app(db):
    growth = GrowthService(db, ScriptedLLM())
    app = FastAPI()
    app.include_router(create_api_router(WebDeps(db=db, llm=None, growth=growth)))
    return app, growth


@pytest.fixture
async def api(db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "admin_token", "testtoken")
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    app, growth = _app(db)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer testtoken"},
    ) as client:
        yield client, db, growth


@pytest.fixture
async def anon(db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "admin_token", "testtoken")
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    app, _ = _app(db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def seed_item(
    db,
    item_id,
    *,
    content="我好像越来越喜欢爵士乐",
    status="candidate",
    kind="insight",
    person_id="p1",
    channel_key=PRIVATE,
    scope="relation",
    condition="",
    retired_reason="",
    revision=1,
    created_at=1000.0,
):
    await db.execute(
        "INSERT INTO growth_items"
        "(id, person_id, channel_key, content, content_key, subject, scope, kind, status,"
        " condition, retired_reason, revision, fingerprint, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            item_id,
            person_id,
            channel_key,
            content,
            content.casefold(),
            "self",
            scope,
            kind,
            status,
            condition,
            retired_reason,
            revision,
            "",
            created_at,
            created_at,
        ),
    )


async def seed_experience(db, exp_id, content, *, ts=1000.0, invalidated=0.0):
    await db.execute(
        "INSERT INTO experiences(id, source_key, episode_id, actor, person_id, channel_key,"
        " content, occurred_at, invalidated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (exp_id, f"ev:{exp_id}", f"ep-{exp_id}", "user", "p1", PRIVATE, content, ts, invalidated),
    )


async def seed_evidence(db, item_id, exp_id, role="support", revision=1):
    await db.execute(
        "INSERT INTO growth_evidence(item_id, experience_id, role, revision, fingerprint, added_at)"
        " VALUES(?,?,?,?,?,?)",
        (item_id, exp_id, role, revision, "", 1500.0),
    )
    await db.execute(
        "INSERT INTO growth_events(item_id, revision, kind, detail, created_at) VALUES(?,?,?,?,?)",
        (item_id, revision, "evidence", json.dumps({"role": role, "added": exp_id}, ensure_ascii=False), 1500.0),
    )


async def test_growth_api_rejects_unauthenticated_reads_and_writes(anon, db):
    """未认证：列表、详情、纠正全部 401，正文不泄露证据原文。"""
    await seed_item(db, "i1", status="active", kind="trait")
    await seed_experience(db, "e1", "证据原文不能被未授权方看到")

    listing = await anon.get("/api/growth")
    detail = await anon.get("/api/growth/i1")
    correct = await anon.post(
        "/api/growth/i1/correct", json={"expected_revision": 1, "reason": "没权限"}
    )
    assert [listing.status_code, detail.status_code, correct.status_code] == [401, 401, 401]
    for resp in (listing, detail, correct):
        assert "证据原文" not in resp.text

    row = await db.query_one("SELECT status, revision FROM growth_items WHERE id='i1'")
    assert (row["status"], row["revision"]) == ("active", 1)  # 未认证写没有副作用


async def test_list_paginates_without_gaps_or_duplicates(api):
    """游标分页：25 条（含同 created_at 的并列）翻完，id 集合完整且不重复。"""
    client, db, _ = api
    ids = [f"i{i:02d}" for i in range(25)]
    for index, item_id in enumerate(ids):
        # 前 5 条同一创建时间：分页必须用 (created_at, id) 稳定排序，不能漏/重
        created = 1000.0 if index < 5 else 1000.0 + index
        await seed_item(db, item_id, content=f"认识 {item_id}", created_at=created)

    seen: list[str] = []
    cursor = None
    for _ in range(10):
        params = {"limit": 7}
        if cursor:
            params["cursor"] = cursor
        resp = await client.get("/api/growth", params=params)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body["items"]) <= 7
        seen.extend(item["id"] for item in body["items"])
        cursor = body["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)), "分页出现重复条目"
    assert set(seen) == set(ids), "分页出现遗漏条目"
    assert len(seen) == 25


async def test_cursor_round_trips_seven_decimal_timestamps(api):
    """游标无损往返：time.time() 的 7 位小数不能被格式化改变，翻页不重复不遗漏。

    定点 ``%.6f`` 会四舍五入；游标偏大时下一页的 ``created_at < 游标`` 会再次命中
    边界行（实测 8 条 limit=3 出现 3 条重复）。
    """
    client, db, _ = api
    base = 1761000000.5347126  # 真实 time.time() 形态：7 位小数
    ids = [f"p{i}" for i in range(8)]
    for index, item_id in enumerate(ids):
        # 相邻条目相差 1ms，小数位仍保留 7 位；定点 %.6f 会把 .5347126 进位成 .534713
        await seed_item(
            db, item_id, content=f"认识 {item_id}", created_at=base + index * 0.001
        )
    expected = list(reversed(ids))  # created_at DESC, id DESC

    seen: list[str] = []
    cursor = None
    for _ in range(10):
        params = {"limit": 3}
        if cursor:
            params["cursor"] = cursor
        resp = await client.get("/api/growth", params=params)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        seen.extend(item["id"] for item in body["items"])
        cursor = body["next_cursor"]
        if not cursor:
            break

    assert seen == expected, f"分页顺序/去重错误：{seen}"
    assert len(seen) == len(set(seen)) == 8


async def test_list_filters_and_limits(api):
    """status/person_id 过滤生效；limit 上限 100；非法状态 422。"""
    client, db, _ = api
    await seed_item(db, "a1", content="认识 a1", status="active", kind="trait", created_at=1000.0)
    await seed_item(db, "c1", content="认识 c1", status="candidate", created_at=1001.0)
    await seed_item(db, "g1", content="认识 g1", status="active", kind="trait", person_id="", created_at=1002.0)

    active = (await client.get("/api/growth", params={"status": "active"})).json()
    assert [item["id"] for item in active["items"]] == ["g1", "a1"]
    assert active["items"][0]["person_id"] == ""  # 历史群级条目：前端标注“不生效/历史群级”

    only_p1 = (await client.get("/api/growth", params={"person_id": "p1"})).json()
    assert [item["id"] for item in only_p1["items"]] == ["c1", "a1"]

    capped = (await client.get("/api/growth", params={"limit": 1000})).json()
    assert capped["next_cursor"] is None
    assert len(capped["items"]) == 3

    # 单页上限 100：120 条种子时只返回 100 条，且仍有下一页
    for index in range(120):
        await seed_item(
            db,
            f"bulk{index:03d}",
            content=f"批量认识 {index}",
            created_at=2000.0 + index,
        )
    hard_cap = (await client.get("/api/growth", params={"limit": 1000})).json()
    assert len(hard_cap["items"]) == 100
    assert hard_cap["next_cursor"], "截断到 100 条时必须给出下一页游标"

    bad = await client.get("/api/growth", params={"status": "gone"})
    assert bad.status_code == 422


async def test_list_does_not_expose_evidence_text(api):
    """列表只给计数；证据原文只在单条详情里。"""
    client, db, _ = api
    await seed_item(db, "i1", status="active", kind="trait")
    await seed_experience(db, "e1", "这是一段私人证据原文")
    await seed_evidence(db, "i1", "e1")

    resp = await client.get("/api/growth")
    assert resp.status_code == 200
    assert "私人证据原文" not in resp.text
    item = resp.json()["items"][0]
    assert item["evidence_count"] == 1
    assert item["counter_count"] == 0


async def test_detail_returns_status_scope_revision_evidence_and_events(api):
    """详情：状态、适用关系、revision、证据（含来源时间/角色）与变更事件。"""
    client, db, _ = api
    await seed_item(
        db, "i1", status="active", kind="trait", condition="只在双方都想放松的夜里", revision=3
    )
    await seed_experience(db, "e1", "这周我们聊了很多爵士乐", ts=1000.0)
    await seed_experience(db, "e2", "今天放爵士乐时你皱了皱眉", ts=1000.0 + DAY)
    await seed_evidence(db, "i1", "e1", "support", revision=2)
    await seed_evidence(db, "i1", "e2", "counter", revision=3)
    await db.execute(
        "INSERT INTO growth_events(item_id, revision, kind, detail, created_at) VALUES(?,?,?,?,?)",
        (
            "i1",
            3,
            "promoted",
            json.dumps(
                {"from_status": "candidate", "to_status": "active", "reason": "两次独立经历"},
                ensure_ascii=False,
            ),
            1800.0,
        ),
    )

    resp = await client.get("/api/growth/i1")
    assert resp.status_code == 200
    body = resp.json()
    item = body["item"]
    assert (item["status"], item["kind"], item["revision"]) == ("active", "trait", 3)
    assert item["scope"] == "relation"
    assert item["condition"] == "只在双方都想放松的夜里"
    assert item["updated_at"] == 1000.0 and item["created_at"] == 1000.0

    roles = [(e["role"], e["experience_id"]) for e in body["evidence"]]
    assert roles == [("counter", "e2"), ("support", "e1")]
    assert all(e["valid"] for e in body["evidence"])
    assert body["evidence"][1]["content"] == "这周我们聊了很多爵士乐"
    assert body["evidence"][1]["at"].endswith("Z")

    events = body["events"]
    assert [e["kind"] for e in events] == ["evidence", "evidence", "promoted"]
    assert events[-1]["detail"]["from_status"] == "candidate"
    assert events[-1]["detail"]["reason"] == "两次独立经历"

    missing = await client.get("/api/growth/nope")
    assert missing.status_code == 404


async def test_correction_retires_item_and_stops_injection_immediately(api):
    """纠正后同一进程的提示词立即不再注入旧内容；替代认识落为候选。"""
    client, db, growth = api
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    await seed_item(db, "i1", status="active", kind="trait", revision=2)
    await seed_experience(db, "e1", "这周我们聊了很多爵士乐")
    await seed_evidence(db, "i1", "e1", "support", revision=2)

    assert "爵士乐" in await growth.select_context(ctx)

    resp = await client.post(
        "/api/growth/i1/correct",
        json={
            "expected_revision": 2,
            "reason": "那只是那几天，不是长期兴趣",
            "replacement": "遇到熟悉的话题时愿意多说几句",
        },
    )
    assert resp.status_code == 200, resp.text
    item = resp.json()["item"]
    assert item["status"] == "retired"
    assert item["revision"] == 3
    assert item["retired_reason"].startswith("用户纠正：")

    assert await growth.select_context(ctx) == ""  # 纠正立即生效，不等下轮审查

    detail = (await client.get("/api/growth/i1")).json()
    assert detail["events"][-1]["kind"] == "corrected"
    assert detail["events"][-1]["detail"]["reason"] == "用户纠正：那只是那几天，不是长期兴趣"

    candidates = (await client.get("/api/growth", params={"status": "candidate"})).json()["items"]
    assert [c["content"] for c in candidates] == ["遇到熟悉的话题时愿意多说几句"]
    assert candidates[0]["kind"] == "insight"


async def test_stale_revision_is_a_conflict_and_does_not_overwrite(api):
    """同一旧 revision 二次纠正返回 409；条目不存在返回 404；空理由 422。"""
    client, db, _ = api
    await seed_item(db, "i1", status="active", kind="trait", revision=1)

    first = await client.post(
        "/api/growth/i1/correct", json={"expected_revision": 1, "reason": "纠正一"}
    )
    assert first.status_code == 200
    assert first.json()["item"]["revision"] == 2

    stale = await client.post(
        "/api/growth/i1/correct", json={"expected_revision": 1, "reason": "旧界面再提交"}
    )
    assert stale.status_code == 409
    assert "revision" in stale.text.lower()

    row = await db.query_one("SELECT status, revision, retired_reason FROM growth_items WHERE id='i1'")
    assert (row["status"], row["revision"]) == ("retired", 2)
    assert row["retired_reason"] == "用户纠正：纠正一"

    missing = await client.post(
        "/api/growth/nope/correct", json={"expected_revision": 1, "reason": "不存在"}
    )
    assert missing.status_code == 404

    blank = await client.post(
        "/api/growth/i1/correct", json={"expected_revision": 2, "reason": "   "}
    )
    assert blank.status_code == 422


async def test_detail_marks_invalidated_evidence_but_keeps_history(api):
    """来源已撤回的证据仍可回看（管理端审计），但标为无效、不再作为注入依据。"""
    client, db, _ = api
    await seed_item(db, "i1", status="active", kind="trait")
    await seed_experience(db, "e1", "被撤回的话", invalidated=time.time())
    await seed_evidence(db, "i1", "e1", "support")

    detail = (await client.get("/api/growth/i1")).json()
    assert len(detail["evidence"]) == 1
    assert detail["evidence"][0]["valid"] is False
    assert detail["item"]["evidence_ids"] == []
    assert await GrowthService(db, ScriptedLLM()).select_context(
        GrowthContext(person_id="p1", channel_key=PRIVATE)
    ) == ""
