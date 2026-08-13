"""插件系统测试：命令分发、help、计算器、工具调用容错。"""
from botheart.adapters.base import Adapter, AdapterRegistry
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.core.llm import LLMClient
from botheart.memory import MemoryStore, VectorStore
from botheart.plugins import PluginContext, PluginLoader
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


async def make_loader(db):
    bus = EventBus()
    adapters = AdapterRegistry()
    cap = CapturingAdapter(bus)
    adapters.register(cap)
    store = MemoryStore(db, VectorStore("t", "http://127.0.0.1:1", lambda texts: None))

    def ctx_builder():
        return PluginContext(
            bus=bus, db=db, llm=LLMClient("", "", mock=True),
            adapters=adapters, memory_store=store,
        )

    loader = PluginLoader(db, ctx_builder)
    await loader.load_all()
    return loader, cap


async def test_dice_command(db):
    loader, cap = await make_loader(db)
    consumed = await loader.dispatch_message(make_msg("/roll 20"))
    assert consumed
    assert cap.sent, "dice 应产生回复"
    import re

    assert re.search(r"\d+", cap.sent[-1]), f"dice 回复应含数字: {cap.sent[-1]}"


async def test_calc_command(db):
    loader, cap = await make_loader(db)
    consumed = await loader.dispatch_message(make_msg("/calc 1+2*3"))
    assert consumed
    assert any("7" in s for s in cap.sent)


async def test_calc_rejects_code_injection(db):
    loader, cap = await make_loader(db)
    consumed = await loader.dispatch_message(make_msg("/calc __import__('os').system('echo hacked')"))
    assert consumed
    joined = " ".join(cap.sent)
    assert "hacked" not in joined


async def test_help_lists_commands(db):
    loader, cap = await make_loader(db)
    consumed = await loader.dispatch_message(make_msg("/help"))
    assert consumed
    assert any("roll" in s.lower() or "calc" in s.lower() for s in cap.sent)


async def test_unknown_command_falls_through(db):
    loader, cap = await make_loader(db)
    consumed = await loader.dispatch_message(make_msg("/不存在的命令xyz"))
    assert not consumed


async def test_invoke_unknown_tool_returns_error(db):
    loader, _ = await make_loader(db)
    result = await loader.invoke_tool("no_such_tool", "{}")
    assert isinstance(result, str) and result


async def test_plugins_listing(db):
    loader, _ = await make_loader(db)
    plugins = loader.list_plugins()
    names = [p["name"] for p in plugins]
    assert any("dice" in n.lower() for n in names), f"内置插件应包含 dice，实际: {names}"
