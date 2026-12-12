"""借鉴功能测试：whoami/dream 插件、记忆证据链接、压缩归档。"""
from botheart.adapters.base import Adapter, AdapterRegistry
from botheart.core.bus import EventBus
from botheart.memory import MemoryConsolidator, MemoryRecallService, MemoryStore
from botheart.plugins import PluginContext, PluginLoader
from botheart.schemas.memory import MemoryEntry, MemoryKind, MemoryRecall
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    OutgoingMessage,
    Platform,
    PlatformProfile,
    extract_text,
    text_segment,
)


class CapturingAdapter(Adapter):
    platform = Platform.CONSOLE

    def __init__(self, bus):
        super().__init__(bus)
        self.sent: list[str] = []

    async def start(self):
        pass

    async def stop(self):
        pass

    async def send(self, channel, segments):
        self.sent.append(extract_text(segments))
        return OutgoingMessage(channel=channel, segments=segments)

    async def get_profile(self):
        return PlatformProfile(platform=Platform.CONSOLE, connected=True)


def make_msg(text: str) -> ChatMessage:
    return ChatMessage(
        platform=Platform.CONSOLE,
        channel=ChatChannel(platform=Platform.CONSOLE, channel_type=ChannelType.PRIVATE, channel_id="console"),
        sender_id="u1",
        sender_name="u1",
        segments=[text_segment(text)],
        raw_text=text,
    )


