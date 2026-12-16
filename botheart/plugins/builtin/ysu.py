"""Owner-private, read-only campus queries with deterministic replies."""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from datetime import datetime

from botheart.config import settings
from botheart.core.clock import local_tz
from botheart.core.outbound_history import record_safe_plugin_event
from botheart.guardrails import GuardrailBlocked
from botheart.logging import get_logger
from botheart.plugins.base import BotPlugin, PluginContext, PluginSendError, StopProcessing
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform
from botheart.ysu.queries import Query, parse
from botheart.ysu import agenda as campus_agenda
from botheart.ysu import reminders
from botheart.ysu.relay import query_remote
from botheart.ysu.worker import CAS_LOGIN_REQUIRED, run as _run

plugin = BotPlugin("ysu", description="燕山大学校务只读查询与主动巡检（拥有者指定私聊）")
log = get_logger(__name__)
_reminder_lock = asyncio.Lock()
_patrol_lock = asyncio.Lock()
_refresh_task: asyncio.Task | None = None
_refresh_wake = asyncio.Event()
_auth_paused: bool = False
_KV_AUTH_ALERT_DATE = "ysu:auth:alert_date"

_PATROL_INTERVAL_SECONDS = 4 * 3600
_ECARD_LOW_YUAN = 20.0
_METER_LOW_KWH = 15.0
_KV_PATROL_LAST_TS = "ysu:patrol:last_ts"
_KV_PATROL_ECARD_ALERT_DATE = "ysu:patrol:ecard_alert_date"
_KV_PATROL_METER_ALERT_DATE = "ysu:patrol:meter_alert_date"
_KV_PATROL_SEEN_GRADES = "ysu:patrol:seen_grades"


def resume_auth() -> bool:
    """伴侣端或交互重新认证成功后解除后台自动同步暂停标记并立即唤醒后台刷新循环（R4-05）。"""
    global _auth_paused
    was_paused = _auth_paused
    if _auth_paused:
        _auth_paused = False
        log.info("燕大 CAS 重新认证成功，已恢复后台自动刷新")
    _refresh_wake.set()
    return was_paused

_REPLY_LIMIT = 4500
_SCHEDULE_PERIODS = {"今天": "today", "明天": "tomorrow", "这周": "week", "本周": "week", "下周": "next"}
_PHRASE_PATTERN = (
    r"\A\s*(?:(?:你?帮我(?:查(?:一下)?|看(?:一下|看)?)|请(?:查(?:一下)?|看(?:一下|看)?))\s*)?"
    r"(?P<period>今天|明天|这周|本周|下周)?(?:我)?"
    r"(?:课表|有什么(?:课|安排)|有哪些课|(?:要|需要)上什么课|上什么课)[？?。]?\s*\Z"
)

_HELP_TOPICS = {
    "课表": (("查今天课表", "schedule today"), ("查下周安排", "schedule next"),
             ("查本学期考试", "exams"), ("按日期查安排（把示例日期换成你要查的日期）", "schedule 2026-11-25"),
             ("查第 18 教学周", "schedule week:18")),
    "学业": (("查成绩", "grades"), ("查成绩第 2 页", "grades 2"),
             ("查指定学期成绩（示例为 2026–2027 学年第一学期）", "grades 2026-2027-1"),
             ("查学分和绩点", "gpa"), ("查培养方案", "plan"),
             ("查学业完成情况", "completion"), ("查学业预警", "warnings")),
    "教室": (("第一步，查教学楼代码", "buildings"),
             ("第二步，查教室列表（把 BUILDING 换成实际教学楼代码）", "classrooms BUILDING"),
             ("查空教室（替换 BUILDING、日期和节次，3-4 表示第 3 至 4 节）", "rooms BUILDING 2026-11-25 3-4"),
             ("查教室今天的课（把 ROOM 换成实际教室代码）", "room ROOM today"),
             ("查校区代码", "campuses"), ("查班级代码", "classes"),
             ("查班级课表（把 CLASS 换成实际班级代码）", "class CLASS week")),
    "校园": (("查综测", "assessment"), ("查劳动记录", "labor"), ("查劳动活动", "labor-activities"),
             ("查双创学分（需启用校方旧接口）", "innovation"), ("查双创批次", "innovation-batches"),
             ("查竞赛库", "catalog competitions"), ("查活动库", "catalog activities"),
             ("用旧版授权查综测（需单独启用）", "assessment-legacy")),
    "生活": (("查一卡通余额", "ecard"), ("查待缴费用", "unpaid"), ("查缴费记录", "payments"),
             ("查空调用电（需配置用电账号）", "meter"), ("查空调充值记录", "meter-recharges")),
}
_HELP_COMMON = (("查本周安排", "schedule"), ("查明天课表", "schedule tomorrow"),
                ("查本周考试", "exams week"), ("查个人成绩", "grades"), ("查一卡通余额", "ecard"))


