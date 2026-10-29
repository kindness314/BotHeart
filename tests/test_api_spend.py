"""无意义 API 消费回归；只替换供应商传输，不发送真实付费请求。"""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from openai import BadRequestError, InternalServerError

from botheart.config import settings
from botheart.core.llm import LLMClient
from botheart.guardrails import GuardrailBlocked
from botheart.schemas.memory import MemoryEntry
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, text_segment
from test_pipeline import FakeRealLLM, make_orch


def unsupported_usage(status=400):
    response = httpx.Response(status, request=httpx.Request("POST", "https://provider/v1/chat/completions"))
    error = BadRequestError if status == 400 else InternalServerError
    return error("stream_options include_usage unsupported", response=response, body={})


@pytest.mark.parametrize("with_tools", [False, True])
@pytest.mark.parametrize("failure", ["network", "server", "stream", "other_bad_request"])
async def test_uncertain_stream_failure_never_repeats_send(tmp_path, monkeypatch, with_tools, failure):
    from test_client_guardrails import price, get_guardrails
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    service = get_guardrails()
    price(service, per_request="0")
    sends = []
    async def broken_stream():
        raise RuntimeError("stream_options failed while reading")
        yield
    async def create(**kwargs):
        sends.append(kwargs)
        if failure == "network":
            raise RuntimeError("stream_options include_usage connection lost")
        if failure == "server":
            raise unsupported_usage(500)
        if failure == "other_bad_request":
            response = httpx.Response(400, request=httpx.Request("POST", "https://provider/v1/chat/completions"))
            raise BadRequestError("invalid messages (stream_options include_usage enabled)", response=response, body={})
        return broken_stream()
    client = LLMClient("http://endpoint/v1", "sk-test")
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    with pytest.raises(Exception):
        if with_tools:
            _ = [event async for event in client.stream_chat_with_tools([], [], model="m")]
        else:
            await client.chat([], model="m")
    assert len(sends) == 1


@pytest.mark.parametrize("with_tools", [False, True])
async def test_explicit_unsupported_usage_rejection_allows_one_compatibility_send(tmp_path, monkeypatch, with_tools):
    from test_client_guardrails import price, get_guardrails, stream, Usage
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    service = get_guardrails()
    price(service)
    sends = []
    async def create(**kwargs):
        sends.append(kwargs)
        if len(sends) == 1:
            raise unsupported_usage()
        return stream(SimpleNamespace(usage=Usage(prompt_tokens=1, completion_tokens=0), choices=[]))
    client = LLMClient("http://endpoint/v1", "sk-test")
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    if with_tools:
        assert [event async for event in client.stream_chat_with_tools([], [], model="m")] == []
    else:
        assert await client.chat([], model="m") == ""
    assert len(sends) == 2
    assert "stream_options" in sends[0] and "stream_options" not in sends[1]

async def test_compatibility_response_without_usage_pauses_before_any_further_send(tmp_path, monkeypatch):
    from test_client_guardrails import price, get_guardrails, stream
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    guards = get_guardrails()
    price(guards)
    sends = []
    async def create(**kwargs):
        sends.append(kwargs)
        if len(sends) == 1:
            raise unsupported_usage()
        return stream(SimpleNamespace(usage=None, choices=[]))
    client = LLMClient("http://endpoint/v1", "sk-test")
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    with pytest.raises(GuardrailBlocked):
        await client.chat([], model="m")
    with pytest.raises(GuardrailBlocked):
        await client.chat([], model="m")
    assert len(sends) == 2
    assert guards.snapshot()["incident"]["reason"] == "unknown_usage"


async def test_duplicate_inbound_only_generates_once_and_ids_are_scoped(db, tmp_path, vector_offline, monkeypatch):
    monkeypatch.setattr(settings, "rate_cool_down_s", 0)
    monkeypatch.setattr(settings, "rate_limit_per_min", 0)
    orch, _ = await make_orch(db, tmp_path, FakeRealLLM(), vector_offline)
    generated = []
    async def reply(msg, person):
        generated.append((msg.channel.key(), msg.sender_id))
    orch._reply = reply
    def msg(channel, sender="u1"):
        return ChatMessage(platform=Platform.QQ,
            channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id=channel),
            sender_id=sender, sender_name=sender, raw_text="相同文本", msg_id="same-id")
    for channel in ("u1", "u2"):
        await db.kv_set(f"qq:private:{channel}", "0")
    await asyncio.gather(orch.handle_message(msg("u1")), orch.handle_message(msg("u1")))
    await orch.handle_message(msg("u2"))
    await orch.handle_message(msg("u1", "another-sender"))
    assert generated == [("qq:private:u1", "u1"), ("qq:private:u2", "u1"), ("qq:private:u1", "another-sender")]
    rows = await db.query("SELECT * FROM messages WHERE platform_msg_id='same-id'")
    assert len(rows) == 3


