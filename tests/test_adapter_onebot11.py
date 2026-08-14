"""OneBot11 适配器事件转换测试：戳一戳分发、自@剥离、引用查询。"""
from botheart.adapters.onebot11.adapter import OneBot11Adapter
from botheart.core.bus import EVENT_MESSAGE_RECEIVED, EventBus
from botheart.schemas.message import Platform, SegmentType


class FakeClient:
    """最小桩：只实现本测试用到的 call_action。"""

    def __init__(self):
        self.connected = True

    async def call_action(self, action, params=None):
        if action == "get_login_info":
            return {"status": "ok", "data": {"user_id": 12345, "nickname": "心"}}
        if action == "get_stranger_info":
            return {"status": "ok", "data": {"user_id": params["user_id"], "nickname": "张三"}}
        if action == "get_msg":
            return {
                "status": "ok",
                "data": {
                    "user_id": 12345,
                    "sender": {"nickname": "心"},
                    "message": [{"type": "text", "data": {"text": "今天天气不错"}}],
                },
            }
        return None


def make_adapter():
    bus = EventBus()
    adapter = OneBot11Adapter(bus)
    adapter.client = FakeClient()
    return bus, adapter


async def _collect(bus):
    got = []
    bus.subscribe(EVENT_MESSAGE_RECEIVED, lambda m: got.append(m))
    return got


async def test_poke_notice_dispatches():
    bus, adapter = make_adapter()
    got = await _collect(bus)
    await adapter._on_event(
        {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "group_id": 8888,
            "user_id": 10001,
            "target_id": 12345,
        }
    )
    assert len(got) == 1
    msg = got[0]
    assert msg.trigger == "poke"
    assert msg.platform == Platform.QQ
    assert msg.channel.channel_id == "8888"
    assert "张三戳了戳你" in msg.raw_text


async def test_poke_other_target_ignored():
    bus, adapter = make_adapter()
    got = await _collect(bus)
    await adapter._on_event(
        {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "group_id": 8888,
            "user_id": 10001,
            "target_id": 99999,
        }
    )
    assert got == []


async def test_group_self_at_stripped():
    bus, adapter = make_adapter()
    got = await _collect(bus)
    await adapter._on_event(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 8888,
            "user_id": 10001,
            "message_id": 555,
            "sender": {"nickname": "张三", "card": "张三"},
            "message": [
                {"type": "at", "data": {"qq": "12345"}},
                {"type": "text", "data": {"text": "在吗"}},
            ],
        }
    )
    assert got[0].raw_text == "在吗"


async def test_get_message_normalized():
    bus, adapter = make_adapter()
    info = await adapter.get_message("m-1")
    assert info == {
        "sender_id": "12345",
        "sender_name": "心",
        "text": "今天天气不错",
    }

async def test_long_message_truncated():
    """安全：超长消息按 max_message_chars 截断，防打爆上下文。"""
    from botheart.config import settings

    bus, adapter = make_adapter()
    got = await _collect(bus)
    long = "啊" * 5000
    await adapter._on_event(
        {
            "post_type": "message",
            "message_type": "private",
            "user_id": 10001,
            "message_id": 1,
            "sender": {"nickname": "张三", "card": "张三"},
            "message": [{"type": "text", "data": {"text": long}}],
        }
    )
    assert len(got) == 1
    assert len(got[0].raw_text) <= settings.max_message_chars
