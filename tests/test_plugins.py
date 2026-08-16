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

async def test_remember_uses_person_id(db):
    """/记住 写入的记忆归属内部 person_id，而非平台 sender_id（否则召回/画像不可见）。"""
    loader, cap = await make_loader(db)
    # 建立绑定：console:u1 → person p1
    from botheart.identity import IdentityResolver

    identity = IdentityResolver(db)
    person = await identity.resolve(Platform.CONSOLE, "u1", "小明")
    await loader.dispatch_message(make_msg("/记住 我养了一只叫年糕的猫"))
    assert any("记住" in s or "年糕" in s for s in cap.sent)
    rows = await db.query("SELECT person_id, kind FROM memories WHERE content LIKE '%年糕%'")
    assert len(rows) == 1
    assert rows[0]["person_id"] == person.id, "记忆必须归属内部 person_id"
    assert rows[0]["kind"] == "core"


async def test_notes_lists_by_person_id(db):
    """/note 与 /notes 使用同一 person_id 维度（写入后能列出）。"""
    loader, cap = await make_loader(db)
    from botheart.identity import IdentityResolver

    identity = IdentityResolver(db)
    person = await identity.resolve(Platform.CONSOLE, "u1", "小明")
    await loader.dispatch_message(make_msg("/note 明天交周报"))
    await loader.dispatch_message(make_msg("/notes"))
    joined = "\n".join(cap.sent)
    assert "周报" in joined
    rows = await db.query("SELECT person_id FROM memories WHERE content LIKE '%周报%'")
    assert rows and rows[0]["person_id"] == person.id

async def test_plugin_events_emitted_when_ctx_builder_late(db):
    """main 构造时 ctx_builder=None 后赋值：事件总线惰性获取，插件加载事件仍发出。"""
    from botheart.core.bus import EVENT_PLUGIN_LOADED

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

    # 模拟 main 装配顺序：先以 None 构造，再赋值 ctx_builder
    loader = PluginLoader(db, None)
    loader.ctx_builder = ctx_builder
    got: list[str] = []
    bus.subscribe(EVENT_PLUGIN_LOADED, lambda name: got.append(name))
    await loader.load_all()
    assert got, "插件加载事件应被广播（惰性获取总线后）"
    assert "dice" in got or any("dice" in g for g in got)

async def test_calc_rejects_huge_power(db):
    """幂运算指数过大会被拒绝（防 9**9**9 耗尽 CPU）。"""
    loader, cap = await make_loader(db)
    await loader.dispatch_message(make_msg("/calc 9**9**9"))
    joined = "\n".join(cap.sent)
    assert "没法算" in joined or "超出" in joined or "过大" in joined


async def test_calc_rejects_huge_result(db):
    """结果超上限被拒绝（防大整数运算卡死）。"""
    loader, cap = await make_loader(db)
    await loader.dispatch_message(make_msg("/calc 999999999999999999*999999999999999999"))
    joined = "\n".join(cap.sent)
    assert "没法算" in joined or "超出" in joined or "过大" in joined
