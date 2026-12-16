"""执行入口使用的内置工具能力清单。"""
import json
import re

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")

_AUTO = {
    "calc": frozenset({"calculate"}),
    "github_read": frozenset({"github_repository", "github_latest_release", "github_recent_releases"}),
    "github_watch": frozenset({"github_monitor_status", "github_discover", "github_to_task"}),
    "public_reader": frozenset({"public_fetch"}),
    "web_search": frozenset({"web_search"}),
    "autonomous_reading": frozenset({"autonomous_reading"}),
    "self_memory": frozenset({"self_memory"}),
    "person_profile": frozenset({"person_profile"}),
    "self_state": frozenset({"self_state"}),
    "workbench": frozenset({"workbench", "work_skills", "care_thread"}),
    "reminder": frozenset({"schedule_reminder", "list_reminders", "cancel_reminder", "manage_reminder", "reminder_history"}),
    "agenda": frozenset({"agenda"}),
    "ysu": frozenset({"ysu_course_reminder", "ysu_schedule", "ysu_agenda_sync", "ysu_campus_info", "ysu_empty_rooms"}),
    "tasks": frozenset({"task_create", "task_list", "task_claim", "task_update_status", "task_detail", "task_assign", "task_release"}),
    "agentmeter": frozenset({"agentmeter_status", "agentmeter_set_alerts"}),
    "life_plan": frozenset({"life_daily_brief"}),
    "plugin_studio": frozenset({"plugin_studio_inspect"}),
    "plugin_bridge": frozenset({"plugin_commands_catalog", "run_plugin_command"}),
}


def classify_tool(plugin: str, name: str, sensitive: bool) -> str:
    """未登记或明确标记敏感的工具均须人工审批。"""
    return "auto" if not sensitive and name in _AUTO.get(plugin, ()) else "human"


def _reject_constant(value: str) -> None:
    raise ValueError(value)


def _strip_trailing_commas_outside_strings(text: str) -> str:
    """仅删除 JSON 字符串字面量外部的尾逗号（,}/,]），绝不改写字符串内容（R7-05）。"""
    out: list[str] = []
    in_str = False
    escaped = False
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def repair_tool_arguments(arguments: str | None) -> str:
    """对模型常见的轻量 JSON 瑕疵做保守修复（空白→{}、代码围栏、字符串外尾逗号）。

    若原字符串已是合法 JSON 对象则原样返回；仅在修复后可解析为合法 JSON 对象时
    返回规范化 JSON，否则返回原字符串交由上层校验。
    """
    raw = "" if arguments is None else str(arguments)
    stripped = raw.strip()
    if not stripped:
        return "{}"
    try:
        existing = json.loads(raw, parse_constant=_reject_constant)
        if isinstance(existing, dict):
            return raw
    except (ValueError, TypeError):
        pass
    cleaned = _FENCE_RE.sub("", stripped).strip()
    for candidate in (cleaned, _strip_trailing_commas_outside_strings(cleaned)):
        try:
            value = json.loads(candidate, parse_constant=_reject_constant)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict):
            return json.dumps(value, ensure_ascii=False)
    return raw


def parse_tool_arguments(arguments: str) -> dict:
    value = json.loads(arguments, parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError('expected a JSON object')
    return value
