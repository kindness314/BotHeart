"""自主阅读：按书目读取有来源的材料，并保存心自己的回应。

本插件不猜测书目与网页之间的对应关系。用户自备材料使用阅读子系统的
安全目录读取器；数据库观点始终标记为二手抽取，而非原文或全文。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import time

from botheart import config
from botheart.agent.reading.archive_sources import read_archive_passage
from botheart.agent.reading.sources import LocalSourceError, load_local_passages_with_sources
from botheart.guardrails import GuardrailBlocked
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChannelType, ChatMessage

plugin = BotPlugin(name="autonomous_reading", description="从书目选择材料，阅读、记录回应并与拥有者共读思辨")

_DISCUSSION_SCHEMA = """
CREATE TABLE IF NOT EXISTS reading_discussions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person_id TEXT NOT NULL DEFAULT '',
    reflection_id TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL,
    owner_view TEXT NOT NULL,
    synthesis TEXT NOT NULL DEFAULT '',
    open_question TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reading_discussions_ts ON reading_discussions(created_at DESC);
"""


import weakref

_DISCUSSION_INIT_DBS: weakref.WeakSet = weakref.WeakSet()


async def _ensure_discussion_table(db) -> None:
    if db is None:
        return
    if db in _DISCUSSION_INIT_DBS:
        return
    if hasattr(db, "execute_schema"):
        await db.execute_schema(_DISCUSSION_SCHEMA)
    else:
        await db.conn.executescript(_DISCUSSION_SCHEMA)
        await db.conn.commit()
    cols = {row["name"] for row in await db.query("PRAGMA table_info(reading_discussions)")}
    if "person_id" not in cols:
        await db.execute("ALTER TABLE reading_discussions ADD COLUMN person_id TEXT NOT NULL DEFAULT ''")
    with contextlib.suppress(TypeError):
        _DISCUSSION_INIT_DBS.add(db)


@plugin.setup
async def _setup(ctx: PluginContext) -> None:
    await _ensure_discussion_table(getattr(ctx, "db", None))


async def _discussion_owner_id(ctx: PluginContext) -> str:
    """仅接受数据库中存在真实 bindings 记录的人物 ID，拒绝合成 platform:sender_id 兜底（R3-03 / R4-09）。"""
    msg = getattr(ctx, "msg", None)
    db = getattr(ctx, "db", None)
    if msg is None or db is None:
        return ""
    row = await db.query_one(
        "SELECT person_id FROM bindings WHERE platform=? AND external_id=? LIMIT 1",
        (msg.platform.value, msg.sender_id),
    )
    if row and row.get("person_id"):
        return str(row["person_id"]).strip()
    paired = getattr(msg, "paired_qq", None)
    if paired is not None:
        row = await db.query_one(
            "SELECT person_id FROM bindings WHERE platform=? AND external_id=? AND is_owner=1 LIMIT 1",
            (paired.platform.value, paired.channel_id),
        )
        if row and row.get("person_id"):
            return str(row["person_id"]).strip()
    return ""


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
    reflection_id: str = "",
    owner_view: str = "",
    synthesis: str = "",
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
        if not trusted_internal and ctx.msg is not None and (
            getattr(ctx.msg, "is_self", False)
            or getattr(getattr(ctx.msg, "channel", None), "channel_type", None) != ChannelType.PRIVATE
            or not await ctx.is_owner(ctx.msg)
        ):
            return _json(error="仅拥有者私聊可查询往期阅读回应")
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
    if action == "share_card":
        if not trusted_internal and (
            ctx.msg is None
            or getattr(ctx.msg, "is_self", False)
            or ctx.msg.channel.channel_type != ChannelType.PRIVATE
            or not await ctx.is_owner(ctx.msg)
        ):
            return _json(error="仅拥有者私聊可发起共读思辨卡片")
        q = (question or "").strip()
        if q and hasattr(service, "search_adopted_reflections"):
            rows = await service.search_adopted_reflections(q, limit=3)
        else:
            rows = await service.store.list_reflections(limit=5, decision="adopt")
            if not rows:
                rows = await service.store.list_reflections(limit=5)
        picked = next((r for r in rows if (r.get("answer") or "").strip()), None)
        if picked is None:
            return _json(error="目前还没有已完成的阅读思考记录，可以先读一段材料。")
        await _ensure_discussion_table(ctx.db)
        owner_pid = await _discussion_owner_id(ctx)
        if not trusted_internal and not owner_pid:
            return _json(error="无法确认当前拥有者身份，暂不读取共读讨论历史")
        prev = await ctx.db.query(
            "SELECT topic,owner_view,synthesis,created_at FROM reading_discussions "
            "WHERE person_id=? AND (reflection_id=? OR topic=?) ORDER BY created_at DESC LIMIT 3",
            (owner_pid, picked.get("id", ""), picked.get("topic", "")),
        ) if (ctx.db is not None and owner_pid) else []
        return _json(
            card={
                "reflection_id": picked.get("id", ""),
                "topic": picked.get("topic", ""),
                "prompt_question": (picked.get("question") or "")[:200],
                "heart_thought": (picked.get("answer") or "")[:500],
                "previous_discussions": [
                    {"owner_view": d["owner_view"][:200], "synthesis": d["synthesis"][:200]} for d in prev
                ],
            },
            hint="请基于这段真实阅读思考，用自然口吻和对方分享你的看法并抛一个具体问题；不要编造没读过的内容。",
        )
    if action == "discuss":
        if not trusted_internal and (
            ctx.msg is None
            or getattr(ctx.msg, "is_self", False)
            or ctx.msg.channel.channel_type != ChannelType.PRIVATE
            or not await ctx.is_owner(ctx.msg)
        ):
            return _json(error="仅拥有者私聊可记录共读思辨沉淀")
        view = (owner_view or "").strip()
        topic_name = (question or "").strip() or (work_id or "").strip()
        ref_id = (reflection_id or "").strip()[:64]
        if not view or len(view) > 800:
            return _json(error="owner_view 须为 1 至 800 字")
        if ref_id:
            matched = None
            if hasattr(service.store, "get_reflection"):
                matched = await service.store.get_reflection(ref_id)
            else:
                rows = await service.store.list_reflections(limit=200)
                matched = next((r for r in rows if r.get("id") == ref_id), None)
            if matched is None:
                return _json(error=f"未找到编号为 {ref_id} 的阅读回应记录")
            if not topic_name:
                topic_name = str(matched.get("topic") or "")
        if not topic_name:
            return _json(error="请提供共读主题（question/work_id）或有效的 reflection_id")
        await _ensure_discussion_table(ctx.db)
        owner_pid = await _discussion_owner_id(ctx)
        if not owner_pid:
            return _json(error="无法确认当前拥有者身份，无法保存共读讨论记录")
        syn = (synthesis or "").strip()[:800]
        await ctx.db.execute(
            "INSERT INTO reading_discussions(person_id,reflection_id,topic,owner_view,synthesis,open_question,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (owner_pid, ref_id, topic_name[:120], view, syn, "", time.time()),
        )
        return _json(
            saved=True,
            topic=topic_name[:120],
            reflection_id=ref_id,
            message="共读对话已沉淀到思辨记录中（不会自动改写核心人格）。",
        )
    if action not in {"read", "reflect"}:
        return _json(error="action 必须是 catalog、read、reflect、reflections、share_card 或 discuss")
    needs_owner = action == "reflect" or source in {"local", "archive"}
    if needs_owner and not trusted_internal and (
        ctx.msg is None
        or not await ctx.is_owner(ctx.msg)
        or (
            source in {"local", "archive"}
            and getattr(getattr(ctx.msg, "channel", None), "channel_type", None) != ChannelType.PRIVATE
        )
    ):
        return _json(error="仅拥有者可发起阅读反思，读取本地/归档原文须在拥有者私聊进行")
    if not isinstance(work_id, str) or work_id not in service.catalog:
        return _json(error="书目中没有此作品")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        return _json(error="offset 必须是非负整数")
    if not isinstance(question, str) or len(question) > 600:
        return _json(error="question 必须是 600 字以内的文本")
    work = service.catalog[work_id]
    if (
        getattr(work, "text", "") == "user_provided"
        and not trusted_internal
        and (
            ctx.msg is None
            or getattr(ctx.msg, "is_self", False)
            or getattr(getattr(ctx.msg, "channel", None), "channel_type", None) != ChannelType.PRIVATE
            or not await ctx.is_owner(ctx.msg)
        )
    ):
        return _json(error="仅拥有者私聊可读取自备本地材料相关观点")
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
    description=("浏览书目，阅读材料并保存回应；也支持 share_card 提取共读思辨卡片发起讨论，"
                 "以及 discuss 把拥有者在共读中的观点与共识/分歧沉淀下来。不会自动修改人格。"),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["catalog", "read", "reflect", "reflections", "share_card", "discuss"],
                       "description": "catalog 浏览书目；read 读材料；reflect 读并写回应；reflections 查往期回应；share_card 取一张共读讨论卡；discuss 沉淀共读双方观点"},
            "work_id": {"type": "string", "description": "书目中的作品 ID"},
            "source": {"type": "string", "enum": ["local", "archive", "viewpoints"],
                       "description": "local 用户材料；archive 既有文本归档；viewpoints 数据库抽取观点"},
            "offset": {"type": "integer", "minimum": 0, "description": "材料序号，从 0 开始"},
            "question": {"type": "string", "description": "reflect 问题 / reflections 或 share_card 搜索主题 / discuss 主题"},
            "reflection_id": {"type": "string", "description": "discuss 时关联的阅读回应 ID（可选）"},
            "owner_view": {"type": "string", "description": "discuss 时拥有者表达的观点或反驳"},
            "synthesis": {"type": "string", "description": "discuss 时双方形成的共识、新问题或保留的分歧"},
        },
        "required": ["action"],
    },
)
async def _autonomous_reading(
    ctx: PluginContext, action: str = "", work_id: str = "", source: str = "",
    offset: int = 0, question: str = "", reflection_id: str = "", owner_view: str = "", synthesis: str = "",
) -> str:
    return await _run_reading_action(
        ctx, action=action, work_id=work_id, source=source,
        offset=offset, question=question, reflection_id=reflection_id,
        owner_view=owner_view, synthesis=synthesis, trusted_internal=False,
    )


@plugin.command("coread", aliases=("共读",), description="抽取一张心最近的共读思辨卡片，开启读书讨论", permission="owner")
async def _cmd_coread(ctx: PluginContext, msg: ChatMessage, args: str) -> str | None:
    if msg.channel.channel_type != ChannelType.PRIVATE or not await ctx.is_owner(msg):
        return None
    raw = json.loads(await _run_reading_action(ctx, action="share_card", question=(args or "").strip(), trusted_internal=True))
    if "error" in raw:
        return raw["error"]
    card = raw["card"]
    lines = [
        f"📖 共读思辨 · 《{card['topic']}》",
        f"问题：{card['prompt_question']}" if card.get("prompt_question") else "",
        f"心的想法：{card['heart_thought']}",
    ]
    prev = card.get("previous_discussions") or []
    if prev:
        lines.append(f"上次共读笔记：{prev[0]['owner_view']}" + (f" → {prev[0]['synthesis']}" if prev[0].get("synthesis") else ""))
    lines.append("你怎么看这段？直接回复聊就行。")
    return "\n".join(line for line in lines if line)
