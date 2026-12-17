"""敏感操作审批服务。

流程：LLM 调用敏感工具 → request() 生成审批单（DB 留痕审计）→ 通知拥有者
（Web 面板审批页 / QQ 私聊命令）→ decide() 批准/拒绝 → 事件广播 →
编排器收到 EVENT_APPROVAL_DECIDED 后主动告知来源会话并（批准时）执行。
超时（approval_timeout_min）惰性判定：任何读取路径先批量标记超时。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import unicodedata
import uuid
from collections.abc import Callable

from botheart.config import settings
from botheart.core.bus import EVENT_APPROVAL_DECIDED, EVENT_APPROVAL_REQUESTED, EVENT_APPROVAL_RESULT, EventBus
from botheart.core.db import DB
from botheart.schemas.message import ChatChannel

log = logging.getLogger(__name__)

APPROVAL_PANEL_ONLY = "参数过长，仅可在面板审批页批准"
_REJECT_COOLDOWN_SECONDS = 5 * 60


def approval_args_text(args: dict) -> str:
    return json.dumps(args, ensure_ascii=False)


def _sanitize_preview_text(text: str) -> str:
    """剔除 Unicode 双向覆盖（如 RLO U+202E）与不可见控制字符，防止 QQ 审批预览视觉伪造。"""
    return "".join(
        ch for ch in text
        if ch in ("\n", "\t") or unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp")
    )


def approval_args_preview(args: dict) -> tuple[str, bool]:
    args_text = approval_args_text(args)
    encoded = args_text.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()[:12]
    limit = settings.approval_qq_max_args_chars
    oversized = len(args_text) > limit
    safe_text = _sanitize_preview_text(args_text)
    preview = safe_text[:limit] + f"\n…（{APPROVAL_PANEL_ONLY}）" if oversized else safe_text
    return f"参数（{len(encoded)} 字节，SHA-256 {digest}）：\n{preview}", oversized


def _json_equal(left: object, right: object) -> bool:
    """比较 JSON 值：对象无序，数组有序，布尔值不同于数字。"""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right)
        )
    return left == right


async def invalidate_approvals_for_messages(
    db: DB, channel_key: str, message_ids: list[str]
) -> list[str]:
    """消息删除/撤回时失效关联待审批单并阻断已批未执行审批，防止撤证后继续执行（P0-2 / P1-LIFE-3）。"""
    target_ids = {str(mid) for mid in (message_ids or []) if mid}
    if not channel_key or not target_ids:
        return []
    rows = await db.query(
        "SELECT id, status, dispatch_state FROM approvals WHERE channel_key=? AND status IN ('pending','approved')",
        (channel_key,),
    )
    if not rows:
        return []
    now = time.time()
    invalidated: list[str] = []
    for row in rows:
        aid = str(row["id"])
        raw_sources = await db.kv_get(f"approval_sources:{aid}")
        if not raw_sources:
            continue
        try:
            src_list = json.loads(raw_sources)
        except (TypeError, ValueError):
            src_list = []
        if not isinstance(src_list, list) or not (target_ids & {str(x) for x in src_list}):
            continue
        # 持久化撤证墓碑：即使审批处于 claimed 在途态或重启恢复队列，执行前也可精确拦截
        await db.kv_set(f"approval_withdrawn:{aid}", "1")
        if row["status"] == "pending":
            await db.execute_mod(
                "UPDATE approvals SET status='timeout', decided_at=?, decided_by='system:source_withdrawn'"
                " WHERE id=? AND status='pending'",
                (now, aid),
            )
            invalidated.append(aid)
            for temp_key in (f"approval_raw_text:{aid}", f"approval_origin:{aid}", f"approval_sources:{aid}"):
                await db.execute("DELETE FROM kv WHERE key=?", (temp_key,))
        else:
            # 对已批准但尚未认领的 queued 单原子转入 blocked；保留 approval_sources 直到派发收尾，绝不退化为无来源放行
            blocked = await db.execute_mod(
                "UPDATE approvals SET dispatch_state='blocked',"
                " result_text='主人批准了，但触发该请求的原始消息已撤回或删除，未执行。'"
                " WHERE id=? AND status='approved' AND dispatch_state='queued'",
                (aid,),
            )
            if blocked or row["dispatch_state"] == "claimed":
                invalidated.append(aid)
            for temp_key in (f"approval_raw_text:{aid}", f"approval_origin:{aid}"):
                await db.execute("DELETE FROM kv WHERE key=?", (temp_key,))
    return invalidated


class ApprovalService:
    def __init__(self, db: DB, bus: EventBus) -> None:
        self.db = db
        self.bus = bus
        self._lock = asyncio.Lock()
        self._dispatch_tasks: set[asyncio.Task] = set()

    # ---------------------------------------------------------------- 请求

    async def request(
        self,
        tool_name: str,
        args: dict,
        channel: ChatChannel,
        requester_id: str,
        requester_name: str,
        *,
        reason: str = "",
        requester_is_owner: bool = False,
        companion_origin: dict | None = None,
        requester_raw_text: str = "",
        source_message_ids: list[str] | tuple[str, ...] | None = None,
    ) -> str:
        """为敏感工具调用生成审批单，返回给 LLM 的回执文本。"""
        await self._expire_stale()
        args_json = approval_args_text(args)
        normalized_args = json.loads(args_json)
        # BEGIN IMMEDIATE 将查找和插入作为一个操作，跨服务实例也不会并发刷单。
        async with self.db.transaction():
            rejected = await self.db.query_one(
                "SELECT 1 FROM approvals WHERE platform=? AND requester_id=? AND tool_name=? "
                "AND status='rejected' AND decided_at>? LIMIT 1",
                (channel.platform.value, requester_id, tool_name, time.time() - _REJECT_COOLDOWN_SECONDS),
            )
            if rejected:
                return "[审批冷却] 主人刚拒绝了该工具的请求，请至少等待 5 分钟，期间勿重试"
            candidates = await self.db.query(
                "SELECT id, args_json FROM approvals WHERE tool_name=? AND channel_key=? "
                "AND requester_id=? AND status='pending' ORDER BY created_at DESC",
                (tool_name, channel.key(), requester_id),
            )
            req_device_id = str((companion_origin or {}).get("device_id") or "")
            for candidate in candidates:
                try:
                    existing_args = json.loads(candidate["args_json"])
                except (TypeError, ValueError):
                    continue
                if not _json_equal(existing_args, normalized_args):
                    continue
                if channel.platform.value == "companion":
                    cand_origin_raw = await self.db.kv_get(f"approval_origin:{candidate['id']}")
                    cand_device_id = ""
                    if cand_origin_raw:
                        try:
                            cand_device_id = str((json.loads(cand_origin_raw) or {}).get("device_id") or "")
                        except (TypeError, ValueError):
                            cand_device_id = ""
                    if cand_device_id != req_device_id:
                        continue
                return f"[审批中] 该操作已请求主人批准（审批号 {candidate['id']}），请等待结果"
            if not requester_is_owner:
                requester_limit = settings.approval_max_pending_per_requester
                if requester_limit and await self.db.query_one(
                    "SELECT 1 FROM approvals WHERE status='pending' AND platform=? AND requester_id=? "
                    "LIMIT 1 OFFSET ?",
                    (channel.platform.value, requester_id, requester_limit - 1),
                ):
                    return "[审批已满] 请求人待审批操作过多，请等待处理，勿重复请求"
                channel_limit = settings.approval_max_pending_per_channel
                if channel_limit and await self.db.query_one(
                    "SELECT 1 FROM approvals WHERE status='pending' AND channel_key=? LIMIT 1 OFFSET ?",
                    (channel.key(), channel_limit - 1),
                ):
                    return "[审批已满] 当前会话待审批操作过多，请等待处理，勿重复请求"
            aid = "ap_" + uuid.uuid4().hex[:10]
            await self.db.execute(
                "INSERT INTO approvals(id, tool_name, args_json, channel_key, platform, "
                "requester_id, requester_name, reason, status, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    tool_name,
                    args_json,
                    channel.key(),
                    channel.platform.value,
                    requester_id,
                    requester_name,
                    reason,
                    "pending",
                    time.time(),
                ),
            )
            if companion_origin:
                await self.db.kv_set(
                    f"approval_origin:{aid}",
                    json.dumps(companion_origin, ensure_ascii=False),
                )
            if requester_raw_text:
                await self.db.kv_set(f"approval_raw_text:{aid}", requester_raw_text[:2000])
            clean_src = [str(mid) for mid in dict.fromkeys(source_message_ids or []) if mid]
            if clean_src:
                await self.db.kv_set(
                    f"approval_sources:{aid}",
                    json.dumps(clean_src, ensure_ascii=False),
                )
                await self.db.kv_set(f"approval_has_sources:{aid}", "1")
        notice = {
            "id": aid,
            "tool_name": tool_name,
            "args": normalized_args,
            "channel_key": channel.key(),
            "requester_id": requester_id,
            "requester_name": requester_name,
            "reason": reason,
            "notified": False,
        }
        await self.bus.emit(EVENT_APPROVAL_REQUESTED, notice)
        log.info("审批请求 %s: %s (args_bytes=%d)", aid, tool_name, len(args_json))
        delivery = '已通知主人' if notice['notified'] else '主人可在管理面板或私聊 /审批 查看'
        return f"[审批中] 该操作需要主人批准（审批号 {aid}），{delivery}，请等待结果"

    # ---------------------------------------------------------------- 决定

    async def decide(
        self, approval_id: str, action: str, decided_by: str, *,
        defer: bool = False, only_pending: bool = False,
        consent_message_ids: list[str] | tuple[str, ...] | None = None,
    ) -> bool:
        """批准/拒绝审批单。action: approve | reject。返回是否成功。"""
        if action not in ("approve", "reject"):
            raise ValueError(f"非法审批动作：{action!r}")
        await self._expire_stale()
        status = "approved" if action == "approve" else "rejected"
        # 原子决策:并发批准时只有先把 pending 翻走的那个成功(防同一审批单被执行两次)
        unique_pending = (" AND NOT EXISTS (SELECT 1 FROM approvals WHERE status='pending' AND id<>?)"
                          if only_pending else '')
        clean_consent: list[str] = []
        if consent_message_ids is not None:
            raw_list = list(consent_message_ids)
            if not raw_list or any(not isinstance(mid, str) or not mid for mid in raw_list):
                return False
            clean_consent = list(dict.fromkeys(raw_list))
        async with self.db.transaction():
            # P1-F04：在审批状态落库同一事务内复核批准消息及全部聚合成员仍未撤回，防止语义判定期间撤回仍误批
            if clean_consent:
                marks = ",".join("?" for _ in clean_consent)
                alive = await self.db.query(
                    f"SELECT id FROM messages WHERE id IN ({marks}) AND COALESCE(recalled_at,0)=0 AND restored_at=0",
                    tuple(clean_consent),
                )
                if len(alive) != len(clean_consent):
                    return False
            # 复核审批单绑定的原始触发消息是否仍有效（未被删除或撤回）
            if status == "approved":
                if (await self.db.kv_get(f"approval_withdrawn:{approval_id}")) == "1":
                    await self.db.execute_mod(
                        "UPDATE approvals SET status='timeout', decided_at=?,"
                        " decided_by='system:source_withdrawn' WHERE id=? AND status='pending'",
                        (time.time(), approval_id),
                    )
                    return False
                src_raw = await self.db.kv_get(f"approval_sources:{approval_id}")
                if src_raw:
                    try:
                        src_ids = [str(x) for x in json.loads(src_raw) if x]
                    except (TypeError, ValueError):
                        src_ids = []
                    if src_ids:
                        s_marks = ",".join("?" for _ in src_ids)
                        s_alive = await self.db.query(
                            f"SELECT id FROM messages WHERE id IN ({s_marks})"
                            " AND COALESCE(recalled_at,0)=0 AND COALESCE(restored_at,0)=0",
                            tuple(src_ids),
                        )
                        if len(s_alive) != len(src_ids):
                            await self.db.execute_mod(
                                "UPDATE approvals SET status='timeout', decided_at=?,"
                                " decided_by='system:source_withdrawn' WHERE id=? AND status='pending'",
                                (time.time(), approval_id),
                            )
                            for temp_key in (
                                f"approval_raw_text:{approval_id}",
                                f"approval_origin:{approval_id}",
                                f"approval_sources:{approval_id}",
                            ):
                                await self.db.execute("DELETE FROM kv WHERE key=?", (temp_key,))
                            return False
            changed = await self.db.execute_mod(
                "UPDATE approvals SET status=?, decided_at=?, decided_by=?, dispatch_state=?"
                " WHERE id=? AND status='pending'" + unique_pending,
                (status, time.time(), decided_by, 'queued' if status == 'approved' else None, approval_id)
                + ((approval_id,) if only_pending else ()),
            )
        if changed != 1:
            return False
        if status == 'approved':
            if defer:
                task = asyncio.create_task(self._dispatch_approved(approval_id))
                self._dispatch_tasks.add(task)
                task.add_done_callback(self._dispatch_finished)
            else:
                await self._dispatch_approved(approval_id)
        else:
            await self._emit_decision(approval_id)
        log.info('审批 %s 被 %s %s', approval_id, decided_by, status)
        return True

    def _dispatch_finished(self, task: asyncio.Task) -> None:
        self._dispatch_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            log.error('审批后台派发失败', exc_info=error)

    async def _dispatch_approved(self, approval_id: str) -> None:
        changed = await self.db.execute_mod(
            "UPDATE approvals SET dispatch_state='claimed' WHERE id=? AND status='approved' AND dispatch_state='queued'",
            (approval_id,),
        )
        if not changed:
            return
        await self._emit_decision(approval_id)
        # The executor saves any definitive outcome before attempting delivery.
        # A missing handler or interrupted execution cannot safely be replayed.
        await self.db.execute(
            "UPDATE approvals SET dispatch_state='unknown' WHERE id=? AND dispatch_state='claimed'",
            (approval_id,),
        )

    async def _emit_decision(self, approval_id: str) -> None:
        row = await self.db.query_one('SELECT * FROM approvals WHERE id=?', (approval_id,))
        if row is None:
            return
        origin_raw = await self.db.kv_get(f"approval_origin:{approval_id}")
        companion_origin = None
        if origin_raw:
            try:
                parsed = json.loads(origin_raw)
                if isinstance(parsed, dict):
                    companion_origin = parsed
            except (TypeError, ValueError):
                companion_origin = None
        requester_raw_text = await self.db.kv_get(f"approval_raw_text:{approval_id}") or ""
        src_raw = await self.db.kv_get(f"approval_sources:{approval_id}")
        source_withdrawn = (await self.db.kv_get(f"approval_withdrawn:{approval_id}")) == "1"
        source_message_ids: list[str] = []
        if src_raw:
            try:
                parsed_src = json.loads(src_raw)
                if isinstance(parsed_src, list):
                    source_message_ids = [str(x) for x in parsed_src if x]
            except (TypeError, ValueError):
                source_message_ids = []
        await self.bus.emit(
            EVENT_APPROVAL_DECIDED,
            {
                "id": approval_id,
                "status": row['status'],
                "tool_name": row["tool_name"],
                "args": json.loads(row["args_json"] or "{}"),
                "channel_key": row["channel_key"],
                "platform": row["platform"],
                "requester_id": row["requester_id"],
                "requester_name": row["requester_name"],
                "requester_raw_text": requester_raw_text,
                "companion_origin": companion_origin,
                "source_message_ids": source_message_ids,
                "source_withdrawn": source_withdrawn,
            },
        )
        # 决策事件分发完成后清理临时 kv 上下文，避免原始对话文本无限留存
        for temp_key in (
            f"approval_origin:{approval_id}",
            f"approval_raw_text:{approval_id}",
            f"approval_sources:{approval_id}",
            f"approval_has_sources:{approval_id}",
            f"approval_withdrawn:{approval_id}",
        ):
            try:
                await self.db.execute("DELETE FROM kv WHERE key=?", (temp_key,))
            except Exception:
                pass

    async def complete_decision(self, approval_id: str, channel_key: str, text: str, *, blocked: bool = False) -> None:
        changed = await self.db.execute_mod(
            "UPDATE approvals SET dispatch_state=CASE WHEN status='approved' THEN ? ELSE dispatch_state END,"
            " result_text=?,result_state='queued' WHERE id=? AND channel_key=? AND result_state IS NULL"
            " AND (dispatch_state='claimed' OR status IN ('rejected','timeout'))",
            ('blocked' if blocked else 'processed', text, approval_id, channel_key),
        )
        if changed:
            await self._dispatch_result(approval_id, channel_key, text)

    async def _dispatch_result(self, approval_id: str, channel_key: str, text: str) -> None:
        claimed = await self.db.execute_mod(
            "UPDATE approvals SET result_state='claimed' WHERE id=? AND result_state='queued'", (approval_id,),
        )
        if not claimed:
            return
        payload = {'channel_key': channel_key, 'text': text, 'state': 'queued'}
        errors = await self.bus.emit(EVENT_APPROVAL_RESULT, payload)
        await self.db.execute(
            "UPDATE approvals SET result_state=? WHERE id=? AND result_state='claimed'",
            ('unknown' if errors else payload['state'], approval_id),
        )

    async def resume_queued(self, is_adapter_ready: Callable[[str], bool], *, wait: bool = True) -> None:
        await self._resume_results(is_adapter_ready)
        rows = await self.db.query("SELECT id, platform FROM approvals WHERE status='approved' AND dispatch_state='queued'")
        while rows:
            pending = []
            for row in rows:
                if is_adapter_ready(row['platform']):
                    aid = row['id']
                    # 防护：重启恢复队列中的 queued 单若已撤证、曾绑定来源但来源缺失、或原消息已撤回/删除，禁止自动执行（R3-P1-2）
                    withdrawn = (await self.db.kv_get(f"approval_withdrawn:{aid}")) == "1"
                    has_sources = (await self.db.kv_get(f"approval_has_sources:{aid}")) == "1"
                    src_raw = await self.db.kv_get(f"approval_sources:{aid}")
                    sources_invalid = False
                    if has_sources and not src_raw:
                        sources_invalid = True
                    elif src_raw:
                        try:
                            src_ids = [str(x) for x in json.loads(src_raw) if x]
                        except (TypeError, ValueError):
                            src_ids = []
                            sources_invalid = True
                        if src_ids:
                            s_ph = ",".join("?" for _ in src_ids)
                            alive = await self.db.query(
                                f"SELECT id FROM messages WHERE id IN ({s_ph})"
                                " AND COALESCE(recalled_at,0)=0 AND COALESCE(restored_at,0)=0",
                                tuple(src_ids),
                            )
                            if len(alive) != len(src_ids):
                                sources_invalid = True
                    if withdrawn or sources_invalid:
                        await self.db.execute_mod(
                            "UPDATE approvals SET dispatch_state='blocked',"
                            " result_text='重启恢复时原消息来源已失效或缺失，为安全起见未自动执行，请重新发起。'"
                            " WHERE id=? AND status='approved' AND dispatch_state='queued'",
                            (aid,),
                        )
                        continue
                    await self._dispatch_approved(aid)
                else:
                    pending.append(row)
            if not pending or not wait:
                return
            rows = pending
            await asyncio.sleep(0.25)

    async def _resume_results(self, is_adapter_ready: Callable[[str], bool]) -> None:
        rows = await self.db.query(
            "SELECT id,platform,channel_key,result_text FROM approvals WHERE result_state='queued'",
        )
        for row in rows:
            if is_adapter_ready(row['platform']):
                await self._dispatch_result(row['id'], row['channel_key'], row['result_text'])

    async def run(self, is_adapter_ready: Callable[[str], bool]) -> None:
        while True:
            try:
                await self._expire_stale()
                await self.resume_queued(is_adapter_ready, wait=False)
            except Exception:
                log.exception('审批周期检查失败')
            await asyncio.sleep(60)

    async def stop(self) -> None:
        tasks = tuple(self._dispatch_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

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
        expired = []
        async with self._lock:
            rows = await self.db.query(
                "SELECT id FROM approvals WHERE status='pending' AND created_at < ?", (cutoff,),
            )
            for r in rows:
                changed = await self.db.execute_mod(
                    "UPDATE approvals SET status='timeout', decided_at=? WHERE id=? AND status='pending'",
                    (time.time(), r['id']),
                )
                if changed:
                    expired.append(r['id'])
        for approval_id in expired:
            await self._emit_decision(approval_id)
            log.info('审批 %s 超时自动拒绝', approval_id)
