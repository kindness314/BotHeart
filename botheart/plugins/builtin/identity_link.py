"""私聊身份关联命令。关联码只在申请人的私聊返回。"""
from botheart.identity.companion import CompanionDevices
from botheart.identity.linking import IdentityLinkService
from botheart.plugins.base import BotPlugin, PluginContext, StopProcessing
from botheart.schemas.message import ChannelType, ChatMessage

plugin = BotPlugin(name="identity_link", description="验证并关联自己的跨平台身份", version="1.0", author="BotHeart")


async def _context(ctx: PluginContext, msg: ChatMessage):
    current = ctx.msg if ctx.msg is not None else msg
    if (current.channel.channel_type != ChannelType.PRIVATE
            or current.platform != current.channel.platform
            or (current.platform.value != "console" and current.sender_id != current.channel.channel_id)):
        raise ValueError("身份关联只能在本人私聊中操作。")
    if (current.channel.key() != msg.channel.key()
            or current.sender_id != msg.sender_id or current.platform != msg.platform):
        raise ValueError("当前消息与私聊身份不匹配。")
    if ctx.person_id_of is not None:
        person_id = await ctx.person_id_of(current)
    else:
        identity = getattr(getattr(ctx, "orchestrator", None), "identity", None)
        if identity is None:
            raise ValueError("身份服务暂不可用。")
        person = await identity.resolve(current.platform, current.sender_id, current.sender_name)
        person_id = person.id
    service = IdentityLinkService(ctx.db)
    await service.initialize()
    return service, person_id, current.channel.key()


@plugin.command("关联身份", description="在旧账号私聊申请十分钟有效的一次性关联码")
async def _request(ctx: PluginContext, msg: ChatMessage, args: str) -> None:
    try:
        service, person_id, channel_key = await _context(ctx, msg)
        token = await service.request(person_id, channel_key)
    except ValueError as exc:
        await ctx.reply(msg, str(exc))
        raise StopProcessing from None
    await ctx.reply(
        msg,
        f"请在你自己的新账号私聊发送：/确认关联 {token}\n关联码十分钟内有效且只能使用一次，请勿转发给他人。",
        record_history=False,
    )
    raise StopProcessing


@plugin.command("确认关联", description="在新账号私聊使用关联码：/确认关联 <关联码>")
async def _confirm(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    try:
        service, person_id, channel_key = await _context(ctx, msg)
        if not args.strip() or len(args.split()) != 1:
            return "请在新账号私聊发送：/确认关联 <关联码>"
        await service.confirm(person_id, channel_key, args.strip())
    except ValueError as exc:
        return str(exc)
    return "身份关联成功。原人物与历史记录保留，已验证身份可在私聊中共享记忆。"


@plugin.command("解除关联", description="在本人私聊解除当前身份的全部直接关联，保留历史记录")
async def _unlink(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    try:
        service, person_id, channel_key = await _context(ctx, msg)
        count = await service.unlink(person_id, channel_key)
    except ValueError as exc:
        return str(exc)
    return f"已解除当前身份的 {count} 项直接关联，人物和历史记录均保留。"


@plugin.command("配对手机", description="申请 BotHeart 安卓客户端的一次性配对码", permission="owner")
async def _pair_phone(ctx: PluginContext, msg: ChatMessage, args: str) -> None:
    if (ctx.msg is not msg or msg.is_self or msg.trigger != "message"
            or msg.channel.channel_type != ChannelType.PRIVATE
            or msg.platform != msg.channel.platform or msg.platform.value not in {'qq', 'qqbot'}
            or msg.sender_id != msg.channel.channel_id or not await ctx.is_owner(msg)):
        await ctx.reply(msg, "请在本人 QQ 私聊申请配对码。")
        return
    try:
        code = await CompanionDevices(ctx.db).issue(msg.platform.value, msg.sender_id)
    except ValueError as exc:
        await ctx.reply(msg, str(exc))
        return
    await ctx.reply(msg, f"在 BotHeart 安卓 App 输入配对码：\n{code}\n十分钟内有效，仅可使用一次。",
                    record_history=False)
    raise StopProcessing


@plugin.command("撤销手机配对", description="撤销由当前 QQ 私聊配对的全部设备", permission="owner")
async def _revoke_phone(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    if (ctx.msg is not msg or msg.is_self or msg.trigger != "message"
            or msg.channel.channel_type != ChannelType.PRIVATE
            or msg.platform != msg.channel.platform or msg.platform.value not in {'qq', 'qqbot'}
            or msg.sender_id != msg.channel.channel_id or not await ctx.is_owner(msg)):
        return "请在本人 QQ 私聊撤销手机配对。"
    count = await CompanionDevices(ctx.db).revoke_from_qq(msg.platform.value, msg.sender_id)
    return f"已撤销 {count} 台设备的访问权限，聊天记录保留。"
