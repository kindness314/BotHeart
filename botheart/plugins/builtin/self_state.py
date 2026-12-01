"""查询本会话的运行状态和本轮实际载入的上下文。"""
import json

from botheart.agent.self_state import snapshot
from botheart.plugins.base import BotPlugin, PluginContext

plugin = BotPlugin(name="self_state", description="感知自己的实际运行状态")


@plugin.tool("self_state", description="查询本轮运行状态，或用 action=capabilities 查询本会话的插件能力和斜杠命令。",
             parameters={"type": "object", "properties": {
                 "action": {"type": "string", "enum": ["status", "capabilities"], "default": "status"},
             }, "additionalProperties": False})
async def _self_state(ctx: PluginContext, action: str = "status") -> str:
    if ctx.msg is None or ctx.orchestrator is None:
        return json.dumps({"error": "缺少可信的当前会话"}, ensure_ascii=False)
    if action == "capabilities":
        rows = await ctx.orchestrator.plugins.model_capabilities(ctx.msg)
        return json.dumps({"plugins": rows}, ensure_ascii=False)
    if action != "status":
        return json.dumps({"error": "未知状态查询方式"}, ensure_ascii=False)
    person = await ctx.orchestrator.identity.resolve(ctx.msg.platform, ctx.msg.sender_id, ctx.msg.sender_name)
    result = await snapshot(ctx.orchestrator, person.id, ctx.msg.channel.key())
    result["external_api_paused"] = ctx.guardrails.snapshot()["paused"]
    return json.dumps(result, ensure_ascii=False)
