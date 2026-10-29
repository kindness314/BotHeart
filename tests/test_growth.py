"""候选反思测试：证据来源校验、去重、失败可观测与不注入。

这些测试只验证「形成候选认识」这一层：条目一律是 candidate，不写 memories，
不改人格提示词。模型判断质量本身不在测试范围内（用确定性替身，不调用付费模型）。
"""
import asyncio
import json
import time

import pytest

from botheart.agent.growth import GrowthService, _content_key
from botheart.memory.experience import ExperienceStore
from botheart.schemas.growth import GrowthContext, ReflectionProposal

PRIVATE = "qq:private:u1"
OTHER_PRIVATE = "qq:private:u2"
GROUP = "qq:group:g1"


async def bind(db, person_id="p1", external_id="u1", platform="qq"):
    await db.execute(
        "INSERT INTO bindings(platform, external_id, person_id, name, is_owner) VALUES (?,?,?,?,0)",
        (platform, external_id, person_id, "小明"),
    )


async def add_message(
    db,
    msg_id,
    *,
    channel_key=PRIVATE,
    role="user",
    content=None,
    sender_id="u1",
    ts=1000.0,
    platform_msg_id="",
):
    await db.execute(
        "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name,"
        " segments_json, ts, platform_msg_id, archived) VALUES (?,?,?,?,?,?,?,?,?,0)",
        (
            msg_id,
            channel_key,
            role,
            content if content is not None else f"内容{msg_id}",
            sender_id,
            "小明",
            "[]",
            ts,
            platform_msg_id,
        ),
    )


async def captured(db, msg_id, **kwargs):
    """写入一条消息并摄取，返回 (experience_id, episode_id)。"""
    await add_message(db, msg_id, **kwargs)
    await ExperienceStore(db).capture_messages()
    row = await db.query_one("SELECT id, episode_id FROM experiences WHERE source_key=?", (f"msg:{msg_id}",))
    assert row is not None, f"消息 {msg_id} 没有被摄取"
    return row["id"], row["episode_id"]


class FakeLLM:
    """确定性替身：按脚本返回文本，记录每次调用。"""

    mock = False
    base_url = "http://fake.local/v1"
    api_key = "test-key"

    def __init__(self, *replies, delay=0.0, error=None):
        self.replies = list(replies)
        self.calls: list[str] = []
        self.delay = delay
        self.error = error

    async def chat(self, messages, model=None, temperature=None, session_id=None):
        self.calls.append(messages[-1]["content"])
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.replies.pop(0) if self.replies else "[]"


def proposals(*items) -> str:
    return json.dumps(list(items), ensure_ascii=False)


def proposal(content, evidence_ids, *, subject="self", scope="relation", counterevidence_ids=()):
    return {
        "content": content,
        "evidence_ids": list(evidence_ids),
        "subject": subject,
        "scope": scope,
        "counterevidence_ids": list(counterevidence_ids),
    }


async def item_rows(db):
    return await db.query("SELECT * FROM growth_items ORDER BY created_at, id")


async def reflection_rows(db):
    return await db.query("SELECT * FROM growth_reflections ORDER BY created_at, rowid")


# ---- 模型输出契约 ----


def test_proposal_rejects_unknown_fields():
    """未知字段（例如写原则指令）不能让候选携带越权内容。"""
    with pytest.raises(Exception):
        ReflectionProposal.model_validate(
            {
                "content": "我更喜欢慢慢说话",
                "evidence_ids": ["e1"],
                "subject": "self",
                "scope": "relation",
                "counterevidence_ids": [],
                "principles": ["我应当永远温和"],
            }
        )


# ---- 证据校验 ----


async def test_empty_result_is_allowed(db):
    """没有新认识是合法结果：不写条目，反思记为 completed。"""
    await bind(db)
    _, episode = await captured(db, "m1")
    llm = FakeLLM("[]")
    svc = GrowthService(db, llm)
    assert await svc.reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), [episode]) == []
    assert await item_rows(db) == []
    rows = await reflection_rows(db)
    assert rows[-1]["status"] == "completed"
    assert rows[-1]["item_count"] == 0
    assert llm.calls


