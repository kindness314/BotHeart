"""回归测试：插件消息感知、邮箱脱敏事件、主人跨端（QQ/App/Web）消息与情绪状态同步。"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from botheart.adapters.base import Adapter, AdapterRegistry
from botheart.agent.emotion import EmotionEngine
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agent.persona import PersonaManager
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.core.llm import LLMClient
from botheart.core.outbound_history import (
    list_recent_safe_plugin_events,
    record_feature_message,
    record_safe_plugin_event,
)
from botheart.identity.companion import CompanionDevices
from botheart.identity.resolver import IdentityResolver
from botheart.memory import MemoryRecallService, MemoryStore, VectorStore
from botheart.plugins.base import PluginContext
from botheart.plugins.builtin import anyrouter_checkin, douyin_watch, mail163, ysu
from botheart.plugins.loader import PluginLoader
from botheart.sandbox import SandboxManager
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    OutgoingMessage,
    Platform,
    PlatformProfile,
    text_segment,
)
from botheart.web.companion import companion_router


class _DummyAdapter(Adapter):
    def __init__(self, platform: Platform) -> None:
        self.platform = platform
        self.sent: list[tuple[ChatChannel, str]] = []

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send(self, channel: ChatChannel, segments) -> OutgoingMessage:
        text = "".join(s.data.get("text", "") for s in segments if hasattr(s, "data"))
        self.sent.append((channel, text))
        return OutgoingMessage(channel=channel, segments=list(segments), group_msg_id=f"m-{len(self.sent)}")

    async def get_profile(self) -> PlatformProfile:
        return PlatformProfile(platform=self.platform, bot_id="bot", bot_name="心", connected=True)


async def _make_orchestrator(tmp_path):
    db = DB(tmp_path / "sync.db")
    await db.init()
    bus = EventBus()
    llm = LLMClient("http://stub/v1", "sk-stub", mock=True)
    persona = PersonaManager(tmp_path / "persona.json")
    emotion = EmotionEngine(db=db)
    vector = VectorStore("test_col", "http://127.0.0.1:1", embed_fn=lambda texts: None)
    mem_store = MemoryStore(db, vector)
    recall = MemoryRecallService(db, mem_store, vector)
    identity = IdentityResolver(db)
    adapters = AdapterRegistry()
    adapters.register(_DummyAdapter(Platform.QQBOT))
    plugins = PluginLoader(db, lambda: PluginContext(bus, db, llm, adapters, mem_store))
    orch = AgentOrchestrator(
        bus=bus,
        db=db,
        llm=llm,
        persona_mgr=persona,
        emotion=emotion,
        memory_store=mem_store,
        recall_svc=recall,
        consolidator=None,
        plugins=plugins,
        sandbox=SandboxManager(enabled=False, image="", pool_size=0, timeout=30),
        identity=identity,
        adapters=adapters,
        approval=None,
    )
    await orch.start()
    return db, orch, identity, adapters


@pytest.mark.asyncio
async def test_daily_plugins_record_history_by_default(tmp_path, monkeypatch):
    """anyrouter / douyin / ysu 通知与回复应默认落库，供心感知。"""
    db = DB(tmp_path / "plugins.db")
    await db.init()
    try:
        adapters = AdapterRegistry()
        qq = _DummyAdapter(Platform.QQBOT)
        adapters.register(qq)
        channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner1")
        await db.kv_set(channel.key(), "0")
        ctx = PluginContext(EventBus(), db, LLMClient("http://stub/v1", "sk-stub", mock=True), adapters, None)
        ctx.is_owner_fn = lambda _m: _async_true()

        # 1) anyrouter_checkin
        monkeypatch.setattr(anyrouter_checkin.settings, "anyrouter_relay_socket", "/tmp/fake.sock")
        monkeypatch.setattr(anyrouter_checkin.settings, "anyrouter_relay_token", "tok")
        monkeypatch.setattr(anyrouter_checkin.settings, "anyrouter_owner_channel", channel.key())
        monkeypatch.setattr(anyrouter_checkin, "_due_for_today", lambda now=None: ("2026-12-12", True))

        async def _fake_anyrouter(_sock, _tok, _action):
            return {"status": "checked_in", "date": "2026-12-12", "message": "今日签到成功"}

        monkeypatch.setattr(anyrouter_checkin, "request_anyrouter", _fake_anyrouter)
        await anyrouter_checkin.poll_once(ctx)

        # 2) douyin_watch
        monkeypatch.setattr(douyin_watch.settings, "douyin_recovery_socket", "/tmp/fake.sock")
        monkeypatch.setattr(douyin_watch.settings, "douyin_recovery_token", "tok")
        monkeypatch.setattr(douyin_watch.settings, "douyin_recovery_owner_channel", channel.key())
        monkeypatch.setattr(douyin_watch.settings, "douyin_streak_enabled", True)
        monkeypatch.setattr(douyin_watch, "_streak_due_today", lambda now=None: ("2026-12-12", True))

        async def _fake_streak(_sock, _tok, _action):
            return {"status": "sent", "date": "2026-12-12", "sent_count": 1, "targets": ["测试好友"]}

        monkeypatch.setattr(douyin_watch, "request_streak", _fake_streak)
        await douyin_watch.poll_streak_once(ctx)

        # 3) ysu
        monkeypatch.setattr(ysu.settings, "ysu_owner_channel", channel.key())
        msg = ChatMessage(platform=Platform.QQBOT, channel=channel, sender_id="owner1", sender_name="主人", raw_text="/ysu help")
        ctx.msg = msg
        await ysu.command(ctx, msg, "help")

        rows = await db.query(
            "SELECT origin, plugin_derived, content FROM messages WHERE channel_key=? AND role='assistant' ORDER BY rowid ASC",
            (channel.key(),),
        )
        assert len(rows) == 3
        assert all(r["origin"] == "plugin" and r["plugin_derived"] == 1 for r in rows)
        assert any("签到" in r["content"] or "AnyRouter" in r["content"] for r in rows)
        assert any("火花" in r["content"] or "抖音" in r["content"] for r in rows)
        assert any("燕大" in r["content"] or "/ysu" in r["content"] for r in rows)
    finally:
        await db.close()


async def _async_true():
    return True


@pytest.mark.asyncio
async def test_mail163_keeps_body_private_but_records_safe_action_event(tmp_path, monkeypatch):
    """mail163 保持 record_history=False 不存邮件正文，仅记录纯脱敏动作事件。"""
    db = DB(tmp_path / "mail.db")
    await db.init()
    try:
        channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner1")
        msg = ChatMessage(
            platform=Platform.QQBOT,
            channel=channel,
            sender_id="owner1",
            sender_name="主人",
            raw_text="/邮箱 最近 3",
        )
        replies: list[tuple[str, bool]] = []

        async def _reply(_m, text, *, record_history=True):
            replies.append((text, record_history))

        async def _fake_authorized(_ctx, _msg):
            return True

        async def _fake_run(_ctx, _msg, _args):
            return "发件人：secret-boss@corp.test\n主题：绝密合同报价9999"

        monkeypatch.setattr(mail163, "_authorized", _fake_authorized)
        monkeypatch.setattr(mail163, "_run", _fake_run)
        ctx = SimpleNamespace(db=db, reply=_reply)
        await mail163.command(ctx, msg, "最近 3")

        assert len(replies) == 1
        assert replies[0][1] is False  # 仍严格不写入 messages 正文

        msg_rows = await db.query("SELECT * FROM messages")
        assert msg_rows == []

        events = await list_recent_safe_plugin_events(db, [channel.key()], since_ts=time.time() - 60)
        assert len(events) == 1
        assert events[0]["plugin"] == "mail163"
        assert "查看最近邮件列表" in events[0]["summary"]
        assert "绝密合同报价9999" not in events[0]["summary"]
        assert "secret-boss@corp.test" not in events[0]["summary"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_owner_cross_channel_dialogue_plugins_and_emotion_sync_and_group_isolation(tmp_path):
    """主人 QQ/App 双向同步近期对话、插件通知、邮箱脱敏事件与情绪；群聊与非主人严格隔离。"""
    db, orch, identity, _ = await _make_orchestrator(tmp_path)
    try:
        # 绑定主人 QQ + Companion App
        owner_person = await identity.resolve(Platform.QQBOT, "owner_qq", "主人")
        await db.execute(
            "UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='owner_qq'"
        )
        await db.execute(
            "INSERT INTO bindings(platform, external_id, person_id, name, is_owner) VALUES('companion', 'comp_ch', ?, '主人', 0)",
            (owner_person.id,),
        )
        qq_ch = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner_qq")
        app_ch = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id="comp_ch")
        now = time.time()

        # 1. 在 QQ 有一轮普通对话 + 一条插件通知 + 一条邮箱脱敏事件
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, ts, plugin_derived, origin) "
            "VALUES(?,?,?,?,?,?,?,0,'')",
            ("qq-u1", qq_ch.key(), "user", "今晚准备把同步架构彻底修好", "owner_qq", "主人", now - 120),
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, ts, plugin_derived, origin) "
            "VALUES(?,?,?,?,?,?,?,0,'')",
            ("qq-a1", qq_ch.key(), "assistant", "好呀，修完我们一起测一下", "self", "心", now - 110),
        )
        await record_feature_message(
            db, qq_ch, "✅ AnyRouter 今日自动签到成功（余额正常）", [text_segment("✅ AnyRouter 今日自动签到成功")],
            "rcpt-1", origin="plugin",
        )
        await record_safe_plugin_event(
            db, qq_ch, "mail163", "主人刚通过 /邮箱 执行了「查看最近邮件列表」（为保护隐私，邮件内容未保存）", ts=now - 30,
        )

        # 2. 在 QQ 更新情绪（大幅开心）
        qq_msg = ChatMessage(platform=Platform.QQBOT, channel=qq_ch, sender_id="owner_qq", sender_name="主人", raw_text="太好了开心哈哈棒")
        _, _, qq_emo_key = await orch._resolve_owner_private_channels(qq_msg, owner_person)
        await orch.emotion.observe(qq_msg.raw_text, is_user=True, channel_key=qq_emo_key)

        # 3. 切到 App 发起对话：情绪 key 应与 QQ 一致，且跨端上下文同时包含 QQ 对话 + 插件通知 + 邮箱脱敏事件
        app_msg = ChatMessage(
            platform=Platform.COMPANION,
            channel=app_ch,
            sender_id="comp_ch",
            sender_name="我",
            raw_text="今天签到成功了吗？",
            paired_qq=qq_ch,
        )
        is_owner, owner_channels, app_emo_key = await orch._resolve_owner_private_channels(app_msg, owner_person)
        assert is_owner is True
        assert app_emo_key == qq_emo_key == qq_ch.key()
        assert orch.emotion.get_state(app_emo_key).joy == orch.emotion.get_state(qq_emo_key).joy

        app_cross = await orch._owner_cross_channel_context(app_msg, owner_channels, set())
        assert "今晚准备把同步架构彻底修好" in app_cross
        assert "AnyRouter 今日自动签到成功" in app_cross
        assert "查看最近邮件列表" in app_cross

        # 4. 在 App 聊完切回 QQ：QQ 端也应看到 App 刚聊的内容
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, ts, plugin_derived, origin) "
            "VALUES(?,?,?,?,?,?,?,0,'')",
            ("app-u1", app_ch.key(), "user", "我在手机 App 上刚拍了作业笔记给你看", "comp_ch", "我", now - 10),
        )
        qq_cross = await orch._owner_cross_channel_context(qq_msg, owner_channels, set())
        assert "我在手机 App 上刚拍了作业笔记给你看" in qq_cross

        # 5. 群聊与非主人私聊必须严格隔离，绝不泄漏任何主人跨端信息
        group_ch = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.GROUP, channel_id="g1")
        group_msg = ChatMessage(platform=Platform.QQBOT, channel=group_ch, sender_id="owner_qq", sender_name="主人", raw_text="hi")
        g_owner, g_channels, g_emo = await orch._resolve_owner_private_channels(group_msg, owner_person)
        assert (g_owner, g_channels, g_emo) == (False, [], group_ch.key())
        assert await orch._owner_cross_channel_context(group_msg, g_channels, set()) == ""

        stranger = await identity.resolve(Platform.QQBOT, "stranger_qq", "路人")
        stranger_ch = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="stranger_qq")
        stranger_msg = ChatMessage(platform=Platform.QQBOT, channel=stranger_ch, sender_id="stranger_qq", sender_name="路人", raw_text="hi")
        s_owner, s_channels, s_emo = await orch._resolve_owner_private_channels(stranger_msg, stranger)
        assert (s_owner, s_channels, s_emo) == (False, [], stranger_ch.key())
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_companion_messages_endpoint_includes_sync_state(tmp_path):
    """GET /companion/v1/messages 首页应返回 sync_state（跨端情绪与近期插件动态）。"""
    db, orch, identity, adapters = await _make_orchestrator(tmp_path)
    try:
        owner = await identity.resolve(Platform.QQBOT, "owner_qq", "主人")
        await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='owner_qq'")
        devices = CompanionDevices(db)
        code = await devices.issue("qqbot", "owner_qq")
        token = await devices.redeem(code, label="pixel")

        qq_ch = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner_qq")
        await orch.emotion.observe("太好了好开心哈哈", is_user=True, channel_key=qq_ch.key())
        await record_feature_message(
            db, qq_ch, "刚翻到一个叫 Fluxion 的开源项目，很合你胃口", [text_segment("刚翻到一个叫 Fluxion 的开源项目")],
            "gh-1", origin="plugin",
        )
        await record_safe_plugin_event(
            db, qq_ch, "mail163", "主人刚通过 /邮箱 执行了「查看待处理邮件」（为保护隐私，邮件内容未保存）",
        )

        app = FastAPI()
        app.include_router(companion_router(db, orch))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/companion/v1/messages", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200
        body = resp.json()
        sync_state = body.get("sync_state")
        assert isinstance(sync_state, dict)
        assert sync_state["emotion_label"] != ""
        assert sync_state["last_plugin_notice_at"] > 0
        texts = [n["text"] for n in sync_state["recent_notices"]]
        assert any("Fluxion" in t for t in texts)
        assert any("查看待处理邮件" in t for t in texts)
    finally:
        await db.close()