def _help_text(args: str) -> str:
    words = args.split()
    topic = words[1] if len(words) == 2 and words[0] == "help" else ""
    if topic == "全部":
        sections = {"常用": _HELP_COMMON, **_HELP_TOPICS}
    elif topic in _HELP_TOPICS:
        sections = {topic: _HELP_TOPICS[topic]}
    else:
        sections = {"常用": _HELP_COMMON}
    blocks = ["燕大查询用法\n在 QQ 私聊发送斜杠开头的整行命令。"]
    blocks.extend(f"【{name}】\n" + "\n\n".join(f"{label}\n/燕大 {command}" for label, command in commands)
                  for name, commands in sections.items())
    if topic not in _HELP_TOPICS and topic != "全部":
        blocks.append("也可以直接发「这周有什么安排？」。\n\n【更多用法】\n"
                      + "\n".join(f"/燕大 help {name}" for name in _HELP_TOPICS))
    return "\n\n".join(blocks)


async def _authorized(ctx: PluginContext, msg: ChatMessage) -> bool:
    channel = msg.channel
    if (ctx is None or ctx.msg is not msg or msg.is_self or msg.trigger != "message"
            or msg.platform != channel.platform or channel.channel_type != ChannelType.PRIVATE
            or not settings.ysu_owner_channel or channel.key() != settings.ysu_owner_channel):
        return False
    # The real terminal adapter uses a fixed pair of channel and sender IDs.
    expected_sender = channel.channel_id
    if msg.platform == Platform.CONSOLE and channel.channel_id == "console":
        expected_sender = "console_user"
    return bool(msg.sender_id and msg.sender_id == expected_sender and await ctx.is_owner(msg))


async def _authorized_tool(ctx: PluginContext, msg: ChatMessage) -> bool:
    if await _authorized(ctx, msg):
        return True
    if (ctx is None or ctx.msg is not msg or msg.is_self or msg.trigger != "message"
            or msg.platform != Platform.COMPANION or msg.channel.channel_type != ChannelType.PRIVATE
            or msg.paired_qq is None or not settings.ysu_owner_channel
            or msg.paired_qq.key() != settings.ysu_owner_channel):
        return False
    return bool(await ctx.is_owner(msg))


async def _query_result(query: Query, args: str) -> str:
    if settings.ysu_relay_socket or settings.ysu_relay_token:
        return await query_remote(args, settings.ysu_relay_socket, settings.ysu_relay_token)
    return await _run(query)


async def _reply(ctx: PluginContext, msg: ChatMessage, query: Query, args: str) -> None:
    if query.action == "help":
        output = _help_text(args)
    else:
        output = await _query_result(query, args)
    if len(output) > _REPLY_LIMIT:
        output = output[:_REPLY_LIMIT].rsplit("\n", 1)[0] + "\n结果已截断，可缩小查询范围。"
    if not await _authorized(ctx, msg):
        raise StopProcessing
    try:
        await ctx.reply(msg, output)
    except (PluginSendError, PermissionError):
        # The loader must consume the turn even when delivery could not be confirmed.
        raise StopProcessing from None


@plugin.command("ysu", aliases=("燕大",), description="燕大校务只读查询，/ysu help 查看用法", permission="owner")
async def command(ctx: PluginContext, msg: ChatMessage, args: str) -> None:
    if not await _authorized(ctx, msg):
        return
    if args.strip().lower() in ("patrol", "巡检"):
        report = await run_campus_patrol(ctx, msg.channel.key(), force=True, notify=False)
        if not await _authorized(ctx, msg):
            raise StopProcessing
        if msg.platform != Platform.CONSOLE and ctx.db is not None and await ctx.db.kv_get(msg.channel.key()) != '0':
            raise StopProcessing
        await ctx.reply(msg, report["summary"])
        return
    try:
        query = parse(args)
    except ValueError:
        query = Query("help")
    await _reply(ctx, msg, query, args)


@plugin.on_message(pattern=_PHRASE_PATTERN, priority=50)
async def schedule_phrase(ctx: PluginContext, msg: ChatMessage) -> None:
    match = re.fullmatch(_PHRASE_PATTERN, msg.raw_text)
    if match is not None and await _authorized(ctx, msg):
        period = _SCHEDULE_PERIODS.get(match["period"], "week")
        await _reply(ctx, msg, Query("schedule", period=period), f"schedule {period}")


@plugin.tool(
    'ysu_schedule',
    description=('只读查询本人燕大课表与考试安排，直接返回教务结果给模型。无需课名。'
                 '仅当用户需要查看或分析课表时用，例如 week:14。课表提醒工具会自行查询，无需预查。'),
    parameters={'type': 'object', 'properties': {
        'period': {'type': 'string', 'description': 'today、tomorrow、week、next、week:N 或 YYYY-MM-DD'},
        'term': {'type': 'string', 'description': '可选学期 YYYY-YYYY-1 或 YYYY-YYYY-2，默认当前学期'},
    }, 'additionalProperties': False},
)
async def schedule_tool(ctx: PluginContext, period: str = 'week', term: str = '') -> str:
    msg = ctx.msg
    denied = {'error': '仅指定拥有者私聊可查询课表。'}
    if msg is None or not await _authorized_tool(ctx, msg):
        return json.dumps(denied, ensure_ascii=False)
    if not re.fullmatch(r'today|tomorrow|week|next|week:[1-9][0-9]?|[0-9]{4}-[0-9]{2}-[0-9]{2}', period) or (
            term and not re.fullmatch(r'[0-9]{4}-[0-9]{4}-[12]', term)):
        return json.dumps({'error': '请提供有效的时间范围和学期。'}, ensure_ascii=False)
    args = f'schedule {period}' + (f' {term}' if term else '')
    try:
        query = parse(args)
    except ValueError:
        return json.dumps({'error': '请提供有效的时间范围和学期。'}, ensure_ascii=False)
    output = await _query_result(query, args)
    if not await _authorized_tool(ctx, msg):
        return json.dumps(denied, ensure_ascii=False)
    if '北京时间' not in output.partition('\n')[0]:
        return json.dumps({'error': output[:300], 'period': period}, ensure_ascii=False)
    return json.dumps({'period': period, 'schedule': output}, ensure_ascii=False)


