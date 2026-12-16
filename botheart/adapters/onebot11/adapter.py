"""OneBot v11 适配器（QQ / NapCat）。"""
from __future__ import annotations

import asyncio
import logging
import time
from botheart.adapters.base import Adapter
from botheart.adapters.onebot11.client import OneBot11Client
from botheart.config import settings
from botheart.guardrails import GuardrailBlocked
from botheart.core.bus import (
    EVENT_ADAPTER_CONNECTED,
    EVENT_ADAPTER_DISCONNECTED,
    EVENT_MESSAGE_RECALLED,
    EVENT_QQ_REQUEST,
    EventBus,
)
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

_MAX_INBOUND_SEGMENTS = 64
_MAX_VOICE_SEGMENTS_PER_MSG = 3
_ONEBOT_TRUSTED_IMAGE_SUFFIXES = (
    ".qpic.cn",
    ".qlogo.cn",
    ".gtimg.cn",
    ".qq.com",
    ".qq.com.cn",
)


def _sanitize_onebot_image_ref(raw: str, *, require_cdn: bool = False) -> str:
    """校验入站 OneBot 图片引用：拦截 file://、本地路径、非标准数字 IP、NAT64/私网；require_cdn=True 时仅放行可信 QQ CDN。"""
    import ipaddress
    import re
    from urllib.parse import urlsplit
    from botheart.core.asr import _is_public_ip

    val = (raw or "").strip()
    if not val or len(val) > 2048:
        return ""
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in val):
        return ""
    low = val.lower()
    if low.startswith(("file:", "base64:", "data:", "ftp:", "gopher:")):
        return ""
    if low.startswith(("http://", "https://")):
        if "\\" in val:
            return ""
        try:
            parsed = urlsplit(val)
        except ValueError:
            return ""
        if parsed.username is not None or parsed.password is not None:
            return ""
        try:
            port = parsed.port
        except ValueError:
            return ""
        if port is not None and port not in (80, 443):
            return ""
        host = (parsed.hostname or "").strip().lower()
        if not host or host in ("localhost", "0.0.0.0") or host.endswith((".local", ".internal")):
            return ""
        # 拦截纯整数、八进制、十六进制及点分非标准 IP 字面量；require_cdn=True 时禁止任意 IP 字面量绕过 CDN 白名单
        if re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9a-fx]+))*", host):
            try:
                ipaddress.ip_address(host)
            except ValueError:
                return ""
            return val if (not require_cdn and _is_public_ip(host)) else ""
        try:
            ipaddress.ip_address(host.split("%", 1)[0])
            return val if (not require_cdn and _is_public_ip(host)) else ""
        except ValueError:
            pass
        if not require_cdn:
            return val
        # 仅放行可信 QQ/腾讯图片 CDN 域名，防止恶意群成员诱使 NapCat 侧请求任意内网/重定向域名
        if host in ("multimedia.nt.qq.com.cn", "multimedia.nt.qq.com", "gchat.qpic.cn", "c2cpicdw.qpic.cn") or any(
            host.endswith(suf) for suf in _ONEBOT_TRUSTED_IMAGE_SUFFIXES
        ):
            return val
        return ""
    # 非 URL 的 QQ 文件名/缓存键禁止包含路径分隔符或驱动器前缀
    if "/" in val or "\\" in val or ".." in val or ":" in val:
        return ""
    return val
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
        self.client = self._make_client()
        self._self_id: str = ""
        self._bot_name: str = ""
        self._lifecycle_lock = asyncio.Lock()
        self._name_cache: dict[str, tuple[str, float]] = {}  # qq -> (昵称, 获取时间)，10 分钟 TTL
        self._seen_messages: dict[tuple[str, str, str, str], None] = {}

    async def _on_connected(self) -> None:
        try:
            profile = await self.get_profile()
            if profile.connected and profile.bot_id:
                self._self_id = profile.bot_id
        except Exception:
            pass
        await self.bus.emit(EVENT_ADAPTER_CONNECTED, {"platform": self.platform.value})

    def _make_client(self) -> OneBot11Client:
        return OneBot11Client(
            settings.napcat_ws_url,
            settings.napcat_token,
            self._on_event,
            on_connect=lambda: asyncio.create_task(self._on_connected()),
            on_disconnect=lambda: asyncio.create_task(
                self.bus.emit(EVENT_ADAPTER_DISCONNECTED, {"platform": self.platform.value})
            ),
        )

    async def start(self) -> None:
        async with self._lifecycle_lock:
            await self.client.start()
            profile = await self.get_profile()
            if profile.connected:
                self._self_id = profile.bot_id
                log.info("QQ 登录账号: %s (%s)", self._bot_name, self._self_id)

    async def reconnect(self) -> None:
        """按最新配置（ws 地址/token）重建连接：清空旧账号缓存防换号后 _self_id 陈旧（R8-03）。"""
        async with self._lifecycle_lock:
            self._self_id = ""
            self._bot_name = ""
            await self.client.close()
            self.client = self._make_client()
            await self.client.start()
            profile = await self.get_profile()
            if profile.connected:
                self._self_id = profile.bot_id
            log.info("OneBot 连接已按新配置重建: %s", settings.napcat_ws_url)

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            await self.client.close()

    # ---------------------------------------------------------------- 入站

    async def _on_event(self, data: dict) -> None:
        if not self._self_id and data.get("self_id"):
            self._self_id = str(data.get("self_id"))
        if data.get("post_type") == "notice":
            await self._on_notice(data)
            return
        if data.get("post_type") == "request":
            await self._on_request(data)
            return
        if data.get("post_type") != "message":
            return
        message_type = data.get("message_type")
        if message_type not in ("group", "private"):
            return
        sender = data.get("sender") or {}
        user_id = str(data.get("user_id") or "")
        if user_id and user_id == str(data.get("self_id") or self._self_id):
            return
        message_id = str(data.get("message_id") or "")
        if message_id:
            channel_id = str(data.get("group_id") or "") if message_type == "group" else user_id
            key = (str(data.get("self_id") or self._self_id), f"{message_type}:{channel_id}", user_id, message_id)
            if key in self._seen_messages:
                return
            self._seen_messages[key] = None  # 在首次 await 前登记，覆盖并发重推的 ASR
            if len(self._seen_messages) > 2048:
                self._seen_messages.pop(next(iter(self._seen_messages)))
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
        # 语音转写：ASR 开启时把语音段替换为文本段（失败保留原段 → [语音] 占位）
        if settings.asr_enabled and any(s.type == SegmentType.VOICE for s in segments):
            try:
                segments = await self._transcribe_voice_segments(segments)
            except GuardrailBlocked as exc:
                # 只终止当前事件；长期收信任务保留，人工恢复后可处理新消息。
                log.info("语音消息处理已暂停：%s", exc)
                return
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

    async def _transcribe_voice_segments(self, segments: list[Segment]) -> list[Segment]:
        """语音段 → ASR 转写文本段（单条消息最多转写 3 段防费用放大）；失败保留原段。"""
        from botheart.core.asr import transcribe_voice

        out: list[Segment] = []
        transcribed = 0
        for s in segments:
            if s.type != SegmentType.VOICE:
                out.append(s)
                continue
            if transcribed >= _MAX_VOICE_SEGMENTS_PER_MSG:
                out.append(s)
                continue
            transcribed += 1
            text = await transcribe_voice(self.client, str(s.data.get("file") or ""))
            if text:
                out.append(Segment(type=SegmentType.TEXT, data={"text": f"[语音] {text}"}))
            else:
                out.append(s)
        return out

    async def _on_request(self, data: dict) -> None:
        """好友/群申请事件：归一化后发总线（编排器落库，面板申请列表读取）。

        NapCat 4.18.x 不支持好友申请查询接口（get_friend_system_msg 1404），
        只能依赖事件持久化覆盖 bot 在线期间到达的申请；群申请另有 get_group_system_msg 兜底。
        """
        request_type = str(data.get("request_type") or "")
        flag = str(data.get("flag") or "")
        if not flag or request_type not in ("friend", "group"):
            return
        user_id = str(data.get("user_id") or "")
        nickname = str(data.get("nickname") or (data.get("sender") or {}).get("nickname") or "")
        if not nickname and user_id:
            try:
                nickname = await self._nickname(user_id)  # 10 分钟缓存
            except Exception:
                nickname = ""
        await self.bus.emit(EVENT_QQ_REQUEST, {
            "flag": flag,
            "kind": request_type,
            "sub_type": str(data.get("sub_type") or "") if request_type == "group" else "",
            "user_id": user_id,
            "nickname": nickname,  # 消费端落库显示用
            "group_id": str(data.get("group_id") or ""),
            "comment": str(data.get("comment") or ""),
            "req_time": data.get("time") or 0,
        })

    async def _on_notice(self, data: dict) -> None:
        """通知事件：消息撤回（标记历史）+ 戳一戳（触发回复）。"""
        if data.get("notice_type") in ("group_recall", "friend_recall"):
            recalled_id = str(data.get("message_id") or "")
            if recalled_id:
                payload: dict[str, str] = {"message_id": recalled_id}
                if data.get("notice_type") == "group_recall" and data.get("group_id"):
                    payload["channel_key"] = ChatChannel(
                        platform=Platform.QQ,
                        channel_type=ChannelType.GROUP,
                        channel_id=str(data["group_id"]),
                    ).key()
                elif data.get("notice_type") == "friend_recall" and data.get("user_id"):
                    payload["channel_key"] = ChatChannel(
                        platform=Platform.QQ,
                        channel_type=ChannelType.PRIVATE,
                        channel_id=str(data["user_id"]),
                    ).key()
                await self.bus.emit(EVENT_MESSAGE_RECALLED, payload)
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
        # 防无界增长：缓存超 500 条时先清过期项，仍超限则按 FIFO 淘汰最旧项
        if len(self._name_cache) > 500:
            stale = [k for k, (_, t) in self._name_cache.items() if now - t >= 600]
            for k in stale:
                self._name_cache.pop(k, None)
            while len(self._name_cache) > 500:
                self._name_cache.pop(next(iter(self._name_cache)))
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


    async def fetch_history(self, channel: ChatChannel, limit: int = 50) -> list[ChatMessage]:
        """拉取通道最近消息（掉线恢复用），按时间正序返回；失败返回空列表。"""
        try:
            if channel.channel_type == ChannelType.PRIVATE:
                resp = await self.client.call_action(
                    "get_friend_msg_history", {"user_id": int(channel.channel_id), "count": limit}
                )
            else:
                resp = await self.client.call_action(
                    "get_group_msg_history", {"group_id": int(channel.channel_id), "count": limit}
                )
        except Exception:
            log.warning("拉取历史失败: %s", channel.key(), exc_info=True)
            return []
        if not resp or resp.get("status") != "ok":
            return []
        raws = (resp.get("data") or {}).get("messages") or []
        out: list[ChatMessage] = []
        for raw in raws:
            sender = raw.get("sender") or {}
            user_id = str(raw.get("user_id") or sender.get("user_id") or "")
            segments = self._to_segments(raw.get("message") or [])
            mentioned = False
            if channel.channel_type == ChannelType.GROUP and self._self_id:
                mentioned = any(
                    s.type == SegmentType.AT and str(s.data.get("qq", "")) == self._self_id
                    for s in segments
                )
                # 与 _on_event 一致：剥离 @bot 段去噪，mentioned 标记保留触发信息
                segments = [
                    s
                    for s in segments
                    if not (s.type == SegmentType.AT and str(s.data.get("qq", "")) == self._self_id)
                ]
            out.append(
                ChatMessage(
                    platform=Platform.QQ,
                    channel=channel,
                    sender_id=user_id,
                    sender_name=str(sender.get("card") or sender.get("nickname") or user_id),
                    segments=segments,
                    raw_text=extract_text(segments)[: settings.max_message_chars],
                    msg_id=str(raw.get("message_id") or ""),
                    timestamp=float(raw.get("time") or 0),
                    is_self=bool(self._self_id and user_id == self._self_id),
                    mentioned=mentioned,
                )
            )
        out.sort(key=lambda m: m.timestamp)
        return out

    async def ocr_image(self, image_ref: str) -> str:
        """NapCat OCR：识别图中文字；仅接受可信 CDN URL 或纯文件名缓存键，防 NapCat 侧 SSRF。"""
        safe_ref = _sanitize_onebot_image_ref(image_ref, require_cdn=True)
        if not safe_ref:
            log.warning("拒绝向 NapCat OCR 传递不安全图片引用")
            return ""
        try:
            resp = await self.client.call_action("ocr_image", {"image": safe_ref})
            if not resp or resp.get("status") != "ok":
                return ""
            texts = (resp.get("data") or {}).get("texts") or []
            return "".join(t.get("text", "") for t in texts).strip()
        except Exception:
            log.warning("OCR 识别失败", exc_info=True)
            return ""

    def _to_segments(self, raw: list) -> list[Segment]:
        out: list[Segment] = []
        if not isinstance(raw, list):
            return out
        for item in raw[:_MAX_INBOUND_SEGMENTS]:
            if not isinstance(item, dict):
                continue
            t = item.get("type", "text")
            # NapCat 部分字段给 int（如 image 的 sub_type=0），Segment.data 是 dict[str,str]，统一转 str
            data = {k: str(v) for k, v in (item.get("data") or {}).items()}
            seg_type = _TYPE_MAP.get(t)
            if seg_type is None:
                continue
            if seg_type == SegmentType.IMAGE:
                for key in ("url", "file"):
                    if key in data:
                        cleaned = _sanitize_onebot_image_ref(data[key])
                        if cleaned:
                            data[key] = cleaned
                        else:
                            data.pop(key, None)
            out.append(Segment(type=seg_type, data=data))
        return out

    # ---------------------------------------------------------------- 出站

    async def send(self, channel: ChatChannel, segments: list[Segment]) -> OutgoingMessage:
        if not self.client.connected:
            log.warning("NapCat 未连接，消息丢弃: %s", channel.key())
            return OutgoingMessage(channel=channel, delivery_offline=True)
        message = self._to_onebot(segments)
        try:
            if channel.channel_type == ChannelType.GROUP:
                params = {"message_type": "group", "group_id": int(channel.channel_id), "message": message}
            else:
                params = {"message_type": "private", "user_id": int(channel.channel_id), "message": message}
        except ValueError:
            log.error("非法 channel_id: %s", channel.channel_id)
            return OutgoingMessage(channel=channel, segments=[])
        resp = await self.client.call_action("send_msg", params)
        if resp is None:
            # 超时或连接中断后无法判断 NapCat 是否已执行发送。
            return OutgoingMessage(channel=channel, segments=[], delivery_uncertain=True)
        if resp.get("status") != "ok":
            return OutgoingMessage(channel=channel, segments=[])
        data = resp.get("data")
        message_id = data.get("message_id") if isinstance(data, dict) else None
        if not message_id:
            return OutgoingMessage(channel=channel, segments=[], delivery_uncertain=True)
        return OutgoingMessage(channel=channel, segments=segments, group_msg_id=str(message_id))

    async def send_file(self, channel: ChatChannel, name: str, b64: str) -> bool:
        """经 NapCat 上传文件到群/私聊（base64 免落盘）。"""
        if not self.client.connected:
            return False
        try:
            if channel.channel_type == ChannelType.GROUP:
                action, params = "upload_group_file", {"group_id": int(channel.channel_id)}
            else:
                action, params = "upload_private_file", {"user_id": int(channel.channel_id)}
        except ValueError:
            log.error("非法 channel_id: %s", channel.channel_id)
            return False
        params.update({"file": f"base64://{b64}", "name": name})
        resp = await self.client.call_action(action, params)
        ok = bool(resp and resp.get("status") == "ok")
        if not ok:
            log.warning("文件上传失败: %s %s", action, name)
        return ok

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

    # ---------------------------------------------------------------- 账号形象（供 Web 面板直接读改，脱离 NapCat WebUI）

    @property
    def connected(self) -> bool:
        """NapCat WS 是否已连接（供状态页/账号卡直接读取）。"""
        return self.client.connected

    @property
    def bot_id(self) -> str:
        """当前登录的 QQ 号（未登录/未连接时为空串）。"""
        return self._self_id

    @property
    def bot_name(self) -> str:
        """当前登录账号的昵称。"""
        return self._bot_name

    async def set_online_status(self, status_num: int) -> bool:
        """设置在线状态（10 在线 / 30 离开 / 40 隐身 / 50 忙碌 / 60 Q 我吧 / 70 请勿打扰）。"""
        try:
            resp = await self.client.call_action(
                "set_online_status",
                {"status": status_num, "ext_status": 0, "battery_status": 0},
            )
            return bool(resp and resp.get("status") == "ok")
        except Exception:
            log.warning("设置在线状态失败", exc_info=True)
            return False

    async def set_nickname(self, nickname: str) -> bool:
        """修改当前账号昵称（set_qq_profile）。"""
        try:
            resp = await self.client.call_action("set_qq_profile", {"nickname": nickname})
            return bool(resp and resp.get("status") == "ok")
        except Exception:
            log.warning("修改昵称失败", exc_info=True)
            return False

    async def set_signature(self, long_nick: str) -> bool:
        """修改个性签名（set_self_longnick）。"""
        try:
            resp = await self.client.call_action("set_self_longnick", {"longNick": long_nick})
            return bool(resp and resp.get("status") == "ok")
        except Exception:
            log.warning("修改签名失败", exc_info=True)
            return False

    async def set_avatar(self, file_ref: str) -> bool:
        """修改头像（set_qq_avatar，仅允许安全 http(s) 图片链接，防本地文件/内网 SSRF）。"""
        from botheart.core.vision import _is_safe_http_image_syntax

        cleaned = (file_ref or "").strip()
        if not cleaned or not _is_safe_http_image_syntax(cleaned):
            log.warning("拒绝向 NapCat set_qq_avatar 传递不安全图片地址")
            return False
        try:
            resp = await self.client.call_action("set_qq_avatar", {"file": cleaned})
            return bool(resp and resp.get("status") == "ok")
        except Exception:
            log.warning("修改头像失败", exc_info=True)
            return False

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
