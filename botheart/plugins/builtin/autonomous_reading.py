"""自主阅读：按书目读取有来源的材料，并保存心自己的回应。

本插件不猜测书目与网页之间的对应关系。用户自备材料使用阅读子系统的
安全目录读取器；数据库观点始终标记为二手抽取，而非原文或全文。
"""
from __future__ import annotations

import asyncio
import json

from botheart import config
from botheart.agent.reading.archive_sources import read_archive_passage
from botheart.agent.reading.sources import LocalSourceError, load_local_passages_with_sources
from botheart.guardrails import GuardrailBlocked
from botheart.plugins.base import BotPlugin, PluginContext

plugin = BotPlugin(name="autonomous_reading", description="从书目选择材料，阅读并记录自己的回应")


def _json(**values) -> str:
    return json.dumps(values, ensure_ascii=False)


async def _material(service, work, source: str, offset: int) -> dict:
    if source == "archive":
        return await asyncio.to_thread(read_archive_passage, config.settings.data_dir / "reading-full-round1", work.id, offset)
    if source == "local":
        if work.text != "user_provided":
            raise ValueError("该书目未授权使用用户自备原文目录")
        passages, files = await asyncio.to_thread(load_local_passages_with_sources, config.settings.reading_path, work.id)
        if offset >= len(passages):
            raise ValueError(f"段落序号超出范围，共 {len(passages)} 段")
        return {
            "kind": "user_provided_passage", "text": passages[offset],
            "sources": files, "offset": offset, "total_passages": len(passages),
            "description": "用户自备材料中的一段；文件列表不代表此段的具体文件，也不证明是完整作品。",
        }
    if source == "viewpoints":
        rows = await service.store.list_viewpoints(work.id, limit=20)
        if not rows:
            raise ValueError("该作品没有可用的数据库观点")
        if offset >= len(rows):
            raise ValueError(f"观点序号超出范围，本次可用 {len(rows)} 条")
        row = rows[offset]
        claim = (row.get("claim") or "").strip()
        if not claim:
            raise ValueError("该数据库观点没有可用内容")
        return {
            "kind": "database_viewpoint", "text": claim[:3000], "viewpoint_id": row.get("id"),
            "offset": offset, "available": len(rows), "truncated": len(claim) > 3000,
            "description": "数据库抽取的观点，可能基于摘要或原文；不是原文，也不能证明已读全文。",
        }
    raise ValueError("source 必须是 local、archive 或 viewpoints")


async def _run_reading_action(
    ctx: PluginContext,
    *,
    action: str = "",
    work_id: str = "",
    source: str = "",
    offset: int = 0,
    question: str = "",
    trusted_internal: bool = False,
) -> str:
    if not config.settings.reading_enabled:
        return _json(error="阅读功能已关闭")
    service = getattr(getattr(ctx, "orchestrator", None), "reading", None)
    if service is None:
        return _json(error="阅读服务不可用")
    if action == "catalog":
        works = sorted(service.catalog.values(), key=lambda item: item.id)
        return _json(works=[{"id": w.id, "title": w.title, "author": w.author,
                             "kind": w.kind, "tags": w.tags, "text_policy": w.text}
                            for w in works])
    if action == "reflections":
        q = (question or "").strip()
        if hasattr(service, "search_adopted_reflections"):
            rows = await service.search_adopted_reflections(q, limit=5)
        else:
            rows = await service.store.list_reflections(limit=5, decision="adopt")
        return _json(reflections=[{
            "id": r.get("id", ""),
            "topic": r.get("topic", ""),
            "question": (r.get("question") or "")[:160],
            "answer": (r.get("answer") or "")[:360],
        } for r in rows])
    if action not in {"read", "reflect"}:
        return _json(error="action 必须是 catalog、read、reflect 或 reflections")
    needs_owner = action == "reflect" or source in {"local", "archive"}
    if needs_owner and not trusted_internal and (ctx.msg is None or not await ctx.is_owner(ctx.msg)):
        return _json(error="仅拥有者可发起阅读反思或读取本地/归档原文")
    if not isinstance(work_id, str) or work_id not in service.catalog:
        return _json(error="书目中没有此作品")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        return _json(error="offset 必须是非负整数")
    if not isinstance(question, str) or len(question) > 600:
        return _json(error="question 必须是 600 字以内的文本")
    work = service.catalog[work_id]
    try:
        material = await _material(service, work, source, offset)
        if action == "read":
            return _json(work_id=work_id, title=work.title, material=material)
        prompt = question.strip() or "面对这段材料，你自己的看法是什么？哪些地方有疑问或需要保留判断？"
        provenance = json.dumps({key: value for key, value in material.items() if key != "text"}, ensure_ascii=False)
        context = (f"作品：{work.title}／{work.author}\n材料来源：{provenance}\n"
                   f"材料：{material['text']}")
        row = await service.ask_reflection(topic=work.title, question=prompt, context=context)
        try:
            answered = await service.answer_reflection(row["id"])
        except GuardrailBlocked:
            raise
        except Exception as exc:
            return _json(error=f"回应生成失败：{type(exc).__name__}", reflection_id=row["id"], material=material)
        if answered.get("status") != "answered" or not (answered.get("answer") or "").strip():
            return _json(error="回应生成失败，失败记录已保存", reflection=answered, material=material)
        return _json(work_id=work_id, material=material, reflection=answered,
                     message="回应已记录，尚未经过人工复核；没有改变人格或批准总结。")
    except GuardrailBlocked:
        raise
    except (ValueError, LocalSourceError) as exc:
        return _json(error=str(exc))
    except Exception as exc:
        return _json(error=f"阅读或保存回应失败：{type(exc).__name__}")


@plugin.tool(
    "autonomous_reading",
    description=("浏览书目，阅读用户自备材料、既有文本归档或数据库观点，并保存自己的回应。"
                 "归档来源需核验；数据库观点不是原文。不会修改人格或批准总结。"),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["catalog", "read", "reflect", "reflections"],
                       "description": "catalog 浏览书目；read 读取材料；reflect 读取材料并保存回应；reflections 回顾自己已采纳的往期阅读回应"},
            "work_id": {"type": "string", "description": "书目中的作品 ID"},
            "source": {"type": "string", "enum": ["local", "archive", "viewpoints"],
                       "description": "local 用户材料；archive 既有文本归档；viewpoints 数据库抽取观点"},
            "offset": {"type": "integer", "minimum": 0, "description": "材料序号，从 0 开始"},
            "question": {"type": "string", "description": "reflect 时可选的问题，或 reflections 时的搜索主题"},
        },
        "required": ["action"],
    },
)
async def _autonomous_reading(
    ctx: PluginContext, action: str = "", work_id: str = "", source: str = "",
    offset: int = 0, question: str = "",
) -> str:
    return await _run_reading_action(
        ctx, action=action, work_id=work_id, source=source,
        offset=offset, question=question, trusted_internal=False,
    )