@plugin.tool(
    'ysu_campus_info',
    description=('只读查询本人燕大校务与生活信息：成绩(grades)、学分绩点(gpa)、校园一卡通余额(ecard)、'
                 '宿舍空调用电/电费(meter)、本学期考试(exams)、官方待缴费用(unpaid)、学业预警(warnings)、教学楼代码列表(buildings)。'
                 '当用户自然语言询问「我一卡通还剩多少钱」「宿舍还有多少度电」「出新成绩了吗」「绩点多少」「最近有什么考试」时调用。'),
    parameters={'type': 'object', 'properties': {
        'kind': {'type': 'string', 'enum': ['grades', 'gpa', 'ecard', 'meter', 'exams', 'unpaid', 'warnings', 'buildings']},
        'term': {'type': 'string', 'description': '可选学期 YYYY-YYYY-1 或 YYYY-YYYY-2（仅 grades/exams 支持）'},
        'page': {'type': 'integer', 'minimum': 1, 'maximum': 20, 'description': '可选页码，默认 1'},
    }, 'required': ['kind'], 'additionalProperties': False},
)
async def campus_info_tool(ctx: PluginContext, kind: str, term: str = '', page: int = 1) -> str:
    global _auth_paused
    msg = ctx.msg
    denied = {'error': '仅指定拥有者私聊可查询燕大校务信息。'}
    if msg is None or not await _authorized_tool(ctx, msg):
        return json.dumps(denied, ensure_ascii=False)
    if term and not re.fullmatch(r'[0-9]{4}-[0-9]{4}-[12]', term):
        return json.dumps({'error': '学期格式应为 YYYY-YYYY-1 或 YYYY-YYYY-2。'}, ensure_ascii=False)
    if type(page) is not int or not 1 <= page <= 20:
        page = 1
    if kind == 'grades':
        parts = ['grades'] + ([term] if term else []) + ([str(page)] if page > 1 else [])
    elif kind == 'exams':
        parts = ['exams'] + ([term] if term else [])
    elif kind == 'unpaid':
        parts = ['unpaid'] + ([str(page)] if page > 1 else [])
    elif kind == 'buildings':
        parts = ['buildings', '-', str(page)] if page > 1 else ['buildings']
    else:
        parts = [kind]
    args = ' '.join(parts)
    try:
        query = parse(args)
        output = await _query_result(query, args)
    except (ValueError, OSError) as exc:
        return json.dumps({'error': f'燕大查询暂不可用：{exc}', 'kind': kind}, ensure_ascii=False)
    if output == CAS_LOGIN_REQUIRED:
        _auth_paused = True
        return json.dumps({'error': CAS_LOGIN_REQUIRED, 'kind': kind, 'auth_failed': True}, ensure_ascii=False)
    if len(output) > _REPLY_LIMIT:
        output = output[:_REPLY_LIMIT].rsplit('\n', 1)[0] + '\n结果已截断。'
    return json.dumps({'kind': kind, 'result': output}, ensure_ascii=False)


@plugin.tool(
    'ysu_empty_rooms',
    description=('只读查询燕大某教学楼指定日期和节次的空教室。若不知道教学楼代码，请先调用 ysu_campus_info(kind="buildings") 获取。'
                 'sections 格式如 "1-2"、"3-4"、"5-6"、"7-8"、"9-10"。'),
    parameters={'type': 'object', 'properties': {
        'building_code': {'type': 'string', 'description': '教学楼代码（先从 buildings 获取）'},
        'day': {'type': 'string', 'description': '日期 YYYY-MM-DD，默认今天'},
        'sections': {'type': 'string', 'description': '节次，例如 3-4 或 5-6'},
        'page': {'type': 'integer', 'minimum': 1, 'maximum': 20},
    }, 'required': ['building_code', 'sections'], 'additionalProperties': False},
)
async def empty_rooms_tool(ctx: PluginContext, building_code: str, sections: str, day: str = '', page: int = 1) -> str:
    global _auth_paused
    msg = ctx.msg
    denied = {'error': '仅指定拥有者私聊可查询空教室。'}
    if msg is None or not await _authorized_tool(ctx, msg):
        return json.dumps(denied, ensure_ascii=False)
    target_day = day.strip() or datetime.now(local_tz()).date().isoformat()
    if type(page) is not int or not 1 <= page <= 20:
        page = 1
    args = f'rooms {building_code.strip()} {target_day} {sections.strip()}' + (f' {page}' if page > 1 else '')
    try:
        query = parse(args)
        output = await _query_result(query, args)
    except (ValueError, OSError) as exc:
        return json.dumps({'error': f'空教室查询失败：{exc}'}, ensure_ascii=False)
    if output == CAS_LOGIN_REQUIRED:
        _auth_paused = True
        return json.dumps({'error': CAS_LOGIN_REQUIRED, 'auth_failed': True}, ensure_ascii=False)
    return json.dumps({'building': building_code.strip(), 'day': target_day, 'sections': sections.strip(), 'result': output},
                      ensure_ascii=False)


