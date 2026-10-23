"""敏感操作审批服务。

流程：LLM 调用敏感工具 → request() 生成审批单（DB 留痕审计）→ 通知拥有者
（Web 面板审批页 / QQ 私聊命令）→ decide() 批准/拒绝 → 事件广播 →
编排器收到 EVENT_APPROVAL_DECIDED 后主动告知来源会话并（批准时）执行。
超时（approval_timeout_min）惰性判定：任何读取路径先批量标记超时。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

from botheart.config import settings
from botheart.core.bus import EVENT_APPROVAL_DECIDED, EVENT_APPROVAL_REQUESTED, EventBus
from botheart.core.db import DB
from botheart.schemas.message import ChatChannel

log = logging.getLogger(__name__)


class ApprovalService:
    def __init__(self, db: DB, bus: EventBus) -> None:
        self.db = db
        self.bus = bus
        self._lock = asyncio.Lock()

    # ---------------------------------------------------------------- 请求

    async def request(
        self,
        tool_name: str,
        args: dict,
        channel: ChatChannel,
        requester_id: str,
        requester_name: str,
    ) -> str:
        """为敏感工具调用生成审批单，返回给 LLM 的回执文本。"""
        await self._expire_stale()
        # 防抖：同一会话对同一工具已有待审单时复用，避免 LLM 重试刷单
        existing = await self.db.query_one(
            "SELECT id FROM approvals WHERE tool_name=? AND channel_key=? "
            "AND status='pending' ORDER BY created_at DESC LIMIT 1",
            (tool_name, channel.key()),
        )
        if existing:
            return f"[审批中] 该操作已请求主人批准（审批号 {existing['id']}），请等待结果"
        aid = "ap_" + uuid.uuid4().hex[:10]
        await self.db.execute(
            "INSERT INTO approvals(id, tool_name, args_json, channel_key, platform, "
            "requester_id, requester_name, status, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                aid,
                tool_name,
                json.dumps(args, ensure_ascii=False),
                channel.key(),
                channel.platform.value,
                requester_id,
                requester_name,
                "pending",
                time.time(),
            ),
        )
        await self.bus.emit(
            EVENT_APPROVAL_REQUESTED,
            {
                "id": aid,
                "tool_name": tool_name,
                "args": args,
                "channel_key": channel.key(),
                "requester_id": requester_id,
                "requester_name": requester_name,
            },
        )
        log.info("审批请求 %s: %s %s", aid, tool_name, str(args)[:80])
        return f"[审批中] 该操作需要主人批准（审批号 {aid}），已通知主人，请等待结果"

    # ---------------------------------------------------------------- 决定

    async def decide(self, approval_id: str, action: str, decided_by: str) -> bool:
        """批准/拒绝审批单。action: approve | reject。返回是否成功。"""
        await self._expire_stale()
        status = "approved" if action == "approve" else "rejected"
        # 原子决策:并发批准时只有先把 pending 翻走的那个成功(防同一审批单被执行两次)
        changed = await self.db.execute_mod(
            "UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE id=? AND status='pending'",
            (status, time.time(), decided_by, approval_id),
        )
        if changed != 1:
            return False
        row = await self.db.query_one(
            "SELECT * FROM approvals WHERE id=?", (approval_id,)
        )
        await self.bus.emit(
            EVENT_APPROVAL_DECIDED,
            {
                "id": approval_id,
                "status": status,
                "tool_name": row["tool_name"],
                "args": json.loads(row["args_json"] or "{}"),
                "channel_key": row["channel_key"],
                "platform": row["platform"],
                "requester_id": row["requester_id"],
                "requester_name": row["requester_name"],
            },
        )
        log.info("审批 %s 被 %s %s", approval_id, decided_by, status)
        return True

    async def get(self, approval_id: str) -> dict | None:
        await self._expire_stale()
        row = await self.db.query_one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if not row:
            return None
        row["args"] = json.loads(row.pop("args_json") or "{}")
        return row

    async def list(self, status: str | None = None, limit: int = 50) -> list[dict]:
        await self._expire_stale()
        sql = "SELECT * FROM approvals"
        params: tuple = ()
        if status:
            sql += " WHERE status=?"
            params = (status,)
        sql += " ORDER BY created_at DESC LIMIT ?"
        rows = await self.db.query(sql, params + (limit,))
        out = []
        for r in rows:
            r["args"] = json.loads(r.pop("args_json") or "{}")
            out.append(r)
        return out

    # ---------------------------------------------------------------- 内部

    async def _expire_stale(self) -> None:
        """惰性超时：把超过时限的 pending 标记为 timeout。"""
        cutoff = time.time() - settings.approval_timeout_min * 60
        async with self._lock:
            rows = await self.db.query(
                "SELECT id FROM approvals WHERE status='pending' AND created_at < ?",
                (cutoff,),
            )
            for r in rows:
                await self.db.execute(
                    "UPDATE approvals SET status='timeout' WHERE id=?",
                    (r["id"],),
                )
                await self.bus.emit(
                    EVENT_APPROVAL_DECIDED,
                    {"id": r["id"], "status": "timeout", "tool_name": "", "args": {}, "channel_key": ""},
                )
                log.info("审批 %s 超时自动拒绝", r["id"])
