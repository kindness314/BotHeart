"""当前会话的续接工作和方法索引；验证由编排器独立执行。"""
from __future__ import annotations

import json
import time

from botheart.guardrails import GuardrailBlocked
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChannelType, Platform

plugin = BotPlugin(name="workbench", description="工作续接、情绪轻承诺回访与可验证的方法库", version="1.1", author="BotHeart")
CARE_PREFIX = "[轻回访] "
_MAX_ACTIVE_CARE_THREADS = 3


async def _list_open_care_threads(bench, person_id: str, channel_key: str) -> list[dict]:
    """直接按轻回访前缀全量查询开放中的轻回访，避免被普通工作事项的 limit=30 截断。"""
    rows = await bench._rows("thread", person_id, channel_key)
    results: list[dict] = []
    for row in rows:
        if row.get("deleted") or row.get("status") != "open":
            continue
        if not str(row.get("title") or "").startswith(CARE_PREFIX):
            continue
        if not await bench._visible(row, person_id, channel_key):
            continue
        results.append(row)
    return results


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
            if (
                ctx.msg is None
                or getattr(ctx.msg, "is_self", False)
                or ctx.msg.channel.channel_type != ChannelType.PRIVATE
                or not await ctx.is_owner(ctx.msg)
            ):
                raise ValueError("主动联系目前只允许在拥有者私聊登记")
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


@plugin.tool(
    "care_thread",
    description=(
        "登记、查看或关闭针对拥有者的情绪/近况轻承诺回访（Care Thread）。"
        "当拥有者提到近期重要或令人牵挂的事（如考试、答辩、面试、生病、赶工截止），"
        "且适合在几小时或一两天后自然关心一句近况时调用 create；事后聊完或对方已说明结果时调用 close。"
        "不要为了小事频繁登记，同时最多保留 3 条进行中的轻回访。"
    ),
    parameters={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": ["create", "list", "close"]},
            "topic": {"type": "string", "description": "简短主题，例如「明天下午答辩」「感冒恢复」"},
            "context": {"type": "string", "description": "对方提到的真实背景（禁止脑补）"},
            "follow_up_hours": {"type": "number", "minimum": 1, "maximum": 168,
                                "description": "多少小时后适合自然回访，默认 24"},
            "thread_id": {"type": "string", "description": "close 时要关闭的回访 ID"},
            "outcome": {"type": "string", "description": "close 时简短记录结果"},
        },
        "required": ["action"],
    },
)
async def care_thread(
    ctx: PluginContext,
    action: str,
    topic: str = "",
    context: str = "",
    follow_up_hours: float = 24.0,
    thread_id: str = "",
    outcome: str = "",
) -> str:
    try:
        bench, person_id, channel_key = await _context(ctx)
        if (
            ctx.msg is None
            or getattr(ctx.msg, "is_self", False)
            or ctx.msg.channel.channel_type != ChannelType.PRIVATE
            or not await ctx.is_owner(ctx.msg)
        ):
            raise ValueError("情绪轻承诺回访仅限拥有者私聊使用")
        # 伴侣 App 登记的轻回访路由到关联的 QQ 私聊，使主动联系能够准时送达
        if ctx.msg.platform == Platform.COMPANION and ctx.msg.paired_qq is not None:
            channel_key = ctx.msg.paired_qq.key()

        if action == "list":
            care_items = await _list_open_care_threads(bench, person_id, channel_key)
            return _json({"care_threads": care_items})

        if action == "create":
            clean_topic = topic.strip()[:60]
            clean_ctx = context.strip()[:240]
            if not clean_topic:
                raise ValueError("请提供具体的回访主题")
            hours = max(1.0, min(168.0, float(follow_up_hours)))
            # 在同一个数据库写事务中完成共享可见范围查询、主题去重、上限校验与写入，消除跨绑定通道并发绕过（R3-11）
            async with bench.db.transaction():
                care_items = await _list_open_care_threads(bench, person_id, channel_key)
                full_title = CARE_PREFIX + clean_topic
                for existing in care_items:
                    if existing.get("title") == full_title:
                        updated = await bench.update_thread(
                            person_id, channel_key, existing["id"], existing["revision"],
                            progress=clean_ctx or existing.get("progress", ""),
                            reason=f"轻承诺回访：{clean_topic}" + (f"（{clean_ctx}）" if clean_ctx else ""),
                            due_at=time.time() + hours * 3600.0,
                            contact_requested=True,
                        )
                        return _json({"deduplicated": True, "thread": updated})
                if len(care_items) >= _MAX_ACTIVE_CARE_THREADS:
                    raise ValueError(f"当前已有 {_MAX_ACTIVE_CARE_THREADS} 条进行中的轻回访，请先关闭已结束的再新增")
                created = await bench.create_thread(
                    person_id,
                    channel_key,
                    title=full_title,
                    progress=clean_ctx,
                    reason=f"轻承诺回访：{clean_topic}" + (f"（{clean_ctx}）" if clean_ctx else ""),
                    due_at=time.time() + hours * 3600.0,
                    contact_requested=True,
                )
                return _json({"created": True, "thread": created})

        if action == "close":
            if not thread_id.strip():
                raise ValueError("关闭轻回访需要提供 thread_id")
            current = await bench.read_thread(person_id, channel_key, thread_id.strip())
            if not str(current.get("title") or "").startswith(CARE_PREFIX):
                raise ValueError("该编号属于普通工作事项，请改用 workbench 工具管理，不可通过 care_thread 关闭")
            if current.get("status") != "open":
                raise ValueError("该轻回访已经结束，无需重复关闭")
            updated = await bench.update_thread(
                person_id,
                channel_key,
                current["id"],
                current["revision"],
                status="done",
                progress=(outcome.strip() or current.get("progress") or "已完成回访")[:240],
                contact_requested=False,
            )
            return _json({"closed": True, "thread": updated})

        raise ValueError("action 必须是 create、list 或 close")
    except GuardrailBlocked:
        raise
    except ValueError as exc:
        return _json({"error": f"轻承诺回访未完成：{exc}"})
    except Exception:
        return _json({"error": "轻承诺回访执行失败，请稍后重试"})