def parse_ecard_balance(output: str) -> float | None:
    match = re.search(r'校园一卡通余额\s*([0-9]+(?:\.[0-9]+)?)\s*元', output or '')
    return float(match.group(1)) if match else None


def parse_meter_remaining(output: str) -> list[tuple[str, float]]:
    results: list[tuple[str, float]] = []
    for match in re.finditer(r'([^\n·]+?)\s*·\s*剩余\s*([0-9]+(?:\.[0-9]+)?)\s*kWh', output or ''):
        results.append((match.group(1).strip(), float(match.group(2))))
    return results


def parse_grade_lines(output: str) -> list[str]:
    lines: list[str] = []
    for raw in (output or '').splitlines():
        line = raw.strip()
        if re.match(r'^20\d{2}-20\d{2}-[12]\s+.+·\s*成绩\s+', line):
            lines.append(line)
    return lines


async def _send_patrol_alert(
    ctx: PluginContext,
    channel_key: str,
    text: str,
    *,
    fallback_items: list[str] | None = None,
    max_fallback_items: int = 5,
) -> tuple[str, set[str]]:
    """投递校园巡检告警，返回 (mode='qq'|'fallback'|'failed', 降级模式下确认完整落条且处于 App 可见容量内的条目集合)（R4-07 / R5-04 / R5-05）。"""
    if not await _source_allowed(ctx, channel_key, check_channel_switch=True):
        return 'failed', set()
    parts = channel_key.split(':', 2)
    if len(parts) != 3 or parts[1] != 'private' or not parts[2]:
        return 'failed', set()
    channel = ChatChannel(platform=Platform(parts[0]), channel_type=ChannelType.PRIVATE, channel_id=parts[2])
    try:
        await ctx.send_text(channel, text)
        return 'qq', set()
    except GuardrailBlocked:
        raise
    except PermissionError:
        log.warning('燕大主动巡检 QQ 提醒被权限拒绝，放弃发送与降级')
        return 'failed', set()
    except Exception:
        log.warning('燕大主动巡检 QQ 提醒发送失败，将按条目降级记录至伴侣通知条')
    # 降级路径按伴侣同步窗口上限（5 条）分批单条落库，避免超出 5 条窗口导致早期成绩永久不可见（R5-04）
    items = (fallback_items if fallback_items else [text])[:max(1, max_fallback_items)]
    recorded: set[str] = set()
    for item in items:
        try:
            await record_safe_plugin_event(ctx.db, channel_key, 'ysu', item)
            recorded.add(item)
        except Exception:
            pass
    return ('fallback' if recorded else 'failed'), recorded


