"""任务板插件：登记、认领、状态流转与 Markdown 文件输出。

命令：
- `/任务` / `/任务列表`：查看未完成任务
- `/任务 添加 <标题>`：快速新建任务
- `/认领 <编号>`、`/完成 <编号> [备注]`、`/放弃 <编号>`
- `/任务状态 <编号> <状态>`、`/任务详情 <编号>`
- `/任务板`：把自动生成的 Markdown 任务板作为文件发到当前会话
- `/任务指派 <编号> <qq:账号|person_id|姓名>`（主人）
- `/任务删除 <编号>`（主人）

LLM 工具：task_create / task_list / task_claim / task_update_status / task_detail。
"""
from __future__ import annotations

import base64
from datetime import datetime
from pathlib import Path

from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChatMessage
from botheart.tasks import (
    STATUS_DONE,
    STATUS_IN_PROGRESS,
    STATUS_LABELS,
    STATUS_TODO,
    TaskStore,
    label_priority,
    label_status,
    normalize_status,
    normalize_task_id,
)

plugin = BotPlugin(
    name="tasks",
    description="任务板：登记、认领、状态跟踪与 Markdown 输出",
    version="1.0",
    author="BotHeart",
)

_fallback_store: TaskStore | None = None


async def _store(ctx: PluginContext) -> TaskStore:
    global _fallback_store
    store = getattr(ctx, "tasks", None)
    if isinstance(store, TaskStore):
        return store
    if _fallback_store is None or _fallback_store.db is not ctx.db:
        _fallback_store = TaskStore(ctx.db)
        await _fallback_store.init()
    return _fallback_store


async def _actor(ctx: PluginContext, msg: ChatMessage) -> tuple[str, str]:
    if ctx.person_id_of is not None:
        pid = await ctx.person_id_of(msg)
    else:
        pid = f"{msg.platform.value}:{msg.sender_id}"
    return pid, msg.sender_name or pid


async def _owner(ctx: PluginContext, msg: ChatMessage | None) -> bool:
    if msg is None or ctx.is_owner_fn is None:
        return False
    return bool(await ctx.is_owner(msg))


def _parse_id(args: str) -> tuple[str, str]:
    parts = (args or "").strip().split(maxsplit=1)
    if not parts:
        return "", ""
    return normalize_task_id(parts[0]), (parts[1] if len(parts) > 1 else "")


def _short_list(tasks: list[dict], limit: int = 15) -> str:
    if not tasks:
        return "暂无任务"
    lines = []
    for task in tasks[:limit]:
        lines.append(
            f"{task['id']} [{label_status(task['status'])}] {task['title']}"
            f"（{label_priority(task.get('priority', 'normal'))}，认领人：{task.get('assignee_name') or '—'}）"
        )
    if len(tasks) > limit:
        lines.append(f"……另有 {len(tasks) - limit} 条，查看完整列表请用管理面板或任务板文件")
    return "\n".join(lines)


async def _list_tasks(ctx: PluginContext, args: str = "") -> str:
    store = await _store(ctx)
    status = normalize_status(args.strip(), default="") if args.strip() else ""
    if status:
        # 显式按状态筛选时必须允许已取消，否则 /任务 已取消 永远为空。
        tasks = await store.list_tasks(status=status, include_cancelled=True, limit=50)
        title = STATUS_LABELS.get(status, status)
    else:
        tasks = await store.list_tasks(status=["todo", "claimed", "in_progress", "blocked"], limit=50)
        title = "未完成"
    stats = await store.stats()
    head = (
        f"任务板：共 {stats['total']} 个 ｜ 待认领 {stats['counts'][STATUS_TODO]} ｜ "
        f"进行中 {stats['counts'][STATUS_IN_PROGRESS]} ｜ 已完成 {stats['counts'][STATUS_DONE]}"
        f" ｜ 逾期 {stats['overdue']}"
    )
    return f"{head}\n{title}（{len(tasks)}）：\n{_short_list(tasks)}"


