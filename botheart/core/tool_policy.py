"""执行入口使用的内置工具能力清单。"""
import json

_AUTO = {
    "calc": frozenset({"calculate"}),
    "github_read": frozenset({"github_repository", "github_latest_release", "github_recent_releases"}),
    "github_invite": frozenset({"github_join_team"}),
    "github_watch": frozenset({"github_monitor_status"}),
    "public_reader": frozenset({"public_fetch"}),
    "web_search": frozenset({"web_search"}),
    "autonomous_reading": frozenset({"autonomous_reading"}),
    "self_memory": frozenset({"self_memory"}),
    "person_profile": frozenset({"person_profile"}),
    "self_state": frozenset({"self_state"}),
    "workbench": frozenset({"workbench", "work_skills"}),
    "reminder": frozenset({"schedule_reminder", "list_reminders", "cancel_reminder", "manage_reminder", "reminder_history"}),
    "agenda": frozenset({"agenda"}),
    "ysu": frozenset({"ysu_course_reminder", "ysu_schedule", "ysu_agenda_sync"}),
    "tasks": frozenset({"task_create", "task_list", "task_claim", "task_update_status", "task_detail", "task_assign", "task_release"}),
}


def classify_tool(plugin: str, name: str, sensitive: bool) -> str:
    """未登记或明确标记敏感的工具均须人工审批。"""
    return "auto" if not sensitive and name in _AUTO.get(plugin, ()) else "human"


def _reject_constant(value: str) -> None:
    raise ValueError(value)


def parse_tool_arguments(arguments: str) -> dict:
    value = json.loads(arguments, parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError('expected a JSON object')
    return value