async def run_campus_patrol(
    ctx: PluginContext,
    channel_key: str,
    *,
    now: float | None = None,
    force: bool = False,
    notify: bool = True,
) -> dict:
    """主动巡检：低一卡通余额预警、低宿舍电费预警、新成绩自动播报（首轮建基线不刷屏；确认投递后再提交去重状态）。"""
    global _auth_paused
    ts = time.time() if now is None else now
    today_iso = datetime.fromtimestamp(ts, local_tz()).date().isoformat()
    if _auth_paused and not force:
        return {'status': 'auth_paused', 'alerts': [], 'summary': '燕大 CAS 登录已暂停，重新登录后恢复巡检。'}
    if notify and not await _source_allowed(ctx, channel_key, check_channel_switch=True):
        return {'status': 'disabled', 'alerts': [], 'summary': '当前会话已停用或无权限，跳过校园主动巡检。'}

    async with _patrol_lock:
        if not force:
            raw_last = await ctx.db.kv_get(_KV_PATROL_LAST_TS)
            try:
                if raw_last and ts - float(raw_last) < _PATROL_INTERVAL_SECONDS:
                    return {'status': 'skipped', 'alerts': [], 'summary': '距上次校园巡检未满周期。'}
            except ValueError:
                pass

        alerts: list[str] = []
        summary_parts: list[str] = []
        pending_alert_kv: list[tuple[str, str, str]] = []  # (kv_key, kv_val, fallback_item_text)
        fallback_items: list[str] = []
        grade_fallback_map: dict[str, str] = {}  # fallback_text -> raw_grade_line
        seen_grades_base: set[str] = set()
        shown_grades: list[str] = []
        silent_baseline_grades: list[str] | None = None

        # 1. 一卡通余额
        try:
            ecard_out = await _query_result(Query('ecard'), 'ecard')
            if ecard_out == CAS_LOGIN_REQUIRED:
                _auth_paused = True
                return {'status': 'auth_failed', 'alerts': [], 'summary': CAS_LOGIN_REQUIRED}
            bal = parse_ecard_balance(ecard_out)
            if bal is not None:
                summary_parts.append(f'一卡通余额：{bal:.2f} 元')
                if bal < _ECARD_LOW_YUAN:
                    last_date = (await ctx.db.kv_get(_KV_PATROL_ECARD_ALERT_DATE)) or ''
                    if force or last_date != today_iso:
                        msg = f'💳 一卡通低余额预警：当前仅剩 {bal:.2f} 元（低于 {_ECARD_LOW_YUAN:.0f} 元），记得及时充值。'
                        alerts.append(msg)
                        fallback_items.append(msg)
                        if notify:
                            pending_alert_kv.append((_KV_PATROL_ECARD_ALERT_DATE, today_iso, msg))
        except (OSError, ValueError) as exc:
            summary_parts.append(f'一卡通查询失败（{exc}）')

        # 2. 宿舍电费
        try:
            meter_out = await _query_result(Query('meter'), 'meter')
            meters = parse_meter_remaining(meter_out)
            if meters:
                summary_parts.append('电表：' + '；'.join(f'{name} 剩 {rem:.2f} kWh' for name, rem in meters))
                low_meters = [(name, rem) for name, rem in meters if rem < _METER_LOW_KWH]
                if low_meters:
                    last_date = (await ctx.db.kv_get(_KV_PATROL_METER_ALERT_DATE)) or ''
                    if force or last_date != today_iso:
                        detail = '、'.join(f'{name} 仅剩 {rem:.2f} kWh' for name, rem in low_meters)
                        msg = f'⚡ 宿舍低电量预警：{detail}（低于 {_METER_LOW_KWH:.0f} kWh），记得及时购电。'
                        alerts.append(msg)
                        fallback_items.append(msg)
                        if notify:
                            pending_alert_kv.append((_KV_PATROL_METER_ALERT_DATE, today_iso, msg))
        except (OSError, ValueError):
            pass

        # 3. 新成绩检测（首次建基线静默保存，后续新增才播报；投递确认后再提交新基线）
        try:
            grades_out = await _query_result(Query('grades', page=1), 'grades')
            if grades_out == CAS_LOGIN_REQUIRED:
                _auth_paused = True
                return {'status': 'auth_failed', 'alerts': [], 'summary': CAS_LOGIN_REQUIRED}
            current_grades = parse_grade_lines(grades_out)
            if current_grades:
                raw_seen = await ctx.db.kv_get(_KV_PATROL_SEEN_GRADES)
                if not raw_seen:
                    silent_baseline_grades = current_grades
                    summary_parts.append(f'成绩基线已建立（{len(current_grades)} 条）')
                else:
                    try:
                        seen_grades_base = set(json.loads(raw_seen))
                    except Exception:
                        seen_grades_base = set()
                    new_grades = [line for line in current_grades if line not in seen_grades_base]
                    if new_grades:
                        shown_grades = new_grades[:8]
                        alerts.append('🎓 燕大新成绩出炉：\n' + '\n'.join(f'· {line}' for line in shown_grades))
                        for g_line in shown_grades:
                            item_text = f'🎓 燕大新成绩：{g_line}'
                            if len(item_text) <= 120:
                                fallback_items.append(item_text)
                                grade_fallback_map[item_text] = g_line
                        summary_parts.append(f'发现 {len(new_grades)} 条新成绩')
                    else:
                        summary_parts.append('成绩无新增')
        except (OSError, ValueError) as exc:
            summary_parts.append(f'成绩检查失败（{exc}）')

        if notify and silent_baseline_grades is not None:
            await ctx.db.kv_set(_KV_PATROL_SEEN_GRADES, json.dumps(silent_baseline_grades, ensure_ascii=False))

        delivery_mode = 'qq'
        fallback_recorded: set[str] = set()
        if notify and alerts:
            delivery_mode, fallback_recorded = await _send_patrol_alert(
                ctx, channel_key, '\n\n'.join(alerts), fallback_items=fallback_items, max_fallback_items=5,
            )
        all_delivered = (delivery_mode == 'qq') or (
            delivery_mode == 'fallback' and bool(fallback_items) and len(fallback_recorded) >= len(fallback_items)
        )
        if notify and delivery_mode in ('qq', 'fallback'):
            for k, v, fb_text in pending_alert_kv:
                # 降级模式下仅提交实际成功写入伴侣通知条的单项告警去重键（R5-05）
                if delivery_mode == 'qq' or fb_text in fallback_recorded:
                    await ctx.db.kv_set(k, v)
            if shown_grades:
                if delivery_mode == 'fallback':
                    # 降级模式下仅把真正完整写入且处于 5 条可见容量内的成绩标为已读（R5-04）
                    committed_grades = [
                        grade_fallback_map[t] for t in fallback_items
                        if t in fallback_recorded and t in grade_fallback_map
                    ]
                else:
                    committed_grades = list(shown_grades)
                if committed_grades:
                    merged = list(dict.fromkeys([*committed_grades, *seen_grades_base]))[:64]
                    await ctx.db.kv_set(_KV_PATROL_SEEN_GRADES, json.dumps(merged, ensure_ascii=False))
            if all_delivered or not alerts:
                await ctx.db.kv_set(_KV_PATROL_LAST_TS, str(ts))
        delivered = all_delivered if (notify and alerts) else True

        summary = '【燕大校园巡检】\n' + ('\n'.join(summary_parts) if summary_parts else '暂无可读取数据。')
        if alerts:
            summary += '\n\n' + '\n\n'.join(alerts)
        return {'status': 'ok', 'alerts': alerts, 'delivered': delivered, 'summary': summary}


