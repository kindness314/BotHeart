"""心可以主动查原话、读邻近上下文并写下可修订的过去想法。"""
from __future__ import annotations

import json

from botheart.plugins.base import BotPlugin, PluginContext

plugin = BotPlugin(name="self_memory", description="检索原话和经历，记录、修订心自己的笔记")


def _json(**values) -> str:
    return json.dumps(values, ensure_ascii=False)


@plugin.tool(
    "self_memory",
    description=("用户请记住已经给出的事实或约定时，用 write 保存并引用原话。"
                 "有本轮已保存来源 ID 时直接传 source_ids；缺证据需先查原话，再完成写入。"
                 "用户问以前说过什么时再读历史：recent 按时间读取当前私聊最近七天原话，"
                 "search 按关键词查找可见原话、经历或笔记，read 按 ID 读原文。"
                 "revise 携带原 revision 修订，list 查看有效笔记。事实与纠正需引用有效的非助手来源。"),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["recent", "search", "read", "write", "revise", "list"]},
            "query": {"type": "string", "description": "search 的字面关键词，最多 200 字"},
            "id": {"type": "string", "description": "read/revise 的 message:id、experience:id 或 note:id"},
            "kind": {"type": "string", "enum": ["thought", "fact", "plan", "question", "correction"]},
            "content": {"type": "string", "description": "write/revise 的完整笔记正文，最多 4000 字"},
            "source_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 30,
                           "description": "message:id 或 experience:id；revise 省略保留来源，可用新的有效来源修正，不能清空已有来源"},
            "revision": {"type": "integer", "minimum": 1, "description": "revise 必须传读取到的版本，冲突会拒绝"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            "neighbors": {"type": "integer", "minimum": 0, "maximum": 5,
                          "description": "read 原话前后各几条，仅原始通道内，默认各 2 条"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
)
async def _self_memory(
    ctx: PluginContext, action: str = "", query: str = "", id: str = "", kind: str = "",
    content: str = "", source_ids: list[str] | None = None, revision: int | None = None,
    limit: int = 10, neighbors: int = 2,
) -> str:
    orch = getattr(ctx, "orchestrator", None)
    service = getattr(orch, "autobiography", None)
    identity = getattr(orch, "identity", None)
    msg = getattr(ctx, "msg", None)
    if service is None or identity is None:
        return _json(ok=False, error="自主记忆服务不可用")
    if msg is None:
        return _json(ok=False, error="缺少当前消息，无法确定记忆可见范围")
    if action not in {"recent", "search", "read", "write", "revise", "list"}:
        return _json(ok=False, error="action 必须是 recent、search、read、write、revise 或 list")
    try:
        person = await identity.resolve(msg.platform, msg.sender_id, msg.sender_name)
        channel_key = msg.channel.key()
        if action == "recent":
            return _json(ok=True, records=await service.recent(person.id, channel_key, limit))
        if action == "search":
            return _json(ok=True, records=await service.search(person.id, channel_key, query, limit))
        if action == "read":
            return _json(ok=True, **await service.read(person.id, channel_key, id, neighbors))
        if action == "list":
            return _json(ok=True, records=await service.list(person.id, channel_key, limit, kind))
        if action == "write":
            record = await service.write(person.id, channel_key, kind, content, source_ids)
        else:
            record = await service.revise(person.id, channel_key, id, content, source_ids,
                                          expected_revision=revision, kind=kind or None)
        return _json(ok=True, record=record, message="已持久保存上述版本及来源，作为心过去的笔记。")
    except ValueError as exc:
        return _json(ok=False, error=str(exc))
    except Exception as exc:
        # 不把异常正文（可能包含数据库内容或连接配置）带回模型。
        return _json(ok=False, error=f"读取或保存记忆失败：{type(exc).__name__}")