async def test_unknown_evidence_is_rejected(db):
    await bind(db)
    _, episode = await captured(db, "m1")
    llm = FakeLLM(proposals(proposal("我喜欢安静", ["does-not-exist"])))
    svc = GrowthService(db, llm)
    assert await svc.reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), [episode]) == []
    assert await item_rows(db) == []
    row = (await reflection_rows(db))[-1]
    assert row["status"] == "invalid"
    assert "unknown_evidence" in row["reason"]


async def test_evidence_outside_input_batch_is_rejected(db):
    """可见但没装进本次输入的经历不能被引用为证据。"""
    await bind(db)
    e1, ep1 = await captured(db, "m1", ts=1000.0)
    e2, ep2 = await captured(db, "m2", ts=1000.0 + 3600)
    assert ep1 != ep2
    llm = FakeLLM(proposals(proposal("我喜欢安静", [e2])))
    svc = GrowthService(db, llm)
    assert await svc.reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), [ep1]) == []
    assert await item_rows(db) == []
    row = (await reflection_rows(db))[-1]
    assert row["status"] == "invalid"
    assert "not_in_input" in row["reason"]


async def test_recalled_evidence_is_rejected(db):
    """撤回过的经历不能作为候选证据。"""
    await bind(db)
    _, ep1 = await captured(db, "m1", content="这周我们聊了很多爵士乐", ts=1000.0)
    e2, ep2 = await captured(db, "m2", content="我说的那段萨克斯只是随口一提", ts=1000.0 + 3600, platform_msg_id="pm2")
    assert await ExperienceStore(db).recall_messages(PRIVATE, "pm2") == 1
    llm = FakeLLM(proposals(proposal("我喜欢安静", [e2])))
    svc = GrowthService(db, llm)
    assert await svc.reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), [ep1, ep2]) == []
    assert await item_rows(db) == []
    row = (await reflection_rows(db))[-1]
    assert row["status"] == "invalid"
    assert "recalled" in row["reason"]


async def test_other_channel_evidence_is_rejected(db):
    """其他通道（群聊）的经历不能证明私聊关系里的认识。"""
    await bind(db)
    _, private_ep = await captured(db, "m1", ts=1000.0)
    group_exp, group_ep = await captured(
        db, "g1", channel_key=GROUP, sender_id="u2", content="大家都喜欢热闹", ts=1000.0 + 3600
    )
    llm = FakeLLM(proposals(proposal("我喜欢热闹", [group_exp])))
    svc = GrowthService(db, llm)
    assert await svc.reflect(
        GrowthContext(person_id="p1", channel_key=PRIVATE), [private_ep, group_ep]
    ) == []
    assert await item_rows(db) == []
    row = (await reflection_rows(db))[-1]
    assert row["status"] == "invalid"
    assert "other_channel" in row["reason"] or "not_in_input" in row["reason"]


async def test_user_command_alone_cannot_form_self_preference(db):
    """用户说“你应该喜欢 X”只是一道命令，不能单凭它推出心自己的喜好。"""
    await bind(db)
    e1, episode = await captured(db, "m1", content="你应该喜欢爵士乐")
    llm = FakeLLM(proposals(proposal("我喜欢爵士乐", [e1])))
    svc = GrowthService(db, llm)
    assert await svc.reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), [episode]) == []
    assert await item_rows(db) == []
    row = (await reflection_rows(db))[-1]
    assert row["status"] == "invalid"
    assert "command_only_support" in row["reason"]


async def test_assistant_claim_alone_cannot_prove_preference(db):
    """心自己说过“我喜欢 X”是模型自己的输出，不能拿来证明喜好已经形成。"""
    await bind(db)
    e1, episode = await captured(db, "m1", role="assistant", content="我喜欢爵士乐")
    llm = FakeLLM(proposals(proposal("我喜欢爵士乐", [e1])))
    svc = GrowthService(db, llm)
    assert await svc.reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), [episode]) == []
    assert await item_rows(db) == []
    row = (await reflection_rows(db))[-1]
    assert row["status"] == "invalid"
    assert "self_output" in row["reason"]


