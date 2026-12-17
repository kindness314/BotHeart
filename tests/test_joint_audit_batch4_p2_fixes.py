"""联合审计 Batch 4.1（P2 细节清理：状态缓存、代理、日程、任务、YSU/AnyRouter/Douyin、.env.example）回归测试。"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from botheart.config import Settings
from botheart.plugins.builtin import agenda as agenda_mod
from botheart.plugins.builtin import tasks as tasks_mod


def test_p2_agenda_dahoutian_does_not_match_houtian():
    """“大后天”只能匹配 +3 天，不得误匹配“后天”(+2 天)。"""
    tz = agenda_mod._tz()
    base = datetime(2026, 12, 17, 10, 0, tzinfo=tz)
    ts = base.timestamp()
    day_plus_2 = (base + timedelta(days=2)).replace(hour=14, minute=0).isoformat()
    day_plus_3 = (base + timedelta(days=3)).replace(hour=14, minute=0).isoformat()
    assert agenda_mod._time_is_explicit("大后天下午2点开会", day_plus_2, ts) is False
    assert agenda_mod._time_is_explicit("大后天下午2点开会", day_plus_3, ts) is True
    assert agenda_mod._time_is_explicit("后天下午2点开会", day_plus_2, ts) is True


def test_p2_tasks_tool_mutation_prefixes_failure_for_outcome_tracking():
    """任务工具写操作 ok=False 时必须带失败前缀，避免被编排器记为 succeeded。"""
    assert tasks_mod._mutation_reply(False, "任务已被他人认领", for_tool=True).startswith("操作失败：")
    assert tasks_mod._mutation_reply(True, "已认领 T-0001", for_tool=True) == "已认领 T-0001"
    assert tasks_mod._mutation_reply(False, "任务已被他人认领", for_tool=False) == "任务已被他人认领"


def test_p2_env_example_has_no_duplicates_or_dead_keys():
    """根目录 .env.example 不得包含重复键或已废弃死键。"""
    repo_root = Path(__file__).resolve().parents[1]
    lines = (repo_root / ".env.example").read_text(encoding="utf-8").splitlines()
    keys = []
    for line in lines:
        s = line.strip()
        if s.startswith("#"):
            s = s.lstrip("#").strip()
        if "=" in s and s.split("=", 1)[0].strip().startswith("BOTHEART_"):
            keys.append(s.split("=", 1)[0].strip())
    cnt = Counter(keys)
    dups = {k: v for k, v in cnt.items() if v > 1}
    assert dups == {}
    cfg_keys = {"BOTHEART_" + name.upper() for name in Settings.model_fields}
    dead = sorted(set(keys) - cfg_keys)
    assert dead == []
    assert "BOTHEART_GUARDRAIL_LOCK_ON_UNKNOWN_USAGE" in keys
    assert "BOTHEART_AGENT_MAX_CONCURRENT_TURNS" in keys


def test_p2_panel_proxy_client_headers_preserves_raw_non_ascii_bytes():
    """PanelProxy._client_headers 基于 raw_headers 透传原始字节，不对非 ASCII 头抛 UnicodeEncodeError。"""
    import importlib.util

    repo_root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("panel_proxy_p2", repo_root / "desktop" / "panel_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    proxy = mod.PanelProxy(static_dir=None, api_url="http://127.0.0.1:8080", port=0)
    fake_upstream = SimpleNamespace(
        status=200,
        headers={"X-Custom": "中文值", "Date": "Thu, 17 Dec 2026 00:00:00 GMT", "Server": "uvicorn"},
        raw_headers=[
            (b"X-Custom", "中文值".encode("utf-8")),
            (b"Date", b"Thu, 17 Dec 2026 00:00:00 GMT"),
            (b"Server", b"uvicorn"),
            (b"Set-Cookie", b"bh_desktop_session=evil; Path=/"),
            (b"Set-Cookie", b"other=ok; Path=/"),
        ],
    )
    out = proxy._client_headers(fake_upstream)
    assert (b"x-custom", "中文值".encode("utf-8")) in out
    assert (b"set-cookie", b"other=ok; Path=/") in out
    assert all(k not in (b"date", b"server") for k, _ in out)
    assert not any(b"bh_desktop_session" in v for _, v in out)
