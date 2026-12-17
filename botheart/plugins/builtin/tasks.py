"""任务板插件：登记、认领、状态流转与 Markdown 文件输出。

命令：
- `/任务` / `/任务列表`：查看未完成任务
- `/任务 添加 <标题>`：快速新建任务
- `/认领 <编号>`、`/完成 <编号> [备注]`、`/放弃 <编号>`
- `/任务状态 <编号> <状态>`、`/任务详情 <编号>`
- `/任务板 [页码] [每图=条数]`：在当前会话查看分页清单
- `/任务指派 <编号> <qq:账号|person_id|姓名>`（主人）
- `/任务删除 <编号>`（主人）

LLM 工具：task_create / task_list / task_claim / task_update_status / task_detail。
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from math import ceil
from time import monotonic

from botheart.config import settings
from botheart.core.outbound_history import record_feature_message
from botheart.logging import get_logger
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChannelType, ChatMessage, Platform, Segment, SegmentType, text_segment
from botheart.tasks import (
    OPEN_STATUSES,
    STATUSES,
    STATUS_CANCELLED,
    STATUS_DONE,
    STATUS_IN_PROGRESS,
    STATUS_TODO,
    TaskStore,
    label_priority,
    label_status,
    normalize_status,
    normalize_task_id,
)
from botheart.tasks.image import MAX_TASKS_PER_IMAGE
from botheart.tasks.store import MAX_OPEN_TASKS_PER_MEMBER, parse_due

plugin = BotPlugin(
    name="tasks",
    description="任务板：登记、认领、状态跟踪与 Markdown 输出",
    version="1.0",
    author="BotHeart",
)

log = get_logger(__name__)
MAX_IMAGES = 6
_ACCOUNT_NAMESPACES = {p.value for p in Platform} | {'person'}
_IMAGE_COOLDOWN = 60
_image_requests: dict[str, float] = {}
_image_render_slot = asyncio.Semaphore(1)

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


def _short_list(tasks: list[dict]) -> str:
    if not tasks:
        return "暂无任务"
    return "\n".join(
        f"{task['id']} [{label_status(task['status'])}] {task['title']}"
        f"（{label_priority(task.get('priority', 'normal'))}，认领人："
        f"{task.get('assignee_name') or task.get('assignee_person_id') or '—'}）"
        f"\n项目：{_task_project(task)}；标签：{'、'.join(task.get('tags', [])) or '—'}"
        f"\n详情：/任务详情 {task['id']}"
        for task in tasks
    )


async def _send_task_image(ctx: PluginContext, stats: dict, tasks: list[dict], **group_info) -> str | None:
    """只向真实触发会话发送一次；以适配器的图片回执确认成功。"""
    msg = ctx.msg
    channel = msg.channel.model_copy(deep=True)
    if msg.platform != channel.platform:
        return "任务板图片未发送：来源平台与会话不一致。"
    adapters = getattr(ctx, "adapters", None)
    adapter = adapters.get(channel.platform) if adapters is not None else None
    if adapter is None:
        return "任务板图片未发送：当前平台适配器不可用。"
    try:
        from botheart.tasks.image import render_task_group

        async with _image_render_slot:
            render = asyncio.create_task(asyncio.to_thread(
                render_task_group, stats, tasks, font_path=settings.task_board_font, **group_info,
            ))
            try:
                image = await asyncio.shield(render)
            except asyncio.CancelledError:
                # Cancellation of the caller cannot stop Pillow's worker thread.
                await asyncio.gather(render, return_exceptions=True)
                raise
    except ValueError:
        return "任务板图片内容超过渲染限制，请查看任务详情，或改用较少的每图条数查询。"
    except Exception:
        return "任务板图片生成失败：请检查任务板字体配置及图片渲染服务。"
    try:
        permission = getattr(ctx, "send_permission", None)
        if permission is not None:
            allowed = permission(channel)
            if inspect.isawaitable(allowed):
                allowed = await allowed
            if not allowed:
                return "任务板图片未发送：当前会话没有发送权限。"
        if ctx.msg is not msg or msg.channel.key() != channel.key():
            return "任务板图片未发送：触发会话已发生变化。"
        segments = []
        if msg.msg_id:
            segments.append(Segment(type=SegmentType.REPLY, data={
                "id": msg.msg_id, "sender_id": msg.sender_id, "sender_name": msg.sender_name,
            }))
        segments.append(Segment(type=SegmentType.IMAGE, data={
            "file": "base64://" + base64.b64encode(image).decode("ascii"),
        }))
        response = await adapter.send(channel, segments)
    except Exception:
        return "任务板图片发送失败，未自动重发；请稍后手动重试。"
    receipt_channel = getattr(response, "channel", None)
    confirmed = any(s.type == SegmentType.IMAGE for s in getattr(response, "segments", []))
    if (getattr(response, "delivery_uncertain", False) or receipt_channel is None
            or receipt_channel.key() != channel.key() or not confirmed):
        return "任务板图片发送未获确认，未自动重发；请检查平台连接与发送额度。"
    if ctx.db is not None and response.group_msg_id:
        label = f"〔已发送任务板图片，本图 {len(tasks)} 项任务〕"
        await record_feature_message(ctx.db, channel, label, [text_segment(label)],
                                     response.group_msg_id, origin='plugin')
    return None


def _task_project(task: dict) -> str:
    tags = {tag for tag in task.get("tags", []) if isinstance(tag, str) and tag}
    title = task.get("title", "")
    parents = {tag.partition(":")[0] for tag in tags if tag.partition(":")[2]}
    candidates = [tag for tag in tags & parents if title.startswith(tag) and len(title) > len(tag)
                  and title[len(tag)].isspace()]
    return max(candidates, key=len) if candidates else "未分组"


@dataclass(slots=True)
class _ProjectStats:
    total: int = 0
    assigned: int = 0
    overdue: int = 0
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(STATUSES, 0))

    def add(self, task: dict, now: float) -> None:
        status = task["status"]
        self.total += 1
        self.counts[status] = self.counts.get(status, 0) + 1
        self.assigned += bool(task.get("assignee_person_id") or task.get("assignee_name"))
        self.overdue += 0 < (task.get("due_at") or 0) < now and status not in (STATUS_DONE, STATUS_CANCELLED)

    def as_dict(self) -> dict:
        return dict(total=self.total, counts=self.counts, assigned=self.assigned,
                    unassigned=self.total - self.assigned, overdue=self.overdue,
                    open=sum(self.counts[s] for s in OPEN_STATUSES), unclaimed=self.counts[STATUS_TODO])


def _image_wait(channel_key: str) -> int:
    now = monotonic()
    while _image_requests:
        oldest = next(iter(_image_requests))
        if _image_requests[oldest] > now:
            break
        del _image_requests[oldest]
    if channel_key in _image_requests:
        return ceil(_image_requests[channel_key] - now)
    _image_requests[channel_key] = now + _IMAGE_COOLDOWN
    return 0


async def _task_groups(ctx: PluginContext, store: TaskStore, filters: dict, title: str, *,
                       page: int, image_size: int, next_hint: str, reader: _MemberRead | None) -> tuple[str, bool]:
    source_msg = ctx.msg
    source_channel_key = source_msg.channel.key()

    projects: dict[str, _ProjectStats] = {}
    windows: dict[str, tuple[range, int, list[dict]]] = {}
    request_start = (page - 1) * MAX_IMAGES
    request_stop = request_start + MAX_IMAGES
    now = time.time()
    async with store.board_snapshot(**filters) as (total, scan):
        if total == 0 and page == 1:
            return "暂无符合筛选条件的任务。", True
        async with scan() as tasks:
            async for task in tasks:
                project = _task_project(task)
                project_stats = projects.get(project)
                if project_stats is None:
                    project_stats = projects[project] = _ProjectStats()
                project_stats.add(task, now)
        image_count = through_page = 0
        for project, stats in projects.items():
            project_pages = (stats.total + image_size - 1) // image_size
            start = max(0, request_start - image_count)
            stop = min(project_pages, request_stop - image_count)
            through_page += min(max(0, stop) * image_size, stats.total)
            if start < stop:
                windows[project] = (range(start * image_size, min(stop * image_size, stats.total)), project_pages, [])
            image_count += project_pages
        pages = max(1, (image_count + MAX_IMAGES - 1) // MAX_IMAGES)
        if page > pages:
            return f"第 {page} 页超出范围，请选择 1 至 {pages} 页。", False

        # Keep only the selected image rows, even when a project has many more tasks.
        offsets: Counter[str] = Counter()
        remaining = sum(len(window[0]) for window in windows.values())
        async with scan() as tasks:
            async for task in tasks:
                project = _task_project(task)
                if project not in windows:
                    continue
                rows, _, items = windows[project]
                if offsets[project] in rows:
                    items.append(reader.task(task) if reader else task)
                    remaining -= 1
                    if remaining == 0:
                        break
                offsets[project] += 1

    confirmed = []
    first_id = next(iter(windows.values()))[2][0]['id']
    for project, (rows, project_pages, items) in windows.items():
        stats = projects[project].as_dict()
        for offset in range(0, len(items), image_size):
            image_page = (rows.start + offset) // image_size + 1
            label = f"第 {image_page}/{project_pages} 张"
            if ctx.msg is not source_msg or source_msg.channel.key() != source_channel_key:
                error = "任务板图片未发送：触发会话已发生变化。"
            else:
                error = await _send_task_image(ctx, stats, items[offset:offset + image_size],
                                               project=project, title=title, page_label=label)
            if error:
                return (f"{error}\n已确认项目：{'、'.join(confirmed) or '无'}"
                        f"\n失败项目：{project}（{label}）；已停止后续图片，未自动重发。"
                        f"\n详情：/任务详情 {items[offset]['id']}", False)
            confirmed.append(f"{project}（{label}）")
    summary = f"任务板图片已发送（{title}，共 {total} 条，第 {page}/{pages} 页，本次 {len(confirmed)} 张）。"
    if page < pages:
        summary += f"\n剩余 {total - through_page} 条。{next_hint}"
    return f"{summary}\n{'；'.join(confirmed)}\n详情：/任务详情 {first_id}", True


def _read_error(mode: str, text: str, **metadata) -> str:
    return text if mode == "command" else json.dumps({"error": text, **metadata}, ensure_ascii=False)


def _display_result(mode: str, text: str) -> str:
    return text if mode == "command" else json.dumps({"display_text": text}, ensure_ascii=False)


def _safe_display_name(name: str | None, person_id: str | None) -> str:
    if not name or name == person_id:
        return ""
    _, _, account = (person_id or "").partition(":")
    namespace, sep, _ = name.partition(":")
    if account == name or (sep and namespace.lower() in _ACCOUNT_NAMESPACES):
        return ""
    return name


@dataclass(frozen=True, slots=True)
class _MemberRead:
    person_id: str = ""
    channel_key: str = ""

    def task(self, task: dict, *, keep_own_id: bool = False) -> dict:
        private = {'source_channel', 'source_message_id', 'created_by', 'assignee_person_id',
                   'created_by_name', 'assignee_name'}
        public = {key: value for key, value in task.items() if key not in private}
        same_channel = self.channel_key and task.get('source_channel') == self.channel_key
        for identity, display in (('created_by', 'created_by_name'), ('assignee_person_id', 'assignee_name')):
            pid = task.get(identity)
            if same_channel or (self.person_id and self.person_id == pid):
                name = _safe_display_name(task.get(display), pid)
                if name:
                    public[display] = name
        if keep_own_id and self.person_id and task.get('assignee_person_id') == self.person_id:
            public['assignee_person_id'] = self.person_id
        return public

    def event(self, event: dict) -> dict:
        public = {key: event[key] for key in ('action', 'created_at')}
        # Event rows do not record the triggering conversation.
        if self.person_id and event.get('actor_id') == self.person_id:
            name = _safe_display_name(event.get('actor_name'), self.person_id)
            if name:
                public['actor_name'] = name
        return public


async def _member_read(ctx: PluginContext, msg: ChatMessage | None) -> _MemberRead | None:
    if await _owner(ctx, msg):
        return None
    if not isinstance(msg, ChatMessage):
        return _MemberRead()
    pid, _ = await _actor(ctx, msg)
    return _MemberRead(pid, msg.channel.key())


async def _task_page(ctx: PluginContext, status: str = "", page: int = 1,
                     limit: int | None = None, person_id: str | None = None, mode: str = "command") -> str:
    store = await _store(ctx)
    status_value = normalize_status(status, default="") if status else ""
    if status and status not in ("全部", "all", "未完成") and not status_value:
        return _read_error(mode, "未知任务状态；用法：/任务 列表 [状态] [页码]")
    msg = getattr(ctx, "msg", None)
    image_delivery = mode != "data" and msg is not None and msg.platform in (Platform.QQ, Platform.QQBOT)
    if limit is None:
        limit = MAX_TASKS_PER_IMAGE if image_delivery else (15 if mode == "command" else 10)
    if page < 1 or limit < 1:
        return _read_error(mode, "页码和每页条数必须为正整数", **({"retry": False} if image_delivery else {}))
    filters = dict(
        status=None if status in ("全部", "all") else status_value or OPEN_STATUSES,
        assignee_person_id=person_id,
        include_cancelled=True,
    )
    title = ("我的 · " if person_id else "") + (label_status(status_value) if status_value else status or "未完成")
    cooldown_note = ""
    if image_delivery and (wait := _image_wait(msg.channel.key())):
        cooldown_note = f"任务板图片发送太频繁，请等待 {wait} 秒后再发图。\n"
        if mode != "command":
            return _read_error(mode, cooldown_note.rstrip(), retry=False)
        image_delivery = False
        limit = 15
    source_channel_key = msg.channel.key() if image_delivery else None
    reader = await _member_read(ctx, msg)
    if reader is not None:
        filters["visible_for"] = (reader.channel_key, reader.person_id)
    elif msg is not None and msg.channel.channel_type == ChannelType.GROUP:
        # 即便拥有者在群聊中执行 /任务，也不得把私聊来源任务倾倒进公开群聊（R9-08）
        filters["visible_for"] = (msg.channel.key(), "")
    if image_delivery:
        if ctx.msg is not msg or msg.channel.key() != source_channel_key:
            return _read_error(mode, "任务板图片未发送：触发会话已发生变化。", retry=False)
        image_size = min(limit, MAX_TASKS_PER_IMAGE)
        if mode == "display":
            next_hint = f"等待 {_IMAGE_COOLDOWN} 秒后继续查看第 {page + 1} 页，保持筛选和每图 {image_size} 条。"
        else:
            if not person_id and status in ("全部", "all"):
                command = f"/任务板 {page + 1}"
            else:
                command = f"/任务 {'我的' if person_id else '列表'} {status or '未完成'} {page + 1}"
            if image_size != MAX_TASKS_PER_IMAGE:
                command += f" 每图={image_size}"
            next_hint = f"等待 {_IMAGE_COOLDOWN} 秒后发送 {command}。"
        text, confirmed = await _task_groups(ctx, store, filters, title, page=page, image_size=image_size,
                                             next_hint=next_hint, reader=reader)
        return _display_result(mode, text) if confirmed else _read_error(mode, text, retry=False)
    limit = min(limit, 30)
    total = await store.count_tasks(**filters)
    pages = max(1, (total + limit - 1) // limit)
    if mode == "data":
        if page > pages:
            return _read_error(mode, "页码超出范围", total=total, page=page, pages=pages, limit=limit)
        tasks = await store.list_tasks(**filters, limit=limit, offset=(page - 1) * limit)
        if reader is not None:
            tasks = [reader.task(task, keep_own_id=True) for task in tasks]
        return json.dumps(dict(
            tasks=tasks, total=total, page=page, pages=pages, limit=limit,
            next_page=page + 1 if page < pages else None,
        ), ensure_ascii=False)
    if reader is not None or (msg is not None and msg.channel.channel_type == ChannelType.GROUP):
        head = f"任务板：当前可见 {total} 条"
    else:
        stats = await store.stats()
        head = f"任务板：总量 {stats['total']} ｜ " + " ｜ ".join(
            f"{label_status(s)} {n}" for s, n in stats["counts"].items()
        ) + f" ｜ 有认领人 {stats['assigned']} ｜ 无人认领 {stats['unassigned']} ｜ 逾期 {stats['overdue']}"
    meta = f"{title}：筛选总量 {total}，第 {page}/{pages} 页，每页 {limit} 条"
    if page > pages:
        return _read_error(mode, f"{cooldown_note}{head}\n{meta}\n页码超出范围，请选择 1 至 {pages} 页")
    tasks = await store.list_tasks(**filters, limit=limit, offset=(page - 1) * limit)
    if reader is not None:
        tasks = [reader.task(task) for task in tasks]
    next_page = "下一页：无（已到末页）"
    if page < pages:
        next_page = (
            f"下一页：请说‘继续查看{title}任务第 {page + 1} 页，每页 {limit} 条’"
            if mode == "display" else f"下一页：/任务 {'我的' if person_id else '列表'} {status or '未完成'} {page + 1}"
        )
    return _display_result(mode, f"{cooldown_note}{head}\n{meta}，本页 {len(tasks)} 条\n{_short_list(tasks)}\n{next_page}")


async def _list_tasks(ctx: PluginContext, args: str = "", person_id: str | None = None,
                      *, default_status: str = "") -> str:
    parts = args.split()
    limit = None
    if parts and parts[-1].startswith("每图="):
        size = parts.pop().removeprefix("每图=")
        if not size.isdecimal():
            return "每图条数必须为正整数"
        limit = int(size)
    page = 1
    if parts and parts[-1].isdecimal():
        page = int(parts.pop())
    if len(parts) > 1:
        return "用法：/任务 列表 [状态] [页码] [每图=条数]"
    return await _task_page(ctx, parts[0] if parts else default_status, page, limit, person_id=person_id)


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
        if not pid:
            return "无法识别请求人，不能登记任务"
        try:
            task = await store.create(
                rest,
                created_by=pid,
                created_by_name=name,
                source="QQ 命令",
                source_channel=msg.channel.key(),
                source_message_id=msg.msg_id,
                open_task_limit=None if await _owner(ctx, msg) else MAX_OPEN_TASKS_PER_MEMBER,
            )
        except ValueError as exc:
            return f"登记失败：{exc}"
        return f"已登记任务 {task['id']}：{task['title']}（待认领）"

    if sub_l in ("列表", "list"):
        return await _list_tasks(ctx, rest)

    if sub_l in ("我的", "mine"):
        pid, _ = await _actor(ctx, msg)
        if not pid:
            return "无法识别你的身份，不能筛选自己认领的任务"
        return await _list_tasks(ctx, rest, person_id=pid)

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
        return await _status_command(ctx, msg, rest)

    if sub_l in ("详情", "show", "info"):
        tid, _ = _parse_id(rest)
        return await _detail(ctx, tid)

    if sub_l in ("指派", "assign"):
        tid, who = _parse_id(rest)
        return await _assign(ctx, msg, tid, who)

    if sub_l in ("删除", "delete"):
        if not await _owner(ctx, msg):
            return "只有主人能删除任务"
        tid, _ = _parse_id(rest)
        if not tid:
            return "用法：/任务 删除 <编号>"
        task = await store.get(tid)
        if task is None or not _is_task_visible_in_context(task, msg, None):
            return f"找不到任务 {tid}"
        pid, name = await _actor(ctx, msg)
        ok, result = await store.delete(tid, pid, name)
        return result

    # 未识别子命令：按状态筛选（如 /任务 进行中）
    status = normalize_status(sub, default="")
    if status:
        return await _list_tasks(ctx, text)
    return "用法：/任务、/任务 添加 <标题>、/认领 <编号>、/完成 <编号>、/任务详情 <编号>"


def _is_task_visible_in_context(
    task: dict,
    msg: ChatMessage | None,
    reader: _MemberRead | None,
) -> bool:
    src = task.get("source_channel") or ""
    channel = getattr(msg, "channel", None) if msg is not None else None
    if channel is not None and getattr(channel, "channel_type", None) == ChannelType.GROUP and ":private:" in src:
        return False
    if reader is None:
        return True
    if ":private:" not in src:
        return True
    if not reader.person_id and not reader.channel_key:
        return False
    is_own = bool(reader.person_id) and reader.person_id in (
        task.get("assignee_person_id"),
        task.get("created_by"),
    )
    return (bool(src) and src == reader.channel_key) or is_own


def _mutation_reply(ok: bool, result: str, *, for_tool: bool = False) -> str:
    if for_tool and not ok and not result.startswith(("操作失败：", "执行失败")):
        return f"操作失败：{result}"
    return result


async def _claim(ctx: PluginContext, msg: ChatMessage, args: str, *, for_tool: bool = False) -> str:
    tid, _ = _parse_id(args)
    if not tid:
        return _mutation_reply(False, "用法：/认领 <编号>，例如 /认领 T-0001", for_tool=for_tool)
    store = await _store(ctx)
    task = await store.get(tid)
    reader = await _member_read(ctx, msg)
    if task is None or not _is_task_visible_in_context(task, msg, reader):
        return _mutation_reply(False, f"找不到任务 {tid}", for_tool=for_tool)
    pid, name = await _actor(ctx, msg)
    ok, result = await store.claim(tid, pid, name, redact_assignee=reader is not None)
    return _mutation_reply(ok, result, for_tool=for_tool)


async def _done(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    tid, note = _parse_id(args)
    if not tid:
        return "用法：/完成 <编号> [备注]，例如 /完成 T-0001 已修复"
    return await _set_status(ctx, msg, tid, STATUS_DONE, note)


async def _release(ctx: PluginContext, msg: ChatMessage, args: str, *, for_tool: bool = False) -> str:
    tid, _ = _parse_id(args)
    if not tid:
        return _mutation_reply(False, "用法：/放弃 <编号>", for_tool=for_tool)
    store = await _store(ctx)
    task = await store.get(tid)
    reader = await _member_read(ctx, msg)
    if task is None or not _is_task_visible_in_context(task, msg, reader):
        return _mutation_reply(False, f"找不到任务 {tid}", for_tool=for_tool)
    pid, name = await _actor(ctx, msg)
    ok, result = await store.release(tid, pid, name, is_owner=await _owner(ctx, msg))
    return _mutation_reply(ok, result, for_tool=for_tool)


async def _assign(ctx: PluginContext, msg: ChatMessage, task_id: str, assignee: str, *, for_tool: bool = False) -> str:
    if not await _owner(ctx, msg):
        return _mutation_reply(False, "只有主人能指派任务", for_tool=for_tool)
    if not task_id or not assignee.strip():
        return _mutation_reply(False, "用法：/任务 指派 <编号> <qq:账号|person_id|姓名>", for_tool=for_tool)
    store = await _store(ctx)
    task = await store.get(task_id)
    if task is None or not _is_task_visible_in_context(task, msg, None):
        return _mutation_reply(False, f"找不到任务 {task_id}", for_tool=for_tool)
    pid, name = await _actor(ctx, msg)
    ok, result = await store.assign(task_id, assignee.strip(), pid, name)
    return _mutation_reply(ok, result, for_tool=for_tool)


async def _status_command(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    tid, rest = _parse_id(args)
    parts = rest.split(maxsplit=1)
    return await _set_status(
        ctx, msg, tid, parts[0] if parts else "", parts[1] if len(parts) > 1 else ""
    )


async def _set_status(
    ctx: PluginContext,
    msg: ChatMessage,
    task_id: str,
    status_text: str,
    note: str = "",
    *,
    for_tool: bool = False,
) -> str:
    if not task_id:
        return _mutation_reply(False, "请提供任务编号，例如 T-0001", for_tool=for_tool)
    status = normalize_status(status_text, default="")
    if not status:
        return _mutation_reply(False, f"未知状态：{status_text or '（空）'}；可用：待认领/进行中/阻塞/已完成/已取消", for_tool=for_tool)
    store = await _store(ctx)
    task = await store.get(task_id)
    reader = await _member_read(ctx, msg)
    if task is None or not _is_task_visible_in_context(task, msg, reader):
        return _mutation_reply(False, f"找不到任务 {task_id}", for_tool=for_tool)
    pid, name = await _actor(ctx, msg)
    ok, result = await store.update_status(
        task_id, status, pid, name, note=note, is_owner=await _owner(ctx, msg)
    )
    return _mutation_reply(ok, result, for_tool=for_tool)


async def _detail(ctx: PluginContext, task_id: str, mode: str = "command") -> str:
    if not task_id:
        return _read_error(mode, "用法：/任务详情 <编号>")
    store = await _store(ctx)
    task = await store.get(task_id)
    if task is None:
        return _read_error(mode, f"找不到任务 {task_id}")
    msg = getattr(ctx, 'msg', None)
    reader = await _member_read(ctx, msg)
    if not _is_task_visible_in_context(task, msg, reader):
        return _read_error(mode, f"找不到任务 {task_id}")
    events = await store.events(task["id"], limit=5)
    if reader is not None:
        task = reader.task(task, keep_own_id=mode == "data")
        events = [reader.event(event) for event in events]
    if mode == "data":
        return json.dumps({"task": task, "events": events}, ensure_ascii=False)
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
    if events:
        lines.append("最近操作：")
        for ev in events:
            when = datetime.fromtimestamp(ev["created_at"]).strftime("%m-%d %H:%M")
            actor = ev.get('actor_name') or ev.get('actor_id') or ''
            action = ev.get('detail') or {
                'create': '登记任务', 'claim': '认领任务', 'release': '放弃认领', 'assign': '指派任务',
                'status': '更新状态', 'import': '导入更新', 'edit': '编辑任务',
            }.get(ev['action'], ev['action'])
            lines.append(f"- {when} {actor + ' ' if actor else ''}{action}")
    return _display_result(mode, "\n".join(lines))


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
    return await _status_command(ctx, msg, args)


@plugin.command("任务详情", aliases=("taskdetail",), description="查看任务详情", permission="any")
async def cmd_detail(ctx: PluginContext, msg: ChatMessage, args: str):
    tid, _ = _parse_id(args)
    return await _detail(ctx, tid)


@plugin.command("任务板", aliases=("taskboard", "任务md"), description="查看任务清单：QQ按项目分页发图，console分页", permission="any")
async def cmd_board(ctx: PluginContext, msg: ChatMessage, args: str):
    return await _list_tasks(ctx, args, default_status="全部")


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
    if not pid:
        return _mutation_reply(False, "无法识别请求人，不能登记任务", for_tool=True)
    is_owner = await _owner(ctx, msg)
    assignee_key = assignee.strip().lower()
    if assignee and assignee_key not in ("me", "我", (name or "").strip().lower()):
        if not is_owner:
            return _mutation_reply(False, "只有主人能把任务指派给别人；你可以先登记为待认领", for_tool=True)
    if assignee and assignee_key in ("me", "我", (name or "").strip().lower()):
        assignee = pid
    due_ts, due_err = parse_due(due)
    if due_err:
        return _mutation_reply(False, due_err, for_tool=True)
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
            tags=[t.strip()[:32] for t in tags.replace("，", ",").split(",") if t.strip()][:12],
            due_at=due_ts,
            open_task_limit=None if is_owner else MAX_OPEN_TASKS_PER_MEMBER,
        )
    except ValueError as exc:
        return _mutation_reply(False, f"登记失败：{exc}", for_tool=True)
    return f"已登记任务 {task['id']}：{task['title']}（{label_status(task['status'])}）"


@plugin.tool(
    "task_list",
    description=("查询任务，可按状态或 mine=true 筛选。默认 data 返回任务字段和分页信息；非拥有者的结果会脱敏。"
                 "统计或导出时，保持筛选条件和 limit 一致，按 next_page 取到 null 再使用全部记录。"
                 "仅在用户只想直接查看任务板时，单独调用并传 mode=display；QQ/QQBOT 按项目分页发图。"),
    parameters={
        "type": "object",
        "properties": {
            "status": {"type": "string", "description": "待认领/已认领/进行中/阻塞/已完成/已取消，all=全部，留空=未完成"},
            "mine": {"type": "boolean", "description": "只看自己认领的任务"},
            "limit": {"type": "integer", "description": "文字或 data 每页条数，最多30，默认10；QQ/QQBOT display 每图条数，最多40，默认40"},
            "page": {"type": "integer", "description": "页码，从1开始；QQ/QQBOT display 每页最多发送6张图"},
            "mode": {"type": "string", "enum": ["data", "display"], "default": "data"},
        },
    },
)
async def tool_list(ctx: PluginContext, status: str = "", mine: bool = False, limit: int | None = None,
                    page: int = 1, mode: str = "data") -> str:
    if mode not in ("data", "display"):
        return _read_error("data", "mode 必须为 data 或 display")
    msg = _tool_actor(ctx)
    pid = (await _actor(ctx, msg))[0] if mine and msg is not None else ""
    if mine and not pid:
        return _read_error(mode, "无法识别你的身份，不能筛选自己认领的任务")
    return await _task_page(ctx, status, int(page), int(limit) if limit is not None else None,
                            pid if mine else None, mode=mode)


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
        return "操作失败：无法确定当前会话"
    return await _claim(ctx, msg, task_id, for_tool=True)


@plugin.tool(
    "task_assign",
    description="指派任务给指定成员；只有主人可以指派。",
    parameters={
        "type": "object",
        "properties": {
            "task_id": {"type": "string", "description": "任务编号，如 T-0001"},
            "assignee": {"type": "string", "description": "qq:账号、person_id 或姓名"},
        },
        "required": ["task_id", "assignee"],
    },
)
async def tool_assign(ctx: PluginContext, task_id: str, assignee: str) -> str:
    msg = _tool_actor(ctx)
    if msg is None:
        return "操作失败：无法确定当前会话"
    return await _assign(ctx, msg, normalize_task_id(task_id), assignee, for_tool=True)


@plugin.tool(
    "task_release",
    description="放弃任务认领；只有认领人或主人可以操作。",
    parameters={
        "type": "object",
        "properties": {"task_id": {"type": "string", "description": "任务编号，如 T-0001"}},
        "required": ["task_id"],
    },
)
async def tool_release(ctx: PluginContext, task_id: str) -> str:
    msg = _tool_actor(ctx)
    if msg is None:
        return "操作失败：无法确定当前会话"
    return await _release(ctx, msg, task_id, for_tool=True)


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
        return "操作失败：无法确定当前会话"
    tid = normalize_task_id(task_id)
    return await _set_status(ctx, msg, tid, status, note, for_tool=True)


@plugin.tool(
    "task_detail",
    description=("查询单个任务的详情与最近操作记录。默认 data 返回结构化数据，非拥有者的结果会脱敏；"
                 "仅在用户只想直接查看详情时，单独调用并传 mode=display。"),
    parameters={
        "type": "object",
        "properties": {
            "task_id": {"type": "string", "description": "任务编号，如 T-0001"},
            "mode": {"type": "string", "enum": ["data", "display"], "default": "data"},
        },
        "required": ["task_id"],
    },
)
async def tool_detail(ctx: PluginContext, task_id: str, mode: str = "data") -> str:
    if mode not in ("data", "display"):
        return _read_error("data", "mode 必须为 data 或 display")
    return await _detail(ctx, normalize_task_id(task_id), mode)


# ---- 生命周期 ----

@plugin.setup
async def setup(ctx: PluginContext) -> None:
    store = await _store(ctx)
    await store.init()
    try:
        await store.write_board()
    except OSError:
        log.warning("任务板初始 Markdown 写入失败", exc_info=True)


@plugin.teardown
async def teardown(ctx: PluginContext) -> None:
    # 任务板无后台循环；禁用插件时保留数据与生成的文件。
    return None
