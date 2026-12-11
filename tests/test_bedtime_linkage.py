"""QQ 早睡提醒与 Android 伴侣手机使用状态联动测试。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from botheart.core.db import DB
from botheart.core.scheduler import SchedulerService
from botheart.identity.bedtime_presence import (
    is_bedtime_reminder,
    read_bedtime_presence,
    record_bedtime_presence,
    should_suppress_bedtime_reminder,
)
from botheart.schemas.message import ChannelType, ChatChannel, OutgoingMessage, Platform, extract_text

CST = timezone(timedelta(hours=8))


def _ts(year: int, month: int, day: int, hour: int, minute: int) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=CST).timestamp()


class _FakeAdapter:
    def __init__(self) -> None:
        self.connected = True
        self.sent: list[tuple[str, str]] = []

    async def send_proactive(self, channel: ChatChannel, segments):
        text = extract_text(segments)
        self.sent.append((channel.key(), text))
        return OutgoingMessage(channel=channel, segments=segments, group_msg_id=f"msg-{len(self.sent)}")


async def _make_db(tmp_path: Path) -> DB:
    db = DB(tmp_path / "bedtime.db")
    await db.init()
    return db


@pytest.mark.asyncio
async def test_bedtime_reminder_classification():
    # 三条真实生产早睡提醒都应命中
    assert is_bedtime_reminder({
        "origin": "", "kind": "recurring", "time_of_day": "23:50",
        "content": "睡了。手机放下，屏幕关掉，12:20 前必须躺下。",
    })
    assert is_bedtime_reminder({
        "origin": "", "kind": "recurring", "time_of_day": "00:20",
        "content": "00:20 了。这次不是商量——手机扣在桌上，起身洗漱，躺下。",
    })
    assert is_bedtime_reminder({
        "origin": "", "kind": "recurring", "time_of_day": "00:50",
        "content": "还没睡？00:50 了。手机放下去，现在睡还来得及。",
    })
    # 非早睡深夜事务提醒不得误伤
    assert not is_bedtime_reminder({
        "origin": "", "kind": "recurring", "time_of_day": "00:10",
        "content": "提交概率论线上作业",
    })
    # 日程/课程来源提醒不得误伤
    assert not is_bedtime_reminder({
        "origin": "ysu-agenda", "kind": "recurring", "time_of_day": "23:50",
        "content": "早睡复习",
    })
    # 白天提醒不得误伤
    assert not is_bedtime_reminder({
        "origin": "", "kind": "recurring", "time_of_day": "14:00",
        "content": "午休早睡一下",
    })


@pytest.mark.asyncio
async def test_suppress_and_resume_lifecycle(tmp_path: Path):
    db = await _make_db(tmp_path)
    try:
        ch = "qq:private:10001"
        r_2350 = {"origin": "", "kind": "recurring", "time_of_day": "23:50", "content": "睡了，放下手机躺下"}
        r_0020 = {"origin": "", "kind": "recurring", "time_of_day": "00:20", "content": "00:20 了，手机扣桌上躺下"}
        r_0050 = {"origin": "", "kind": "recurring", "time_of_day": "00:50", "content": "还没睡？现在睡还来得及"}

        # 1) 无上报时保守照常发
        sup, reason = await should_suppress_bedtime_reminder(db, ch, r_2350, now=_ts(2026, 12, 10, 23, 50))
        assert not sup and reason == "linkage_disabled_or_absent"

        # 2) 手机亮屏使用中 → 照常发
        await record_bedtime_presence(db, ch, enabled=True, in_use=True, now=_ts(2026, 12, 10, 23, 49))
        sup, reason = await should_suppress_bedtime_reminder(db, ch, r_2350, now=_ts(2026, 12, 10, 23, 50))
        assert not sup and reason == "phone_in_use"

        # 3) 刚息屏 4 分钟（不足 10 分钟阈值）→ 照常发
        await record_bedtime_presence(
            db, ch, enabled=True, in_use=False,
            screen_off_since=_ts(2026, 12, 10, 23, 46),
            now=_ts(2026, 12, 10, 23, 47),
        )
        sup, reason = await should_suppress_bedtime_reminder(db, ch, r_2350, now=_ts(2026, 12, 10, 23, 50))
        assert not sup and reason == "idle_below_threshold"

        # 4) 息屏已达 14 分钟 → 23:50 跳过并确认当晚睡眠周期
        await record_bedtime_presence(
            db, ch, enabled=True, in_use=False,
            screen_off_since=_ts(2026, 12, 10, 23, 36),
            now=_ts(2026, 12, 10, 23, 48),
        )
        sup, reason = await should_suppress_bedtime_reminder(db, ch, r_2350, now=_ts(2026, 12, 10, 23, 50))
        assert sup and reason == "phone_idle_confirmed"

        # 5) 手机进入深度 Doze 超过 30 分钟无新心跳，但当晚周期已确认入睡 → 00:20 与 00:50 也跳过
        sup, reason = await should_suppress_bedtime_reminder(db, ch, r_0020, now=_ts(2026, 12, 11, 0, 20))
        assert sup and reason == "same_night_asleep_continuity"
        sup, reason = await should_suppress_bedtime_reminder(db, ch, r_0050, now=_ts(2026, 12, 11, 0, 50))
        assert sup and reason == "same_night_asleep_continuity"

        # 6) 中途 00:10 重新亮屏使用 → 清除当晚入睡标记 → 00:20 恢复发送
        await record_bedtime_presence(db, ch, enabled=True, in_use=True, now=_ts(2026, 12, 11, 0, 10))
        state = await read_bedtime_presence(db, ch)
        assert state is not None and state["asleep_cycle"] is None
        sup, reason = await should_suppress_bedtime_reminder(db, ch, r_0020, now=_ts(2026, 12, 11, 0, 20))
        assert not sup and reason == "phone_in_use"

        # 7) 明晚新周期（2026-12-11 23:50）：昨晚确认入睡不会误伤今晚，且超时无上报保守照常发
        await record_bedtime_presence(
            db, ch, enabled=True, in_use=False,
            screen_off_since=_ts(2026, 12, 10, 23, 36),
            now=_ts(2026, 12, 10, 23, 48),
        )
        sup, reason = await should_suppress_bedtime_reminder(db, ch, r_2350, now=_ts(2026, 12, 11, 23, 50))
        assert not sup and reason == "stale_report_conservative_send"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_stale_report_without_confirmed_sleep_falls_back_to_send(tmp_path: Path):
    db = await _make_db(tmp_path)
    try:
        ch = "qq:private:10001"
        r_0020 = {"origin": "", "kind": "recurring", "time_of_day": "00:20", "content": "00:20 了，手机放下躺下"}
        # 23:40 刚锁屏 2 分钟后 App 被杀掉（未满 10 分钟确认入睡），00:20 已超 30 分钟无上报 → 保守照常发
        await record_bedtime_presence(
            db, ch, enabled=True, in_use=False,
            screen_off_since=_ts(2026, 12, 10, 23, 38),
            now=_ts(2026, 12, 10, 23, 40),
        )
        sup, reason = await should_suppress_bedtime_reminder(db, ch, r_0020, now=_ts(2026, 12, 11, 0, 20))
        assert not sup and reason == "stale_report_conservative_send"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_scheduler_skips_and_advances_recurring_bedtime_task(tmp_path: Path, monkeypatch):
    db = await _make_db(tmp_path)
    try:
        ch = "qq:private:10001"
        await db.kv_set(ch, "0")
        adapter = _FakeAdapter()
        sched = SchedulerService(db, {Platform.QQ: adapter})

        due_at = _ts(2026, 12, 10, 23, 50)
        await db.execute(
            "INSERT INTO scheduled_tasks(id,channel_key,kind,run_at,time_of_day,weekdays,until_date,content,created_at,status,origin,last_fired_date)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("bed1", ch, "recurring", due_at, "23:50", "1234567", "", "睡了。手机放下，躺下。", due_at - 3600, "active", "", ""),
        )
        # 手机已息屏 15 分钟
        await record_bedtime_presence(
            db, ch, enabled=True, in_use=False,
            screen_off_since=_ts(2026, 12, 10, 23, 35),
            now=_ts(2026, 12, 10, 23, 48),
        )

        monkeypatch.setattr("botheart.core.scheduler.time.time", lambda: due_at + 5)
        await sched._fire_due()

        # 不应发 QQ，但规则仍保持 active 且 run_at 推进到明晚 23:50，同时记入 skipped 投递记录
        assert adapter.sent == []
        row = await db.query_one("SELECT status, run_at, last_fired_date FROM scheduled_tasks WHERE id='bed1'")
        assert row["status"] == "active"
        assert row["run_at"] == _ts(2026, 12, 11, 23, 50)
        assert row["last_fired_date"] == "2026-12-10"
        delivery = await db.query_one("SELECT state FROM reminder_deliveries WHERE reminder_id='bed1'")
        assert delivery["state"] == "skipped"

        # 00:10 重新亮屏拿起手机 → 00:20 恢复发送 QQ 提醒
        due_0020 = _ts(2026, 12, 11, 0, 20)
        await db.execute(
            "INSERT INTO scheduled_tasks(id,channel_key,kind,run_at,time_of_day,weekdays,until_date,content,created_at,status,origin,last_fired_date)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("bed2", ch, "recurring", due_0020, "00:20", "1234567", "", "00:20 了，手机扣桌上躺下。", due_at - 3600, "active", "", ""),
        )
        await record_bedtime_presence(db, ch, enabled=True, in_use=True, now=_ts(2026, 12, 11, 0, 10))
        monkeypatch.setattr("botheart.core.scheduler.time.time", lambda: due_0020 + 5)
        await sched._fire_due()
        assert len(adapter.sent) == 1
        assert "00:20" in adapter.sent[0][1]
    finally:
        await db.close()
