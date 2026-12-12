"""成长测试：反思/审查状态机、纠正与证据失效、选取与提示词格式化。

覆盖范围：
- 反思只写 candidate，证据必须来自本次装入的可见经历；用户命令不能单独证明心自己的喜好；
- 审查按资格（不同 episode/UTC 日期）+ 明确判断晋升、退役或收窄；mock 模式不反思；
- 用户纠正、撤回、删除让条目显式退役或立即不注入，事件不复制来源原文；
- `select`/`select_context` 的范围、有效性与提示词格式（只注入 active trait 的抽象认识）。

模型判断质量本身不在测试范围内（用确定性替身，不调用付费模型）。
"""
import asyncio
import json
import time

import pytest

from botheart.agent.growth import (
    GrowthItemNotFound,
    GrowthRevisionConflict,
    GrowthService,
    _content_key,
)
from botheart.memory.experience import ExperienceStore
from botheart.schemas.growth import GrowthContext, ReflectionProposal

PRIVATE = "qq:private:u1"
OTHER_PRIVATE = "qq:private:u2"
GROUP = "qq:group:g1"
_EXISTING_HEADER = "已有认识（只有内容与适用条件"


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


async def test_consolidation_reviews_new_experiences_once(db, vector_offline):
    """固化把新经历送入反思+审查：每上下文每轮一次；没有新消息的下一轮不重复请求。"""
    from botheart.memory import MemoryConsolidator, MemoryStore

    await bind(db)
    await db.kv_set(PRIVATE, "0")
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
    assert stats["reviewed"] == 1
    rows = await item_rows(db)
    assert len(rows) == 1
    assert rows[0]["status"] == "candidate"
    # 没有新消息：下一轮不再反思（也没有可重付的请求）
    assert (await consolidator.run_consolidation())["reviewed"] == 0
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


# ---- 成长状态机：资格、审查、反例、选取 ----


DAY = 86400.0


class GrowthRoutingLLM:
    """按提示词类型分派脚本的确定性替身：反思与成长审查各走各的回复队列。"""

    mock = False
    base_url = "http://fake.local/v1"
    api_key = "test-key"

    def __init__(self, reflect=(), review=()):
        self.reflect_replies = list(reflect)
        self.review_replies = list(review)
        self.reflect_calls = 0
        self.review_calls = 0

    async def chat(self, messages, model=None, temperature=None, session_id=None):
        prompt = messages[-1]["content"]
        if "成长审查" in prompt:
            self.review_calls += 1
            return self.review_replies.pop(0) if self.review_replies else "[]"
        self.reflect_calls += 1
        return self.reflect_replies.pop(0) if self.reflect_replies else "[]"


def decisions(*entries) -> str:
    return json.dumps(list(entries), ensure_ascii=False)


def decision(item_id, *, action="promote", reason="", condition=""):
    return {
        "item_id": item_id,
        "decision": action,
        "reason": reason,
        "condition": condition,
    }


async def add_experience(db, exp_id, *, content="经历", ts=1000.0, episode=None, invalidated=0.0):
    """直接写一条经历（只用于不关心消息关联的选取/失效测试）。"""
    await db.execute(
        "INSERT INTO experiences(id, source_key, episode_id, actor, person_id, channel_key,"
        " content, occurred_at, invalidated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (exp_id, f"ev:{exp_id}", episode or f"ep-{exp_id}", "user", "p1", PRIVATE, content, ts, invalidated),
    )


async def item_row(db, item_id):
    row = await db.query_one("SELECT * FROM growth_items WHERE id=?", (item_id,))
    assert row is not None
    return row


async def make_active(db, content="我好像越来越喜欢爵士乐", prefix="m"):
    """两天两条经历 -> 候选 -> 审查晋升为 active trait，返回 (item, episode ids)。"""
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    e1, ep1 = await captured(db, f"{prefix}1", content="这周我们聊了很多爵士乐", ts=1000.0)
    e2, ep2 = await captured(db, f"{prefix}2", content="今天又聊了一整晚爵士乐", ts=1000.0 + DAY)
    item = (
        await GrowthService(db, FakeLLM(proposals(proposal(content, [e1, e2])))).reflect(ctx, [ep1, ep2])
    )[0]
    await GrowthService(db, GrowthRoutingLLM(review=[decisions(decision(item.id))])).review(ctx, [])
    assert (await item_row(db, item.id))["status"] == "active"
    return item, (ep1, ep2)


async def test_promotion_requires_two_episodes_on_two_utc_dates(db):
    """同一 episode 的多条消息只算一组支持；不同 episode 但同一天也还不够资格。

    资格只是必要条件：满足后仍要审查明确判断，才晋升为 trait。
    """
    await bind(db)
    e1, ep1 = await captured(db, "m1", content="这周我们聊了很多爵士乐", ts=1000.0)
    e2, ep2 = await captured(db, "m2", content="你还放了一段现场录音给我", ts=1000.0 + 3600)
    assert ep1 != ep2  # 相隔一小时：不同 episode，但同一个 UTC 日期
    svc = GrowthService(db, FakeLLM(proposals(proposal("我好像越来越喜欢爵士乐", [e1, e2]))))
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    item = (await svc.reflect(ctx, [ep1, ep2]))[0]
    assert (item.status, item.kind) == ("candidate", "insight")

    # 资格不足：不发出审查请求，也不晋升
    review_llm = GrowthRoutingLLM(review=[decisions(decision(item.id))])
    assert await GrowthService(db, review_llm).review(ctx, []) == []
    assert review_llm.review_calls == 0
    assert (await item_row(db, item.id))["status"] == "candidate"

    # 第二天的新 episode 补上第二个日期
    e3, ep3 = await captured(db, "m3", content="今天又聊了一整晚爵士乐", ts=1000.0 + DAY)
    await GrowthService(db, FakeLLM(proposals(proposal("我好像越来越喜欢爵士乐", [e3])))).reflect(ctx, [ep3])
    review_llm = GrowthRoutingLLM(review=[decisions(decision(item.id, reason="两次独立经历"))])
    changed = await GrowthService(db, review_llm).review(ctx, [])
    assert review_llm.review_calls == 1
    row = await item_row(db, item.id)
    assert (row["status"], row["kind"]) == ("active", "trait")
    assert row["scope"] == "relation"  # 关系内晋升不会变成全局
    assert row["revision"] == 3  # created -> 追加证据 -> 晋升
    assert [i.id for i in changed] == [item.id]

    events = await db.query("SELECT kind, detail FROM growth_events WHERE item_id=? ORDER BY id", (item.id,))
    assert [e["kind"] for e in events] == ["created", "evidence", "promoted"]
    detail = json.loads(events[-1]["detail"])
    assert detail["from_status"] == "candidate"
    assert detail["content"] == "我好像越来越喜欢爵士乐"  # 旧内容留在事件里
    assert row["content"] == "我好像越来越喜欢爵士乐"  # 内容本身不被改写