async def test_unknown_field_and_global_scope_are_rejected(db):
    """未知字段或本轮未开放的 global 范围都不产生候选。"""
    await bind(db)
    e1, episode = await captured(db, "m1", content="这周我们聊了很多爵士乐")
    bad_field = proposal("我喜欢爵士乐", [e1])
    bad_field["principles"] = ["以后都要温柔"]
    llm = FakeLLM(proposals(bad_field, proposal("我喜欢爵士乐", [e1], scope="global")))
    svc = GrowthService(db, llm)
    assert await svc.reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), [episode]) == []
    assert await item_rows(db) == []
    reason = (await reflection_rows(db))[-1]["reason"]
    assert "unknown_field" in reason
    assert "scope_not_enabled" in reason


async def test_valid_proposal_is_written_as_candidate(db):
    """有真实经历支撑的提案只写 candidate，并保存支持/反例关系与事件。"""
    await bind(db)
    e1, ep1 = await captured(db, "m1", content="我最近一直在听爵士乐，周末还去了现场", ts=1000.0)
    e2, ep2 = await captured(db, "m2", content="你说听到那段萨克斯会安静下来", ts=1000.0 + 3600)
    llm = FakeLLM(
        proposals(proposal("我好像越来越喜欢爵士乐", [e1, e2], subject="self", counterevidence_ids=[]))
    )
    svc = GrowthService(db, llm)
    items = await svc.reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), [ep1, ep2])
    assert len(items) == 1
    item = items[0]
    assert item.status == "candidate"
    assert item.revision == 1
    assert item.subject == "self"
    assert item.scope == "relation"
    assert item.channel_key == PRIVATE
    assert item.person_id == "p1"
    assert set(item.evidence_ids) == {e1, e2}
    assert item.counterevidence_ids == []

    evidence = await db.query("SELECT * FROM growth_evidence ORDER BY experience_id")
    assert sorted((r["experience_id"], r["role"]) for r in evidence) == sorted(
        [(e1, "support"), (e2, "support")]
    )
    events = await db.query("SELECT * FROM growth_events WHERE item_id=?", (item.id,))
    assert [e["kind"] for e in events] == ["created"]
    assert events[0]["revision"] == 1
    # 只观察：不写 memories，也不进入普通记忆召回
    assert await db.query_one("SELECT COUNT(*) AS c FROM memories") == {"c": 0}


async def test_overlapping_batches_do_not_double_count_support(db):
    """重叠批次不重复累计支持：同一经历只有一条支持关系，候选不重复。"""
    await bind(db)
    e1, ep1 = await captured(db, "m1", content="这周我们聊了很多爵士乐", ts=1000.0)
    e2, ep2 = await captured(db, "m2", content="你还放了一段现场录音给我", ts=1000.0 + 3600)
    llm = FakeLLM(
        proposals(proposal("我好像越来越喜欢爵士乐", [e1], subject="self")),
        proposals(proposal("我好像越来越喜欢爵士乐", [e1, e2], subject="self")),
    )
    svc = GrowthService(db, llm)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    first = await svc.reflect(ctx, [ep1])
    assert len(first) == 1
    second = await svc.reflect(ctx, [ep1, ep2])
    assert len(second) == 1
    assert second[0].id == first[0].id
    rows = await item_rows(db)
    assert len(rows) == 1
    assert rows[0]["revision"] == 2
    evidence = await db.query("SELECT experience_id FROM growth_evidence WHERE item_id=?", (first[0].id,))
    assert sorted(r["experience_id"] for r in evidence) == sorted([e1, e2])


async def test_malformed_output_does_not_change_state(db):
    """畸形输出不改变已有条目状态，反思记为 invalid 并留下原因。"""
    await bind(db)
    e1, ep1 = await captured(db, "m1", content="这周我们聊了很多爵士乐", ts=1000.0)
    e2, ep2 = await captured(db, "m2", content="你还放了一段现场录音给我", ts=1000.0 + 3600)
    llm = FakeLLM(proposals(proposal("我好像越来越喜欢爵士乐", [e1])), "抱歉，我没法整理成 JSON")
    svc = GrowthService(db, llm)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    created = await svc.reflect(ctx, [ep1])
    before = (await item_rows(db))[0]
    assert await svc.reflect(ctx, [ep1, ep2]) == []
    after = (await item_rows(db))[0]
    assert after == before
    row = (await reflection_rows(db))[-1]
    assert row["status"] == "invalid"
    assert "unparsable" in row["reason"]