async def _cmd_task(ctx: PluginContext, msg: ChatMessage, args: str) -> str | None:
    store = await _store(ctx)
    text = (args or "").strip()
    if not text:
        return await _list_tasks(ctx)

    sub, _, rest = text.partition(" ")
    sub_l = sub.strip().lower()
    rest = rest.strip()

    if sub_l in ("添加", "新增", "add", "create"):
        if not rest:
            return "用法：/任务 添加 <标题>"
        pid, name = await _actor(ctx, msg)
        task = await store.create(
            rest,
            created_by=pid,
            created_by_name=name,
            source="QQ 命令",
            source_channel=msg.channel.key(),
            source_message_id=msg.msg_id,
        )
        return f"已登记任务 {task['id']}：{task['title']}（待认领）"

    if sub_l in ("列表", "list"):
        return await _list_tasks(ctx, rest)

    if sub_l in ("认领", "claim"):
        return await _claim(ctx, msg, rest)

    if sub_l in ("完成", "done"):
        return await _done(ctx, msg, rest)

    if sub_l in ("放弃", "release"):
        return await _release(ctx, msg, rest)

    if sub_l in ("开始", "start", "进行中"):
        tid, _ = _parse_id(rest)
        return await _set_status(ctx, msg, tid, STATUS_IN_PROGRESS)

    if sub_l in ("状态", "status"):
        tid, status_text = _parse_id(rest)
        return await _set_status(ctx, msg, tid, status_text)

    if sub_l in ("详情", "show", "info"):
        tid, _ = _parse_id(rest)
        return await _detail(ctx, tid)

    if sub_l in ("指派", "assign"):
        if not await _owner(ctx, msg):
            return "只有主人能指派任务"
        tid, who = _parse_id(rest)
        if not tid or not who:
            return "用法：/任务 指派 <编号> <qq:账号|person_id|姓名>"
        pid, name = await _actor(ctx, msg)
        ok, result = await store.assign(tid, who, pid, name)
        return result

    if sub_l in ("删除", "delete"):
        if not await _owner(ctx, msg):
            return "只有主人能删除任务"
        tid, _ = _parse_id(rest)
        if not tid:
            return "用法：/任务 删除 <编号>"
        pid, name = await _actor(ctx, msg)
        ok, result = await store.delete(tid, pid, name)
        return result

    # 未识别子命令：按状态筛选（如 /任务 进行中）
    status = normalize_status(sub, default="")
    if status:
        return await _list_tasks(ctx, sub)
    return "用法：/任务、/任务 添加 <标题>、/认领 <编号>、/完成 <编号>、/任务详情 <编号>"