async def _snapshot() -> dict:
    if settings.ysu_relay_socket or settings.ysu_relay_token:
        raw = await query_remote('lecture-snapshot', settings.ysu_relay_socket, settings.ysu_relay_token)
    else:
        raw = await _run(Query('lecture-snapshot', period='week'))
    return reminders.decode_snapshot(raw)


async def _source_allowed(ctx: PluginContext, channel_key: str, *, check_channel_switch: bool = False) -> bool:
    if not channel_key or channel_key != settings.ysu_owner_channel:
        return False
    parts = channel_key.split(':', 2)
    if len(parts) != 3:
        return False
    platform, kind, external = parts
    if kind != 'private' or not external:
        return False
    if check_channel_switch and ctx.db is not None and await ctx.db.kv_get(channel_key) != '0':
        return False
    try:
        channel = ChatChannel(platform=Platform(platform), channel_type=ChannelType.PRIVATE, channel_id=external)
    except ValueError:
        return False
    sender = 'console_user' if platform == 'console' and external == 'console' else external
    actor = ChatMessage(platform=channel.platform, channel=channel, sender_id=sender, sender_name='')
    is_owner_fn = getattr(ctx, 'is_owner', None)
    if is_owner_fn is None:
        return False
    return bool((getattr(ctx, 'send_permission', None) is None or ctx.send_permission(channel)) and await is_owner_fn(actor))


async def _sync_agenda(ctx: PluginContext, channel: str) -> dict:
    global _auth_paused
    try:
        raw = await _query_result(Query('agenda-snapshot', period='week'), 'agenda-snapshot')
    except (OSError, ValueError):
        await campus_agenda.mark_failed(ctx.db, channel)
        return {'error': '教务同步失败，保留上次成功的日程。'}
    if raw == CAS_LOGIN_REQUIRED:
        await campus_agenda.mark_failed(ctx.db, channel)
        _auth_paused = True
        return {'error': CAS_LOGIN_REQUIRED, 'auth_failed': True}
    if not await _source_allowed(ctx, channel):
        return {'error': '当前会话不能同步燕大日程。'}
    try:
        result = await campus_agenda.refresh(ctx.scheduler, channel, raw)
        _auth_paused = False
        return result
    except ValueError as exc:
        return {'error': str(exc)}


_AGENDA_SYNC_REQUEST = (r'\A\s*(?:(?:(?:请|帮我|请帮我)\s*)?(?:同步|刷新|启用)燕大日程'
                        r'|严格按照课表建(?:提醒)?|(?:你)?(?:帮我)?看一下最新的课表然后整体更新一遍)[。！!]?\s*\Z')


@plugin.tool(
    'ysu_agenda_sync',
    description='仅当拥有者当前明确要求同步燕大日程时调用。一次同步课程、实验、考试和线下课提醒。',
    parameters={'type': 'object', 'properties': {}, 'additionalProperties': False},
)
async def sync_agenda_tool(ctx: PluginContext) -> str:
    msg = ctx.msg
    if (ctx.scheduler is None or msg is None or not await _authorized(ctx, msg)
            or not re.fullmatch(_AGENDA_SYNC_REQUEST, msg.raw_text)):
        return json.dumps({'error': '请本人明确发送「同步燕大日程」。'}, ensure_ascii=False)
    channel = msg.channel.key()
    async with _reminder_lock:
        result = await _sync_agenda(ctx, channel)
    return json.dumps(result, ensure_ascii=False)


@plugin.on_message(pattern=_AGENDA_SYNC_REQUEST, priority=60)
async def sync_agenda_message(ctx: PluginContext, msg: ChatMessage) -> str | None:
    if not await _authorized(ctx, msg):
        return None
    result = json.loads(await sync_agenda_tool(ctx))
    if 'error' in result:
        return result['error']
    return (f"燕大日程已同步，共 {result['events']} 项，生成 {result['reminders']} 条待发线下课提醒。"
            f"另有 {result['covered_by_manual']} 个场次沿用已有提醒。")


_AGENDA_REMINDER_CHANGE = (
    r'\A\s*(?:(暂停|恢复)燕大课程提醒\s+([^\s。！？](?:[^\r\n。！？]{0,120}?[^\s。！？])?)'
    r'|([^\s。！？?，、][^\r\n。！？?，、]{0,59})不上了(?:已经)?)[。！!]?\s*\Z'
)


