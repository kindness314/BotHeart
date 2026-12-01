import json

import pytest

from botheart.agent.growth import GrowthService
from botheart.core.db import DB
from botheart.schemas.growth import GrowthContext


CONTEXT = GrowthContext(channel_key="qq:private:u1", person_id="p1")


class ProviderUnavailable(Exception):
    status_code = 503


class GrowthModel:
    def __init__(self, *failures):
        self.failures = iter(failures)
        self.calls = []

    async def chat(self, messages, **kwargs):
        prompt = messages[-1]["content"]
        self.calls.append(prompt)
        failure = next(self.failures, None)
        if failure:
            raise failure
        if "条目（JSON；" not in prompt:
            return "[]"
        targets = json.loads(prompt.rsplit("：\n", 1)[1])
        return json.dumps([{"item_id": item["item_id"], "decision": "hold"} for item in targets])


@pytest.fixture
async def db(tmp_path):
    database = DB(tmp_path / "growth.db")
    await database.init()
    try:
        yield database
    finally:
        await database.close()


async def add_experience(db, index):
    await db.execute(
        "INSERT INTO experiences(id,source_key,episode_id,actor,person_id,channel_key,content,occurred_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (f"e{index}", f"source{index}", f"episode{index}", "user", CONTEXT.person_id,
         CONTEXT.channel_key, f"一起经历的事情 {index}", index * 86400),
    )


async def add_candidates(db, count):
    for index in (1, 2):
        await add_experience(db, index)
    for index in range(count):
        item_id = f"candidate-{index:02}"
        await db.execute(
            "INSERT INTO growth_items(id,person_id,channel_key,content,content_key,subject,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (item_id, CONTEXT.person_id, CONTEXT.channel_key, item_id, item_id, "self", index, index),
        )
        await db.execute_many(
            "INSERT INTO growth_evidence(item_id,experience_id,role,added_at) VALUES(?,?,?,?)",
            [(item_id, experience, "support", index) for experience in ("e1", "e2")],
        )


async def test_review_reaches_later_candidates_without_resending_unchanged_items(db):
    await add_candidates(db, 12)
    llm = GrowthModel()
    growth = GrowthService(db, llm)
    before = await db.query("SELECT id, revision, updated_at FROM growth_items ORDER BY id")

    await growth.review_pending(CONTEXT)
    assert await db.query("SELECT state FROM growth_progress") == [{"state": "done"}, {"state": "done"}]
    growth = GrowthService(db, llm)
    assert await growth.pending_contexts() == [CONTEXT]
    await growth.review_pending(CONTEXT)
    assert await growth.pending_contexts() == []
    await growth.review_pending(CONTEXT)

    assert len(llm.calls) == 3  # 1 reflection, followed by 2 review batches
    assert '"item_id": "candidate-10"' not in llm.calls[1]
    assert '"item_id": "candidate-10"' in llm.calls[2]
    assert '"item_id": "candidate-11"' in llm.calls[2]
    assert '"item_id": "candidate-00"' not in llm.calls[2]
    assert await db.query("SELECT id, revision, updated_at FROM growth_items ORDER BY id") == before

    await add_experience(db, 3)
    await db.execute(
        "INSERT INTO growth_evidence(item_id,experience_id,role,added_at) VALUES(?,?,?,?)",
        ("candidate-00", "e3", "support", 3),
    )
    await growth.review(CONTEXT, [])
    assert len(llm.calls) == 4
    assert '"item_id": "candidate-00"' in llm.calls[3]


async def test_review_retries_a_transient_failure_then_skips_unchanged_targets(db):
    await add_candidates(db, 1)
    llm = GrowthModel(ProviderUnavailable())
    growth = GrowthService(db, llm)

    for _ in range(3):
        await growth.review(CONTEXT, [])

    assert len(llm.calls) == 2
    assert llm.calls[0] == llm.calls[1]
    assert (await db.query_one("SELECT review_sig FROM growth_items"))["review_sig"]


@pytest.mark.parametrize(
    ("failures", "expected_states"),
    [
        ([ProviderUnavailable()], ["pending", "done"]),
        ([ProviderUnavailable()] * 4, ["pending", "pending", "pending", "attempted"]),
        ([RuntimeError("provider 503")], ["attempted"]),
    ],
)
async def test_reflection_retries_only_transient_failures_with_a_persisted_limit(db, failures, expected_states):
    await add_experience(db, 1)
    llm = GrowthModel(*failures)
    for state in expected_states:
        growth = GrowthService(db, llm)
        await growth.review_pending(CONTEXT)
        assert (await db.query_one("SELECT state FROM growth_progress WHERE experience_id='e1'"))["state"] == state

    await growth.review_pending(CONTEXT)
    assert len(llm.calls) == len(expected_states)
