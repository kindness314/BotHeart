"""供心查询的实际运行状态；不推断主观感受或未执行的动作。"""
from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime

from botheart.config import settings
from botheart.memory.scope import related_person_ids, visible_channels
from botheart.guardrails import get_guardrails
from botheart.schemas.message import Platform
from botheart.memory.experience import valid_experience_sql

CURRENT_TURN: ContextVar[dict | None] = ContextVar("botheart_current_turn", default=None)


async def snapshot(orch, person_id: str, channel_key: str, *, workbench_snapshot: dict | None = None) -> dict:
    channels = await visible_channels(orch.db, person_id, channel_key)
    marks = ",".join("?" for _ in channels)
    params = tuple(channels)
    messages = await orch.db.query_one(
        f"SELECT count(*) AS total,sum(role='assistant') AS self_messages FROM messages "
        f"WHERE channel_key IN ({marks}) AND COALESCE(recalled_at,0)=0", params)
    failures = await orch.db.query(
        f"SELECT id,content,outcome,occurred_at FROM experiences e WHERE channel_key IN ({marks}) "
        "AND actor='tool' AND outcome IN ('failed','denied') AND " + valid_experience_sql("e") +
        " ORDER BY occurred_at DESC LIMIT 3", params)
    turn = CURRENT_TURN.get()
    state = {
        "observed_at": datetime.now().astimezone().isoformat(timespec="minutes"),
        "interpretation": "这是本次采样的状态。消息计数只包含已落库的原文，一次完整对话通常新增两条消息和一条自己的输出；本轮可能尚未全部落库。跨时刻计数或开关不同，不证明过去读错或记错，也可能是新增记录或管理员更新了配置。",
        "storage": {"raw_messages": messages["total"], "own_sent_messages": messages["self_messages"] or 0,
                    "scope": "当前群聊" if ":group:" in channel_key else "当前身份及已验证关联的私聊",
                    "verified_identity_count": len(await related_person_ids(orch.db, person_id))},
        "current_turn": dict(turn) if turn else {"status": "没有本轮载入清单，不能推断已召回内容"},
        "available_plugins": orch.plugins.available_plugin_names(channel_key),
        "capabilities": {
            "autobiography": getattr(orch, "autobiography", None) is not None,
            "workbench": getattr(orch, "workbench", None) is not None,
            "growth": {"enabled": settings.growth_enabled, "assembled": getattr(orch, "growth", None) is not None},
            "reading": {"enabled": settings.reading_enabled, "assembled": getattr(orch, "reading", None) is not None},
            "proactive_contact": {"enabled": settings.initiator_enabled,
                                  "quiet_hours": [settings.initiator_sleep_hour, settings.initiator_wake_hour]},
            "sandbox": bool(getattr(orch.sandbox, "available", False)),
        },
        "recent_tool_failures": failures,
        "limits": "只显示可见记录；工具失败不等于人格缺陷；未载入不等于未保存。",
    }
    emotion = orch.emotion.get_state(channel_key)
    state["emotional_model"] = {
        "source": "持久化情绪模型，关键词驱动并随时间衰减，不证明主观感受",
        "description": emotion.describe() if emotion is not None else "unavailable",
    }
    bench = getattr(orch, "workbench", None)
    if bench is not None:
        if workbench_snapshot is not None:
            state["pending_work"] = list(workbench_snapshot.get("pending_work") or [])
            state["skills"] = list(workbench_snapshot.get("skills") or [])
        else:
            state["pending_work"] = [{k: row[k] for k in ("id", "title", "status", "revision", "due_at")}
                                     for row in await bench.list_threads(person_id, channel_key) if row["status"] in {"open", "blocked"}]
            state["skills"] = await bench.list_skills(person_id, channel_key)
    parts = channel_key.split(":", 2)
    adapter = orch.adapters.get(Platform(parts[0])) if len(parts) == 3 else None
    state["channel"] = {"allowed": parts[0] == Platform.CONSOLE.value or await orch.db.kv_get(channel_key) == "0",
                        "adapter_assembled": adapter is not None}
    if adapter is not None:
        try:
            profile = await adapter.get_profile()
            state["channel"]["connected"] = profile.connected
        except Exception as exc:
            state["channel"]["connected"] = "unknown"
            state["channel"]["reason"] = type(exc).__name__
    state["external_api_paused"] = get_guardrails().is_paused()
    return state
