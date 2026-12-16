"""插件基类：装饰器 API 与运行期注入的上下文。

插件模块通过全局变量 `plugin = BotPlugin(...)` 暴露自身，再用
`@plugin.command` / `@plugin.on_message` / `@plugin.tool` 注册处理函数。
"""
from __future__ import annotations

from typing import Awaitable, Callable

from botheart.core.bus import EVENT_MESSAGE_SENT
from botheart.core.outbound_history import record_feature_message
from botheart.guardrails import GuardrailBlocked, get_guardrails
from botheart.schemas.memory import MemoryEntry, MemoryKind
from botheart.memory.experience import redact_secrets
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, Segment, SegmentType, text_segment


async def is_owner_private_or_paired(
    ctx: PluginContext | None,
    msg: ChatMessage,
    owner_channel_key: str,
) -> bool:
    """严格核验当前消息来自指定拥有者私聊，或来自已配对到该拥有者通道的伴侣 App 私聊。"""
    owner_key = (owner_channel_key or "").strip()
    channel = msg.channel
    if (
        ctx is None
        or ctx.msg is not msg
        or msg.is_self
        or msg.trigger != "message"
        or msg.platform != channel.platform
        or channel.channel_type != ChannelType.PRIVATE
        or not owner_key
    ):
        return False
    channel_matches = channel.key() == owner_key or (
        msg.platform == Platform.COMPANION
        and msg.paired_qq is not None
        and msg.paired_qq.key() == owner_key
    )
    if not channel_matches:
        return False
    expected_sender = (
        "console_user"
        if (msg.platform == Platform.CONSOLE and channel.channel_id == "console")
        else channel.channel_id
    )
    return bool(msg.sender_id and msg.sender_id == expected_sender and await ctx.is_owner(msg))


class PluginSendError(RuntimeError):
    """The adapter did not confirm delivery of a private plugin reply."""


class PluginContext:
    """运行期注入给插件的环境。

    由 main 通过 ctx_builder 构造；loader 按插件与调用复制并绑定，
    注入当前会话可用的 commands、身份解析与发送权限检查。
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
        send_permission: Callable[[ChatChannel], bool] | None = None,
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
        self.send_permission = send_permission
        # 由 PluginLoader 注入：
        self.commands: list[Command] = []  # 当前会话可用的命令（help 插件使用）
        self.is_owner_fn: Callable[[ChatMessage], Awaitable[bool]] | None = None
        self.person_id_of: Callable[[ChatMessage], Awaitable[str]] | None = None
        # 当前真实触发消息；仅携带审批来源会话时保持 None。
        self.msg: ChatMessage | None = None
        self._reply_sent = False
        self._private_response_sent = False

    async def send_text(self, channel: ChatChannel, text: str, *, record_history: bool = True) -> None:
        """经适配器发送文本；插件策略按实际目标会话复核，拒绝时抛 PermissionError。"""
        if self.send_permission is not None and not self.send_permission(channel):
            raise PermissionError(f"插件在当前会话不可用：{channel.key()}")
        if self.adapters is None:
            raise PluginSendError(f"平台适配器管理器未就绪：{channel.platform.value}")
        adapter = self.adapters.get(channel.platform)
        if adapter is None:
            raise PluginSendError(f"目标平台适配器未注册或已停用：{channel.platform.value}")
        segments = []
        if (channel.channel_type == ChannelType.GROUP and self.msg is not None
                and not self._reply_sent and self.msg.channel.key() == channel.key() and self.msg.msg_id):
            segments.append(Segment(type=SegmentType.REPLY, data={"id": self.msg.msg_id}))
        segments.append(text_segment(text))
        response = await adapter.send(channel, segments)
        if not record_history:
            if not getattr(response, "segments", None):
                raise PluginSendError("插件消息没有取得确认正文")
            self._private_response_sent = True
            return
        # 此处只记录插件真正通过适配器发出的消息；编排器直发回复不经过这里。
        history_segments = list(getattr(response, "segments", []))
        confirmed = "".join(s.data.get("text", "") for s in history_segments if s.type == SegmentType.TEXT)
        if not confirmed:
            raise PluginSendError("插件消息未送达或未取得确认正文")
        if self.msg is not None and self.msg.channel.key() == channel.key():
            target = {"id": self.msg.msg_id, "sender_id": self.msg.sender_id, "sender_name": self.msg.sender_name}
            history_segments = [s for s in history_segments if s.type != SegmentType.REPLY]
            history_segments.insert(0, Segment(type=SegmentType.REPLY, data=target))
        if self.db is not None:
            await record_feature_message(self.db, channel, confirmed, history_segments,
                                         str(getattr(response, 'group_msg_id', '') or ''), origin='plugin')
        if segments[0].type == SegmentType.REPLY:
            self._reply_sent = True
        if self.bus:
            await self.bus.emit(EVENT_MESSAGE_SENT, {"channel": channel.key(), "text": redact_secrets(confirmed)})

    async def reply(self, msg: ChatMessage, text: str, *, record_history: bool = True) -> None:
        """回复当前会话，私密业务结果可不写入聊天历史。"""
        await self.send_text(msg.channel, text, record_history=record_history)

    async def memory_add(
        self,
        person_id: str,
        content: str,
        kind: str = "core",
        source_channel: str = "",
        *,
        source_message_id: str = "",
        source_type: str = "",
    ) -> bool:
        """写入一条记忆（经由 MemoryStore，返回是否写入成功；GuardrailBlocked 照常上抛）。

        source_channel 记录来源通道，供群聊召回/命令按来源收紧；为空的旧写入仍按
        来源不明处理，不默认当公开内容。
        """
        if self.memory_store is None:
            return False
        entry = MemoryEntry(
            person_id=person_id,
            kind=MemoryKind(kind) if isinstance(kind, str) else kind,
            content=content,
            source_channel=source_channel,
            source_message_id=source_message_id,
            source_type=source_type,
        )
        try:
            await self.memory_store.add(entry)
            return True
        except GuardrailBlocked:
            raise
        except Exception:
            return False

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
        self._name = name
        self.description = description
        self.version = version
        self.author = author
        self.commands: list[Command] = []
        self.rules: list[Rule] = []
        self.tools: list[Tool] = []
        self._setup = None
        self._teardown = None

    @property
    def name(self) -> str:
        return self._name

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