@plugin.on_message(pattern=_AGENDA_REMINDER_CHANGE, priority=60)
async def change_agenda_reminders(ctx: PluginContext, msg: ChatMessage) -> str | None:
    if ctx.scheduler is None or not await _authorized(ctx, msg):
        return None
    match = re.fullmatch(_AGENDA_REMINDER_CHANGE, msg.raw_text)
    if not match:
        return None
    channel = msg.channel.key()
    async with _reminder_lock:
        if not await _source_allowed(ctx, channel):
            return None
        paused = match[1] != '恢复'
        exclude = match[3] is not None
        try:
            course = await campus_agenda.set_course_paused(
                ctx.scheduler, channel, (match[2] or match[3]).strip(), paused, exclude=exclude,
            )
        except ValueError as exc:
            if exclude:
                return None
            return str(exc)
    if exclude:
        return f'已从本学期个人日程跳过「{course}」，并暂停对应提醒。学校原始课表仍可查看。'
    if paused:
        return f'已暂停本学期「{course}」的教务日程提醒。课表仍会显示该课程，重新同步也会保留暂停设置。'
    return f'已恢复本学期「{course}」的教务日程提醒。按最新同步课表和线上规则提醒。'


async def _notify_cas_expired_once(ctx: PluginContext, channel_key: str) -> None:
    """CAS 授权失效暂停后台刷新时，每日最多主动提醒主人一次，避免 6 小时后课表提醒静默过期（R4-05）。"""
    today = datetime.now(local_tz()).date().isoformat()
    if (await ctx.db.kv_get(_KV_AUTH_ALERT_DATE)) == today:
        return
    if not await _source_allowed(ctx, channel_key, check_channel_switch=True):
        return
    parts = (channel_key or "").split(":", 2)
    if len(parts) != 3 or parts[1] != "private":
        return
    try:
        ch = ChatChannel(platform=Platform(parts[0]), channel_type=ChannelType.PRIVATE, channel_id=parts[2])
    except ValueError:
        return
    notice = (
        "⚠️ 燕大教务 CAS 登录已失效，后台课表自动同步已暂停（超过 6 小时未同步后上课提醒将过期）。\n"
        "请在伴侣 App 重新验证燕大登录，或完成登录后发送「同步燕大日程」立即恢复。"
    )
    try:
        await ctx.send_text(ch, notice)
        await ctx.db.kv_set(_KV_AUTH_ALERT_DATE, today)
    except GuardrailBlocked:
        raise
    except PermissionError:
        log.warning("燕大 CAS 失效通知被权限拒绝，不降级")
    except Exception:
        with contextlib.suppress(Exception):
            await record_safe_plugin_event(ctx.db, ch, "ysu", notice)
            await ctx.db.kv_set(_KV_AUTH_ALERT_DATE, today)


async def _refresh_loop(ctx: PluginContext) -> None:
    global _auth_paused
    consecutive_failures = 0
    while True:
        sleep_s = reminders.REFRESH_SECONDS
        try:
            channel = settings.ysu_owner_channel
            if _auth_paused:
                # 即使 CAS 暂停，依然尝试运行不依赖 CAS 的寝室电费巡检，并支持 _refresh_wake 秒级唤醒（R4-05）
                if await _source_allowed(ctx, channel):
                    with contextlib.suppress(Exception):
                        await run_campus_patrol(ctx, channel)
                _refresh_wake.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(_refresh_wake.wait(), timeout=reminders.REFRESH_SECONDS)
                continue
            if await _source_allowed(ctx, channel):
                async with _reminder_lock:
                    if (await campus_agenda.read(ctx.db, channel))['updated_at']:
                        result = await _sync_agenda(ctx, channel)
                        if 'error' in result:
                            consecutive_failures += 1
                            if result.get('auth_failed'):
                                log.warning('燕大 CAS 授权已失效，已暂停后台自动刷新（手动重新认证或发送「同步燕大日程」后恢复）')
                                await _notify_cas_expired_once(ctx, channel)
                            else:
                                if consecutive_failures == 1:
                                    log.warning('燕大日程未刷新，保留上次快照（将退避重试）')
                                sleep_s = min(6 * 3600, reminders.REFRESH_SECONDS * (2 ** min(consecutive_failures - 1, 2)))
                        else:
                            consecutive_failures = 0
                    else:
                        state = await reminders.read_state(ctx.db, channel)
                        if state['rules']:
                            await reminders.apply_snapshot(ctx.scheduler, channel, state, await _snapshot())
                            consecutive_failures = 0
                await run_campus_patrol(ctx, channel)
        except (ValueError, OSError):
            consecutive_failures += 1
            if consecutive_failures == 1:
                log.warning('燕大提醒暂未刷新，保留既有规则（将退避重试）')
            sleep_s = min(6 * 3600, reminders.REFRESH_SECONDS * (2 ** min(consecutive_failures - 1, 2)))
        except Exception:
            log.exception('燕大提醒刷新失败')
        _refresh_wake.clear()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(_refresh_wake.wait(), timeout=sleep_s)