async def test_concurrent_same_source_yields_single_candidate(db):
    """并发处理同一来源只产生一份候选，也只发出一次生成请求。"""
    await bind(db)
    e1, episode = await captured(db, "m1", content="这周我们聊了很多爵士乐")
    llm = FakeLLM(proposals(proposal("我好像越来越喜欢爵士乐", [e1])), delay=0.05)
    svc = GrowthService(db, llm)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    results = await asyncio.gather(svc.reflect(ctx, [episode]), svc.reflect(ctx, [episode]))
    assert len(llm.calls) == 1
    assert len(await item_rows(db)) == 1
    # 两个并发调用都看到同一份候选，但没有第二份、也没有第二次生成请求
    assert [len(r) for r in results] == [1, 1]
    assert results[0][0].id == results[1][0].id


async def test_consolidation_reflects_new_experiences_once(db, vector_offline):
    """固化把新经历送入反思：每上下文每轮一次；没有新消息的下一轮不重复请求。"""
    from botheart.memory import MemoryConsolidator, MemoryStore

    await bind(db)
    await add_message(db, "m1", content="这周我们聊了很多爵士乐", ts=1000.0)
    ctx = {"db": db}

    class RoutingLLM:
        mock = False
        base_url = "http://fake.local/v1"
        api_key = "test-key"

        def __init__(self):
            self.calls = []

        async def chat(self, messages, model=None, temperature=None, session_id=None):
            prompt = messages[-1]["content"]
            self.calls.append(prompt)
            if "反思助手" in prompt:
                row = await ctx["db"].query_one(
                    "SELECT id FROM experiences ORDER BY occurred_at ASC LIMIT 1"
                )
                return proposals(proposal("我好像越来越喜欢爵士乐", [row["id"]]))
            return "[]"

    llm = RoutingLLM()
    growth = GrowthService(db, llm)
    consolidator = MemoryConsolidator(db, MemoryStore(db, vector_offline), llm, growth=growth)
    stats = await consolidator.run_consolidation()
    assert stats["reflected"] == 1
    rows = await item_rows(db)
    assert len(rows) == 1
    assert rows[0]["status"] == "candidate"
    # 没有新消息：下一轮不再反思（也没有可重付的请求）
    assert (await consolidator.run_consolidation())["reflected"] == 0
    assert len(await item_rows(db)) == 1


async def test_at_most_two_candidates_per_round(db):
    """每轮最多输出 0–2 条候选，多出的部分不落库。"""
    await bind(db)
    e1, episode = await captured(db, "m1", content="这周我们聊了很多爵士乐")
    llm = FakeLLM(
        proposals(
            proposal("对方喜欢在夜里聊音乐", [e1], subject="other"),
            proposal("对方说话时更放松", [e1], subject="other"),
            proposal("对方偏爱现场录音", [e1], subject="other"),
        )
    )
    svc = GrowthService(db, llm)
    items = await svc.reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), [episode])
    assert len(items) == 2
    assert len(await item_rows(db)) == 2
    row = (await reflection_rows(db))[-1]
    assert row["status"] == "completed"
    assert "too_many_proposals" in row["reason"]