async def test_each_reply_embeds_recall_query_once(db, tmp_path, vector_online):
    calls = []
    async def embed(texts):
        calls.append(texts)
        return [[0.1, 0.2, 0.3] for _ in texts]
    orch, _ = await make_orch(db, tmp_path, FakeRealLLM(), vector_online)
    await orch.memory_store.add(MemoryEntry(person_id="global", content="全局记忆"))
    vector_online.embed_fn = embed
    text = await orch.handle_text("问候")
    assert text
    assert calls == [["问候"]]


async def test_shared_embedding_preserves_extra_global_quota_and_touches_once(db, tmp_path, vector_online, monkeypatch):
    monkeypatch.setattr(settings, "memory_recall_k", 1)
    class ContextLLM(FakeRealLLM):
        def __init__(self):
            super().__init__()
            self.contexts = []
        async def stream_chat_with_tools(self, messages, tools, **kwargs):
            self.contexts.append(messages)
            yield "content", "收到"
    llm = ContextLLM()
    orch, _ = await make_orch(db, tmp_path, llm, vector_online)
    person = await orch.identity.resolve(Platform.CONSOLE, "console_user", "我")
    await orch.memory_store.add(MemoryEntry(person_id=person.id, content="本人记忆", importance=1))
    for i in range(3):
        await orch.memory_store.add(MemoryEntry(person_id="global", content=f"全局记忆{i}", importance=0.1))
    await orch.handle_text("问候")
    context = llm.contexts[0][0]["content"]
    assert "本人记忆" in context
    assert all(context.count(f"全局记忆{i}") == 1 for i in range(3))
    assert all(r["access_count"] == 1 for r in await db.query("SELECT access_count FROM memories"))


async def test_shared_empty_embedding_does_not_reissue_paid_request(db, vector_online):
    from botheart.memory import MemoryRecallService, MemoryStore
    from botheart.schemas.memory import MemoryRecall
    calls = []
    async def embed(texts):
        calls.append(texts)
        return []
    vector_online.embed_fn = embed
    recall = MemoryRecallService(db, MemoryStore(db, vector_online), vector_online)
    embedding = await recall.embed_query("查询")
    assert await recall.recall(MemoryRecall(query="查询"), query_embedding=embedding) == []
    assert await recall.recall(MemoryRecall(query="查询", person_id="p"), query_embedding=embedding) == []
    assert calls == [["查询"]]
    assert await recall.embed_query("  ") == []
    vector_online.available = False
    assert await recall.embed_query("离线") == []
    assert calls == [["查询"]]


async def test_repeated_search_reuses_result_but_other_tool_rounds_continue(db, tmp_path, vector_offline, monkeypatch):
    from botheart.plugins.base import BotPlugin
    monkeypatch.setattr(settings, "agent_tool_rounds", 4)
    class ToolsLLM(FakeRealLLM):
        def __init__(self):
            super().__init__()
            self.requests = []
        async def stream_chat_with_tools(self, messages, tools, **kwargs):
            self.requests.append(messages.copy())
            n = (len(self.requests) - 1) % 3 + 1
            if n <= 2:
                yield "tool_calls", [
                    {"id": f"s{n}", "name": "web_search", "arguments": '{"query":"新闻"}' if n == 1 else '{ "query": "新闻" }'},
                    {"id": f"t{n}", "name": "tick", "arguments": '{}'},
                ]
            else:
                yield "content", "依据结果完成回答"
    llm = ToolsLLM()
    orch, _ = await make_orch(db, tmp_path, llm, vector_offline)
    orch.plugins._plugins.clear()
    plugin = BotPlugin("spend-test")
    executed = []
    @plugin.tool("web_search")
    async def search(ctx, query):
        executed.append("search")
        return "搜索结果"
    @plugin.tool("tick")
    async def tick(ctx):
        executed.append("tick")
        return "新的状态"
    orch.plugins._plugins[plugin.name] = plugin
    assert await orch.handle_text("查新闻") == "依据结果完成回答"
    assert executed == ["search", "tick", "tick"]
    results = [m for m in llm.requests[-1] if m["role"] == "tool" and m["tool_call_id"].startswith("s")]
    assert [m["content"] for m in results] == ["搜索结果", "搜索结果"]
    await orch.handle_text("再查一次新闻")
    # 缓存只属于一次回复，不跨用户请求复用实时搜索。
    assert len(llm.requests) == 6
    assert executed == ["search", "tick", "tick", "search", "tick", "tick"]


