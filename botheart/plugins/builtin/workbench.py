"""当前会话的续接工作和方法索引；验证由编排器独立执行。"""
from __future__ import annotations

import json

from botheart.guardrails import GuardrailBlocked
from botheart.plugins.base import BotPlugin, PluginContext

plugin = BotPlugin(name="workbench", description="工作续接与可验证的方法库", version="1.0", author="BotHeart")


async def _context(ctx: PluginContext):
    msg = getattr(ctx, "msg", None)
    orchestrator = getattr(ctx, "orchestrator", None)
    bench = getattr(orchestrator, "workbench", None)
    identity = getattr(ctx, "identity", None) or getattr(orchestrator, "identity", None)
    if msg is None or identity is None:
        raise ValueError("无法确定当前会话及身份")
    if bench is None:
        raise ValueError("工作续接服务尚未启用")
    person = await identity.resolve(msg.platform, msg.sender_id, msg.sender_name)
    return bench, person.id, msg.channel.key()


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False)


@plugin.tool(
    "workbench",
    description="管理当前会话的持续工作。create/list/read/update/history/delete；状态 open/blocked/done/cancelled。修改必须带最新 revision；主动联系只向拥有者登记，发送仍受实际权限和回执约束。",
    parameters={
        "type": "object", "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": ["list", "read", "create", "update", "history", "delete"]},
            "thread_id": {"type": "string"}, "revision": {"type": "integer"},
            "title": {"type": "string"}, "progress": {"type": "string"},
            "reason": {"type": "string", "description": "主动联系的具体理由"},
            "status": {"type": "string", "enum": ["open", "blocked", "done", "cancelled"]},
            "due_at": {"type": ["number", "null"], "description": "Unix 时间；null 清除到期时间"},
            "contact_requested": {"type": "boolean"},
            "source_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 30},
        }, "required": ["action"],
    },
)
async def workbench(ctx: PluginContext, action: str, thread_id: str = "", revision: int = 0,
                    title: str | None = None, progress: str | None = None, reason: str | None = None,
                    status: str | None = None, due_at: float | None | str = "unset",
                    contact_requested: bool | None = None, source_ids: list[str] | None = None) -> str:
    try:
        bench, person_id, channel_key = await _context(ctx)
        if contact_requested:
            if not await ctx.is_owner(ctx.msg):
                raise ValueError("主动联系目前只允许向拥有者登记")
        if action == "list":
            return _json(await bench.list_threads(person_id, channel_key, status=status or ""))
        if action == "read":
            return _json(await bench.read_thread(person_id, channel_key, thread_id))
        if action == "history":
            return _json(await bench.thread_history(person_id, channel_key, thread_id))
        if action == "delete":
            return _json(await bench.delete_thread(person_id, channel_key, thread_id, revision))
        fields = {key: value for key, value in dict(title=title, progress=progress, reason=reason,
                  status=status, contact_requested=contact_requested, source_ids=source_ids).items() if value is not None}
        if due_at != "unset":
            fields["due_at"] = due_at
        if action == "create":
            fields.setdefault("title", "")
            return _json(await bench.create_thread(person_id, channel_key, **fields))
        if action == "update":
            return _json(await bench.update_thread(person_id, channel_key, thread_id, revision, **fields))
        raise ValueError("未知工作操作")
    except GuardrailBlocked:
        raise
    except ValueError as exc:
        return _json({"error": f"工作续接未完成：{exc}"})
    except Exception:
        return _json({"error": "工作续接执行失败，请稍后重试"})


@plugin.tool(
    "work_skills",
    description="按需读取或修订工作方法，方法与人格分开。list/read/propose/revise/history/validate；候选不等于已学会。validate 只请求编排器独立核验，必须引用实际成功的工具经历，不接受自报验证通过。技能内容只保存和读取，不自动执行。",
    parameters={
        "type": "object", "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": ["list", "read", "propose", "revise", "validate", "history"]},
            "skill_id": {"type": "string"}, "revision": {"type": "integer"},
            "name": {"type": "string"}, "description": {"type": "string"},
            "procedure": {"type": "string"}, "pitfalls": {"type": "string"},
            "verification": {"type": "string", "description": "可实际检查的验收方法，保存文字不会使验证通过"},
            "source_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 30},
            "evidence_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 30,
                             "description": "实际发生的可见工具经历 experience:id；独立检查会读取原结果"},
        }, "required": ["action"],
    },
)
async def work_skills(ctx: PluginContext, action: str, skill_id: str = "", revision: int = 0,
                      name: str | None = None, description: str | None = None, procedure: str | None = None,
                      pitfalls: str | None = None, verification: str | None = None,
                      source_ids: list[str] | None = None, evidence_ids: list[str] | None = None) -> str:
    try:
        bench, person_id, channel_key = await _context(ctx)
        if action == "list":
            return _json(await bench.list_skills(person_id, channel_key))
        if action == "read":
            return _json(await bench.read_skill(person_id, channel_key, skill_id))
        if action == "history":
            return _json(await bench.skill_history(person_id, channel_key, skill_id))
        if action == "validate":
            validator = getattr(ctx.orchestrator, "validate_work_skill", None)
            if validator is None:
                raise ValueError("独立验证服务尚未启用；方法保留为候选")
            result = await validator(person_id, channel_key, skill_id, revision, evidence_ids or [])
            return _json(result)
        fields = {key: value for key, value in dict(name=name, description=description, procedure=procedure,
                  pitfalls=pitfalls, verification=verification, source_ids=source_ids).items() if value is not None}
        if action == "propose":
            for field in ("name", "description", "procedure", "verification"):
                fields.setdefault(field, "")
            return _json(await bench.propose(person_id, channel_key, **fields))
        if action == "revise":
            return _json(await bench.revise(person_id, channel_key, skill_id, revision, **fields))
        raise ValueError("未知方法操作")
    except GuardrailBlocked:
        raise
    except ValueError as exc:
        return _json({"error": f"方法操作未完成：{exc}"})