async def make_loader(db, llm_mock, vector_offline):
    bus = EventBus()
    adapters = AdapterRegistry()
    cap = CapturingAdapter(bus)
    adapters.register(cap)
    store = MemoryStore(db, vector_offline)
    recall = MemoryRecallService(db, store, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    ctx = PluginContext(
        bus=bus, db=db, llm=llm_mock, adapters=adapters, memory_store=store, consolidator=con
    )
    loader = PluginLoader(db, lambda: ctx)
    await loader.load_all()
    return loader, cap, store


async def test_whoami_command_replies(db, llm_mock, vector_offline):
    loader, cap, _ = await make_loader(db, llm_mock, vector_offline)
    consumed = await loader.dispatch_message(make_msg("/whoami"))
    assert consumed, "命令应被插件消费"
    assert cap.sent and "平台" in cap.sent[-1]


async def test_dream_command_runs_consolidation(db, llm_mock, vector_offline, monkeypatch):
    from botheart.config import settings

    monkeypatch.setattr(settings, "owner_binding", "console:u1")
    loader, cap, _ = await make_loader(db, llm_mock, vector_offline)
    consumed = await loader.dispatch_message(make_msg("/梦境"))
    assert consumed
    assert cap.sent and "整理" in cap.sent[-1]

async def test_memory_source_message_link(db, llm_mock, vector_offline):
    store = MemoryStore(db, vector_offline)
    entry = MemoryEntry(
        person_id="global",
        kind=MemoryKind.SEMANTIC,
        content="测试记忆",
        importance=0.8,
        source_channel="qq:private:10001",
        source_message_id="m1,m2",
    )
    await store.add(entry)
    got = await store.get(entry.id)
    assert got is not None
    assert got.source_message_id == "m1,m2"
    rows = await store.query(person_id="global", limit=10)
    assert any(r.id == entry.id for r in rows)

class ProfileStubLLM:
    """返回画像 JSON 的假 LLM（非 mock，用于触发画像生成）。"""

    mock = False

    async def chat(self, messages, model=None, temperature=None, session_id=None):
        return (
            '{"summary": "小明的画像：喜欢年糕，最近在找工作", '
            '"preferences": ["喜欢年糕"], "relationships": [], '
            '"important_facts": ["喜欢年糕"], "recent_status": ["最近在找工作"]}'
        )


async def test_memory_version_chain_supersedes(db, llm_mock, vector_offline):
    """同主题新记忆取代旧记忆：旧记忆 superseded，默认查询只返回新版本。"""
    from botheart.memory import MemoryConsolidator
    from botheart.schemas.memory import MemoryKind

    store = MemoryStore(db, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    e1 = MemoryEntry(
        person_id="global", kind=MemoryKind.SEMANTIC, content="张三喜欢年糕",
        importance=0.7, subject="张三", source_type="summary",
    )
    await store.add(e1)
    superseded_id = await con._supersede_same_subject("global", MemoryKind.SEMANTIC, "张三")
    assert superseded_id == e1.id
    e2 = MemoryEntry(
        person_id="global", kind=MemoryKind.SEMANTIC, content="张三现在不喜欢年糕了",
        importance=0.8, subject="张三", source_type="summary", supersedes_id=e1.id,
    )
    await store.add(e2)
    # 默认 active：只有新版本
    active = await store.query(person_id="global", limit=10)
    active_ids = {e.id for e in active}
    assert e2.id in active_ids and e1.id not in active_ids
    # status 空串：全量（版本链可审计回溯）
    all_rows = await store.query(person_id="global", limit=10, status="")
    all_ids = {e.id for e in all_rows}
    assert e1.id in all_ids and e2.id in all_ids
    got = await store.get(e1.id)
    assert got.status == "superseded"


async def test_profile_generation_and_storage(db, llm_mock, vector_offline):
    """画像卡：LLM 聚合人物记忆生成结构化画像并落库。"""
    from botheart.memory import MemoryConsolidator

    await db.execute(
        "INSERT INTO persons(id, name, note, created_at, last_active_at) VALUES('p1','小明','',0,0)"
    )
    store = MemoryStore(db, vector_offline)
    entry = MemoryEntry(
        person_id="p1", kind=MemoryKind.SEMANTIC, content="小明喜欢年糕",
        importance=0.7, subject="小明", source_type="summary",
    )
    await store.add(entry)
    con = MemoryConsolidator(db, store, ProfileStubLLM())
    updated = await con.update_profiles(["p1"])
    assert updated == 1
    row = await db.query_one(
        "SELECT summary, profile_json FROM person_profiles WHERE person_id='p1'"
    )
    assert row is not None
    assert "小明" in row["summary"]
    assert "preferences" in row["profile_json"]

class SummaryStubLLM:
    """返回结构化记忆列表的假 LLM（含 subject）。"""

    mock = False

    async def chat(self, messages, model=None, temperature=None, session_id=None):
        return (
            '[{"content": "用户透露了银行卡密码", "subject": "银行卡", "importance": 0.9}]'
        )


async def test_consolidation_memory_isolated_by_person(db, llm_mock, vector_offline):
    """安全：私聊固化的记忆归属说话人，绝不写 global（防跨人泄露）。"""
    from botheart.memory import MemoryConsolidator

    await db.execute(
        "INSERT INTO bindings(platform, external_id, person_id, name, is_owner)"
        " VALUES('qq','10001','p_A','A',0)"
    )
    store = MemoryStore(db, vector_offline)
    con = MemoryConsolidator(db, store, SummaryStubLLM())
    person_id = await con._resolve_person("qq:private:10001", "10001")
    assert person_id == "p_A", "私聊对象应解析为绑定人物"
    await db.execute(
        "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, segments_json, ts)"
        " VALUES('m1','qq:private:10001','user','我的银行卡密码是 123456','10001','A','[]',1.0)"
    )
    created, overflow_ids = await con._summarize_channel(
        "qq:private:10001",
        [{"id": "m1", "role": "user", "content": "我的银行卡密码是 123456", "ts": 1.0}],
        person_id,
    )
    assert not overflow_ids
    assert created, "应生成记忆"
    assert all(e.person_id == "p_A" for e in created), "记忆必须归属说话人，而非 global"
    # 未绑定账号兜底为平台 id（也不写 global）
    fallback = await con._resolve_person("qq:private:99999", "99999")
    assert fallback == "qq:99999"


async def test_recall_does_not_leak_other_person_memory(db, llm_mock, vector_offline):
    """安全：B 的召回不包含 A 的记忆。"""
    from botheart.memory import MemoryConsolidator, MemoryRecallService

    store = MemoryStore(db, vector_offline)
    recall = MemoryRecallService(db, store, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    await con._resolve_person("qq:private:10001", "10001")
    a_entry = MemoryEntry(
        person_id="p_A", kind=MemoryKind.SEMANTIC, content="A 的秘密",
        importance=0.9, source_channel="qq:private:10001",
    )
    await store.add(a_entry)
    hits = await recall.recall(MemoryRecall(query="秘密", person_id="p_B", limit=10))
    assert all(e.person_id != "p_A" for e in hits), "B 的召回不得包含 A 的记忆"
    assert hits == []



async def test_embed_uses_configured_model(monkeypatch, tmp_path):
    """embed 必须把模型名传给客户端（配置的 llm_embed_model 生效，而非硬编码）。"""
    from botheart.core.llm import LLMClient
    from botheart.config import settings
    from botheart.guardrails import get_guardrails
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    get_guardrails().set_prices([{
        "provider": "http://x/v1", "model": "my-embed-model", "operation": "embed",
        "currency": "CNY", "cny_per_unit": "1", "input_per_million": "0",
        "output_per_million": "0", "cached_input_per_million": "0", "per_request": "0",
    }])

    client = LLMClient("http://x/v1", "sk-test", mock=False)
    seen: dict = {}

    class FakeEmbeddings:
        def __init__(self):
            self.create = self._create

        async def _create(self, model=None, input=None, **_kwargs):
            seen["model"] = model
            return type("R", (), {"data": [type("D", (), {"embedding": [0.1, 0.2]})()]})()

    client._embed_client = type(
        "Fake", (), {"embeddings": FakeEmbeddings()}
    )()
    vecs = await client.embed(["你好"], model="my-embed-model")
    assert seen["model"] == "my-embed-model"
    assert vecs == [[0.1, 0.2]]


async def test_embed_mock_ignores_model(llm_mock):
    """mock 模式 embed 不要求 model 参数（保持向后兼容）。"""
    vecs = await llm_mock.embed(["你好"])
    assert vecs and len(vecs[0]) > 0

async def test_chat_passes_temperature(monkeypatch):
    """chat 必须把 temperature 传给客户端（llm_temperature 配置生效而非硬编码 0.8）。"""
    from botheart.core.llm import LLMClient

    client = LLMClient("http://x/v1", "sk-test", mock=False)
    seen: dict = {}

    async def fake_stream(self, messages, model=None, temperature=None, session_id=None):
        seen["temperature"] = temperature
        yield "ok"

    monkeypatch.setattr(LLMClient, "stream_chat", fake_stream)
    await client.chat([{"role": "user", "content": "hi"}], model="m", temperature=0.3)
    assert seen["temperature"] == 0.3


async def test_llm_usage_tracks_successes_and_failures(monkeypatch, tmp_path):
    """真实模型调用分别累计成功与失败；token 为空也不能漏掉成功次数。"""
    import pytest

    from types import SimpleNamespace

    from botheart.core.llm import LLMClient
    from botheart.config import settings
    from botheart.guardrails import get_guardrails
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    get_guardrails().set_prices([{
        "provider": "http://x/v1", "model": "m", "operation": "chat",
        "currency": "CNY", "cny_per_unit": "1", "input_per_million": "0",
        "output_per_million": "0", "cached_input_per_million": "0", "per_request": "0",
    }])

    client = LLMClient("http://x/v1", "sk-test", mock=False)

    async def chunks():
        yield SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
            choices=[],
        )

    async def create_stream(**_kwargs):
        return chunks()

    client._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create_stream)))
    assert await client.chat([{"role": "user", "content": "hi"}], model="m") == ""

    async def fail_stream(**_kwargs):
        raise RuntimeError("provider down")

    client._client.chat.completions.create = fail_stream
    with pytest.raises(RuntimeError, match="provider down"):
        await client.chat([{"role": "user", "content": "hi"}], model="m")

    assert client.usage_snapshot() == {
        "m": {"prompt": 3, "completion": 2, "calls": 1, "errors": 1}
    }


def test_llm_usage_restore_defaults_old_failures_to_zero():
    """旧持久化数据没有 errors 字段时按 0 恢复，不把历史成功当失败。"""
    from botheart.core.llm import LLMClient

    client = LLMClient("", "", mock=True)
    client.load_usage({"m": {"prompt": 8, "completion": 4, "calls": 5}})
    assert client.usage_snapshot()["m"] == {
        "prompt": 8, "completion": 4, "calls": 5, "errors": 0,
    }