async def test_proactive_without_delivery_adapter_does_not_generate(db, tmp_path, vector_offline):
    class NoSpendLLM(FakeRealLLM):
        async def chat(self, *args, **kwargs):
            raise AssertionError("无适配器不应生成")
    orch, _ = await make_orch(db, tmp_path, NoSpendLLM(), vector_offline)
    person = await orch.identity.resolve(Platform.CONSOLE, "console", "测试")
    await orch.proactive_message(person, ChatChannel(platform=Platform.CONSOLE, channel_type=ChannelType.PRIVATE, channel_id="console"))
    assert await db.query("SELECT * FROM messages") == []


async def test_proactive_obeys_existing_qq_permission_before_generation(db, tmp_path, vector_offline):
    class NoSpendLLM(FakeRealLLM):
        async def chat(self, *args, **kwargs):
            raise AssertionError("被禁通道不应生成")
    orch, qq = await make_orch(db, tmp_path, NoSpendLLM(), vector_offline)
    person = await orch.identity.resolve(Platform.QQ, "u1", "测试")
    await orch.proactive_message(person, ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="u1"))
    assert qq.sent == []


async def test_vector_unreachable_never_embeds(monkeypatch):
    from botheart.memory import vector
    calls = []
    class Unreachable:
        def __init__(self, **kwargs):
            pass
        async def get_collections(self):
            raise OSError("qdrant offline")
        async def close(self):
            pass
    async def embed(texts):
        calls.append(texts)
        return [[0.1, 0.2]]
    monkeypatch.setattr(vector, "AsyncQdrantClient", Unreachable)
    store = vector.VectorStore("test", "http://offline", embed)
    await store.init()
    await store.init()
    assert not store.available
    assert calls == []


async def test_zero_byte_audio_never_posts(monkeypatch):
    from botheart.core import asr
    monkeypatch.setattr(settings, "asr_api_key", "sk-test")
    def session():
        raise AssertionError("空音频不应发送供应商")
    monkeypatch.setattr(asr.aiohttp, "ClientSession", session)
    assert await asr._transcribe(b"") is None


@pytest.mark.parametrize("outcome", ["empty", "error", "blocked"])
async def test_compaction_same_source_attempted_once_across_instances(db, tmp_path, monkeypatch, outcome):
    from test_compaction import make_orch as compact_orch
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "history_compaction_threshold", 10)
    monkeypatch.setattr(settings, "history_compaction_batch", 5)
    class Compactor(FakeRealLLM):
        def __init__(self):
            super().__init__()
            self.calls = []
        async def chat(self, messages, **kwargs):
            self.calls.append(messages)
            if outcome == "error":
                raise OSError("uncertain response")
            if outcome == "blocked":
                raise GuardrailBlocked("暂停")
            return ""
    llm = Compactor()
    orch, _ = await compact_orch(db, tmp_path, llm)
    channel = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="p1")
    for i in range(11):
        await orch._save_history(ChatMessage(platform=Platform.QQ, channel=channel,
            sender_id="p1", sender_name="人", raw_text=f"源消息{i}", timestamp=i + 1), "user")
    other, _ = await compact_orch(db, tmp_path, llm)
    async def attempt(owner):
        try:
            await owner._maybe_compact(channel.key())
        except (OSError, GuardrailBlocked):
            pass
    await asyncio.gather(attempt(orch), attempt(other))
    await attempt(other)
    assert len(llm.calls) == 1
    prompt = llm.calls[0][0]["content"]
    assert all(f"源消息{i}" in prompt for i in range(5))
    assert len(await db.query("SELECT * FROM messages WHERE archived=0")) == 11
    for i in range(11, 16):
        await orch._save_history(ChatMessage(platform=Platform.QQ,channel=channel,sender_id="p1",sender_name="人",
            raw_text=f"新消息{i}",timestamp=i + 1), "user")
    await attempt(other)
    assert len(llm.calls) == 2


