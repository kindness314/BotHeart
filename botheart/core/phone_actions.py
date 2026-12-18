"""受控手机端动作协议与实时回执代理（Phase 2：心 ↔ Android Companion 控机闭环）。

所有动作均经严格白名单与参数边界校验，按 (channel_key, device_id) 隔离分发，
仅暴露给已配对且为主人身份的 Companion 会话。高风险动作（拨号/短信）强制标记
requires_confirm=True，由手机端弹确认条经主人点击后方可执行。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

MAX_INSTALLED_APPS = 300
MAX_PENDING_PER_DEVICE = 8
DEFAULT_ACTION_TTL_SEC = 60.0
DEFAULT_WAIT_TIMEOUT_SEC = 25.0
CONFIRM_WAIT_TIMEOUT_SEC = 45.0
CAPABILITY_TTL_SEC = 7 * 86400.0

_PACKAGE_RE = re.compile(r"^[a-zA-Z0-9._-]{1,120}$")
_PHONE_CONTROL_TARGETS = frozenset({
    "flashlight",
    "media_volume",
    "alarm_volume",
    "ring_volume",
    "dnd",
    "wifi_settings",
    "bluetooth_settings",
    "display_settings",
    "sound_settings",
})
_PHONE_CONTROL_ACTIONS = frozenset({"on", "off", "toggle", "set", "up", "down", "open"})
_NAVIGATE_MODES = frozenset({"driving", "walking", "transit", "riding"})
_COMMUNICATE_KINDS = frozenset({"dial", "sms"})
_MEDIA_OPS = frozenset({"play_pause", "play", "pause", "next", "previous", "stop"})
_SCENE_NAMES = frozenset({"sleep", "morning", "commute"})
_UI_ACT_OPS_V1 = frozenset({"click_text", "click_id", "input_text", "scroll_down", "scroll_up", "back", "home"})
_UI_ACT_OPS = _UI_ACT_OPS_V1 | frozenset({
    "click_index",
    "tap_xy",
    "long_press",
    "swipe",
    "input_and_submit",
    "wait_ms",
    "recents",
})
_HIGH_RISK_UI_KEYWORDS = (
    "支付", "付款", "转账", "确认支付", "立即支付", "发红包", "下单", "提交订单", "立即购买",
    "购买", "结账", "结算", "买单", "打款", "汇款", "提现", "充值",
    "删除", "清空", "注销", "卸载", "重置", "格式化", "恢复出厂", "退出登录",
    "发送", "发布", "回复", "提交", "拨打", "确认", "确定", "同意", "允许", "授权",
    "pay", "transfer", "checkout", "purchase", "buy", "order", "submit", "confirm",
    "allow", "grant", "approve", "delete", "remove", "erase", "wipe", "reset",
    "uninstall", "send", "post",
)

PHONE_TOOL_TO_ACTION: dict[str, str] = {
    "phone_set_alarm": "set_alarm",
    "phone_set_timer": "set_timer",
    "phone_show_alarms": "show_alarms",
    "phone_open_app": "open_app",
    "phone_control": "control",
    "phone_navigate": "navigate",
    "phone_communicate": "communicate",
    "phone_calendar_add": "calendar_add",
    "phone_read_notifications": "read_notifications",
    "phone_reply_notification": "reply_notification",
    "phone_ui_inspect": "ui_inspect",
    "phone_ui_act": "ui_act",
    "phone_media_control": "media_control",
    "phone_device_status": "device_status",
    "phone_find_contact": "find_contact",
    "phone_run_scene": "run_scene",
    "phone_open_deeplink": "open_deeplink",
    "phone_run_complex_task": "run_complex_task",
    "phone_save_task_recipe": "save_task_recipe",
}
PHONE_TOOL_NAMES = frozenset(PHONE_TOOL_TO_ACTION)


PHONE_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "phone_set_alarm",
            "description": "在主人当前安卓手机上设置系统闹钟（调用系统时钟）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "hour": {"type": "integer", "minimum": 0, "maximum": 23, "description": "24小时制小时（0-23）"},
                    "minute": {"type": "integer", "minimum": 0, "maximum": 59, "description": "分钟（0-59）"},
                    "message": {"type": "string", "description": "闹钟备注标题，例如「起床」「开会」"},
                    "days": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1, "maximum": 7},
                        "description": "可选重复星期（1=周一 … 7=周日）；不传则为单次闹钟",
                    },
                    "skip_ui": {"type": "boolean", "description": "是否尽量后台静默创建（默认 true）"},
                },
                "required": ["hour", "minute"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_set_timer",
            "description": "在主人手机上启动系统倒计时。",
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "integer", "minimum": 1, "maximum": 86400, "description": "倒计时总秒数（1-86400）"},
                    "message": {"type": "string", "description": "倒计时备注，例如「泡面」「番茄钟」"},
                    "skip_ui": {"type": "boolean", "description": "是否尽量后台直接启动（默认 true）"},
                },
                "required": ["seconds"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_show_alarms",
            "description": "打开主人手机的系统闹钟列表界面。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_open_app",
            "description": "打开主人手机上已安装的应用（支持中文名、简称或英文名，如微信、B站、高德地图、学习通、网易云音乐、设置等）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {"type": "string", "description": "要打开的应用名称或常用简称"},
                    "package_name": {"type": "string", "description": "可选精确包名（若已知）"},
                },
                "required": ["app_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_control",
            "description": "控制主人手机常用硬件与系统设置：手电筒、媒体/闹钟/铃声音量、勿扰模式、Wi-Fi/蓝牙/显示/声音设置页。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": sorted(_PHONE_CONTROL_TARGETS),
                        "description": "控制目标",
                    },
                    "action": {
                        "type": "string",
                        "enum": sorted(_PHONE_CONTROL_ACTIONS),
                        "description": "动作：on/off/toggle（开关）、set/up/down（音量）、open（打开设置页）",
                    },
                    "value": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "当 action=set 时指定的百分比（0-100）",
                    },
                },
                "required": ["target", "action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_navigate",
            "description": "在主人手机上拉起地图导航到指定目的地（优先高德地图/百度地图，回退系统地图）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "destination": {"type": "string", "description": "目的地名称或地址"},
                    "mode": {
                        "type": "string",
                        "enum": ["driving", "walking", "transit", "riding"],
                        "description": "出行方式（默认 driving）",
                    },
                },
                "required": ["destination"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_communicate",
            "description": "准备拨打电话或发送短信草稿（安全分级：手机端会弹窗请主人点击确认后再跳转到拨号盘/短信页，绝不静默外呼或静默发送）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["dial", "sms"], "description": "dial=拨号，sms=短信草稿"},
                    "target": {"type": "string", "description": "电话号码（若只知道联系人名字可填名字，但拨号/短信优先填号码）"},
                    "body": {"type": "string", "description": "短信正文草稿（仅 kind=sms 时使用）"},
                },
                "required": ["kind", "target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_calendar_add",
            "description": "向主人手机系统日历写入或预填一条日程事件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "日程标题"},
                    "start_ms": {"type": "integer", "description": "开始时间（Unix 毫秒时间戳）"},
                    "end_ms": {"type": "integer", "description": "结束时间（Unix 毫秒时间戳，须大于等于 start_ms）"},
                    "location": {"type": "string", "description": "可选地点"},
                    "description": {"type": "string", "description": "可选备注"},
                },
                "required": ["title", "start_ms", "end_ms"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_read_notifications",
            "description": "读取主人手机当前未读系统通知（需主人已在系统开启 BotHeart 通知使用权；自动跳过验证码/银行/支付类敏感通知），用于语音摘要播报。",
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {"type": "string", "description": "可选按应用筛选，如「微信」「QQ」「短信」"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "最多返回条数（默认 8）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_reply_notification",
            "description": "通过系统通知快捷回复（RemoteInput）免切屏回复某条聊天消息。安全分级：手机端会弹窗请主人点击确认后再发出。",
            "parameters": {
                "type": "object",
                "properties": {
                    "notification_key": {"type": "string", "description": "来自 phone_read_notifications 返回的 notification_key"},
                    "reply_text": {"type": "string", "description": "要发送的回复正文"},
                    "recipient_label": {"type": "string", "description": "收件人/会话名称（用于手机端确认卡片展示）"},
                },
                "required": ["notification_key", "reply_text", "recipient_label"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_ui_inspect",
            "description": "通过按需开启的无障碍服务查看当前手机屏幕的可点击控件与可见文本（自动跳过密码/验证码框）。v2 协议返回带编号 #i、归一化坐标 b:[x1,y1,x2,y2]（0-1000）、flags 与 snapshot_id 的精简控件树。",
            "parameters": {
                "type": "object",
                "properties": {
                    "max_nodes": {"type": "integer", "minimum": 1, "maximum": 80, "description": "最多返回的控件节点数（默认 60）"},
                    "include_vision": {"type": "boolean", "description": "是否按需附带 Set-of-Mark 编号截图（仅在无障碍节点极少或操作无变化时使用，敏感页自动拒绝）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_ui_act",
            "description": "通过按需开启的无障碍服务在当前手机界面执行受控操作。v2 优先使用 click_index（传 snapshot_id 与 index），节点缺失时才用 tap_xy（0-1000 归一化坐标）。涉及支付/转账/删除/提交订单/发送等高风险动作由手机端权威核验并弹窗请主人确认。",
            "parameters": {
                "type": "object",
                "properties": {
                    "op": {
                        "type": "string",
                        "enum": sorted(_UI_ACT_OPS),
                        "description": "操作类型：click_index / tap_xy / long_press / swipe / input_and_submit / wait_ms / recents / click_text / click_id / input_text / scroll_down / scroll_up / back / home",
                    },
                    "snapshot_id": {"type": "integer", "description": "来自最近一次 phone_ui_inspect 的 snapshot_id（click_index 必填，input_and_submit/long_press 可选）"},
                    "index": {"type": "integer", "minimum": 1, "maximum": 80, "description": "控件编号 #i（click_index 必填）"},
                    "x": {"type": "integer", "minimum": 0, "maximum": 1000, "description": "归一化横坐标（0-1000，tap_xy / 坐标 long_press）"},
                    "y": {"type": "integer", "minimum": 0, "maximum": 1000, "description": "归一化纵坐标（0-1000，tap_xy / 坐标 long_press）"},
                    "x1": {"type": "integer", "minimum": 0, "maximum": 1000, "description": "滑动起点横坐标（0-1000）"},
                    "y1": {"type": "integer", "minimum": 0, "maximum": 1000, "description": "滑动起点纵坐标（0-1000）"},
                    "x2": {"type": "integer", "minimum": 0, "maximum": 1000, "description": "滑动终点横坐标（0-1000）"},
                    "y2": {"type": "integer", "minimum": 0, "maximum": 1000, "description": "滑动终点纵坐标（0-1000）"},
                    "duration_ms": {"type": "integer", "minimum": 100, "maximum": 1500, "description": "滑动时长毫秒（默认 320）"},
                    "ms": {"type": "integer", "minimum": 100, "maximum": 3000, "description": "等待毫秒（仅 wait_ms 使用）"},
                    "target": {"type": "string", "description": "目标按钮文字或控件 ID（click_text / click_id / input_text 时使用）"},
                    "text": {"type": "string", "description": "要输入的文本（input_text / input_and_submit 使用）"},
                },
                "required": ["op"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_media_control",
            "description": "控制主人手机当前正在播放的音乐/视频媒体：播放/暂停、下一首、上一首、停止。",
            "parameters": {
                "type": "object",
                "properties": {
                    "op": {
                        "type": "string",
                        "enum": sorted(_MEDIA_OPS),
                        "description": "媒体操作：play_pause / play / pause / next / previous / stop",
                    },
                },
                "required": ["op"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_device_status",
            "description": "查询主人手机当前状态：电量百分比与是否充电、网络类型、音量、勿扰状态、是否正在播放音乐。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_find_contact",
            "description": "按姓名模糊查找主人手机通讯录中的联系人号码（需主人已授通讯录权限，仅返回前几条匹配，用于拨号/短信前核对）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "联系人姓名关键词，如「妈妈」「张三」"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_run_scene",
            "description": "一键执行组合手机场景：sleep（我要睡了：降音量+开勿扰+可选设明早闹钟+同步入睡状态）、morning（早安起床：关勿扰+恢复音量+报电量）、commute（我出门了：调音量+可选拉起导航+报电量）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "scene": {
                        "type": "string",
                        "enum": sorted(_SCENE_NAMES),
                        "description": "场景名：sleep / morning / commute",
                    },
                    "alarm_hour": {"type": "integer", "minimum": 0, "maximum": 23, "description": "可选：sleep 场景顺便设的明早闹钟小时"},
                    "alarm_minute": {"type": "integer", "minimum": 0, "maximum": 59, "description": "可选：sleep 场景顺便设的明早闹钟分钟"},
                    "destination": {"type": "string", "description": "可选：commute 场景顺便拉起导航的目的地"},
                },
                "required": ["scene"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_open_deeplink",
            "description": "1步直达常用国产 App 的安全搜索/功能页（严格白名单，不含任何支付/付款码/转账入口）：taobao_search / jd_search / meituan_search / amap_search / bilibili_search / netease_music_search / xiaohongshu_search / zhihu_search / baidu_search。",
            "parameters": {
                "type": "object",
                "properties": {
                    "entry_id": {
                        "type": "string",
                        "enum": [
                            "taobao_search", "jd_search", "meituan_search", "amap_search",
                            "bilibili_search", "netease_music_search", "xiaohongshu_search",
                            "zhihu_search", "baidu_search",
                        ],
                        "description": "白名单直达入口 ID",
                    },
                    "query": {"type": "string", "description": "搜索关键词"},
                },
                "required": ["entry_id", "query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_run_complex_task",
            "description": "启动专用多步手机操控循环（Phone Agent），在手机上自动完成跨 App 多步复杂任务（如美团搜奶茶加购、淘宝查快递、网易云搜歌播放等）。全程顶部显示急停胶囊，遇高危动作弹窗确认、遇登录/验证码暂停由主人接管。",
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "清晰的多步操作目标，例如「在美团搜索霸王茶姬并加购，停在支付前」"},
                    "budget": {"type": "integer", "minimum": 4, "maximum": 20, "description": "最大步数预算（默认 12，上限 20）"},
                },
                "required": ["goal"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_save_task_recipe",
            "description": "当主人明确要求「记住这个做法」时，保存刚刚成功完成的复杂手机任务的脱敏操作骨架（绝不保存输入原文与隐私信息）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "来自 phone_run_complex_task 返回的 task_id"},
                },
                "required": ["task_id"],
            },
        },
    },
]


def get_phone_tool_schemas(ui_protocol: int = 1) -> list[dict[str, Any]]:
    """按设备上报的 ui_protocol 协商下发工具定义：旧版（<2）仅暴露 v1 无障碍原语，新版（>=2）暴露全部 v2 原语。"""
    if ui_protocol >= 2:
        return list(PHONE_TOOL_SCHEMAS)
    schemas: list[dict[str, Any]] = []
    for item in PHONE_TOOL_SCHEMAS:
        fn = item.get("function", {})
        name = fn.get("name")
        if name == "phone_ui_inspect":
            schemas.append({
                "type": "function",
                "function": {
                    "name": "phone_ui_inspect",
                    "description": "通过按需开启的无障碍服务查看当前手机屏幕的可点击控件与可见文本（自动跳过密码/验证码框）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "max_nodes": {"type": "integer", "minimum": 1, "maximum": 80, "description": "最多返回的控件节点数（默认 40）"},
                        },
                    },
                },
            })
        elif name == "phone_ui_act":
            schemas.append({
                "type": "function",
                "function": {
                    "name": "phone_ui_act",
                    "description": "通过按需开启的无障碍服务在当前手机界面执行受控操作（点击文字/控件、输入文字、上下滚动、返回、回桌面）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "op": {
                                "type": "string",
                                "enum": sorted(_UI_ACT_OPS_V1),
                                "description": "操作类型：click_text / click_id / input_text / scroll_down / scroll_up / back / home",
                            },
                            "target": {"type": "string", "description": "目标按钮文字或控件 ID"},
                            "text": {"type": "string", "description": "要输入的文本（仅 input_text 时使用）"},
                        },
                        "required": ["op"],
                    },
                },
            })
        elif name in {"phone_open_deeplink", "phone_run_complex_task", "phone_save_task_recipe"}:
            # v1 旧客户端不暴露 Phase 2/3 工具
            continue
        else:
            schemas.append(item)
    return schemas


def _clean_text(value: Any, max_len: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("参数必须为字符串")
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def _require_int(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须为整数")
    if value < lo or value > hi:
        raise ValueError(f"{name} 超出允许范围 [{lo}, {hi}]")
    return value


def validate_phone_action(action_type: str, params: dict[str, Any]) -> tuple[dict[str, Any], bool, str]:
    """校验并规范化手机动作参数，返回 (normalized_params, requires_confirm, summary)。"""
    if not isinstance(params, dict):
        raise ValueError("动作参数必须为对象")

    if action_type == "set_alarm":
        hour = _require_int(params.get("hour"), "hour", 0, 23)
        minute = _require_int(params.get("minute"), "minute", 0, 59)
        message = _clean_text(params.get("message", ""), 80)
        raw_days = params.get("days")
        days: list[int] = []
        if raw_days is not None:
            if not isinstance(raw_days, list) or len(raw_days) > 7:
                raise ValueError("days 必须为长度不超过 7 的星期数组")
            seen: set[int] = set()
            for item in raw_days:
                d = _require_int(item, "days[]", 1, 7)
                if d not in seen:
                    seen.add(d)
                    days.append(d)
        skip_ui = bool(params.get("skip_ui", True))
        label = f"「{message}」" if message else ""
        return (
            {"hour": hour, "minute": minute, "message": message, "days": days, "skip_ui": skip_ui},
            False,
            f"设闹钟 {hour:02d}:{minute:02d}{label}",
        )

    if action_type == "set_timer":
        seconds = _require_int(params.get("seconds"), "seconds", 1, 86400)
        message = _clean_text(params.get("message", ""), 80)
        skip_ui = bool(params.get("skip_ui", True))
        label = f"「{message}」" if message else ""
        return (
            {"seconds": seconds, "message": message, "skip_ui": skip_ui},
            False,
            f"倒计时 {seconds} 秒{label}",
        )

    if action_type == "show_alarms":
        return {}, False, "查看系统闹钟"

    if action_type == "open_app":
        app_name = _clean_text(params.get("app_name", ""), 60)
        package_name = _clean_text(params.get("package_name", ""), 120)
        if not app_name and not package_name:
            raise ValueError("必须提供 app_name 或 package_name")
        if package_name and not _PACKAGE_RE.fullmatch(package_name):
            raise ValueError("package_name 格式无效")
        return (
            {"app_name": app_name, "package_name": package_name},
            False,
            f"打开应用「{app_name or package_name}」",
        )

    if action_type == "control":
        target = _clean_text(params.get("target", ""), 32).lower()
        action = _clean_text(params.get("action", ""), 16).lower()
        if target not in _PHONE_CONTROL_TARGETS:
            raise ValueError(f"不支持的控制目标：{target}")
        if action not in _PHONE_CONTROL_ACTIONS:
            raise ValueError(f"不支持的控制动作：{action}")
        allowed_by_target = {
            "flashlight": {"on", "off", "toggle"},
            "dnd": {"on", "off", "toggle"},
            "media_volume": {"up", "down", "set", "on", "off"},
            "alarm_volume": {"up", "down", "set", "on", "off"},
            "ring_volume": {"up", "down", "set", "on", "off"},
            "wifi_settings": {"open", "on"},
            "bluetooth_settings": {"open", "on"},
            "display_settings": {"open", "on"},
            "sound_settings": {"open", "on"},
        }
        if action not in allowed_by_target.get(target, _PHONE_CONTROL_ACTIONS):
            raise ValueError(f"目标 {target} 不支持动作 {action}")
        normalized: dict[str, Any] = {"target": target, "action": action}
        if action == "set":
            normalized["value"] = _require_int(params.get("value"), "value", 0, 100)
        elif params.get("value") is not None:
            normalized["value"] = _require_int(params.get("value"), "value", 0, 100)
        return normalized, False, f"调整手机设置 {target}:{action}"

    if action_type == "navigate":
        destination = _clean_text(params.get("destination", ""), 160)
        if not destination:
            raise ValueError("destination 不能为空")
        mode = _clean_text(params.get("mode", "driving"), 16).lower() or "driving"
        if mode not in _NAVIGATE_MODES:
            raise ValueError(f"不支持的出行方式：{mode}")
        return {"destination": destination, "mode": mode}, False, f"导航到「{destination}」"

    if action_type == "communicate":
        kind = _clean_text(params.get("kind", ""), 16).lower()
        if kind not in _COMMUNICATE_KINDS:
            raise ValueError(f"不支持的通信类型：{kind}")
        target = _clean_text(params.get("target", ""), 64)
        if not target:
            raise ValueError("target 不能为空")
        body = _clean_text(params.get("body", ""), 300) if kind == "sms" else ""
        verb = "拨号给" if kind == "dial" else "准备短信给"
        return {"kind": kind, "target": target, "body": body}, True, f"{verb} {target}"

    if action_type == "calendar_add":
        title = _clean_text(params.get("title", ""), 120)
        if not title:
            raise ValueError("title 不能为空")
        start_ms = _require_int(params.get("start_ms"), "start_ms", 946684800000, 4102444800000)
        end_ms = _require_int(params.get("end_ms"), "end_ms", start_ms, start_ms + 7 * 86400 * 1000)
        location = _clean_text(params.get("location", ""), 120)
        description = _clean_text(params.get("description", ""), 400)
        return (
            {
                "title": title,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "location": location,
                "description": description,
            },
            False,
            f"写入系统日历「{title}」",
        )

    if action_type == "read_notifications":
        app_name = _clean_text(params.get("app_name", ""), 60)
        limit = _require_int(params.get("limit", 8), "limit", 1, 20)
        label = f"（{app_name}）" if app_name else ""
        return {"app_name": app_name, "limit": limit}, False, f"读取未读通知{label}"

    if action_type == "reply_notification":
        key = _clean_text(params.get("notification_key", ""), 160)
        reply_text = _clean_text(params.get("reply_text", ""), 300)
        recipient = _clean_text(params.get("recipient_label", ""), 60)
        if not key or not reply_text or not recipient:
            raise ValueError("notification_key、reply_text、recipient_label 均不能为空")
        return (
            {"notification_key": key, "reply_text": reply_text, "recipient_label": recipient},
            True,
            f"快捷回复「{recipient}」：{reply_text[:40]}",
        )

    if action_type == "ui_inspect":
        max_nodes = _require_int(params.get("max_nodes", 60), "max_nodes", 1, 80)
        include_vision = bool(params.get("include_vision", False))
        norm_inspect: dict[str, Any] = {"max_nodes": max_nodes}
        if include_vision:
            norm_inspect["include_vision"] = True
        return norm_inspect, False, "读取当前页面控件结构"

    if action_type == "ui_act":
        op = _clean_text(params.get("op", ""), 24).lower()
        if op not in _UI_ACT_OPS:
            raise ValueError(f"不支持的界面操作：{op}")
        target = _clean_text(params.get("target", ""), 120)
        text = _clean_text(params.get("text", ""), 300)
        norm_act: dict[str, Any] = {"op": op}
        if target:
            norm_act["target"] = target
        if text:
            norm_act["text"] = text

        if op in {"click_text", "click_id"} and not target:
            raise ValueError(f"{op} 必须提供 target")
        if op in {"input_text", "input_and_submit"} and not text:
            raise ValueError(f"{op} 必须提供 text")

        if op == "click_index":
            norm_act["snapshot_id"] = _require_int(params.get("snapshot_id"), "snapshot_id", 1, 9_999_999_999_999_999)
            norm_act["index"] = _require_int(params.get("index"), "index", 1, 80)
        elif op == "tap_xy":
            norm_act["x"] = _require_int(params.get("x"), "x", 0, 1000)
            norm_act["y"] = _require_int(params.get("y"), "y", 0, 1000)
        elif op == "long_press":
            if params.get("index") is not None:
                norm_act["snapshot_id"] = _require_int(params.get("snapshot_id"), "snapshot_id", 1, 9_999_999_999_999_999)
                norm_act["index"] = _require_int(params.get("index"), "index", 1, 80)
            else:
                norm_act["x"] = _require_int(params.get("x"), "x", 0, 1000)
                norm_act["y"] = _require_int(params.get("y"), "y", 0, 1000)
        elif op == "swipe":
            norm_act["x1"] = _require_int(params.get("x1"), "x1", 0, 1000)
            norm_act["y1"] = _require_int(params.get("y1"), "y1", 0, 1000)
            norm_act["x2"] = _require_int(params.get("x2"), "x2", 0, 1000)
            norm_act["y2"] = _require_int(params.get("y2"), "y2", 0, 1000)
            norm_act["duration_ms"] = _require_int(params.get("duration_ms", 320), "duration_ms", 100, 1500)
        elif op == "input_and_submit":
            if params.get("index") is not None:
                norm_act["snapshot_id"] = _require_int(params.get("snapshot_id"), "snapshot_id", 1, 9_999_999_999_999_999)
                norm_act["index"] = _require_int(params.get("index"), "index", 1, 80)
        elif op == "wait_ms":
            norm_act["ms"] = _require_int(params.get("ms", 600), "ms", 100, 3000)

        combined_lower = f"{target} {text}".lower()
        is_high_risk = op in {"click_text", "click_id", "input_text", "input_and_submit"} and any(
            kw in combined_lower for kw in _HIGH_RISK_UI_KEYWORDS
        )
        summary_map = {
            "click_text": f"点击界面按钮「{target}」",
            "click_id": f"点击控件 {target}",
            "click_index": f"点击界面控件 #{norm_act.get('index', '')}",
            "tap_xy": f"点击屏幕坐标 ({norm_act.get('x', 0)}, {norm_act.get('y', 0)})",
            "long_press": f"长按控件 #{norm_act['index']}" if "index" in norm_act else f"长按坐标 ({norm_act.get('x', 0)}, {norm_act.get('y', 0)})",
            "swipe": "滑动当前页面",
            "input_text": f"在「{target or '当前输入框'}」输入：{text[:32]}",
            "input_and_submit": f"输入并搜索：{text[:32]}",
            "wait_ms": f"等待页面加载 {norm_act.get('ms', 600)}ms",
            "scroll_down": "向下滚动当前页面",
            "scroll_up": "向上滚动当前页面",
            "back": "返回上一页",
            "home": "回到手机桌面",
            "recents": "打开最近任务",
        }
        return (
            norm_act,
            is_high_risk,
            summary_map[op],
        )

    if action_type == "media_control":
        op = _clean_text(params.get("op", ""), 20).lower()
        if op not in _MEDIA_OPS:
            raise ValueError(f"不支持的媒体操作：{op}")
        labels = {
            "play_pause": "切换播放/暂停",
            "play": "继续播放媒体",
            "pause": "暂停媒体播放",
            "next": "切换下一首",
            "previous": "切换上一首",
            "stop": "停止媒体播放",
        }
        return {"op": op}, False, labels[op]

    if action_type == "device_status":
        return {}, False, "查询手机电量与系统状态"

    if action_type == "find_contact":
        query = _clean_text(params.get("query", ""), 40)
        if not query:
            raise ValueError("query 不能为空")
        return {"query": query}, False, f"查找联系人「{query}」"

    if action_type == "run_scene":
        scene = _clean_text(params.get("scene", ""), 20).lower()
        if scene not in _SCENE_NAMES:
            raise ValueError(f"不支持的组合场景：{scene}")
        norm: dict[str, Any] = {"scene": scene}
        if params.get("alarm_hour") is not None:
            norm["alarm_hour"] = _require_int(params.get("alarm_hour"), "alarm_hour", 0, 23)
            norm["alarm_minute"] = _require_int(params.get("alarm_minute", 0), "alarm_minute", 0, 59)
        dest = _clean_text(params.get("destination", ""), 160)
        if dest:
            norm["destination"] = dest
        scene_labels = {"sleep": "执行睡前场景", "morning": "执行早安场景", "commute": "执行出门场景"}
        return norm, False, scene_labels[scene]

    if action_type == "open_deeplink":
        from botheart.core.phone_recipes import resolve_deeplink

        entry_id = _clean_text(params.get("entry_id", ""), 40).lower()
        query = _clean_text(params.get("query", ""), 80)
        resolved = resolve_deeplink(entry_id, query)
        return (
            {
                "entry_id": resolved["entry_id"],
                "package": resolved["package"],
                "uri": resolved["uri"],
                "query": resolved["query"],
            },
            False,
            f"直达「{resolved['app_name']}」搜索：{resolved['query'][:20]}",
        )

    raise ValueError(f"不支持的手机动作类型：{action_type}")


@dataclass
class DeviceCapabilities:
    supports_phone_actions: bool = False
    assistant_active: bool = False
    ui_protocol: int = 1
    voice_metrics: dict[str, int | float] = field(default_factory=dict)
    installed_apps: list[dict[str, str]] = field(default_factory=list)
    updated_at: float = field(default_factory=time.monotonic)


@dataclass
class PendingPhoneAction:
    request_id: str
    channel_key: str
    device_id: str
    action_type: str
    params: dict[str, Any]
    requires_confirm: bool
    summary: str
    created_at: float
    expires_at: float
    future: asyncio.Future[dict[str, Any]]
    completed: bool = False

    def wire_payload(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "action": self.action_type,
            "params": self.params,
            "requires_confirm": self.requires_confirm,
            "summary": self.summary,
            "expires_in_sec": max(1, int(self.expires_at - time.monotonic())),
        }


StreamSink = Callable[[dict[str, Any]], Awaitable[None]]


class PhoneActionBroker:
    """进程内伴侣手机动作实时路由与回执协调器。"""

    def __init__(self) -> None:
        self._capabilities: dict[tuple[str, str], DeviceCapabilities] = {}
        self._sinks: dict[tuple[str, str], list[StreamSink]] = {}
        self._pending: dict[str, PendingPhoneAction] = {}

    def _prune(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        expired_caps = [
            key for key, cap in self._capabilities.items()
            if now - cap.updated_at > CAPABILITY_TTL_SEC
        ]
        for key in expired_caps:
            self._capabilities.pop(key, None)

        expired_actions = [
            rid for rid, item in self._pending.items()
            if item.completed or now >= item.expires_at
        ]
        for rid in expired_actions:
            item = self._pending.pop(rid, None)
            if item is not None and not item.future.done():
                item.future.set_result({"ok": False, "message": "手机端操作已超时未回执。"})

    def register_capabilities(
        self,
        channel_key: str,
        device_id: str,
        *,
        supports_phone_actions: bool = True,
        assistant_active: bool = False,
        ui_protocol: int | None = None,
        voice_metrics: dict[str, int | float] | None = None,
        installed_apps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if not channel_key or not device_id:
            return {"supports_phone_actions": False, "apps_count": 0}
        self._prune()
        key = (channel_key, device_id)
        existing = self._capabilities.get(key)
        sanitized_apps: list[dict[str, str]]
        if installed_apps is not None:
            sanitized_apps = []
            seen_pkg: set[str] = set()
            for raw in installed_apps[:MAX_INSTALLED_APPS]:
                if not isinstance(raw, dict):
                    continue
                pkg = _clean_text(raw.get("package", ""), 120)
                label = _clean_text(raw.get("label", ""), 60)
                if not pkg or not _PACKAGE_RE.fullmatch(pkg) or pkg in seen_pkg:
                    continue
                seen_pkg.add(pkg)
                sanitized_apps.append({"package": pkg, "label": label or pkg})
        elif existing is not None:
            sanitized_apps = existing.installed_apps
        else:
            sanitized_apps = []

        if ui_protocol is not None:
            resolved_ui_proto = max(1, min(10, int(ui_protocol)))
        elif existing is not None:
            resolved_ui_proto = existing.ui_protocol
        else:
            resolved_ui_proto = 1

        if voice_metrics is not None:
            sanitized_metrics: dict[str, int | float] = {}
            for k, v in list(voice_metrics.items())[:24]:
                clean_k = _clean_text(str(k), 40)
                if not clean_k or isinstance(v, bool) or not isinstance(v, (int, float)):
                    continue
                if v < 0 or v > 1_000_000_000:
                    continue
                sanitized_metrics[clean_k] = v
        elif existing is not None:
            sanitized_metrics = existing.voice_metrics
        else:
            sanitized_metrics = {}

        cap = DeviceCapabilities(
            supports_phone_actions=bool(supports_phone_actions),
            assistant_active=bool(assistant_active),
            ui_protocol=resolved_ui_proto,
            voice_metrics=sanitized_metrics,
            installed_apps=sanitized_apps,
            updated_at=time.monotonic(),
        )
        self._capabilities[key] = cap
        return {
            "supports_phone_actions": cap.supports_phone_actions,
            "assistant_active": cap.assistant_active,
            "ui_protocol": cap.ui_protocol,
            "apps_count": len(cap.installed_apps),
        }

    def get_ui_protocol(self, channel_key: str, device_id: str) -> int:
        if not channel_key or not device_id:
            return 1
        self._prune()
        cap = self._capabilities.get((channel_key, device_id))
        return cap.ui_protocol if cap is not None else 1

    def get_voice_metrics(self, channel_key: str, device_id: str) -> dict[str, int | float]:
        self._prune()
        cap = self._capabilities.get((channel_key, device_id))
        return dict(cap.voice_metrics) if cap is not None else {}

    def has_phone_actions(self, channel_key: str, device_id: str) -> bool:
        if not channel_key or not device_id:
            return False
        self._prune()
        cap = self._capabilities.get((channel_key, device_id))
        return bool(cap and cap.supports_phone_actions)

    def resolve_installed_package(self, channel_key: str, device_id: str, app_name: str) -> str:
        """若设备上报了应用列表，辅助精确/包含匹配包名（未命中返回空字符串，由手机端模糊匹配）。"""
        self._prune()
        cap = self._capabilities.get((channel_key, device_id))
        if not cap or not cap.installed_apps or not app_name:
            return ""
        needle = app_name.strip().lower()
        for app in cap.installed_apps:
            if app["label"].lower() == needle or app["package"].lower() == needle:
                return app["package"]
        for app in cap.installed_apps:
            if needle in app["label"].lower():
                return app["package"]
        return ""

    @contextlib.contextmanager
    def bind_stream_sink(self, channel_key: str, device_id: str, sink: StreamSink):
        key = (channel_key, device_id)
        stack = self._sinks.setdefault(key, [])
        stack.append(sink)
        try:
            yield
        finally:
            cur = self._sinks.get(key)
            if cur is not None:
                for i in range(len(cur) - 1, -1, -1):
                    if cur[i] is sink:
                        cur.pop(i)
                        break
                if not cur:
                    self._sinks.pop(key, None)

    async def push_event(self, channel_key: str, device_id: str, event_payload: dict[str, Any]) -> bool:
        """向当前活跃的伴侣流式连接推送状态事件（如 Phone Agent task_state 迷你胶囊/接管切换）。"""
        stack = self._sinks.get((channel_key, device_id))
        sink = stack[-1] if stack else None
        if sink is None:
            return False
        try:
            await asyncio.wait_for(sink(event_payload), timeout=3.0)
            return True
        except Exception:
            return False

    async def dispatch_and_wait(
        self,
        channel_key: str,
        device_id: str,
        action_type: str,
        params: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if not self.has_phone_actions(channel_key, device_id):
            return {"ok": False, "message": "当前手机端未启用控机能力或已离线。"}

        normalized, requires_confirm, summary = validate_phone_action(action_type, params)
        if action_type == "open_app" and not normalized.get("package_name") and normalized.get("app_name"):
            matched_pkg = self.resolve_installed_package(channel_key, device_id, normalized["app_name"])
            if matched_pkg:
                normalized["package_name"] = matched_pkg

        self._prune()
        active_for_device = sum(
            1 for item in self._pending.values()
            if item.channel_key == channel_key and item.device_id == device_id and not item.completed
        )
        if active_for_device >= MAX_PENDING_PER_DEVICE:
            return {"ok": False, "message": "当前待执行的手机动作过多，请稍后再试。"}

        loop = asyncio.get_running_loop()
        now = time.monotonic()
        # ui_act 可能由手机端权威门禁动态升级为确认卡，统一给予 CONFIRM_WAIT_TIMEOUT_SEC 等待窗口
        wait_sec = timeout if timeout is not None else (
            CONFIRM_WAIT_TIMEOUT_SEC if (requires_confirm or action_type == "ui_act") else DEFAULT_WAIT_TIMEOUT_SEC
        )
        # P0-4：统一服务端等待超时与动作 TTL，避免 45s 超时后 60s TTL 产生客户端过期误执行窗口
        ttl_sec = wait_sec
        request_id = uuid4().hex
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        entry = PendingPhoneAction(
            request_id=request_id,
            channel_key=channel_key,
            device_id=device_id,
            action_type=action_type,
            params=normalized,
            requires_confirm=requires_confirm,
            summary=summary,
            created_at=now,
            expires_at=now + ttl_sec,
            future=future,
        )
        self._pending[request_id] = entry
        try:
            stack = self._sinks.get((channel_key, device_id))
            sink = stack[-1] if stack else None
            if sink is not None:
                try:
                    await asyncio.wait_for(
                        sink({"type": "device_action", "action": entry.wire_payload()}),
                        timeout=5.0,
                    )
                except Exception:
                    return {"ok": False, "message": "向手机推送控制指令失败，请检查网络连接。"}

            try:
                result = await asyncio.wait_for(future, timeout=wait_sec)
                return result
            except asyncio.TimeoutError:
                entry.completed = True
                if requires_confirm:
                    return {"ok": False, "message": "等待手机端主人确认超时，已取消该操作。"}
                return {"ok": False, "message": "等待手机执行回执超时，请确认 App 保持前台或语音浮层在线。"}
        finally:
            entry.completed = True
            self._pending.pop(request_id, None)

    def list_pending(self, channel_key: str, device_id: str) -> list[dict[str, Any]]:
        self._prune()
        return [
            item.wire_payload()
            for item in self._pending.values()
            if item.channel_key == channel_key and item.device_id == device_id and not item.completed
        ]

    def complete_action(
        self,
        request_id: str,
        *,
        channel_key: str,
        device_id: str,
        ok: bool,
        message: str = "",
        details: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """接收手机端回执。校验 request_id、设备归属、未过期且未重放。"""
        self._prune()
        entry = self._pending.get(request_id)
        if entry is None:
            return False, "动作不存在或已过期。"
        if entry.channel_key != channel_key or entry.device_id != device_id:
            return False, "设备身份与动作归属不匹配。"
        if entry.completed or entry.future.done():
            return False, "该动作已提交过回执。"

        entry.completed = True
        self._pending.pop(request_id, None)
        payload: dict[str, Any] = {
            "ok": bool(ok),
            "message": _clean_text(message, 400) or ("已在手机上完成。" if ok else "手机端执行失败。"),
            "action": entry.action_type,
        }
        if isinstance(details, dict) and details:
            safe_details: dict[str, Any] = {}
            total_str_chars = 0
            str_limit = 9000 if entry.action_type == "ui_inspect" else 2800
            for k, v in list(details.items())[:16]:
                if isinstance(k, str) and len(k) <= 40:
                    if k == "som_image_b64":
                        # 仅 ui_inspect 允许内存态 SoM 截图回传（≤380KB Base64），绝不落盘
                        if entry.action_type == "ui_inspect" and isinstance(v, str) and 0 < len(v) <= 380_000:
                            safe_details[k] = v
                        continue
                    if isinstance(v, str):
                        budget = max(0, str_limit - total_str_chars)
                        if budget <= 0:
                            continue
                        clipped = _clip_detail_string(k, v, budget)
                        total_str_chars += len(clipped)
                        safe_details[k] = clipped
                    elif isinstance(v, (int, float, bool)) or v is None:
                        safe_details[k] = v
            if safe_details:
                payload["details"] = safe_details
        entry.future.set_result(payload)
        return True, "ok"

    def revoke_device(self, channel_key: str, device_id: str) -> None:
        key = (channel_key, device_id)
        self._capabilities.pop(key, None)
        self._sinks.pop(key, None)
        to_cancel = [
            rid for rid, item in self._pending.items()
            if item.channel_key == channel_key and item.device_id == device_id
        ]
        for rid in to_cancel:
            item = self._pending.pop(rid, None)
            if item is not None:
                item.completed = True
                if not item.future.done():
                    item.future.set_result({"ok": False, "message": "设备授权已撤销，操作已取消。"})

    def revoke_device_by_id(self, device_id: str) -> None:
        if not device_id:
            return
        keys = [k for k in list(self._capabilities) if k[1] == device_id]
        keys += [k for k in list(self._sinks) if k[1] == device_id and k not in keys]
        for ch_key, dev_id in keys:
            self.revoke_device(ch_key, dev_id)
        to_cancel = [rid for rid, item in self._pending.items() if item.device_id == device_id]
        for rid in to_cancel:
            item = self._pending.pop(rid, None)
            if item is not None:
                item.completed = True
                if not item.future.done():
                    item.future.set_result({"ok": False, "message": "设备授权已撤销，操作已取消。"})


def _clip_detail_string(key: str, value: str, budget: int) -> str:
    """对 JSON 数组回执字段按完整条目裁剪，避免把内部 JSON 拦腰截断。"""
    if len(value) <= budget:
        return value
    if key.endswith("_json"):
        if budget < 2:
            return ""
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                kept: list[Any] = []
                for item in parsed:
                    candidate = json.dumps([*kept, item], ensure_ascii=False)
                    if len(candidate) > budget:
                        break
                    kept.append(item)
                return json.dumps(kept, ensure_ascii=False)
        except (ValueError, TypeError):
            pass
    return value[:budget]


phone_actions = PhoneActionBroker()
