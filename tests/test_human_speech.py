"""Tests for human-like speech improvements: prompt gating, voice anchor, burst coalescing, and natural bubble splitting."""
from __future__ import annotations

import asyncio

import pytest

from botheart.agent.dispatcher import ChannelDispatcher
from botheart.agent.orchestrator import (
    AgentOrchestrator,
    _strip_casual_markdown,
    _wants_runtime_state,
)
from botheart.agent.prompts import NATURAL_VOICE_ANCHOR
from botheart.config import settings
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    Platform,
    Segment,
    SegmentType,
    text_segment,
)


def _private_msg(text: str, msg_id: str = "m1", sender: str = "u1", segments=None) -> ChatMessage:
    ch = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id=sender)
    return ChatMessage(
        platform=Platform.QQBOT,
        channel=ch,
        sender_id=sender,
        sender_name="Owner",
        raw_text=text,
        segments=segments if segments is not None else [text_segment(text)],
        msg_id=msg_id,
    )


def test_runtime_state_gating_avoids_casual_chat_jargon():
    assert not _wants_runtime_state("晚安，今天好累")
    assert not _wants_runtime_state("我现在让你的链路应该更完善了，你能感觉到吗")
    assert not _wants_runtime_state("那个志愿汇早就结束了")
    assert _wants_runtime_state("现在开了哪些插件")
    assert _wants_runtime_state("刚才为什么报错了")
    assert _wants_runtime_state("查一下沙盒状态")
    assert "自然中文口语" in NATURAL_VOICE_ANCHOR
    assert "workbench" in NATURAL_VOICE_ANCHOR


def test_strip_casual_markdown_and_natural_paragraph_splitting(monkeypatch):
    monkeypatch.setattr(settings, "reply_split_len", 240)
    orch = object.__new__(AgentOrchestrator)

    # 1. Casual bold removed & blank-line split into natural bubbles even under 240 chars
    reply = "刚帮你把那几条**志愿汇签到提醒**都撤掉了。\n\n明天早上不会再响了。"
    chunks = orch._split_reply(reply)
    assert chunks == ["刚帮你把那几条志愿汇签到提醒都撤掉了。", "明天早上不会再响了。"]

    # 2. More than 3 paragraphs capped cleanly at 3 bubbles
    many = "第一句。\n\n第二句。\n\n第三句。\n\n第四句。"
    chunks_many = orch._split_reply(many)
    assert len(chunks_many) == 3
    assert chunks_many[0] == "第一句。"
    assert chunks_many[1] == "第二句。"
    assert "第三句。" in chunks_many[2] and "第四句。" in chunks_many[2]

    # 3. Code fences & structured lists preserved verbatim
    code_reply = "看这个写法：\n\n```python\nx = **2**\n```"
    assert _strip_casual_markdown(code_reply) == code_reply
    assert orch._split_reply(code_reply) == [code_reply]

    list_reply = "我帮你记好了：\n- **周四** 8:00 物理\n- **周五** 14:00 英语"
    assert _strip_casual_markdown(list_reply) == list_reply
    assert orch._split_reply(list_reply) == [list_reply]


@pytest.mark.asyncio
async def test_dispatcher_coalesces_rapid_private_text_burst():
    received: list[ChatMessage] = []

    async def handle(msg: ChatMessage) -> None:
        received.append(msg)

    disp = ChannelDispatcher(handle, concurrency=2, capacity=20, coalesce_s=0.12)
    try:
        await disp.submit(_private_msg("这个志愿汇不是已经结束了…", msg_id="m1"))
        await asyncio.sleep(0.03)
        await disp.submit(_private_msg("那个事件早就结束了", msg_id="m2"))
        await asyncio.sleep(0.25)
    finally:
        await disp.stop()

    assert len(received) == 1
    assert received[0].raw_text == "这个志愿汇不是已经结束了…\n那个事件早就结束了"
    assert received[0].msg_id == "m2"


@pytest.mark.asyncio
async def test_dispatcher_does_not_coalesce_slash_commands_images_or_groups():
    received: list[ChatMessage] = []

    async def handle(msg: ChatMessage) -> None:
        received.append(msg)

    disp = ChannelDispatcher(handle, concurrency=2, capacity=20, coalesce_s=0.12)
    try:
        # Text followed immediately by slash command -> text handled first, then command, NOT merged
        await disp.submit(_private_msg("帮我看看", msg_id="m1"))
        await asyncio.sleep(0.02)
        await disp.submit(_private_msg("/help", msg_id="m2"))
        # Image message not merged
        img_seg = [Segment(type=SegmentType.IMAGE, data={"url": "https://example.com/a.png"})]
        await disp.submit(_private_msg("", msg_id="m3", segments=img_seg))
        # Group messages never coalesced
        grp = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.GROUP, channel_id="g1")
        for idx, text in enumerate(("第一句", "第二句"), 1):
            await disp.submit(ChatMessage(
                platform=Platform.QQBOT, channel=grp, sender_id="u1", sender_name="U",
                raw_text=text, segments=[text_segment(text)], msg_id=f"gm{idx}",
            ))
        await asyncio.sleep(0.25)
    finally:
        await disp.stop()

    private_msgs = [m for m in received if m.channel.channel_type == ChannelType.PRIVATE]
    group_msgs = [m for m in received if m.channel.channel_type == ChannelType.GROUP]
    assert [m.msg_id for m in private_msgs] == ["m1", "m2", "m3"]
    assert [m.msg_id for m in group_msgs] == ["gm1", "gm2"]
