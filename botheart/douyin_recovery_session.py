"""One short-lived recovery challenge, scoped to the initiating device."""
import asyncio
import time
from dataclasses import dataclass

from botheart.douyin_recovery import recovery_view


@dataclass(frozen=True)
class _Challenge:
    device: str
    deadline: float
    expires_at: int
    image: str


class RecoverySession:
    def __init__(self, browser, *, monotonic=time.monotonic, wall=time.time, lifetime=60, lock: asyncio.Lock | None = None):
        if type(lifetime) is not int or not 1 <= lifetime <= 120:
            raise ValueError('Invalid recovery lifetime')
        self._lifetime = lifetime
        self._browser = browser
        self._monotonic = monotonic
        self._wall = wall
        self._lock = lock if lock is not None else asyncio.Lock()
        self._challenge = None
        self._expiry_task = None

    async def _clear(self):
        self._challenge = None
        task, self._expiry_task = self._expiry_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        await self._browser.close_qr()

    async def _expire(self, challenge):
        await asyncio.sleep(max(0, challenge.deadline - self._monotonic()))
        async with self._lock:
            if self._challenge is challenge:
                await self._clear()

    async def shutdown(self):
        async with self._lock:
            if self._challenge is not None:
                await self._clear()

    async def run(self, op: str, device: str) -> dict:
        if op not in ('status', 'start', 'poll', 'cancel') or not device:
            raise ValueError('Invalid recovery operation')
        async with self._lock:
            challenge = self._challenge
            if challenge and (self._monotonic() >= challenge.deadline or self._wall() >= challenge.expires_at):
                await self._clear()
                challenge = None
            if challenge and op != 'status' and device != challenge.device:
                return {'state': 'checking'}
            state = await self._browser.inspect()
            if state != 'login_required':
                if challenge:
                    await self._clear()
                return recovery_view({'state': state}, op, now=self._wall())
            if op == 'status':
                return {'state': 'login_required'}
            if op == 'cancel':
                if challenge:
                    await self._clear()
                return {'state': 'login_required'}
            if op == 'poll' and not challenge:
                return {'state': 'expired'}
            if not challenge:
                deadline = self._monotonic() + self._lifetime
                expires_at = int(self._wall()) + self._lifetime
                try:
                    image = await self._browser.open_qr()
                except BaseException:
                    await self._browser.close_qr()
                    raise
                challenge = _Challenge(device, deadline, expires_at, image)
                self._challenge = challenge
                self._expiry_task = asyncio.create_task(self._expire(challenge))
            view = recovery_view({'state': 'qr', 'image': challenge.image, 'expires_at': challenge.expires_at},
                                 op, now=self._wall())
            if view['state'] != 'qr' or self._monotonic() >= challenge.deadline:
                await self._clear()
                return {'state': 'expired'} if self._monotonic() >= challenge.deadline else view
            return view
