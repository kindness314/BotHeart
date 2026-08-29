"""OneBot v11 适配器（QQ / NapCat）。"""
from __future__ import annotations

import logging
import time
from botheart.adapters.base import Adapter
from botheart.adapters.onebot11.client import OneBot11Client
from botheart.config import settings
from botheart.core.bus import EVENT_MESSAGE_RECALLED, EventBus
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    OutgoingMessage,
    Platform,
    PlatformProfile,
    Segment,
    SegmentType,
    extract_text,
    text_segment,
)

log = logging.getLogger(__name__)

# OneBot v11 消息类型 → 内部 SegmentType
_TYPE_MAP = {
    "text": SegmentType.TEXT,
    "face": SegmentType.FACE,
    "image": SegmentType.IMAGE,
    "at": SegmentType.AT,
    "reply": SegmentType.REPLY,
    "record": SegmentType.VOICE,
    "voice": SegmentType.VOICE,
    "video": SegmentType.VIDEO,
    "file": SegmentType.FILE,
}


class OneBot11Adapter(Adapter):
    platform = Platform.QQ

    def __init__(self, bus: EventBus) -> None:
        super().__init__(bus)
        self.client = OneBot11Client(
            settings.napcat_ws_url, settings.napcat_token, self._on_event
        )
        self._self_id: str = ""
        self._bot_name: str = ""
        self._name_cache: dict[str, tuple[str, float]] = {}  # qq -> (昵称, 获取时间)，10 分钟 TTL

    async def start(self) -> None:
        await self.client.start()
        profile = await self.get_profile()
        if profile.connected:
            self._self_id = profile.bot_id
            log.info("QQ 登录账号: %s (%s)", self._bot_name, self._self_id)

    async def reconnect(self) -> None:
        """按最新配置（ws 地址/token）重建连接：面板保存设置后热生效。"""
        await self.client.close()
        self.client = OneBot11Client(
            settings.napcat_ws_url, settings.napcat_token, self._on_event
        )
        await self.client.start()
        # 重建后重新拉取登录账号：换号或首次连接未登录时 self_id 需刷新，
        # 否则 @ 剥离 / is_self / 戳一戳判定全部失效
        profile = await self.get_profile()
        if profile.connected:
            self._self_id = profile.bot_id
        log.info("OneBot 连接已按新配置重建: %s", settings.napcat_ws_url)

    async def stop(self) -> None:
        await self.client.close()

    # ---------------------------------------------------------------- 入站

    async def _on_event(self, data: dict) -> None:
        if data.get("post_type") == "notice":
            await self._on_notice(data)
            return
        if data.get("post_type") != "message":
            return
        message_type = data.get("message_type")
        if message_type not in ("group", "private"):
            return
        sender = data.get("sender") or {}
        user_id = str(data.get("user_id") or "")
        if message_type == "group":
            channel = ChatChannel(
                platform=Platform.QQ,
                channel_type=ChannelType.GROUP,
                channel_id=str(data.get("group_id") or ""),
            )
            if not self._self_id:
                await self._ensure_self_id()
        else:
            channel = ChatChannel(
                platform=Platform.QQ,
                channel_type=ChannelType.PRIVATE,
                channel_id=user_id,
            )
        segments = self._to_segments(data.get("message") or [])
        mentioned = False
        if message_type == "group" and self._self_id:
            mentioned = any(
                s.type == SegmentType.AT and str(s.data.get("qq", "")) == self._self_id
                for s in segments
            )
            # 剥离对机器人自己的 @，避免 "@心 你好" 的 @ 噪音进入文本与历史；
            # 但触发判定依赖 @，故用 mentioned 标记保留触发信息
            segments = [
                s
                for s in segments
                if not (s.type == SegmentType.AT and str(s.data.get("qq", "")) == self._self_id)
            ]
        msg = ChatMessage(
            platform=Platform.QQ,
            channel=channel,
            sender_id=user_id,
            sender_name=str(sender.get("card") or sender.get("nickname") or user_id),
            segments=segments,
            raw_text=extract_text(segments)[: settings.max_message_chars],
            msg_id=str(data.get("message_id") or ""),
            is_self=bool(self._self_id and user_id == self._self_id),
            mentioned=mentioned,
        )
        await self._dispatch(msg)

    async def _on_notice(self, data: dict) -> None:
        """通知事件：消息撤回（标记历史）+ 戳一戳（触发回复）。"""
        if data.get("notice_type") in ("group_recall", "friend_recall"):
            recalled_id = str(data.get("message_id") or "")
            if recalled_id:
                await self.bus.emit(EVENT_MESSAGE_RECALLED, {"message_id": recalled_id})
            return
        if data.get("notice_type") != "notify" or data.get("sub_type") != "poke":
            return
        user_id = str(data.get("user_id") or "")
        target_id = str(data.get("target_id") or "")
        if not user_id or not target_id or user_id == target_id:
            return  # 信息不全或自己戳自己
        if not self._self_id:
            await self._ensure_self_id()
        if not self._self_id or target_id != self._self_id:
            return  # 只响应戳机器人本人的事件
        group_id = data.get("group_id")
        if group_id:
            channel = ChatChannel(
                platform=Platform.QQ,
                channel_type=ChannelType.GROUP,
                channel_id=str(group_id),
            )
        else:
            # 好友戳一戳：没有 group_id，按私聊通道处理
            channel = ChatChannel(
                platform=Platform.QQ,
                channel_type=ChannelType.PRIVATE,
                channel_id=user_id,
            )
        name = await self._nickname(user_id)
        msg = ChatMessage(
            platform=Platform.QQ,
            channel=channel,
            sender_id=user_id,
            sender_name=name,
            segments=[text_segment(f"{name}戳了戳你")],
            raw_text=f"{name}戳了戳你",
            trigger="poke",
        )
        await self._dispatch(msg)

    async def _ensure_self_id(self) -> None:
        """兜底拉取登录信息（start 已做，事件早于 profile 返回时用）。"""
        try:
            await self.get_profile()
        except Exception:
            pass

    async def _nickname(self, user_id: str) -> str:
        """取用户昵称（10 分钟缓存），失败退化为 QQ 号。"""
        now = time.time()
        cached = self._name_cache.get(user_id)
        if cached and now - cached[1] < 600:
            return cached[0]
        # 防无界增长：缓存超 500 条时清理过期项
        if len(self._name_cache) > 500:
            stale = [k for k, (_, t) in self._name_cache.items() if now - t >= 600]
            for k in stale:
                self._name_cache.pop(k, None)
        name = user_id
        try:
            resp = await self.client.call_action("get_stranger_info", {"user_id": user_id})
            if resp and resp.get("status") == "ok" and resp.get("data"):
                name = str(resp["data"].get("nickname") or user_id)
        except Exception:
            pass
        self._name_cache[user_id] = (name, now)
        return name

    async def get_message(self, msg_id: str) -> dict | None:
        """按平台消息 id 查询原文（get_msg），归一化为 {sender_id, sender_name, text}；失败返回 None。"""
        try:
            resp = await self.client.call_action("get_msg", {"message_id": msg_id})
        except Exception:
            return None
        if not resp or resp.get("status") != "ok" or not resp.get("data"):
            return None
        data = resp["data"]
        sender = data.get("sender") or {}
        sender_id = str(data.get("user_id") or sender.get("user_id") or "")
        sender_name = str(sender.get("card") or sender.get("nickname") or sender_id)
        raw = data.get("message")
        if isinstance(raw, list):
            text = extract_text(self._to_segments(raw))
        else:
            text = str(raw or "")
        return {"sender_id": sender_id, "sender_name": sender_name, "text": text}

    def _to_segments(self, raw: list) -> list[Segment]:
        out: list[Segment] = []
        for item in raw:
            t = item.get("type", "text")
            data = dict(item.get("data") or {})
            seg_type = _TYPE_MAP.get(t)
            if seg_type is None:
                continue
            out.append(Segment(type=seg_type, data=data))
        return out

    # ---------------------------------------------------------------- 出站

    async def send(self, channel: ChatChannel, segments: list[Segment]) -> OutgoingMessage:
        if not self.client.connected:
            log.warning("NapCat 未连接，消息丢弃: %s", extract_text(segments)[:50])
            return OutgoingMessage(channel=channel, segments=segments)
        message = self._to_onebot(segments)
        try:
            if channel.channel_type == ChannelType.GROUP:
                params = {"message_type": "group", "group_id": int(channel.channel_id), "message": message}
            else:
                params = {"message_type": "private", "user_id": int(channel.channel_id), "message": message}
        except ValueError:
            log.error("非法 channel_id: %s", channel.channel_id)
            return OutgoingMessage(channel=channel, segments=segments)
        resp = await self.client.call_action("send_msg", params)
        group_msg_id = ""
        if resp and resp.get("status") == "ok" and resp.get("data"):
            group_msg_id = str(resp["data"].get("message_id") or "")
        return OutgoingMessage(channel=channel, segments=segments, group_msg_id=group_msg_id)

    def _to_onebot(self, segments: list[Segment]) -> list[dict]:
        out: list[dict] = []
        for seg in segments:
            d = seg.data
            if seg.type == SegmentType.TEXT:
                out.append({"type": "text", "data": {"text": d.get("text", "")}})
            elif seg.type == SegmentType.IMAGE:
                keep = {k: v for k, v in d.items() if k in ("file", "url", "path")}
                out.append({"type": "image", "data": keep})
            elif seg.type == SegmentType.AT:
                out.append({"type": "at", "data": {"qq": d.get("qq", "")}})
            elif seg.type == SegmentType.REPLY:
                out.append({"type": "reply", "data": {"id": d.get("id", "")}})
            elif seg.type == SegmentType.FACE:
                out.append({"type": "face", "data": {"id": d.get("id", "")}})
            elif seg.type in (SegmentType.VOICE, SegmentType.RECORD):
                # OneBot v11 语音段类型固定为 record（无 voice 段，发错会被忽略）
                out.append({"type": "record", "data": dict(d)})
            else:
                out.append({"type": seg.type.value, "data": dict(d)})
        return out

    async def get_profile(self) -> PlatformProfile:
        resp = await self.client.call_action("get_login_info")
        if resp and resp.get("status") == "ok" and resp.get("data"):
            data = resp["data"]
            self._self_id = str(data.get("user_id") or "")
            self._bot_name = str(data.get("nickname") or "")
            return PlatformProfile(
                platform=Platform.QQ,
                bot_id=self._self_id,
                bot_name=self._bot_name,
                connected=self.client.connected,
            )
        return PlatformProfile(platform=Platform.QQ, connected=self.client.connected)

    async def add_emoji_like(self, message_id: str, emoji_id: int) -> None:
        """给指定消息贴表情回应（QQ 长按消息表情，非发送）；失败仅告警不阻断。"""
        if not self.client.connected:
            return
        try:
            resp = await self.client.call_action(
                "set_msg_emoji_like",
                {"message_id": str(message_id), "emoji_id": int(emoji_id)},
            )
            if resp is None:
                log.warning("表情回应无响应 message_id=%s", message_id)
        except Exception:
            log.warning("表情回应失败 message_id=%s", message_id, exc_info=True)