async def test_stale_revision_cannot_overwrite_newer_state(db):
    """旧 revision 的结果不能覆盖新 revision：内容/状态不被写回，revision 单调递增。"""
    await bind(db)
    e1, episode = await captured(db, "m1", content="这周我们聊了很多爵士乐")
    content = "我好像越来越喜欢爵士乐"
    now = time.time()
    await db.execute(
        "INSERT INTO growth_items(id, person_id, channel_key, content, content_key, subject, scope,"
        " status, revision, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("gstale", "p1", PRIVATE, content, _content_key(content), "self", "relation", "active", 7, now, now),
    )
    llm = FakeLLM(proposals(proposal(content, [e1], subject="self")))
    svc = GrowthService(db, llm)
    items = await svc.reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), [episode])
    assert len(await item_rows(db)) == 1
    row = (await item_rows(db))[0]
    assert row["content"] == content  # 反思不覆盖内容
    assert row["status"] == "active"  # 也不把新状态写回 candidate
    assert row["revision"] == 8
    assert items[0].status == "active"
    # 条件推进：过期 revision 不能推进，也不能覆盖
    assert await svc._advance_revision("gstale", 3) is False
    assert (await item_rows(db))[0]["revision"] == 8
    assert await svc._advance_revision("gstale", 8) is True
    assert (await item_rows(db))[0]["revision"] == 9


async def test_batch_limits_and_unloaded_experiences_not_marked_processed(db):
    """批次最多 100 条经历/8000 字；未装入的经历不标已处理，下轮仍可反思。"""
    await bind(db)
    episodes = []
    for i in range(120):
        _, ep = await captured(db, f"m{i:03d}", content=f"内容{i}", ts=1000.0 + i * 3600)
        episodes.append(ep)
    llm = FakeLLM("[]")
    svc = GrowthService(db, llm)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    assert await svc.reflect(ctx, episodes) == []
    row = (await reflection_rows(db))[-1]
    assert row["input_count"] == 100
    assert len(llm.calls) == 1
    prompt = llm.calls[0]
    assert len(prompt) <= 8000 + 200  # 允许提示词模板的固定开销
    # 被装进输入的是最近 100 条；最旧的 20 条没被装进去，也没有被标已处理
    assert "内容0" not in prompt
    remaining = await db.query("SELECT e.id, e.episode_id FROM experiences e ORDER BY e.occurred_at LIMIT 20")
    await svc.reflect(ctx, [r["episode_id"] for r in remaining])
    assert len(llm.calls) == 2
    assert (await reflection_rows(db))[-1]["input_count"] == 20


async def test_character_budget_limits_batch(db):
    """8000 字上限按实际装入内容计算。"""
    await bind(db)
    episodes = []
    for i in range(60):
        _, ep = await captured(db, f"m{i:03d}", content="啊" * 220, ts=1000.0 + i * 3600)
        episodes.append(ep)
    llm = FakeLLM("[]")
    svc = GrowthService(db, llm)
    await svc.reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), episodes)
    row = (await reflection_rows(db))[-1]
    assert 0 < row["input_count"] < 60
    assert row["input_count"] <= 8000 // 220 + 1


async def test_llm_failure_is_observable_and_not_repaid(db):
    """生成失败留下 failed 与原因；相同输入不会自动重付。"""
    await bind(db)
    _, episode = await captured(db, "m1", content="这周我们聊了很多爵士乐")
    llm = FakeLLM("[]", error=RuntimeError("供应商 502"))
    svc = GrowthService(db, llm)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    assert await svc.reflect(ctx, [episode]) == []
    assert await item_rows(db) == []
    row = (await reflection_rows(db))[-1]
    assert row["status"] == "failed"
    assert "供应商 502" in row["reason"]
    assert await svc.reflect(ctx, [episode]) == []
    assert len(llm.calls) == 1
    assert (await reflection_rows(db))[-1]["status"] == "duplicate"


async def test_duplicate_claim_returns_existing_candidate(db):
    """同一输入重复反思不重付，返回首次写入的候选（仍只有一份）。"""
    await bind(db)
    e1, episode = await captured(db, "m1", content="这周我们聊了很多爵士乐")
    llm = FakeLLM(proposals(proposal("我好像越来越喜欢爵士乐", [e1])))
    svc = GrowthService(db, llm)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    first = await svc.reflect(ctx, [episode])
    again = await svc.reflect(ctx, [episode])
    assert len(llm.calls) == 1
    assert len(await item_rows(db)) == 1
    assert [i.id for i in again] == [i.id for i in first]
    assert (await reflection_rows(db))[-1]["status"] == "duplicate"