async def test_promotion_requires_explicit_review_judgement(db):
    """满足资格也不自动晋升：审查判断 hold 时保持候选，次数不是充分条件。"""
    await bind(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    ids, episodes = [], []
    for i in range(3):
        exp, ep = await captured(db, f"m{i}", content="我最近每天都在听音乐", ts=1000.0 + i * DAY)
        ids.append(exp)
        episodes.append(ep)
    item = (
        await GrowthService(db, FakeLLM(proposals(proposal("我喜欢音乐", ids)))).reflect(ctx, episodes)
    )[0]
    review_llm = GrowthRoutingLLM(
        review=[decisions(decision(item.id, action="hold", reason="这只是对方的偏好，不是心自己的"))]
    )
    assert await GrowthService(db, review_llm).review(ctx, []) == []
    assert review_llm.review_calls == 1
    row = await item_row(db, item.id)
    assert (row["status"], row["kind"]) == ("candidate", "insight")
    # 三条不同日期的支持在建立候选时一次写入；没有审查的明确判断就不晋升
    assert row["revision"] == 1
    events = await db.query("SELECT kind FROM growth_events WHERE item_id=? ORDER BY id", (item.id,))
    assert "promoted" not in [e["kind"] for e in events]


async def test_three_directive_episodes_still_do_not_make_a_self_preference(db):
    """三次“你应该喜欢音乐”仍只是对方的要求，推不出心自己的喜好。"""
    await bind(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    ids, episodes = [], []
    for i in range(3):
        exp, ep = await captured(db, f"m{i}", content="你应该喜欢音乐", ts=1000.0 + i * DAY)
        ids.append(exp)
        episodes.append(ep)
    svc = GrowthService(db, FakeLLM(proposals(proposal("我喜欢音乐", ids))))
    assert await svc.reflect(ctx, episodes) == []
    assert await item_rows(db) == []
    assert "command_only_support" in (await reflection_rows(db))[-1]["reason"]


async def test_counterexample_can_retire_an_active_trait(db):
    """反例可以让已生效的倾向退役；退役保留旧内容与变更事件。"""
    await bind(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    item, _ = await make_active(db)
    e3, ep3 = await captured(db, "m3", content="今天放爵士乐时你皱了皱眉", ts=1000.0 + 2 * DAY)
    e4, _ = await captured(db, "m4", content="你说这音乐太吵了，宁愿安静", ts=1000.0 + 2 * DAY + 60)
    await GrowthService(
        db, FakeLLM(proposals(proposal("我好像越来越喜欢爵士乐", [e3], counterevidence_ids=[e4])))
    ).reflect(ctx, [ep3])
    review_llm = GrowthRoutingLLM(
        review=[decisions(decision(item.id, action="retire", reason="反例：实际反应是嫌吵"))]
    )
    changed = await GrowthService(db, review_llm).review(ctx, [])
    assert review_llm.review_calls == 1
    row = await item_row(db, item.id)
    assert row["status"] == "retired"
    assert row["retired_reason"] == "反例：实际反应是嫌吵"
    assert row["content"] == "我好像越来越喜欢爵士乐"
    events = await db.query("SELECT kind, detail FROM growth_events WHERE item_id=? ORDER BY id", (item.id,))
    assert events[-1]["kind"] == "retired"
    assert json.loads(events[-1]["detail"])["from_status"] == "active"
    assert [i.id for i in changed] == [item.id]
    assert await GrowthService(db, FakeLLM()).select(ctx) == []


async def test_counterexample_can_narrow_an_active_trait_with_a_condition(db):
    """反例也可以只收窄适用范围：生成带条件的新 revision，内容与状态不被覆盖。"""
    await bind(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    item, _ = await make_active(db, content="我喜欢在夜里聊音乐")
    e3, ep3 = await captured(db, "m3", content="今天放音乐时你很快换了话题", ts=1000.0 + 2 * DAY)
    e4, _ = await captured(db, "m4", content="你说今天不想听音乐，只想安静", ts=1000.0 + 2 * DAY + 60)
    await GrowthService(
        db, FakeLLM(proposals(proposal("我喜欢在夜里聊音乐", [e3], counterevidence_ids=[e4])))
    ).reflect(ctx, [ep3])
    review_llm = GrowthRoutingLLM(
        review=[decisions(decision(item.id, action="condition", condition="只在双方都想放松的夜里"))]
    )
    await GrowthService(db, review_llm).review(ctx, [])
    row = await item_row(db, item.id)
    assert (row["status"], row["kind"]) == ("active", "trait")
    assert row["condition"] == "只在双方都想放松的夜里"
    assert row["content"] == "我喜欢在夜里聊音乐"
    events = await db.query("SELECT kind, detail FROM growth_events WHERE item_id=? ORDER BY id", (item.id,))
    assert events[-1]["kind"] == "conditioned"
    detail = json.loads(events[-1]["detail"])
    assert detail["condition"] == "只在双方都想放松的夜里"
    assert detail["from_condition"] == ""  # 上一版的适用条件留在事件里
    selected = await GrowthService(db, FakeLLM()).select(ctx)
    assert [i.id for i in selected] == [item.id]
    assert selected[0].condition == "只在双方都想放松的夜里"


async def test_same_experience_cannot_be_both_support_and_counter(db):
    """同一经历只能有一个角色：后判为反例时替换旧的支持关系，不双插。"""
    await bind(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    e1, ep1 = await captured(db, "m1", content="这周我们聊了很多爵士乐", ts=1000.0)
    item = (
        await GrowthService(db, FakeLLM(proposals(proposal("我好像越来越喜欢爵士乐", [e1])))).reflect(
            ctx, [ep1]
        )
    )[0]
    e2, ep2 = await captured(db, "m2", content="不过那天你其实很快就换了话题", ts=1000.0 + 60)
    await GrowthService(
        db,
        FakeLLM(proposals(proposal("我好像越来越喜欢爵士乐", [e2], counterevidence_ids=[e1]))),
    ).reflect(ctx, [ep1, ep2])
    rows = await db.query(
        "SELECT role FROM growth_evidence WHERE item_id=? AND experience_id=?", (item.id, e1)
    )
    assert [r["role"] for r in rows] == ["counter"]
    current = await GrowthService(db, FakeLLM())._item(item.id)
    assert current.evidence_ids == [e2]
    assert current.counterevidence_ids == [e1]
    assert current.status == "candidate"


async def test_overlapping_support_and_counter_in_one_proposal_keeps_one_role(db):
    """同一提案里既支持又反例时，反例优先，且只留一条角色关系。"""
    await bind(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    e1, ep1 = await captured(db, "m1", content="这周我们聊了很多爵士乐", ts=1000.0)
    e2, _ = await captured(db, "m2", content="今天又聊了一整晚爵士乐", ts=1000.0 + 60)
    svc = GrowthService(
        db, FakeLLM(proposals(proposal("我好像越来越喜欢爵士乐", [e1, e2], counterevidence_ids=[e1])))
    )
    item = (await svc.reflect(ctx, [ep1]))[0]
    assert "counter_overrides_support" in (await reflection_rows(db))[-1]["reason"]
    assert item.evidence_ids == [e2]
    assert item.counterevidence_ids == [e1]


async def test_select_returns_valid_active_traits_only(db):
    """select 只返回有效 active trait；candidate/retired/证据失效的都不返回，且不改状态。"""
    await bind(db)
    now = time.time()
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)

    async def insert_item(item_id, *, status="active", kind="trait", exp_id=None, invalidated=0.0, ts=1000.0):
        if exp_id is not None:
            await add_experience(db, exp_id, ts=ts, invalidated=invalidated)
        await db.execute(
            "INSERT INTO growth_items(id, person_id, channel_key, content, content_key, subject, scope,"
            " kind, status, revision, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                item_id,
                "p1",
                PRIVATE,
                f"内容{item_id}",
                _content_key(f"内容{item_id}"),
                "self",
                "relation",
                kind,
                status,
                2,
                now,
                now,
            ),
        )
        if exp_id is not None:
            await db.execute(
                "INSERT INTO growth_evidence(item_id, experience_id, role, revision, fingerprint, added_at)"
                " VALUES(?,?,?,?,?,?)",
                (item_id, exp_id, "support", 2, "f", now),
            )

    for i in range(8):
        await insert_item(f"good{i}", exp_id=f"exp{i}", ts=1000.0 + i)
    await insert_item("candidate", status="candidate", kind="insight", exp_id="expc")
    await insert_item("retired", status="retired", exp_id="expr")
    await insert_item("broken", exp_id="expb", invalidated=now)

    svc = GrowthService(db, FakeLLM())
    selected = await svc.select(ctx)
    assert len(selected) == 6  # 本次 prompt 选取上限
    assert all(i.status == "active" and i.kind == "trait" for i in selected)
    ids = {i.id for i in selected}
    assert "broken" not in ids and "candidate" not in ids and "retired" not in ids
    assert len(await svc.select(ctx, 2)) == 2
    assert await svc.select(ctx, 0) == []
    # 关系隔离：其他人、群聊都看不到
    assert await svc.select(GrowthContext(person_id="p2", channel_key=OTHER_PRIVATE)) == []
    assert await svc.select(GrowthContext(person_id="", channel_key=GROUP)) == []
    # 未入选的条目不会退役，也不会因为被查看而增加支持
    rows = await item_rows(db)
    assert sum(1 for r in rows if r["status"] == "active") == 9
    untouched = await item_row(db, "good0")
    assert untouched["revision"] == 2 and untouched["updated_at"] == now
    evidence = await db.query("SELECT COUNT(*) AS c FROM growth_evidence WHERE item_id='good0'")
    assert evidence[0]["c"] == 1


async def test_review_never_touches_persona_card(db, tmp_path):
    """自动成长接口只写成长表：不写 principles，也不改初始人设卡。"""
    from botheart.agent.persona import PersonaManager

    path = tmp_path / "persona.yaml"
    PersonaManager(path).get()  # 写默认新卡（含五段根基）
    before = path.read_bytes()
    await bind(db)
    item, _ = await make_active(db)
    assert (await item_row(db, item.id))["status"] == "active"
    assert path.read_bytes() == before
    card = PersonaManager(path).get()
    assert len(card.principles) == 5


async def test_consolidation_reviews_and_promotes_eligible_candidate(db, vector_offline):
    """真实固化一轮就走完反思+审查：两条不同 episode/日期的经历晋升为 active trait。"""
    from botheart.memory import MemoryConsolidator, MemoryStore

    await bind(db)
    await db.kv_set(PRIVATE, "0")
    await add_message(db, "m1", content="这周我们聊了很多爵士乐", ts=1000.0)
    await add_message(db, "m2", content="今天又聊了一整晚爵士乐", ts=1000.0 + DAY)
    ctx = {"db": db}

    class ReviewingLLM:
        mock = False
        base_url = "http://fake.local/v1"
        api_key = "test-key"

        def __init__(self):
            self.calls: list[str] = []

        async def chat(self, messages, model=None, temperature=None, session_id=None):
            prompt = messages[-1]["content"]
            self.calls.append(prompt)
            if "反思助手" in prompt:
                rows = await ctx["db"].query("SELECT id FROM experiences ORDER BY occurred_at ASC")
                return proposals(proposal("我好像越来越喜欢爵士乐", [r["id"] for r in rows]))
            if "成长审查" in prompt:
                item = await ctx["db"].query_one("SELECT id FROM growth_items LIMIT 1")
                return decisions(decision(item["id"], reason="两次独立经历"))
            return "[]"

    llm = ReviewingLLM()
    growth = GrowthService(db, llm)
    consolidator = MemoryConsolidator(db, MemoryStore(db, vector_offline), llm, growth=growth)
    stats = await consolidator.run_consolidation()

    rows = await item_rows(db)
    assert len(rows) == 1
    assert (rows[0]["status"], rows[0]["kind"]) == ("active", "trait")
    events = await db.query("SELECT kind FROM growth_events WHERE item_id=? ORDER BY id", (rows[0]["id"],))
    assert "promoted" in [e["kind"] for e in events]
    assert stats["reviewed"] == 1
    selected = await growth.select(GrowthContext(person_id="p1", channel_key=PRIVATE))
    assert [i.id for i in selected] == [rows[0]["id"]]
    # 同输入不重付：下一轮没有新经历，不再请求反思/审查
    assert (await consolidator.run_consolidation())["reviewed"] == 0
    assert sum(1 for c in llm.calls if "成长审查" in c) == 1


async def test_group_context_records_experience_but_forms_no_growth(db, vector_offline):
    """群聊经历照常入账，但不反思/不产生成长条目：成长以一对一关系为粒度。"""
    from botheart.memory import MemoryConsolidator, MemoryStore

    await bind(db)
    await add_message(db, "g1", channel_key=GROUP, sender_id="u1", content="群里聊了很多爵士乐", ts=1000.0)
    await add_message(
        db, "g2", channel_key=GROUP, sender_id="u1", content="今天又在群里聊爵士乐", ts=1000.0 + DAY
    )

    class RecordingLLM:
        mock = False
        base_url = "http://fake.local/v1"
        api_key = "test-key"

        def __init__(self):
            self.calls: list[str] = []

        async def chat(self, messages, model=None, temperature=None, session_id=None):
            self.calls.append(messages[-1]["content"])
            return "[]"

    llm = RecordingLLM()
    consolidator = MemoryConsolidator(
        db, MemoryStore(db, vector_offline), llm, growth=GrowthService(db, llm)
    )
    stats = await consolidator.run_consolidation()

    assert stats["reviewed"] == 0
    assert await db.query("SELECT COUNT(*) AS c FROM growth_items") == [{"c": 0}]
    assert await db.query("SELECT COUNT(*) AS c FROM growth_reflections") == [{"c": 0}]
    assert not [c for c in llm.calls if "反思助手" in c or "成长审查" in c], "群聊不应请求反思"
    # 经历账本仍完整记录群聊互动
    visible = await ExperienceStore(db).visible(GrowthContext(person_id="", channel_key=GROUP))
    assert len(visible) == 2


async def test_active_trait_survives_restart(tmp_path):
    """重启持久化：active trait 重开数据库后仍是 active，候选/退役不会被带成 active。"""
    from botheart.core.db import DB

    path = tmp_path / "growth.db"
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    db = DB(path)
    await db.init()
    try:
        await bind(db)
        item, _ = await make_active(db)
        assert (await item_row(db, item.id))["status"] == "active"
    finally:
        await db.close()

    reopened = DB(path)
    await reopened.init()
    try:
        selected = await GrowthService(reopened, FakeLLM()).select(ctx)
        assert [(i.id, i.status, i.kind) for i in selected] == [(item.id, "active", "trait")]
    finally:
        await reopened.close()


# ---- 纠正、撤销与证据失效闭环 ----


async def make_active_tracked(
    db, *, prefix="t", content="我好像越来越喜欢爵士乐", platform_prefix="pm"
):
    """带平台消息 id 的 active trait：平台撤回事件可以把它撤证。"""
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    pm1, pm2 = f"{platform_prefix}{prefix}1", f"{platform_prefix}{prefix}2"
    e1, ep1 = await captured(
        db, f"{prefix}1", content="这周我们聊了很多爵士乐", ts=1000.0, platform_msg_id=pm1
    )
    e2, ep2 = await captured(
        db, f"{prefix}2", content="今天又聊了一整晚爵士乐", ts=1000.0 + DAY, platform_msg_id=pm2
    )
    item = (
        await GrowthService(db, FakeLLM(proposals(proposal(content, [e1, e2])))).reflect(ctx, [ep1, ep2])
    )[0]
    await GrowthService(db, GrowthRoutingLLM(review=[decisions(decision(item.id))])).review(ctx, [])
    row = await item_row(db, item.id)
    assert row["status"] == "active"
    current = await GrowthService(db, FakeLLM())._item(item.id)
    return current, (pm1, pm2)


async def test_select_excludes_item_immediately_after_evidence_recall(db):
    """撤回后下一次 select 立即排除（不等固化）；部分撤证仍有有效支持时保留。"""
    await bind(db)
    item, (pm1, pm2) = await make_active_tracked(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    svc = GrowthService(db, FakeLLM())
    store = ExperienceStore(db)
    assert [i.id for i in await svc.select(ctx)] == [item.id]

    assert await store.recall_messages(PRIVATE, pm1) == 1
    assert [i.id for i in await svc.select(ctx)] == [item.id]
    assert await svc.retire_withdrawn(PRIVATE) == []
    assert (await item_row(db, item.id))["status"] == "active"

    assert await store.recall_messages(PRIVATE, pm2) == 1
    assert await svc.select(ctx) == []
    # select 只读：立即排除不等于改状态
    assert (await item_row(db, item.id))["status"] == "active"


async def test_recall_retires_unbacked_item_with_explicit_reason(db):
    """支持证据全部撤回时显式退役，理由标为撤回；事件不保留来源原文。"""
    await bind(db)
    item, (pm1, pm2) = await make_active_tracked(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    svc = GrowthService(db, FakeLLM())
    store = ExperienceStore(db)
    await store.recall_messages(PRIVATE, pm1)
    await store.recall_messages(PRIVATE, pm2)

    retired = await svc.retire_withdrawn(PRIVATE)
    assert [i.id for i in retired] == [item.id]
    row = await item_row(db, item.id)
    assert row["status"] == "retired"
    assert row["retired_reason"].startswith("撤回")
    assert await svc.select(ctx) == []

    event = (
        await db.query(
            "SELECT kind, detail FROM growth_events WHERE item_id=? ORDER BY id DESC LIMIT 1", (item.id,)
        )
    )[0]
    assert event["kind"] == "retired"
    detail = json.loads(event["detail"])
    assert detail["from_status"] == "active"
    assert "content" not in detail  # 撤回后事件不复制敏感原文
    # 再跑一次不重复退役、也不重复推进 revision
    assert await svc.retire_withdrawn(PRIVATE) == []
    assert (await item_row(db, item.id))["revision"] == row["revision"]


async def test_compressed_archive_does_not_invalidate_evidence(db):
    """历史压缩（archived=1、recalled_at=0）不代表撤回：仍可注入。"""
    await bind(db)
    item, _ = await make_active_tracked(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    svc = GrowthService(db, FakeLLM())
    await db.execute("UPDATE messages SET archived=1 WHERE channel_key=?", (PRIVATE,))
    assert [i.id for i in await svc.select(ctx)] == [item.id]
    assert await svc.retire_withdrawn(PRIVATE) == []
    assert (await item_row(db, item.id))["status"] == "active"


async def test_deleted_source_message_is_not_injectable(db):
    """来源消息被物理删除（留下悬空来源关联）→ 经历不可注入。"""
    await bind(db)
    item, _ = await make_active_tracked(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    await db.execute("DELETE FROM messages WHERE id IN (?,?)", ("t1", "t2"))
    assert await GrowthService(db, FakeLLM()).select(ctx) == []
    # 条目本身不被只读的 select 改动
    assert (await item_row(db, item.id))["status"] == "active"


async def test_missing_experience_row_is_not_injectable(db):
    """证据经历整行缺失（被删除）→ 支持证据无效，条目不再注入。"""
    await bind(db)
    item, _ = await make_active_tracked(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    await db.execute("DELETE FROM experiences WHERE source_key IN ('msg:t1','msg:t2')")
    assert await GrowthService(db, FakeLLM()).select(ctx) == []


async def test_correct_requires_matching_revision_and_retires(db):
    """用户纠正按 revision 条件更新；旧 revision 返回可识别冲突，不静默覆盖。"""
    await bind(db)
    item, _ = await make_active_tracked(db)
    svc = GrowthService(db, FakeLLM())
    corrected = await svc.correct(item.id, item.revision, reason="她其实并不喜欢爵士乐")
    assert corrected.id == item.id
    assert corrected.status == "retired"
    assert corrected.revision == item.revision + 1
    assert corrected.retired_reason == "用户纠正：她其实并不喜欢爵士乐"

    events = await db.query("SELECT kind, detail FROM growth_events WHERE item_id=? ORDER BY id", (item.id,))
    assert events[-1]["kind"] == "corrected"
    detail = json.loads(events[-1]["detail"])
    assert detail["from_status"] == "active"
    assert detail["content"] == item.content  # 历史可重建；内容本身不被改写

    with pytest.raises(GrowthRevisionConflict) as conflict:
        await svc.correct(item.id, item.revision, reason="过期界面的再次提交")
    assert conflict.value.item_id == item.id
    assert conflict.value.expected_revision == item.revision
    assert conflict.value.actual_revision == corrected.revision
    assert (await item_row(db, item.id))["retired_reason"] == "用户纠正：她其实并不喜欢爵士乐"

    with pytest.raises(GrowthItemNotFound):
        await svc.correct("does-not-exist", 1, reason="无此条目")
    with pytest.raises(ValueError):
        await svc.correct(item.id, corrected.revision, reason="   ")


async def test_correct_replacement_is_unverified_candidate(db):
    """replacement 落为无证据候选：不是已发生经验，也不越过晋升资格。"""
    await bind(db)
    item, _ = await make_active_tracked(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    svc = GrowthService(db, FakeLLM())
    await svc.correct(
        item.id,
        item.revision,
        reason="她更喜欢安静的相处",
        replacement="我喜欢安静一点的夜晚",
    )

    rows = await item_rows(db)
    assert len(rows) == 2
    replacement = next(r for r in rows if r["id"] != item.id)
    assert (replacement["status"], replacement["kind"], replacement["revision"]) == (
        "candidate",
        "insight",
        1,
    )
    assert (
        await db.query("SELECT COUNT(*) AS c FROM growth_evidence WHERE item_id=?", (replacement["id"],))
    )[0]["c"] == 0
    # 没有登记新经历：replacement 不能冒充“已经发生过的经验”
    assert (await db.query("SELECT COUNT(*) AS c FROM experiences"))[0]["c"] == 2
    assert await svc.select(ctx) == []

    # 没有支持证据的候选不进入审查（资格门槛先拦住），模型不能把它直接抬成 active
    llm = GrowthRoutingLLM(review=[decisions(decision(replacement["id"]))])
    assert await GrowthService(db, llm).review(ctx, []) == []
    assert llm.review_calls == 0
    assert (await item_row(db, replacement["id"]))["status"] == "candidate"

    events = await db.query(
        "SELECT kind, detail FROM growth_events WHERE item_id=? ORDER BY id", (replacement["id"],)
    )
    assert [e["kind"] for e in events] == ["created"]
    detail = json.loads(events[0]["detail"])
    assert detail["origin"] == "user_correction"
    assert detail["replaces"] == item.id

    # 已退役条目不能再纠正：再次纠正抛 ValueError，状态/revision 不变，也不制造同义事件
    current = await item_row(db, item.id)
    with pytest.raises(ValueError):
        await svc.correct(
            item.id, int(current["revision"]), reason="再想了一下", replacement=item.content
        )
    after = await item_row(db, item.id)
    assert (after["status"], after["revision"]) == ("retired", current["revision"])
    assert len(await item_rows(db)) == 2
    kinds = [
        e["kind"]
        for e in await db.query(
            "SELECT kind FROM growth_events WHERE item_id=? ORDER BY id", (item.id,)
        )
    ]
    assert kinds.count("corrected") == 1  # 没有第二次退役事件


async def test_repeated_reflection_does_not_resurrect_corrected_item(db):
    """用户纠正退役后，同一内容的旧反思重放不会复活条目、也不追加支持。"""
    await bind(db)
    item, _ = await make_active_tracked(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    svc = GrowthService(db, FakeLLM())
    corrected = await svc.correct(item.id, item.revision, reason="不要这样记住我")

    e3, ep3 = await captured(db, "t3", content="今天又在聊爵士乐", ts=1000.0 + 2 * DAY)
    touched = await GrowthService(
        db, FakeLLM(proposals(proposal(item.content, [e3])))
    ).reflect(ctx, [ep3])
    assert [i.id for i in touched] == [item.id]
    assert len(await item_rows(db)) == 1
    row = await item_row(db, item.id)
    assert (row["status"], row["revision"]) == ("retired", corrected.revision)
    assert (
        await db.query("SELECT COUNT(*) AS c FROM growth_evidence WHERE experience_id=?", (e3,))
    )[0]["c"] == 0
    assert await svc.select(ctx) == []


async def test_correction_is_one_transaction(db):
    """纠正事件/状态/revision 同事务：写事件失败时状态与 revision 回滚。"""
    await bind(db)
    item, _ = await make_active_tracked(db)
    svc = GrowthService(db, FakeLLM())
    before_events = (await db.query("SELECT COUNT(*) AS c FROM growth_events"))[0]["c"]

    async def boom(*args, **kwargs):
        raise RuntimeError("事件写入失败")

    svc._append_event = boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await svc.correct(item.id, item.revision, reason="事务测试")

    row = await item_row(db, item.id)
    assert (row["status"], row["revision"], row["retired_reason"]) == ("active", item.revision, "")
    assert (await db.query("SELECT COUNT(*) AS c FROM growth_events"))[0]["c"] == before_events


async def test_forget_messages_retires_items_and_keeps_events_content_free(db):
    """删除请求：私人内容物理清除，关联条目显式退役，事件只留无内容状态记录。"""
    await bind(db)
    item, _ = await make_active_tracked(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    svc = GrowthService(db, FakeLLM())
    forgotten = await svc.forget_messages(["t1", "t2"], reason="用户要求删除")
    assert [i.id for i in forgotten] == [item.id]

    row = await item_row(db, item.id)
    assert row["status"] == "retired"
    assert row["retired_reason"] == "删除：用户要求删除"
    assert (await db.query("SELECT COUNT(*) AS c FROM messages"))[0]["c"] == 0
    assert (await db.query("SELECT COUNT(*) AS c FROM experiences"))[0]["c"] == 0
    assert (await db.query("SELECT COUNT(*) AS c FROM experience_sources"))[0]["c"] == 0
    assert await svc.select(ctx) == []

    event = (
        await db.query(
            "SELECT kind, detail FROM growth_events WHERE item_id=? ORDER BY id DESC LIMIT 1", (item.id,)
        )
    )[0]
    assert event["kind"] == "retired"
    detail = json.loads(event["detail"])
    assert detail["from_status"] == "active"
    assert "content" not in detail
    assert "爵士乐" not in event["detail"]


# ---- 事务隔离与有效证据过滤（修复轮 1） ----


async def test_transaction_rollback_keeps_concurrent_other_writes(db):
    """事务 A 回滚只回滚自己的写入；事务外协程同时提交的行必须保留。"""
    started = asyncio.Event()
    attempted = asyncio.Event()

    async def transactional():
        with pytest.raises(RuntimeError):
            async with db.transaction():
                await db.execute("INSERT INTO kv(key,value) VALUES('inside','tx')")
                started.set()
                await attempted.wait()
                await asyncio.sleep(0.05)  # 让事务外写入先撞上写锁
                raise RuntimeError("rollback")

    async def outside():
        await started.wait()
        attempted.set()
        await db.execute("INSERT INTO kv(key,value) VALUES('outside','committed')")

    await asyncio.gather(transactional(), outside())
    rows = {
        r["key"]: r["value"]
        for r in await db.query(
            "SELECT key,value FROM kv WHERE key IN ('inside','outside')"
        )
    }
    assert rows == {"outside": "committed"}


async def test_transaction_commit_keeps_concurrent_other_writes(db):
    """事务 A 提交时，事务外协程插入的行不能被并入事务、也不能丢失。"""
    started = asyncio.Event()
    attempted = asyncio.Event()

    async def transactional():
        async with db.transaction():
            await db.execute("INSERT INTO kv(key,value) VALUES('inside','tx')")
            started.set()
            await attempted.wait()
            await asyncio.sleep(0.05)

    async def outside():
        await started.wait()
        attempted.set()
        await db.execute("INSERT INTO kv(key,value) VALUES('outside','committed')")

    await asyncio.gather(transactional(), outside())
    rows = {
        r["key"]: r["value"]
        for r in await db.query(
            "SELECT key,value FROM kv WHERE key IN ('inside','outside')"
        )
    }
    assert rows == {"inside": "tx", "outside": "committed"}


async def test_nested_transaction_reuses_outer_and_rolls_back_together(db):
    """嵌套 transaction 不自行提交：最外层回滚时内外层写入一起回滚。"""
    with pytest.raises(RuntimeError):
        async with db.transaction():
            await db.execute("INSERT INTO kv(key,value) VALUES('outer','1')")
            async with db.transaction():
                await db.execute("INSERT INTO kv(key,value) VALUES('inner','2')")
            raise RuntimeError("outer rollback")
    assert await db.query("SELECT key FROM kv WHERE key IN ('outer','inner')") == []


async def test_item_exposes_only_currently_valid_evidence(db):
    """_item 只输出当前仍有效的支持证据 id（撤回/经历删除都不再带出）。"""
    await bind(db)
    item, (pm1, _pm2) = await make_active_tracked(db)
    ids = {r["source_key"]: r["id"] for r in await db.query("SELECT id, source_key FROM experiences")}
    svc = GrowthService(db, FakeLLM())
    before = (await svc._item(item.id)).evidence_ids
    assert set(before) == {ids["msg:t1"], ids["msg:t2"]}

    await ExperienceStore(db).recall_messages(PRIVATE, pm1)
    after_recall = (await svc._item(item.id)).evidence_ids
    assert after_recall == [eid for eid in before if eid != ids["msg:t1"]]

    await db.execute("DELETE FROM experiences WHERE id=?", (after_recall[0],))
    current = await svc._item(item.id)
    assert current.evidence_ids == []


async def test_item_filters_withdrawn_counterevidence(db):
    """反例证据被撤回后，counterevidence_ids 也不再带出该经历。"""
    await bind(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    e1, ep1 = await captured(db, "c1", content="这周我们聊了很多爵士乐", platform_msg_id="cp1")
    e2, ep2 = await captured(
        db, "c2", content="不过那天你很快就换了话题", ts=1060.0, platform_msg_id="cp2"
    )
    item = (
        await GrowthService(
            db,
            FakeLLM(proposals(proposal("我好像越来越喜欢爵士乐", [e1], counterevidence_ids=[e2]))),
        ).reflect(ctx, [ep1, ep2])
    )[0]
    svc = GrowthService(db, FakeLLM())
    assert (await svc._item(item.id)).counterevidence_ids == [e2]
    await ExperienceStore(db).recall_messages(PRIVATE, "cp2")
    assert (await svc._item(item.id)).counterevidence_ids == []


# ---- 提示词消费：select_context（Task 7） ----


async def add_item(
    db,
    item_id,
    *,
    content="我好像越来越喜欢爵士乐",
    person_id="p1",
    channel_key=PRIVATE,
    status="active",
    kind="trait",
    condition="",
    exp_id=None,
    exp_channel=None,
    invalidated=0.0,
    ts=1000.0,
):
    """直接写一条成长条目（可选带一条支持经历），只用于选取/格式化测试。"""
    now = time.time()
    if exp_id is not None:
        await db.execute(
            "INSERT INTO experiences(id, source_key, episode_id, actor, person_id, channel_key,"
            " content, occurred_at, invalidated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                exp_id,
                f"ev:{exp_id}",
                f"ep-{exp_id}",
                "user",
                person_id if exp_channel is None else "p1",
                exp_channel or channel_key,
                f"经历{exp_id}",
                ts,
                invalidated,
            ),
        )
    await db.execute(
        "INSERT INTO growth_items(id, person_id, channel_key, content, content_key, subject, scope,"
        " kind, status, condition, revision, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,2,?,?)",
        (
            item_id,
            person_id,
            channel_key,
            content,
            _content_key(content),
            "self",
            "relation",
            kind,
            status,
            condition,
            now,
            now + ts,
        ),
    )
    if exp_id is not None:
        await db.execute(
            "INSERT INTO growth_evidence(item_id, experience_id, role, revision, fingerprint, added_at)"
            " VALUES(?,?,?,?,?,?)",
            (item_id, exp_id, "support", 2, "f", now),
        )


async def test_select_context_returns_abstract_lines_only(db):
    """成长段只有抽象行为内容：无条目 id、无通道/人物、无证据原文。"""
    await bind(db)
    await add_item(db, "g1", condition="聊到音乐时", exp_id="gexp1")
    svc = GrowthService(db, FakeLLM())
    text = await svc.select_context(GrowthContext(person_id="p1", channel_key=PRIVATE))
    assert text == "我好像越来越喜欢爵士乐（适用条件：聊到音乐时）"
    assert "g1" not in text and "gexp1" not in text
    assert PRIVATE not in text and "p1" not in text
    assert "经历gexp1" not in text


async def test_select_context_drops_newlines_from_trait_content(db):
    """条目内容里的换行被压成一行：不能借内容伪造新的提示词章节。"""
    await bind(db)
    await add_item(db, "g1", content="第一句\n# 假装标题", exp_id="gexp1")
    text = await GrowthService(db, FakeLLM()).select_context(
        GrowthContext(person_id="p1", channel_key=PRIVATE)
    )
    assert text == "第一句 # 假装标题"
    assert "\n" not in text


async def test_select_context_is_scoped_by_channel_and_person(db):
    """pA 私聊 / pB 私聊互不串；同人不同通道也不串；群级条目不参与注入。"""
    await bind(db)
    await add_item(db, "a", content="在 A 的关系里更爱聊音乐", exp_id="ea")
    await add_item(db, "b", content="在 B 的关系里更安静", person_id="p2",
                   channel_key=OTHER_PRIVATE, exp_id="eb")
    await add_item(db, "g", content="群里更爱接梗", person_id="", channel_key=GROUP, exp_id="eg")
    svc = GrowthService(db, FakeLLM())

    assert await svc.select_context(GrowthContext(person_id="p1", channel_key=PRIVATE)) == "在 A 的关系里更爱聊音乐"
    assert await svc.select_context(GrowthContext(person_id="p2", channel_key=OTHER_PRIVATE)) == "在 B 的关系里更安静"
    # 群级历史条目（person_id=""）永不注入：成长以一对一关系为粒度，群聊不是一个人
    assert await svc.select_context(GrowthContext(person_id="", channel_key=GROUP)) == ""
    # 其他人物 / 同人换通道 / 未知人物都不加载
    assert await svc.select_context(GrowthContext(person_id="p2", channel_key=PRIVATE)) == ""
    assert await svc.select_context(GrowthContext(person_id="p1", channel_key=OTHER_PRIVATE)) == ""
    assert await svc.select_context(GrowthContext(person_id="pX", channel_key=PRIVATE)) == ""


async def test_select_context_skips_candidate_retired_and_broken_evidence(db):
    """candidate / retired / 证据失效都不进成长段，也不改它们的状态。"""
    await bind(db)
    now = time.time()
    await add_item(db, "ok", content="生效的认识", exp_id="eok")
    await add_item(db, "cand", content="候选认识", status="candidate", kind="insight", exp_id="ec")
    await add_item(db, "ret", content="退役认识", status="retired", exp_id="er")
    await add_item(db, "broken", content="失去支持的倾向", exp_id="eb2", invalidated=now)
    text = await GrowthService(db, FakeLLM()).select_context(
        GrowthContext(person_id="p1", channel_key=PRIVATE)
    )
    assert text == "生效的认识"
    for item_id, status in (("cand", "candidate"), ("ret", "retired"), ("broken", "active")):
        assert (await item_row(db, item_id))["status"] == status


async def test_select_context_stops_immediately_after_evidence_recall(db):
    """支持证据全部撤回后，下一次读取立即不含该条（不等固化/重启）。"""
    await bind(db)
    item, (pm1, pm2) = await make_active_tracked(db)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    svc = GrowthService(db, FakeLLM())
    assert await svc.select_context(ctx) == item.content

    store = ExperienceStore(db)
    await store.recall_messages(PRIVATE, pm1)
    assert await svc.select_context(ctx) == item.content  # 还有一条有效支持

    await store.recall_messages(PRIVATE, pm2)
    assert await svc.select_context(ctx) == ""


# ---- 跨批次累积、容量上限与事务原子性（最终审查修复） ----


class ReusingReflectionLLM:
    """确定性替身：从反思 prompt 的「已有认识」段读到候选就逐字复用。

    只用于证明提示词里确实带上了已有认识、且复用后证据归并到同一条目；
    它不判断内容好坏，也不调用真实模型。
    """

    mock = False
    base_url = "http://fake.local/v1"
    api_key = "test-key"

    def __init__(self, db, content="我好像越来越喜欢爵士乐"):
        self.db = db
        self.content = content
        self.reflect_prompts: list[str] = []
        self.review_prompts: list[str] = []

    async def chat(self, messages, model=None, temperature=None, session_id=None):
        prompt = messages[-1]["content"]
        if "成长审查" in prompt:
            self.review_prompts.append(prompt)
            row = await self.db.query_one(
                "SELECT id FROM growth_items ORDER BY created_at ASC, id ASC LIMIT 1"
            )
            return decisions(decision(row["id"], reason="两个不同 episode/日期")) if row else "[]"
        if "反思助手" not in prompt:
            return "[]"  # 记忆总结等其它请求：不产出内容
        self.reflect_prompts.append(prompt)
        # 替身模拟"新经历支持提示词里的已有认识"：逐字复用同一 content
        reused = self.content
        ids = [
            line[1 : line.index("]")]
            for line in prompt.splitlines()
            if line.startswith("[") and "]" in line
        ]
        return proposals(proposal(reused, ids))


async def test_cross_batch_candidate_accumulates_and_promotes(db, vector_offline):
    """跨批次累积：第二批反思看到已有候选并原样复用 → 证据归并 → 两 episode 晋升。

    每批只有一个 episode（第二批的 `since` 边界之后只有新经历），因此若不把已有
    候选带给模型，候选永远只有一条 episode 支持，`_review_targets` 不会审它，
    面板也永远只有候选。这里用确定性替身断言整条链路。
    """
    from botheart.memory import MemoryConsolidator, MemoryStore

    await bind(db)
    await db.kv_set(PRIVATE, "0")
    # 私聊第一天；另有一条更晚的群消息把固化游标推到私聊消息之后
    await add_message(db, "m1", content="这周我们聊了很多爵士乐", ts=DAY)
    await add_message(db, "g1", channel_key=GROUP, content="群里闲聊", ts=3 * DAY)
    llm = ReusingReflectionLLM(db)
    growth = GrowthService(db, llm)
    consolidator = MemoryConsolidator(db, MemoryStore(db, vector_offline), llm, growth=growth)

    await consolidator.run_consolidation()
    rows = await item_rows(db)
    assert len(rows) == 1
    item_id = rows[0]["id"]
    assert (rows[0]["status"], rows[0]["kind"]) == ("candidate", "insight")
    assert len(llm.reflect_prompts) == 1
    assert _EXISTING_HEADER not in llm.reflect_prompts[0]  # 第一次没有可复用的候选
    support = await db.query(
        "SELECT experience_id FROM growth_evidence WHERE item_id=? AND role='support'", (item_id,)
    )
    assert len(support) == 1
    assert llm.review_prompts == []  # 单 episode 不进入审查

    # 第四天的新 episode：second batch 只装这条经历
    await add_message(db, "m2", content="今天又聊了一整晚爵士乐", ts=4 * DAY)
    await consolidator.run_consolidation()

    second_prompt = llm.reflect_prompts[-1]
    assert _EXISTING_HEADER in second_prompt  # 已有认识段确实出现在第二批 prompt
    assert "- 我好像越来越喜欢爵士乐" in second_prompt  # 行为断言：prompt 里确实有已有候选
    assert item_id not in second_prompt  # 只带内容，不带条目 id
    assert PRIVATE not in second_prompt
    assert "p1" not in second_prompt

    rows = await item_rows(db)
    assert len(rows) == 1  # 复用同一内容：归并，不新建近义候选
    assert (rows[0]["status"], rows[0]["kind"]) == ("active", "trait")
    groups = await db.query(
        "SELECT e.episode_id, e.occurred_at FROM growth_evidence ev"
        " JOIN experiences e ON e.id = ev.experience_id"
        " WHERE ev.item_id=? AND ev.role='support'",
        (item_id,),
    )
    assert len({g["episode_id"] for g in groups}) == 2
    assert len({_utc_day(g["occurred_at"]) for g in groups}) == 2
    assert len(llm.review_prompts) == 1
    assert await growth.select_context(GrowthContext(person_id="p1", channel_key=PRIVATE)) == (
        "我好像越来越喜欢爵士乐"
    )


def _utc_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(float(ts)))


async def test_candidate_capacity_retires_oldest_and_records_event(db):
    """候选容量上限：每上下文最多 200 条候选，超出的最旧候选显式退役并记事件。"""
    from botheart.agent.growth import MAX_CANDIDATES_PER_CONTEXT, REASON_CAPACITY

    await bind(db)
    for i in range(MAX_CANDIDATES_PER_CONTEXT):
        await db.execute(
            "INSERT INTO growth_items(id, person_id, channel_key, content, content_key, subject,"
            " scope, kind, status, revision, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,1,?,?)",
            (
                f"old{i:04d}",
                "p1",
                PRIVATE,
                f"旧候选{i}",
                f"旧候选{i}",
                "other",
                "relation",
                "insight",
                "candidate",
                1000.0 + i,
                1000.0 + i,
            ),
        )
    # active 不受候选上限影响
    await add_item(db, "keep", content="已生效的认识", status="active", kind="trait")

    e1, ep1 = await captured(db, "m1", content="这周我们聊了很多爵士乐", ts=1000.0 + DAY)
    llm = FakeLLM(proposals(proposal("我好像越来越喜欢爵士乐", [e1], subject="other")))
    await GrowthService(db, llm).reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), [ep1])

    candidates = await db.query(
        "SELECT id FROM growth_items WHERE status='candidate' ORDER BY created_at ASC, id ASC"
    )
    assert len(candidates) == MAX_CANDIDATES_PER_CONTEXT
    assert "old0000" not in [row["id"] for row in candidates]  # 最旧的被退役
    assert "old0001" in [row["id"] for row in candidates]

    pruned = await item_row(db, "old0000")
    assert pruned["status"] == "retired"
    assert pruned["retired_reason"].startswith(REASON_CAPACITY)
    assert pruned["revision"] == 2
    events = await db.query(
        "SELECT kind, detail FROM growth_events WHERE item_id='old0000' ORDER BY id"
    )
    assert [e["kind"] for e in events] == ["retired"]
    detail = json.loads(events[0]["detail"])
    assert detail["from_status"] == "candidate" and detail["to_status"] == "retired"
    assert detail["reason"].startswith(REASON_CAPACITY)
    assert (await item_row(db, "keep"))["status"] == "active"


async def test_merge_rolls_back_item_and_evidence_when_event_write_fails(db, monkeypatch):
    """条目+证据+事件同事务：事件写入失败时条目与证据都不落库。"""
    await bind(db)
    e1, ep1 = await captured(db, "m1", content="这周我们聊了很多爵士乐")
    svc = GrowthService(db, FakeLLM(proposals(proposal("我好像越来越喜欢爵士乐", [e1]))))

    async def boom(*args, **kwargs):
        raise RuntimeError("事件写入失败")

    monkeypatch.setattr(svc, "_append_event", boom)
    with pytest.raises(RuntimeError):
        await svc.reflect(GrowthContext(person_id="p1", channel_key=PRIVATE), [ep1])

    assert await db.query("SELECT COUNT(*) AS c FROM growth_items") == [{"c": 0}]
    assert await db.query("SELECT COUNT(*) AS c FROM growth_evidence") == [{"c": 0}]
    assert await db.query("SELECT COUNT(*) AS c FROM growth_events") == [{"c": 0}]


async def test_decision_rolls_back_state_when_event_write_fails(db, monkeypatch):
    """状态+事件同事务：事件写入失败时状态与 revision 不推进（不出现"已晋升无记录"）。"""
    await bind(db)
    e1, ep1 = await captured(db, "m1", content="这周我们聊了很多爵士乐", ts=1000.0)
    e2, ep2 = await captured(db, "m2", content="今天又聊了一整晚爵士乐", ts=1000.0 + DAY)
    content = "我好像越来越喜欢爵士乐"
    item = (
        await GrowthService(db, FakeLLM(proposals(proposal(content, [e1, e2])))).reflect(
            GrowthContext(person_id="p1", channel_key=PRIVATE), [ep1, ep2]
        )
    )[0]
    assert item.status == "candidate"

    svc = GrowthService(db, GrowthRoutingLLM(review=[decisions(decision(item.id))]))

    async def boom(*args, **kwargs):
        raise RuntimeError("事件写入失败")

    monkeypatch.setattr(svc, "_append_event", boom)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    with pytest.raises(RuntimeError):
        await svc.review(ctx, [])

    row = await item_row(db, item.id)
    assert (row["status"], row["kind"], row["revision"]) == ("candidate", "insight", 1)
    promoted = await db.query("SELECT COUNT(*) AS c FROM growth_events WHERE kind='promoted'")
    assert promoted == [{"c": 0}]
    assert await svc.select_context(ctx) == ""


async def test_evidence_counts_ignore_invalid_and_dangling_evidence(db):
    """列表计数与 select 同口径：撤回/来源删除/经历缺失的证据不计入。"""
    await bind(db)
    await add_item(db, "i1", exp_id="e1")
    await db.execute(
        "INSERT INTO experiences(id, source_key, episode_id, actor, person_id, channel_key,"
        " content, occurred_at, invalidated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        ("e2", "ev:e2", "ep-e2", "user", "p1", PRIVATE, "被撤回的话", 1000.0, time.time()),
    )
    await db.execute(
        "INSERT INTO growth_evidence(item_id, experience_id, role, revision, fingerprint, added_at)"
        " VALUES(?,?,?,?,?,?)",
        ("i1", "e2", "support", 2, "f", 1000.0),
    )
    await db.execute(
        "INSERT INTO growth_evidence(item_id, experience_id, role, revision, fingerprint, added_at)"
        " VALUES(?,?,?,?,?,?)",
        ("i1", "gone", "counter", 2, "f", 1000.0),  # 悬空：经历行不存在
    )
    svc = GrowthService(db, FakeLLM())
    assert await svc.evidence_counts(["i1"]) == {"i1": {"support": 1, "counter": 0}}
    assert await svc.evidence_counts(["i1", "nope"]) == {
        "i1": {"support": 1, "counter": 0},
        "nope": {"support": 0, "counter": 0},
    }


async def test_retire_unbacked_rechecks_validity_inside_lock(db, monkeypatch):
    """失效判断在锁内重做：判断发生时上下文锁必须已被持有，旧结论不能直接退役。"""
    await bind(db)
    await add_item(db, "i1", exp_id="e1")
    svc = GrowthService(db, FakeLLM())
    locked_at_check: list[bool] = []

    async def fake_valid_roles(item_id, role):
        locked_at_check.append(svc._locks[(PRIVATE, "p1")].locked())
        return 1  # 锁内复查：仍有有效支持，不退役

    monkeypatch.setattr(svc, "_valid_roles", fake_valid_roles)
    retired = await svc.retire_for_deleted(["e1"])
    assert retired == []
    assert locked_at_check == [True]
    assert (await item_row(db, "i1"))["status"] == "active"


class CountingReflectionLLM:
    """记录请求并按类型应答的确定性替身（记忆总结一律空结果）。"""

    mock = False
    base_url = "http://fake.local/v1"
    api_key = "test-key"

    def __init__(self, db):
        self.db = db
        self.calls: list[str] = []

    async def chat(self, messages, model=None, temperature=None, session_id=None):
        prompt = messages[-1]["content"]
        self.calls.append(prompt)
        if "反思助手" not in prompt:
            return "[]"
        row = await self.db.query_one("SELECT id FROM experiences ORDER BY occurred_at ASC LIMIT 1")
        return proposals(proposal("我好像越来越喜欢爵士乐", [row["id"]])) if row else "[]"


async def test_growth_switch_off_stops_consolidation_then_resumes(db, vector_offline, monkeypatch):
    """运行时开关：关闭后固化为 0 反思、0 条目；打开后同一条链路恢复。"""
    from botheart.config import settings
    from botheart.memory import MemoryConsolidator, MemoryStore

    await bind(db)
    await db.kv_set(PRIVATE, "0")
    await add_message(db, "m1", content="这周我们聊了很多爵士乐", ts=1000.0)
    llm = CountingReflectionLLM(db)
    consolidator = MemoryConsolidator(
        db, MemoryStore(db, vector_offline), llm, growth=GrowthService(db, llm)
    )

    monkeypatch.setattr(settings, "growth_enabled", False)
    stats = await consolidator.run_consolidation()
    assert stats["reviewed"] == 0
    assert await db.query("SELECT COUNT(*) AS c FROM growth_items") == [{"c": 0}]
    assert await db.query("SELECT COUNT(*) AS c FROM growth_reflections") == [{"c": 0}]
    assert not [c for c in llm.calls if "反思助手" in c]
    # 经历照常入账：关的是成长，不是经历账本
    assert (await db.query("SELECT COUNT(*) AS c FROM experiences"))[0]["c"] == 1

    monkeypatch.setattr(settings, "growth_enabled", True)
    await add_message(db, "m2", content="今天又聊了一整晚爵士乐", ts=1000.0 + DAY)
    stats = await consolidator.run_consolidation()
    assert stats["reviewed"] == 1
    rows = await item_rows(db)
    assert len(rows) == 1 and rows[0]["status"] == "candidate"
    assert [c for c in llm.calls if "反思助手" in c]