async def test_initiator_round_uses_cooldown_without_duplicate_generation(db, monkeypatch):
    from botheart.agent.initiator import Initiator
    monkeypatch.setattr(settings, "initiator_channel_cooldown_s", 3600)
    calls = []
    async def proactive(person, channel):
        calls.append(channel.key())
    await db.execute("INSERT INTO persons(id,name) VALUES('p1','人')")
    await db.execute("INSERT INTO bindings(platform,external_id,person_id,name) VALUES('qq','p1','p1','人')")
    await db.execute("INSERT INTO channels(key,platform,channel_type,channel_id,last_active) VALUES('qq:private:p1','qq','private','p1',1)")
    initiator = Initiator(proactive, interval_min=1, max_per_day=4, wake_hour=0, sleep_hour=24, db=db)
    await initiator._run_round()
    await initiator._run_round()
    assert calls == ["qq:private:p1"]

async def test_skipped_proactive_does_not_consume_daily_quota(db):
    from botheart.agent.initiator import Initiator
    async def skipped(person, channel):
        return False
    await db.execute("INSERT INTO persons(id,name) VALUES('skip','人')")
    await db.execute("INSERT INTO bindings(platform,external_id,person_id,name) VALUES('qq','skip','skip','人')")
    await db.execute("INSERT INTO channels(key,platform,channel_type,channel_id,last_active) VALUES('qq:private:skip','qq','private','skip',1)")
    initiator = Initiator(skipped,interval_min=1,max_per_day=1,wake_hour=0,sleep_hour=24,db=db)
    await initiator._run_round()
    assert await db.query("SELECT * FROM kv WHERE key LIKE 'init%'") == []


async def test_recovery_does_not_regenerate_already_received_message(db, tmp_path, vector_offline, monkeypatch):
    import time
    from test_pipeline import _HistoryAdapter
    monkeypatch.setattr(settings, "recovery_settle_s", 0)
    channel = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="u1")
    msg = ChatMessage(platform=Platform.QQ, channel=channel, sender_id="u1", sender_name="人",
        raw_text="已处理的消息", msg_id="replayed", timestamp=time.time())
    orch, _ = await make_orch(db, tmp_path, FakeRealLLM(), vector_offline,
        adapter_factory=lambda bus: _HistoryAdapter(bus, [msg]))
    await db.kv_set(channel.key(), "0")
    await orch._record_channel(channel)
    await orch._save_history(msg, "user")
    generated = []
    async def reply(*args):
        generated.append(True)
    orch._reply = reply
    await orch._recover_missed("qq", time.time() - 60)
    assert len(await db.query("SELECT * FROM messages")) == 1
    assert generated == []

async def test_compaction_never_archives_content_missing_from_prompt(db, tmp_path, monkeypatch):
    from test_compaction import make_orch as compact_orch
    monkeypatch.setattr(settings, "history_compaction_threshold", 10)
    monkeypatch.setattr(settings, "history_compaction_batch", 5)
    class Compactor(FakeRealLLM):
        async def chat(self, messages, **kwargs):
            assert "末尾验收证据" in messages[0]["content"]
            return '{"summary":"长消息已完整概括","key_messages":[]}'
    orch, _ = await compact_orch(db, tmp_path, Compactor())
    channel = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="long")
    for i in range(11):
        await orch._save_history(ChatMessage(platform=Platform.QQ,channel=channel,sender_id="p",sender_name="p",
            raw_text=("长内容" * 2500 + "末尾验收证据") if i == 0 else "后续消息", timestamp=i + 1), "user")
    await orch._maybe_compact(channel.key())
    assert len(await db.query("SELECT id FROM messages WHERE archived=1")) >= 1