async def _claim(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    tid, _ = _parse_id(args)
    if not tid:
        return "用法：/认领 <编号>，例如 /认领 T-0001"
    store = await _store(ctx)
    pid, name = await _actor(ctx, msg)
    ok, result = await store.claim(tid, pid, name)
    return result


async def _done(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    tid, note = _parse_id(args)
    if not tid:
        return "用法：/完成 <编号> [备注]，例如 /完成 T-0001 已修复"
    return await _set_status(ctx, msg, tid, STATUS_DONE, note)


async def _release(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    tid, _ = _parse_id(args)
    if not tid:
        return "用法：/放弃 <编号>"
    store = await _store(ctx)
    pid, name = await _actor(ctx, msg)
    ok, result = await store.release(tid, pid, name, is_owner=await _owner(ctx, msg))
    return result


async def _set_status(
    ctx: PluginContext,
    msg: ChatMessage,
    task_id: str,
    status_text: str,
    note: str = "",
) -> str:
    if not task_id:
        return "请提供任务编号，例如 T-0001"
    status = normalize_status(status_text, default="")
    if not status:
        return f"未知状态：{status_text or '（空）'}；可用：待认领/进行中/阻塞/已完成/已取消"
    store = await _store(ctx)
    pid, name = await _actor(ctx, msg)
    ok, result = await store.update_status(
        task_id, status, pid, name, note=note, is_owner=await _owner(ctx, msg)
    )
    return result


async def _detail(ctx: PluginContext, task_id: str) -> str:
    if not task_id:
        return "用法：/任务详情 <编号>"
    store = await _store(ctx)
    task = await store.get(task_id)
    if task is None:
        return f"找不到任务 {task_id}"
    lines = [
        f"{task['id']} {task['title']}",
        f"状态：{label_status(task['status'])} ｜ 优先级：{label_priority(task['priority'])}",
        f"认领人：{task.get('assignee_name') or '—'}",
    ]
    if task.get("due_at"):
        lines.append("截止：" + datetime.fromtimestamp(task["due_at"]).strftime("%Y-%m-%d"))
    if task.get("tags"):
        lines.append("标签：" + "、".join(task["tags"]))
    if task.get("description"):
        lines.append("描述：" + task["description"])
    if task.get("external_url"):
        lines.append("链接：" + task["external_url"])
    events = await store.events(task["id"], limit=5)
    if events:
        lines.append("最近操作：")
        for ev in events:
            when = datetime.fromtimestamp(ev["created_at"]).strftime("%m-%d %H:%M")
            lines.append(f"- {when} {ev['actor_name'] or ev['actor_id']} {ev['detail'] or ev['action']}")
    return "\n".join(lines)


# ---- 命令 ----

@plugin.command("任务", aliases=("tasks", "task", "任务列表"), description="任务板：查看/添加/认领/完成", permission="any")
async def cmd_task(ctx: PluginContext, msg: ChatMessage, args: str):
    return await _cmd_task(ctx, msg, args)


@plugin.command("认领", aliases=("claim",), description="认领一个任务", permission="any")
async def cmd_claim(ctx: PluginContext, msg: ChatMessage, args: str):
    return await _claim(ctx, msg, args)


@plugin.command("完成", aliases=("done",), description="完成一个任务", permission="any")
async def cmd_done(ctx: PluginContext, msg: ChatMessage, args: str):
    return await _done(ctx, msg, args)


@plugin.command("放弃", aliases=("release",), description="放弃认领的任务", permission="any")
async def cmd_release(ctx: PluginContext, msg: ChatMessage, args: str):
    return await _release(ctx, msg, args)


@plugin.command("任务状态", aliases=("taskstatus",), description="更新任务状态", permission="any")
async def cmd_status(ctx: PluginContext, msg: ChatMessage, args: str):
    tid, status_text = _parse_id(args)
    return await _set_status(ctx, msg, tid, status_text)


@plugin.command("任务详情", aliases=("taskdetail",), description="查看任务详情", permission="any")
async def cmd_detail(ctx: PluginContext, msg: ChatMessage, args: str):
    tid, _ = _parse_id(args)
    return await _detail(ctx, tid)


@plugin.command("任务板", aliases=("taskboard", "任务md"), description="把 Markdown 任务板发到当前会话", permission="any")
async def cmd_board(ctx: PluginContext, msg: ChatMessage, args: str):
    store = await _store(ctx)
    path = await store.write_board()
    if path is None:
        return "任务板尚未配置输出路径"
    adapter = ctx.adapters.get(msg.platform) if ctx.adapters else None
    send_file = getattr(adapter, "send_file", None)
    if send_file is not None and msg.platform.value != "console":
        try:
            data = Path(path).read_bytes()
            ok = await send_file(msg.channel, "任务板.md", base64.b64encode(data).decode("ascii"))
            if ok:
                return "Markdown 任务板已发送"
        except Exception:
            pass
    return f"任务板已生成：{path}"


# ---- LLM 工具 ----

def _tool_actor(ctx: PluginContext) -> ChatMessage | None:
    return getattr(ctx, "msg", None)


@plugin.tool(
    "task_create",
    description="把用户交代的事情登记成规范化任务。标题简洁明确；可给描述、优先级(high/normal/low)、截止日期(YYYY-MM-DD)、标签、认领人。",
    parameters={
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "任务标题"},
            "description": {"type": "string", "description": "任务详情/验收标准"},
            "priority": {"type": "string", "enum": ["high", "normal", "low"], "description": "优先级"},
            "due": {"type": "string", "description": "截止日期 YYYY-MM-DD，可留空"},
            "tags": {"type": "string", "description": "逗号分隔的标签"},
            "assignee": {"type": "string", "description": "认领人：qq:账号 / person_id / 姓名；留空=待认领"},
        },
        "required": ["title"],
    },
)
async def tool_create(
    ctx: PluginContext,
    title: str,
    description: str = "",
    priority: str = "normal",
    due: str = "",
    tags: str = "",
    assignee: str = "",
) -> str:
    store = await _store(ctx)
    msg = _tool_actor(ctx)
    pid, name = await _actor(ctx, msg) if msg is not None else ("", "")
    assignee_key = assignee.strip().lower()
    if assignee and assignee_key not in ("me", "我", (name or "").strip().lower()):
        if not await _owner(ctx, msg):
            return "只有主人能把任务指派给别人；你可以先登记为待认领"
    if assignee and assignee_key in ("me", "我", (name or "").strip().lower()):
        assignee = pid
    from botheart.tasks.store import parse_due

    due_ts, due_err = parse_due(due)
    if due_err:
        return due_err
    try:
        task = await store.create(
            title,
            description=description,
            priority=priority,
            assignee=assignee,
            created_by=pid,
            created_by_name=name,
            source="对话登记",
            source_channel=msg.channel.key() if msg else "",
            source_message_id=msg.msg_id if msg else "",
            tags=[t for t in tags.replace("，", ",").split(",") if t.strip()],
            due_at=due_ts,
        )
    except ValueError as exc:
        return f"登记失败：{exc}"
    return f"已登记任务 {task['id']}：{task['title']}（{label_status(task['status'])}）"


@plugin.tool(
    "task_list",
    description="查看任务板。可按状态筛选；mine=true 只看自己认领的任务。",
    parameters={
        "type": "object",
        "properties": {
            "status": {"type": "string", "description": "待认领/已认领/进行中/阻塞/已完成/已取消，留空=未完成"},
            "mine": {"type": "boolean", "description": "只看自己认领的任务"},
            "limit": {"type": "integer", "description": "最多条数，默认 10"},
        },
    },
)
async def tool_list(ctx: PluginContext, status: str = "", mine: bool = False, limit: int = 10) -> str:
    store = await _store(ctx)
    msg = _tool_actor(ctx)
    pid = (await _actor(ctx, msg))[0] if msg is not None else ""
    status_value = normalize_status(status, default="") if status else ""
    tasks = await store.list_tasks(
        status=status_value if status_value else ["todo", "claimed", "in_progress", "blocked"],
        assignee_person_id=pid if mine else None,
        include_cancelled=bool(status_value),
        limit=max(1, min(int(limit or 10), 30)),
    )
    stats = await store.stats()
    return (
        f"共 {stats['total']} 个任务（待认领 {stats['counts'][STATUS_TODO]}，"
        f"进行中 {stats['counts'][STATUS_IN_PROGRESS]}，逾期 {stats['overdue']}）\n"
        + _short_list(tasks, limit=30)
    )


@plugin.tool(
    "task_claim",
    description="认领一个待认领任务。",
    parameters={
        "type": "object",
        "properties": {"task_id": {"type": "string", "description": "任务编号，如 T-0001"}},
        "required": ["task_id"],
    },
)
async def tool_claim(ctx: PluginContext, task_id: str) -> str:
    msg = _tool_actor(ctx)
    if msg is None:
        return "无法确定当前会话"
    return await _claim(ctx, msg, task_id)


@plugin.tool(
    "task_update_status",
    description="更新任务状态；只有认领人或主人可以改。状态：进行中/阻塞/已完成/已取消。",
    parameters={
        "type": "object",
        "properties": {
            "task_id": {"type": "string", "description": "任务编号，如 T-0001"},
            "status": {"type": "string", "description": "目标状态"},
            "note": {"type": "string", "description": "备注，可留空"},
        },
        "required": ["task_id", "status"],
    },
)
async def tool_update_status(ctx: PluginContext, task_id: str, status: str, note: str = "") -> str:
    msg = _tool_actor(ctx)
    if msg is None:
        return "无法确定当前会话"
    tid = normalize_task_id(task_id)
    return await _set_status(ctx, msg, tid, status, note)


@plugin.tool(
    "task_detail",
    description="查看单个任务的详情与最近操作记录。",
    parameters={
        "type": "object",
        "properties": {"task_id": {"type": "string", "description": "任务编号，如 T-0001"}},
        "required": ["task_id"],
    },
)
async def tool_detail(ctx: PluginContext, task_id: str) -> str:
    return await _detail(ctx, normalize_task_id(task_id))


# ---- 生命周期 ----

@plugin.setup
async def setup(ctx: PluginContext) -> None:
    store = await _store(ctx)
    await store.init()
    await store.write_board()


@plugin.teardown
async def teardown(ctx: PluginContext) -> None:
    # 任务板无后台循环；禁用插件时保留数据与生成的文件。
    return None
