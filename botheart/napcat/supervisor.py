"""NapCat 掉线自愈看门狗。

背景（生产实测）：QQ 服务端下发 KickedOffLine 后，NapCat 自行重启 QQ NT 时不带
`-q`，直接落到二维码登录；BotHeart 只无限重连 WS，于是机器人可以离线几十小时，
直到人工扫码。本模块负责：

- 连续断连 N 次 → 用 NapCatManager.restart()（会带 `-q` 快速登录）拉起；
- 重启冷却，避免重启风暴；
- 重启后仍连不上、且 NapCat 停在扫码页 → 明显告警（面板 phase 同步为 awaiting_scan）。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

log = logging.getLogger(__name__)


class NapCatSupervisor:
    """周期性检查 WS 连通性，断了就重启 NapCat。"""

    def __init__(
        self,
        manager,
        is_connected: Callable[[], bool],
        *,
        interval: float = 20.0,
        fail_threshold: int = 9,
        restart_cooldown: float = 600.0,
        scan_grace: float = 240.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.manager = manager
        self._is_connected = is_connected
        self.interval = interval
        self.fail_threshold = fail_threshold
        self.restart_cooldown = restart_cooldown
        self.scan_grace = scan_grace
        self._clock = clock

        self._failures = 0
        self._last_restart = float("-inf")
        self._scan_alerted = False

    async def tick(self) -> str:
        """检查一次。返回 ok / waiting / cooldown / restart / restart_failed / awaiting_scan。"""
        if self._is_connected():
            if self._failures:
                log.info("NapCat 连接已恢复（连续 %d 次未连接后）", self._failures)
            self._failures = 0
            self._scan_alerted = False
            return "ok"

        # 进程没在跑（用户手动停止 / 未启动）：不越俎代庖
        if not getattr(getattr(self.manager, "status", None), "running", True):
            self._failures = 0
            return "stopped"

        now = self._clock()

        # 刚重启过且过了启动宽限期仍未连上：确认是否卡在扫码页
        if (
            not self._scan_alerted
            and self._last_restart > float("-inf")
            and now - self._last_restart >= self.scan_grace
        ):
            phase = await self.manager.get_phase()
            if phase == "awaiting_scan":
                self._scan_alerted = True
                log.warning(
                    "NapCat 重启后停在扫码页，需要人工扫码登录（面板 → QQ 接入 → 扫码登录）"
                )
                return "awaiting_scan"

        # 已经确认卡在扫码页时不再累加失败或反复重启打断人工扫码
        if self._scan_alerted:
            phase = await self.manager.get_phase()
            if phase == "awaiting_scan":
                return "awaiting_scan"
            self._scan_alerted = False

        self._failures += 1
        if self._failures < self.fail_threshold:
            return "awaiting_scan" if self._scan_alerted else "waiting"
        if now - self._last_restart < self.restart_cooldown:
            return "cooldown"

        log.warning(
            "NapCat 连续 %d 次未连接（约 %.0f 秒），重启 NapCat 尝试快速登录",
            self._failures,
            self._failures * self.interval,
        )
        self._failures = 0
        self._last_restart = now
        self._scan_alerted = False
        ok = await self.manager.restart()
        if not ok:
            log.error("NapCat 重启失败：%s", getattr(getattr(self.manager, "status", None), "error", "") or "未知错误")
            return "restart_failed"
        return "restart"

    async def run(self) -> None:
        """后台循环；单个 tick 异常不影响后续。"""
        log.info("NapCat 看门狗已启动（%ss 检查一次）", self.interval)
        while True:
            await asyncio.sleep(self.interval)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("NapCat 看门狗检查失败")
