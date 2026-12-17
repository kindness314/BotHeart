"""QQ 官方机器人 WebSocket 网关。

职责：握手（Hello → Identify/Resume）、心跳（带最近 seq）、事件入队与独立消费、
按关闭码决策重连。协议事实（已核验官方文档与 @tencent-connect/qqbot-nodejs@1.0.5）：

- op10 Hello（``d.heartbeat_interval`` 毫秒）→ op2 Identify
  ``{token: "QQBot <token>", intents, shard: [0,1]}`` 或 op6 Resume
  ``{token, session_id, seq}``；op1 心跳 ``d=最近 seq``；op11 心跳 ACK；
  op7/op9 服务端要求重连（op9 ``d=false`` 表示会话不可恢复，需清会话并刷新令牌）。
- 关闭码：``4004`` 令牌失效 → 刷新令牌重连；``4006/4007/4009/4900-4913``
  → 清会话 + 刷新令牌重连；``4008`` 限流 → 等 60s；``4914``（机器人未上线/
  仅沙箱环境）/``4915``（被封禁）→ 终态：停止重连并把原因写入 ``fatal_reason``。
- 重连退避 ``[1,2,5,10,30,60]`` 秒；5 秒内快速断开累计 3 次 → 等 60s。
- intents 只订阅 ``1<<25``（GROUP_AND_C2C）；未获批的 intents 会被平台直接关闭连接。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import websockets
from websockets.exceptions import ConnectionClosed

from botheart.logging import get_logger

log = get_logger(__name__)

INTENT_GROUP_AND_C2C = 1 << 25  # C2C 私聊 + 群 @ + 消息开关事件（不订阅频道类）

_RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0, 60.0)
_RATE_LIMIT_DELAY_S = 60.0
_QUICK_DISCONNECT_S = 5.0
_MAX_QUICK_DISCONNECTS = 3
_HANDSHAKE_TIMEOUT_S = 30.0

_OP_HEARTBEAT = 1
_OP_IDENTIFY = 2
_OP_RESUME = 6
_OP_RECONNECT = 7
_OP_INVALID_SESSION = 9
_OP_HELLO = 10
_OP_HEARTBEAT_ACK = 11

# 终态关闭码：4914=机器人未上线/仅沙箱环境，4915=被封禁；停止重连并暴露原因
_FATAL_CODES = {
    4914: "机器人未上线或仅允许沙箱环境（关闭码 4914）",
    4915: "机器人已被平台封禁（关闭码 4915）",
}
# 会话失效：清 session_id/seq 后重新 Identify（并刷新令牌）
_SESSION_CLEAR_CODES = {4006, 4007, 4009, *range(4900, 4914)}
_REFRESH_TOKEN_CODES = {4004, *_SESSION_CLEAR_CODES}
_RATE_LIMIT_CODES = {4008}


_MAX_LANE_EVENTS = 64
_MAX_CONTROL_LANE_EVENTS = 128
_CONTROL_EVENT_TYPES = frozenset({
    "READY",
    "RESUMED",
    "C2C_MSG_REJECT",
    "C2C_MSG_RECEIVE",
    "GROUP_MSG_REJECT",
    "GROUP_MSG_RECEIVE",
    "GROUP_ADD_ROBOT",
    "GROUP_DEL_ROBOT",
    "FRIEND_ADD",
    "FRIEND_DEL",
})
_COALESCABLE_TOGGLE_EVENTS = frozenset({
    "C2C_MSG_REJECT",
    "C2C_MSG_RECEIVE",
    "GROUP_MSG_REJECT",
    "GROUP_MSG_RECEIVE",
})


@dataclass
class _EventLane:
    events: deque[tuple[str, dict, asyncio.Task | None]] = field(default_factory=deque)
    worker: asyncio.Task | None = None


def _event_channel(event_type: str, data: dict) -> tuple[str, str] | None:
    if event_type.startswith("GROUP_"):
        return ("group", str(data.get("group_openid") or ""))
    if event_type == "C2C_MESSAGE_CREATE":
        author = data.get("author") or {}
        return ("c2c", str(author.get("user_openid") or author.get("id") or ""))
    if event_type in ("C2C_MSG_REJECT", "C2C_MSG_RECEIVE"):
        return ("c2c", str(data.get("openid") or ""))
    return None


def _close_code_of(exc: BaseException) -> int:
    """从 ConnectionClosed 异常里取对端关闭码；取不到返回 0。"""
    if isinstance(exc, ConnectionClosed):
        rcvd = getattr(exc, "rcvd", None)
        code = getattr(rcvd, "code", None)
        if code:
            return int(code)
    return 0


class QQBotGateway:
    """WS 生命周期：连接、鉴权、心跳、重连与关闭码策略。

    ``clear_token_fn`` 为可选回调（对齐参考 SDK 的 clearTokenCache）：收到需要
    刷新令牌的关闭码时由调用方作废令牌缓存，保证重连时拿到新令牌。
    """

    def __init__(
        self,
        *,
        token_fn: Callable[[], Awaitable[str]],
        gateway_url_fn: Callable[[], Awaitable[str]],
        on_event: Callable[[str, dict], Awaitable[None]],
        on_state: Callable[[str], None] | None = None,
        intents: int = INTENT_GROUP_AND_C2C,
        clear_token_fn: Callable[[], None] | None = None,
    ) -> None:
        self._token_fn = token_fn
        self._gateway_url_fn = gateway_url_fn
        self._on_event = on_event
        self._on_state = on_state
        self._clear_token_fn = clear_token_fn
        self.intents = intents
        # 运行状态（面板读取）：connected 仅在 READY/RESUMED 后为真
        self.connected = False
        self.fatal_reason = ""
        self.last_error = ""
        self.session_id = ""
        self.last_seq: int | None = None
        self._lane_drop_count = 0
        self._lane_drop_last_log = float("-inf")
        self._lane_event_drop_count = 0
        self._lane_event_drop_last_log = float("-inf")
        self._stop = False
        self._ws: Any = None
        self._run_task: asyncio.Task | None = None
        self._event_lanes: dict[tuple[str, str] | None, _EventLane] = {}
        self._dispatch_sem = asyncio.Semaphore(32)
        self._send_lock = asyncio.Lock()
        self._ready_event = asyncio.Event()
        self._last_ack_at = 0.0
        self._attempt_established = False
        self._opened_at: float | None = None

    # ---------------------------------------------------------------- 生命周期

    async def start(self) -> None:
        """后台启动连接循环；返回即已启动（不等待首次连接）。"""
        if self._run_task is not None and not self._run_task.done():
            return
        self._stop = False
        self._run_task = asyncio.create_task(self._run())

    async def stop(self, *, drain_events: bool = False) -> None:
        """Stop receiving frames before draining the accepted events on reload."""
        self._stop = True
        if self._run_task is not None:
            self._run_task.cancel()
            await asyncio.gather(self._run_task, return_exceptions=True)
            self._run_task = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                log.debug("关闭 QQ 网关连接异常", exc_info=True)
            self._ws = None
        tasks = [lane.worker for lane in self._event_lanes.values() if lane.worker is not None]
        if not drain_events:
            for task in tasks:
                task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._event_lanes.clear()
            self.connected = False

    # ---------------------------------------------------------------- 主循环

    async def _run(self) -> None:
        backoff_index = 0
        quick_disconnects = 0
        while not self._stop:
            self._set_state("connecting")
            close_code = 0
            try:
                close_code = await self._connect_and_read()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                close_code = _close_code_of(exc)
                if not close_code:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    log.warning("QQ 网关连接失败: %s", exc)
            self.connected = False
            self._ws = None
            if self._stop:
                return
            if close_code in _FATAL_CODES:
                reason = _FATAL_CODES[close_code]
                self.fatal_reason = reason
                self.last_error = reason
                log.error("QQ 网关进入终态：%s，停止重连", reason)
                self._set_state("fatal")
                return
            if close_code in _REFRESH_TOKEN_CODES:
                self._clear_token()
                if close_code in _SESSION_CLEAR_CODES:
                    self.session_id = ""
                    self.last_seq = None
                    log.info("QQ 网关重连（关闭码 %s）：清会话 + 刷新令牌", close_code)
                else:
                    log.info("QQ 网关重连（关闭码 %s）：刷新令牌", close_code)
            elif close_code in _RATE_LIMIT_CODES:
                log.warning("QQ 网关被限流（4008），等待 %.0fs 后重连", _RATE_LIMIT_DELAY_S)
                await self._sleep(_RATE_LIMIT_DELAY_S)
                continue
            if not self._attempt_established and self.session_id:
                # RESUME 未建立即断开（含握手超时 4000 / 1006 / 1000）：清空过期 session 改走重新 IDENTIFY
                self.session_id = ""
                self.last_seq = None
                log.warning("QQ 网关 RESUME 握手未完成即断开（关闭码 %s），已清空会话改走 IDENTIFY", close_code or "-")
            if self._attempt_established:
                backoff_index = 0
            # 快速断开只统计「连上后 5 秒内又断」；没连上（取令牌/握手失败）只走退避
            if self._opened_at is not None:
                if time.monotonic() - self._opened_at < _QUICK_DISCONNECT_S:
                    quick_disconnects += 1
                else:
                    quick_disconnects = 0
            if quick_disconnects >= _MAX_QUICK_DISCONNECTS:
                quick_disconnects = 0
                delay = _RATE_LIMIT_DELAY_S
                log.warning("QQ 网关连续快速断开 %d 次，等待 %.0fs 后重连", _MAX_QUICK_DISCONNECTS, delay)
            else:
                delay = _RECONNECT_DELAYS[min(backoff_index, len(_RECONNECT_DELAYS) - 1)]
                backoff_index += 1
            log.info("QQ 网关 %.0fs 后重连（关闭码 %s）", delay, close_code or "-")
            await self._sleep(delay)

    async def _connect_and_read(self) -> int:
        """连接一次并读循环直到断开；返回对端关闭码（0 = 正常结束/服务端要求重连）。"""
        self._attempt_established = False
        self._opened_at = None
        url = await self._gateway_url_fn()
        token = await self._token_fn()
        async with websockets.connect(
            url, max_size=4 * 1024 * 1024, ping_interval=30, ping_timeout=20
        ) as ws:
            self._ws = ws
            self._opened_at = time.monotonic()
            first = json.loads(await asyncio.wait_for(ws.recv(), timeout=_HANDSHAKE_TIMEOUT_S))
            heartbeat_ms: Any = 45000
            if isinstance(first, dict) and first.get("op") == _OP_HELLO:
                heartbeat_ms = (first.get("d") or {}).get("heartbeat_interval") or 45000
            try:
                interval_s = max(float(heartbeat_ms) / 1000.0, 0.05)
            except (TypeError, ValueError):
                interval_s = 45.0
            self._ready_event = asyncio.Event()
            self._last_ack_at = time.monotonic()
            if self.session_id and self.last_seq is not None:
                await self._send(ws, {"op": _OP_RESUME, "d": {
                    "token": f"QQBot {token}", "session_id": self.session_id, "seq": self.last_seq,
                }})
            else:
                await self._send(ws, {"op": _OP_IDENTIFY, "d": {
                    "token": f"QQBot {token}", "intents": self.intents, "shard": [0, 1],
                }})
            heartbeat = asyncio.create_task(self._heartbeat_loop(ws, interval_s))
            handshake_guard = asyncio.create_task(self._handshake_watchdog(ws))
            try:
                return await self._read_loop(ws)
            finally:
                handshake_guard.cancel()
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await handshake_guard
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat

    async def _handshake_watchdog(self, ws: Any) -> None:
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=_HANDSHAKE_TIMEOUT_S)
        except asyncio.TimeoutError:
            log.warning("QQ 网关 Identify/Resume 后 %ss 内未收到 READY/RESUMED，主动断开重连", _HANDSHAKE_TIMEOUT_S)
            with contextlib.suppress(Exception):
                await ws.close(code=4000, reason="handshake timeout")

    async def _read_loop(self, ws: Any) -> int:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except ValueError:
                log.warning("QQ 网关收到非 JSON 帧，已忽略")
                continue
            if not isinstance(msg, dict):
                continue
            op = msg.get("op", 0)
            seq = msg.get("s")
            if seq is not None:
                self.last_seq = seq
            if op == _OP_HELLO:
                continue
            if op == _OP_HEARTBEAT:  # 服务端要求立即补一次心跳
                await self._send(ws, {"op": _OP_HEARTBEAT, "d": self.last_seq})
                continue
            if op == _OP_HEARTBEAT_ACK:
                self._last_ack_at = time.monotonic()
                continue
            if op == _OP_RECONNECT:
                log.info("QQ 网关要求重连（op7）")
                return 0
            if op == _OP_INVALID_SESSION:
                can_resume = bool(msg.get("d"))
                log.info("QQ 网关会话失效（op9，可恢复=%s）", can_resume)
                if not can_resume:
                    self.session_id = ""
                    self.last_seq = None
                    self._clear_token()
                return 0
            event_type = str(msg.get("t") or "")
            if not event_type:
                continue
            data = msg.get("d")
            if data is None or (event_type == "RESUMED" and not isinstance(data, dict)):
                data = {}
            if not isinstance(data, dict):
                log.warning("QQ 网关事件数据不是对象，已忽略: %s", event_type)
                continue
            if event_type == "READY":
                self.session_id = str(data.get("session_id") or "")
                self._ready_event.set()
                self._mark_established()
            elif event_type == "RESUMED":
                self._ready_event.set()
                self._mark_established()
            self._queue_event(event_type, data)
        # 迭代正常结束（对端 1000/1001 优雅关闭）
        return int(ws.close_code or 0)

    async def _heartbeat_loop(self, ws: Any, interval_s: float) -> None:
        sent_since_ack = 0
        ack_timeout_s = max(interval_s * 2.5, 10.0)
        while True:
            await asyncio.sleep(interval_s)
            if sent_since_ack >= 2 and (time.monotonic() - self._last_ack_at) > ack_timeout_s:
                log.warning("QQ 网关业务心跳连续未收到 ACK（>%.1fs），主动断开重连", ack_timeout_s)
                with contextlib.suppress(Exception):
                    await ws.close(code=4000, reason="heartbeat ack timeout")
                return
            try:
                await self._send(ws, {"op": _OP_HEARTBEAT, "d": self.last_seq})
                sent_since_ack += 1
                if self._last_ack_at >= (time.monotonic() - interval_s):
                    sent_since_ack = 1
            except Exception:
                # 断开（ConnectionClosed）或写失败时主动关闭 ws，确保读循环立即进入重连
                log.debug("QQ 网关心跳发送失败", exc_info=True)
                with contextlib.suppress(Exception):
                    await ws.close(code=4000, reason="heartbeat send failed")
                return

    def _queue_event(self, event_type: str, data: dict) -> None:
        key = _event_channel(event_type, data)
        if key is not None:
            data["_received_at"] = time.time()
        control = self._event_lanes.get(None) if key is not None else None
        lane = self._event_lanes.get(key)
        if lane is None:
            if len(self._event_lanes) >= 512:
                self._lane_drop_count += 1
                now = time.monotonic()
                if now - self._lane_drop_last_log >= 10.0:
                    dropped = self._lane_drop_count
                    self._lane_drop_count = 0
                    self._lane_drop_last_log = now
                    log.warning(
                        "QQ 网关活跃会话通道达到上限（512），近 10s 已丢弃 %d 条过载事件（最新：%s）",
                        dropped,
                        event_type,
                    )
                return
            lane = self._event_lanes[key] = _EventLane()
        if len(lane.events) >= _MAX_LANE_EVENTS:
            is_ctrl = event_type in _CONTROL_EVENT_TYPES
            if is_ctrl:
                # 控制事件（开关/入群/退群）绝不被普通消息静默挤出：优先淘汰最旧的非控制事件；
                # 若同通道已有可覆盖的开关事件（REJECT/RECEIVE），先合并旧开关避免洪峰无界增长（P1-8）
                evicted = False
                for idx, (et, _, _) in enumerate(lane.events):
                    if et not in _CONTROL_EVENT_TYPES:
                        del lane.events[idx]
                        evicted = True
                        break
                if not evicted and event_type in _COALESCABLE_TOGGLE_EVENTS:
                    for idx, (et, _, _) in enumerate(lane.events):
                        if et in _COALESCABLE_TOGGLE_EVENTS:
                            del lane.events[idx]
                            evicted = True
                            break
                if not evicted and len(lane.events) >= _MAX_CONTROL_LANE_EVENTS:
                    # 队列全部为控制事件且达硬上限：优先淘汰最旧的非 REJECT 控制事件，保底禁用语义且严守内存上界
                    for idx, (et, _, _) in enumerate(lane.events):
                        if not et.endswith("_REJECT"):
                            del lane.events[idx]
                            evicted = True
                            break
                    if not evicted:
                        lane.events.popleft()
                        evicted = True
                if evicted:
                    self._record_lane_event_drop(key, event_type)
            else:
                # 普通消息队列满时：淘汰最旧的非控制消息并计数告警；若队列全为控制事件则丢弃当前普通消息
                evicted = False
                for idx, (et, _, _) in enumerate(lane.events):
                    if et not in _CONTROL_EVENT_TYPES:
                        del lane.events[idx]
                        evicted = True
                        break
                self._record_lane_event_drop(key, event_type)
                if not evicted:
                    return
        lane.events.append((event_type, data, control.worker if control is not None else None))
        if lane.worker is None:
            lane.worker = asyncio.create_task(self._event_worker(key, lane))

    def _record_lane_event_drop(self, key: tuple[str, str] | None, event_type: str) -> None:
        self._lane_event_drop_count += 1
        now = time.monotonic()
        if now - self._lane_event_drop_last_log >= 10.0:
            dropped = self._lane_event_drop_count
            self._lane_event_drop_count = 0
            self._lane_event_drop_last_log = now
            log.warning(
                "QQ 网关单会话队列达到上限（%d），近 10s 已淘汰 %d 条普通事件（channel=%s，最新=%s）",
                _MAX_LANE_EVENTS,
                dropped,
                key,
                event_type,
            )

    async def _event_worker(self, key: tuple[str, str] | None, lane: _EventLane) -> None:
        """Handle each conversation in receive order without serializing other conversations."""
        try:
            while lane.events:
                event_type, data, control = lane.events.popleft()
                try:
                    if control is not None:
                        await asyncio.shield(control)
                    async with self._dispatch_sem:
                        await self._on_event(event_type, data)
                except Exception:
                    log.exception("QQ 网关事件处理失败: %s", event_type)
        finally:
            del self._event_lanes[key]

    # ---------------------------------------------------------------- 内部

    async def _send(self, ws: Any, payload: dict) -> None:
        async with self._send_lock:
            await ws.send(json.dumps(payload, ensure_ascii=False))

    def _mark_established(self) -> None:
        self.connected = True
        self.last_error = ""
        self._attempt_established = True
        self._set_state("online")

    def _set_state(self, state: str) -> None:
        if self._on_state is None:
            return
        try:
            self._on_state(state)
        except Exception:
            log.exception("QQ 网关 on_state 回调失败")

    def _clear_token(self) -> None:
        if self._clear_token_fn is None:
            return
        try:
            self._clear_token_fn()
        except Exception:
            log.exception("刷新 QQ 令牌失败")

    async def _sleep(self, seconds: float) -> None:
        """等待退避时长（单点封装：测试可替换，不真等 60s）。"""
        await asyncio.sleep(seconds)