@plugin.setup
async def _setup_reminders(ctx: PluginContext) -> None:
    global _refresh_task
    if _refresh_task is not None and not _refresh_task.done():
        _refresh_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _refresh_task
        _refresh_task = None
    if ctx.scheduler is not None and settings.ysu_owner_channel:
        ctx.scheduler.source_permissions[reminders.ORIGIN] = lambda channel: _source_allowed(ctx, channel)
        ctx.scheduler.source_permissions[campus_agenda.ORIGIN] = lambda channel: _source_allowed(ctx, channel)
        ctx.scheduler.source_permissions[campus_agenda.PERSONAL_ORIGIN] = lambda channel: _source_allowed(ctx, channel)
        _refresh_task = asyncio.create_task(_refresh_loop(ctx))


@plugin.teardown
async def _stop_reminders(ctx: PluginContext) -> None:
    global _refresh_task
    if ctx.scheduler is not None:
        ctx.scheduler.source_permissions.pop(reminders.ORIGIN, None)
        ctx.scheduler.source_permissions.pop(campus_agenda.ORIGIN, None)
        ctx.scheduler.source_permissions.pop(campus_agenda.PERSONAL_ORIGIN, None)
    if _refresh_task is not None:
        _refresh_task.cancel()
        await asyncio.gather(_refresh_task, return_exceptions=True)
        _refresh_task = None


@plugin.tool(
    'ysu_course_reminder',
    description=('指定拥有者私聊的燕大线上课提醒。用户要求按实际课表提前提醒时用 set。'
                 'course 填课名或代码，ordinal 是同一课程在每教学周第几次开课，minutes 是提前量。'
                 '仅请记住线上属性时用记忆工具。查询规则用 list，取消指定规则用 remove。'),
    parameters={'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['set', 'list', 'remove']},
        'course': {'type': 'string', 'description': '教务课名或课程代码'},
        'ordinal': {'type': 'integer', 'minimum': 1, 'maximum': 10},
        'minutes': {'type': 'integer', 'minimum': 1, 'maximum': 120},
    }, 'required': ['action'], 'additionalProperties': False},
)
async def course_reminder(ctx: PluginContext, action: str, course: str = '', ordinal: int = 0,
                          minutes: int = 0) -> str:
    msg = ctx.msg
    if msg is None or not await _authorized(ctx, msg) or ctx.scheduler is None:
        return '当前会话不能管理燕大提醒。'
    channel = msg.channel.key()
    async with _reminder_lock:
        state = await reminders.read_state(ctx.db, channel)
        if (await campus_agenda.read(ctx.db, channel))['updated_at']:
            return '当前课表提醒由燕大日程管理。可以说「同步燕大日程」更新，原线上课规则已停止投递。'
        if action == 'list':
            return await reminders.describe(ctx.scheduler, channel, state)
        if action not in ('set', 'remove') or not course.strip() or type(ordinal) is not int or not 1 <= ordinal <= 10:
            return '请提供课程及其每教学周第几次开课。'
        try:
            if action == 'remove':
                code, _ = reminders.match_course(course.strip(), list(state['rules'].values()))
                if state['rules'].pop(f'{code}:{ordinal}', None) is None:
                    return '没有匹配的提醒规则。'
                events = {key: item for key, item in state.get('events', {}).items()
                          if key.split(':')[1::2] != [code, str(ordinal)]}
                state['events'] = events
                async with ctx.db.transaction():
                    await ctx.scheduler.replace_source(channel, reminders.ORIGIN, events,
                                                       state['refreshed_at'] + reminders.FRESH_SECONDS, now=time.time())
                    await ctx.db.kv_set(reminders.state_key(channel), json.dumps(state, ensure_ascii=False))
            else:
                if type(minutes) is not int or not 1 <= minutes <= 120:
                    return '请指定提前 1 至 120 分钟。'
                try:
                    snapshot = await _snapshot()
                except (ValueError, OSError):
                    return '这次无法取得完整课表，提醒规则未变更。'
                code, name = reminders.match_course(course.strip(), snapshot['meetings'])
                key = f'{code}:{ordinal}'
                if key not in state['rules'] and len(state['rules']) >= 20:
                    return '已有 20 条线上课提醒规则，请先移除不用的规则。'
                rule = {'code': code, 'name': name, 'ordinal': ordinal, 'minutes': minutes, 'term': snapshot['term']}
                events = reminders.planned_events(snapshot['term'], snapshot['meetings'], {key: rule})
                if not any(at > time.time() for at, _ in events.values()):
                    return '本周和下周的完整课表中没有符合条件的未来场次，规则未变更。'
                if not await _authorized(ctx, msg) or not await _source_allowed(ctx, channel):
                    return '当前会话不能管理燕大提醒。'
                state['rules'][key] = rule
                await reminders.apply_snapshot(ctx.scheduler, channel, state, snapshot)
        except ValueError as exc:
            return str(exc)
        result = '已移除燕大线上课提醒。' if action == 'remove' else '已登记燕大线上课提醒。'
        return result + '\n' + await reminders.describe(ctx.scheduler, channel, state)
