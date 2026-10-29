"""插件基类：装饰器 API 与运行期注入的上下文。

插件模块通过全局变量 `plugin = BotPlugin(...)` 暴露自身，再用
`@plugin.command` / `@plugin.on_message` / `@plugin.tool` 注册处理函数。
"""
from __future__ import annotations

from typing import Awaitable, Callable

from botheart.core.bus import EVENT_MESSAGE_SENT
from botheart.guardrails import GuardrailBlocked, get_guardrails
from botheart.schemas.memory import MemoryEntry, MemoryKind
from botheart.schemas.message import ChatChannel, ChatMessage, text_segment


class PluginContext:
    """运行期注入给插件的环境。

    由 main 通过 ctx_builder 构造；loader 每次分发消息前重建，
    并额外注入 commands（全部命令元数据）与 is_owner_fn（拥有者判断）。
    """
    def __init__(
        self,
        bus,
        db,
        llm,
        adapters,
        memory_store,
        orchestrator=None,
        approval=None,
        consolidator=None,
        scheduler=None,
        tasks=None,
    ) -> None:
        self.bus = bus
        self.db = db
        self.llm = llm
        self.guardrails = get_guardrails()
        self.adapters = adapters  # AdapterRegistry 或 None
        self.memory_store = memory_store  # MemoryStore 或 None
        self.orchestrator = orchestrator
        self.approval = approval  # ApprovalService 或 None
        self.consolidator = consolidator  # MemoryConsolidator 或 None（/梦境 手动固化用）
        self.scheduler = scheduler  # SchedulerService（定时提醒）
        self.tasks = tasks  # TaskStore（任务板）
        # 由 PluginLoader 注入：
        self.commands: list[Command] = []  # 全部插件的 Command 元数据（help 插件使用）
        self.is_owner_fn: Callable[[ChatMessage], Awaitable[bool]] | None = None
        self.person_id_of: Callable[[ChatMessage], Awaitable[str]] | None = None
        # 当前触发消息（仅 LLM 工具调用时由 invoke_tool 注入；命令/规则走参数传 msg）
        self.msg: ChatMessage | None = None
    async def send_text(self, channel: ChatChannel, text: str) -> None:
        """经适配器发送一条文本消息。"""
        if self.adapters is None:
            return
        adapter = self.adapters.get(channel.platform)
        if adapter is None:
            return
        await adapter.send(channel, [text_segment(text)])
        if self.bus:
            await self.bus.emit(EVENT_MESSAGE_SENT, {"channel": channel.key(), "text": text})

    async def reply(self, msg: ChatMessage, text: str) -> None:
        """回复当前会话（同一通道）。"""
        await self.send_text(msg.channel, text)

    async def memory_add(self, person_id: str, content: str, kind: str = "core") -> None:
        """写入一条记忆（经由 MemoryStore，写失败不阻断回复）。"""
        if self.memory_store is None:
            return
        entry = MemoryEntry(
            person_id=person_id,
            kind=MemoryKind(kind) if isinstance(kind, str) else kind,
            content=content,
        )
        try:
            await self.memory_store.add(entry)
        except GuardrailBlocked:
            raise
        except Exception:
            # 记忆写失败不应影响消息回复
            pass

    async def is_owner(self, msg: ChatMessage) -> bool:
        """判断消息发送者是否为拥有者（走 loader 注入的判断函数）。"""
        if self.is_owner_fn is None:
            return False
        return bool(await self.is_owner_fn(msg))


class StopProcessing(Exception):
    """抛出此异常让消息处理链立即停止（该消息视为已消费）。"""


class Command:
    """一条斜杠命令的元数据。"""

    def __init__(self, name, aliases, description, permission, fn):
        self.name = name
        self.aliases = tuple(aliases or ())
        self.description = description
        self.permission = permission  # "any" 或 "owner"
        self.fn = fn


class Rule:
    """一条消息规则（on_message 注册）。"""

    def __init__(self, pattern, priority, fn):
        self.pattern = pattern  # None = 匹配所有消息
        self.priority = priority
        self.fn = fn


class Tool:
    """一个 LLM 工具（function calling）的元数据。"""

    def __init__(self, name, description, parameters, fn, sensitive=False):
        self.name = name
        self.description = description
        self.parameters = parameters or {"type": "object", "properties": {}}
        self.fn = fn
        # 敏感工具：LLM 调用时不直接执行，需拥有者审批
        self.sensitive = sensitive


class BotPlugin:
    """插件基类：通过装饰器注册命令、规则、工具与生命周期钩子。"""

    def __init__(self, name, description="", version="1.0", author=""):
        self.name = name
        self.description = description
        self.version = version
        self.author = author
        self.commands: list[Command] = []
        self.rules: list[Rule] = []
        self.tools: list[Tool] = []
        self._setup = None
        self._teardown = None

    def command(self, name, aliases=(), description="", permission="any"):
        """注册斜杠命令：fn: async (ctx, msg: ChatMessage, args: str) -> str | None。"""

        def _deco(fn):
            self.commands.append(Command(name, aliases, description, permission, fn))
            return fn

        return _deco

    def on_message(self, pattern=None, priority=0):
        """注册消息规则：fn: async (ctx, msg) -> str | None（返回 str = 发送并停止）。"""

        def _deco(fn):
            self.rules.append(Rule(pattern, priority, fn))
            return fn

        return _deco

    def tool(self, name, description="", parameters=None, sensitive=False):
        """注册 LLM 工具：fn: async (ctx, **kwargs) -> str。sensitive=True 时需审批。"""

        def _deco(fn):
            self.tools.append(Tool(name, description, parameters, fn, sensitive=sensitive))
            return fn

        return _deco

    def setup(self, fn):
        """注册加载/启用时的生命周期钩子：fn: async (ctx)。"""
        self._setup = fn
        return fn

    def teardown(self, fn):
        """注册卸载/禁用时的生命周期钩子：fn: async (ctx)。"""
        self._teardown = fn
        return fn
