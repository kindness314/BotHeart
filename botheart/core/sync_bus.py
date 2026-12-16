"""轻量多端状态同步总线（Phase 1）：资源版本号（revision）与变更失效通知（resource.changed）。

设计目标：
- 为每个业务资源维护单调递增版本号（如 ``extension:agentmeter:state``），支持乐观并发校验
  （``expected_revision`` 冲突时明确返回 409，不静默覆盖其他端刚提交的修改）；
- 为 Web / Desktop / 支持推送的新终端提供有界异步 SSE 订阅队列，只广播轻量失效事件
  （``{type, resource, revision, updated_at}``），慢消费者自动丢弃旧事件防内存积压。
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import asdict, dataclass
from typing import Any


class RevisionConflictError(Exception):
    """乐观并发版本号不匹配时抛出（映射到 HTTP 409）。"""

    def __init__(self, resource: str, expected: int, current: int) -> None:
        self.resource = resource
        self.expected = expected
        self.current = current
        super().__init__(f"资源 {resource} 版本冲突：期望 v{expected}，当前 v{current}")


@dataclass(frozen=True)
class ResourceChangeEvent:
    type: str
    resource: str
    revision: int
    updated_at: int
    actor: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SyncBus:
    """进程级轻量资源版本号与状态失效广播总线。"""

    def __init__(self, *, max_subscribers: int = 64, queue_size: int = 64) -> None:
        self._revisions: dict[str, int] = {}
        self._updated_at: dict[str, int] = {}
        self._resource_locks: dict[str, asyncio.Lock] = {}
        self._subscribers: set[asyncio.Queue[ResourceChangeEvent]] = set()
        self._max_subscribers = max(4, int(max_subscribers))
        self._queue_size = max(8, int(queue_size))

    def resource_lock(self, resource: str) -> asyncio.Lock:
        """按资源键返回串行锁，防止 expected_revision 检查与 bump 之间的并发覆盖（R6-07）。"""
        key = str(resource)
        lock = self._resource_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._resource_locks[key] = lock
        return lock

    def get_revision(self, resource: str) -> int:
        return self._revisions.get(str(resource), 0)

    def get_meta(self, resource: str) -> dict[str, Any]:
        key = str(resource)
        return {
            "resource": key,
            "revision": self._revisions.get(key, 0),
            "updated_at": self._updated_at.get(key, 0),
        }

    def check_expected_revision(self, resource: str, expected_revision: int | None) -> None:
        if expected_revision is None:
            return
        cur = self.get_revision(resource)
        if int(expected_revision) != cur:
            raise RevisionConflictError(str(resource), int(expected_revision), cur)

    def bump(self, resource: str, *, actor: str = "") -> ResourceChangeEvent:
        key = str(resource)
        rev = self._revisions.get(key, 0) + 1
        now = int(time.time())
        self._revisions[key] = rev
        self._updated_at[key] = now
        ev = ResourceChangeEvent(
            type="resource.changed",
            resource=key,
            revision=rev,
            updated_at=now,
            actor=actor,
        )
        for q in list(self._subscribers):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                # 慢消费者丢弃最旧一条，保证最新失效通知入队且绝不无限积压内存
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    q.put_nowait(ev)
                except asyncio.QueueFull:
                    pass
        return ev

    def subscribe(self) -> asyncio.Queue[ResourceChangeEvent]:
        if len(self._subscribers) >= self._max_subscribers:
            raise RuntimeError("实时同步连接数已达上限")
        q: asyncio.Queue[ResourceChangeEvent] = asyncio.Queue(maxsize=self._queue_size)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[ResourceChangeEvent]) -> None:
        self._subscribers.discard(q)

    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def reset(self) -> None:
        self._revisions.clear()
        self._updated_at.clear()
        self._resource_locks.clear()
        self._subscribers.clear()


sync_bus = SyncBus()
