"""审批服务与敏感工具闸门测试。"""
import time

from botheart.core.approval import ApprovalService
from botheart.core.bus import EventBus
from botheart.schemas.message import ChannelType, ChatChannel, Platform


def make_channel() -> ChatChannel:
    return ChatChannel(
        platform=Platform.CONSOLE, channel_type=ChannelType.PRIVATE, channel_id="c1"
    )


async def test_request_creates_pending(db):
    svc = ApprovalService(db, EventBus())
    receipt = await svc.request("sandbox_exec", {"code": "print(1)"}, make_channel(), "u1", "小明")
    assert "审批中" in receipt and "ap_" in receipt
    items = await svc.list(status="pending")
    assert len(items) == 1
    assert items[0]["tool_name"] == "sandbox_exec"
    assert items[0]["args"] == {"code": "print(1)"}


async def test_duplicate_request_reuses_pending(db):
    """防抖：同一会话同一工具的待审单复用，不重复刷单。"""
    svc = ApprovalService(db, EventBus())
    ch = make_channel()
    r1 = await svc.request("tool_x", {}, ch, "u1", "小明")
    r2 = await svc.request("tool_x", {}, ch, "u1", "小明")
    assert "审批中" in r1 and "审批中" in r2
    items = await svc.list(status="pending")
    assert len(items) == 1


async def test_decide_approve_and_reject(db):
    svc = ApprovalService(db, EventBus())
    await svc.request("tool_x", {}, make_channel(), "u1", "小明")
    aid = (await svc.list(status="pending"))[0]["id"]
    assert await svc.decide(aid, "approve", "主人")
    assert (await svc.get(aid))["status"] == "approved"
    # 已处理的单不能再决定
    assert not await svc.decide(aid, "reject", "主人")


async def test_decide_unknown_returns_false(db):
    svc = ApprovalService(db, EventBus())
    assert not await svc.decide("ap_nonexist", "approve", "主人")


async def test_decide_concurrent_only_one_wins(db):
    """并发批准同一审批单只有一个成功(原子 UPDATE):防同一敏感工具被执行两次。"""
    import asyncio

    bus = EventBus()
    fired = []
    from botheart.core.bus import EVENT_APPROVAL_DECIDED

    bus.subscribe(EVENT_APPROVAL_DECIDED, lambda p: fired.append(p))
    svc = ApprovalService(db, bus)
    await svc.request("tool_x", {}, make_channel(), "u1", "小明")
    aid = (await svc.list(status="pending"))[0]["id"]
    results = await asyncio.gather(*[svc.decide(aid, "approve", "主人") for _ in range(5)])
    assert results.count(True) == 1
    assert len(fired) == 1  # 只执行一次


async def test_expire_stale_marks_timeout(db):
    """超过时限的 pending 在读取路径上被惰性标记为 timeout。"""
    svc = ApprovalService(db, EventBus())
    await svc.request("tool_x", {}, make_channel(), "u1", "小明")
    aid = (await svc.list(status="pending"))[0]["id"]
    old = time.time() - 11 * 60  # 11 分钟前（默认超时 10 分钟）
    await db.execute("UPDATE approvals SET created_at=? WHERE id=?", (old, aid))
    items = await svc.list(status="pending")
    assert items == []
    assert (await svc.get(aid))["status"] == "timeout"
