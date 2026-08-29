"""OneBot v11 WebSocket 客户端。

职责：连接 NapCat、心跳保活、断线自动重连（指数退避）、
action 调用（echo + Future 匹配）、事件回调分发。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable

import websockets
from websockets.exceptions import ConnectionClosed

log = logging.getLogger(__name__)


class OneBot11Client:
    def __init__(
        self,
        ws_url: str,
        token: str = "",
        on_event: Callable[[dict], Awaitable[None]] | None = None,
    ) -> None:
        self.ws_url = ws_url
        self.token = token
        self.on_event = on_event
        self.connected = False
        self._ws: Any = None
        self._pending: dict[str, asyncio.Future] = {}
        self._stop = False
        self._connect_task: asyncio.Task | None = None
        # 事件队列：recv 循环只快速分发（resolve action 响应 + 入队事件），
        # 事件由独立 worker 异步处理；否则消息处理（跑 LLM 可能数秒）会阻塞
        # recv 循环，导致 action 响应（send_msg 等）读不到而全部超时。
        self._event_queue: asyncio.Queue | None = None
        self._event_task: asyncio.Task | None = None

    async def start(self) -> None:
        self._stop = False
        self._event_queue = asyncio.Queue()
        self._event_task = asyncio.create_task(self._event_worker())
        self._connect_task = asyncio.create_task(self._run())
        log.info("OneBot11 客户端启动: %s", self.ws_url)

    async def _run(self) -> None:
        backoff = 1.0
        while not self._stop:
            try:
                headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
                async with websockets.connect(
                    self.ws_url,
                    additional_headers=headers,
                    ping_interval=30,
                    ping_timeout=20,
                    max_size=16 * 1024 * 1024,
                ) as ws:
                    self._ws = ws
                    self.connected = True
                    log.info("已连接 NapCat: %s", self.ws_url)
                    backoff = 1.0
                    async for raw in ws:
                        try:
                            data = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if "echo" in data:
                            # action 响应
                            fut = self._pending.pop(str(data["echo"]), None)
                            if fut and not fut.done():
                                fut.set_result(data)
                        elif self.on_event is not None and self._event_queue is not None:
                            await self._event_queue.put(data)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("连接断开（%s），%.0fs 后重连", exc, backoff)
            finally:
                self.connected = False
                self._ws = None
                for fut in self._pending.values():
                    if not fut.done():
                        fut.set_exception(ConnectionClosed(None, None))
                self._pending.clear()
            if self._stop:
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    async def _event_worker(self) -> None:
        """独立消费事件队列：消息处理（可能跑 LLM）不阻塞 WS recv 循环。"""
        while self._event_queue is not None:
            data = await self._event_queue.get()
            try:
                if self.on_event is not None:
                    await self.on_event(data)
            except Exception:
                log.exception("事件处理失败")

    async def call_action(self, action: str, params: dict | None = None) -> dict | None:
        """调用 OneBot 动作，返回响应 dict；未连接/超时返回 None。"""
        if not self.connected or self._ws is None:
            return None
        echo = f"bh_{time.time_ns()}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[echo] = fut
        try:
            await self._ws.send(json.dumps({"action": action, "params": params or {}, "echo": echo}))
            return await asyncio.wait_for(fut, timeout=10)
        except asyncio.TimeoutError:
            self._pending.pop(echo, None)
            log.warning("action 超时: %s", action)
            return None
        except ConnectionClosed:
            self._pending.pop(echo, None)
            return None

    async def close(self) -> None:
        self._stop = True
        if self._connect_task:
            self._connect_task.cancel()
            try:
                await self._connect_task
            except asyncio.CancelledError:
                pass
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
        self.connected = False
