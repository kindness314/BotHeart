import json
from types import SimpleNamespace

import pytest

from botheart import config
from botheart.agent.workbench import WorkBench
from botheart.core.db import DB
from botheart.plugins.builtin import autonomous_reading as ar_plugin
from botheart.plugins.builtin import workbench as wb_plugin
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform


@pytest.mark.asyncio
async def test_coread_share_card_and_discuss_loop(tmp_path, monkeypatch):
    db = DB(tmp_path / "coread.db")
    await db.init()
    try:
        monkeypatch.setattr(config.settings, "reading_enabled", True)
        reflections = [
            {
                "id": "ref-1",
                "topic": "理想国",
                "question": "正义究竟是强者的利益还是灵魂的秩序？",
                "answer": "我倾向于后者，但城邦隐喻里个人自主权被压得太扁了。",
                "decision": "adopt",
            }
        ]

        class FakeStore:
            async def list_reflections(self, limit=5, decision=None):
                return reflections[:limit]

        class FakeReading:
            catalog = {}
            store = FakeStore()

            async def search_adopted_reflections(self, q, limit=5):
                return [r for r in reflections if not q or q in r["topic"] or q in r["answer"]][:limit]

        await db.execute("INSERT INTO persons(id,name) VALUES('owner-person','我')")
        await db.execute(
            "INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','owner','owner-person',1)"
        )
        chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner")
        msg = ChatMessage(platform=Platform.QQBOT, channel=chan, sender_id="owner", sender_name="我")

        async def is_owner(_m):
            return True

        ctx = SimpleNamespace(
            db=db,
            msg=msg,
            is_owner=is_owner,
            orchestrator=SimpleNamespace(reading=FakeReading()),
        )

        card = json.loads(await ar_plugin._autonomous_reading(ctx, action="share_card", question="理想国"))
        assert card["card"]["reflection_id"] == "ref-1"
        assert "灵魂的秩序" in card["card"]["prompt_question"]

        saved = json.loads(
            await ar_plugin._autonomous_reading(
                ctx,
                action="discuss",
                reflection_id="ref-1",
                owner_view="我觉得城邦隐喻更像思想实验，不是政治蓝图。",
                synthesis="双方同意把城邦当作放大镜，但对哲学王是否必然走向专制保留分歧。",
            )
        )
        assert saved["saved"] is True
        assert saved["topic"] == "理想国"

        # Subsequent /共读 command surfaces previous discussion note
        cmd_out = await ar_plugin._cmd_coread(ctx, msg, "理想国")
        assert "共读思辨" in cmd_out
        assert "思想实验" in cmd_out
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_care_thread_routes_companion_to_paired_qq_and_enforces_cap(tmp_path):
    db = DB(tmp_path / "care.db")
    await db.init()
    try:
        bench = WorkBench(db)
        await bench.initialize()
        await db.execute("INSERT INTO persons(id,name) VALUES('owner-person','我')")
        await db.execute(
            "INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','owner','owner-person',1),('companion','dev1','owner-person',0)"
        )

        class FakeIdentity:
            async def resolve(self, platform, sender_id, sender_name):
                return SimpleNamespace(id="owner-person", name=sender_name)

        qq_chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner")
        app_chan = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id="dev1")
        app_msg = ChatMessage(
            platform=Platform.COMPANION,
            channel=app_chan,
            sender_id="dev1",
            sender_name="我",
            paired_qq=qq_chan,
        )

        async def is_owner(_m):
            return True

        ctx = SimpleNamespace(
            db=db,
            msg=app_msg,
            is_owner=is_owner,
            identity=FakeIdentity(),
            orchestrator=SimpleNamespace(workbench=bench, identity=FakeIdentity()),
        )

        created = json.loads(
            await wb_plugin.care_thread(
                ctx, action="create", topic="明天下午答辩", context="担心演示翻车", follow_up_hours=18
            )
        )
        assert created["created"] is True
        tid = created["thread"]["id"]
        # Stored under paired_qq channel so proactive_contact delivers via QQ!
        qq_threads = await bench.list_threads("owner-person", qq_chan.key(), status="open")
        assert any(t["id"] == tid and t["contact_requested"] for t in qq_threads)

        # Same topic deduplicates
        dedup = json.loads(
            await wb_plugin.care_thread(
                ctx, action="create", topic="明天下午答辩", context="刚排练完好多了", follow_up_hours=20
            )
        )
        assert dedup["deduplicated"] is True

        # Cap at 3 active care threads
        await wb_plugin.care_thread(ctx, action="create", topic="发烧退烧没", follow_up_hours=12)
        await wb_plugin.care_thread(ctx, action="create", topic="周三面试", follow_up_hours=24)
        fourth = json.loads(await wb_plugin.care_thread(ctx, action="create", topic="第四条", follow_up_hours=12))
        assert "error" in fourth

        # Closing one frees slot
        closed = json.loads(await wb_plugin.care_thread(ctx, action="close", thread_id=tid, outcome="顺利通过"))
        assert closed["closed"] is True
        listed = json.loads(await wb_plugin.care_thread(ctx, action="list"))
        assert len(listed["care_threads"]) == 2
    finally:
        await db.close()
