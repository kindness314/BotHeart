"""借鉴功能测试：whoami/dream 插件、记忆证据链接、压缩归档。"""
from botheart.adapters.base import Adapter, AdapterRegistry
from botheart.core.bus import EventBus
from botheart.memory import MemoryConsolidator, MemoryRecallService, MemoryStore
from botheart.plugins import PluginContext, PluginLoader
from botheart.schemas.memory import MemoryEntry, MemoryKind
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
