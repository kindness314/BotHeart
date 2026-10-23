"""OneBot11 适配器事件转换测试：戳一戳分发、自@剥离、引用查询。"""
from botheart.adapters.onebot11.adapter import OneBot11Adapter
from botheart.core.bus import EVENT_MESSAGE_RECEIVED, EventBus
from botheart.schemas.message import Platform, SegmentType


class FakeClient:
    """最小桩：只实现本测试用到的 call_action。"""

    def __init__(self):
        self.connected = True
        self._connect_task = None

    async def start(self):
        pass

    async def close(self):
        self.connected = False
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


async def test_image_segment_with_int_fields():
    """NapCat 图片段 data 含 int 字段（sub_type=0）：不炸 pydantic，值转 str。"""
    bus, adapter = make_adapter()
    got = await _collect(bus)
    await adapter._on_event(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 8888,
            "user_id": 10001,
            "sender": {"nickname": "张三"},
            "message": [{"type": "image", "data": {"file": "a.jpg", "sub_type": 0, "url": "http://x/a.jpg"}}],
        }
    )
    assert len(got) == 1
    seg = got[0].segments[0]
    assert seg.type == SegmentType.IMAGE
    assert seg.data["sub_type"] == "0" and seg.data["url"] == "http://x/a.jpg"


async def test_friend_request_event_emitted():
    """好友申请 request 事件：归一化后上总线（面板申请列表的数据源）。"""
    from botheart.core.bus import EVENT_QQ_REQUEST

    bus, adapter = make_adapter()
    got = []
    bus.subscribe(EVENT_QQ_REQUEST, lambda p: got.append(p))
    await adapter._on_event(
        {
            "post_type": "request",
            "request_type": "friend",
            "user_id": 10001,
            "comment": "加个好友",
            "flag": "flag-abc",
            "time": 1700000000,
        }
    )
    assert len(got) == 1
    assert got[0]["kind"] == "friend" and got[0]["flag"] == "flag-abc"
    assert got[0]["user_id"] == "10001" and got[0]["comment"] == "加个好友"
    # 缺 flag 的事件丢弃
    await adapter._on_event({"post_type": "request", "request_type": "friend", "user_id": 1})
    assert len(got) == 1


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
    assert got[0].mentioned is True, "@ 自己应打 mentioned 标记（供编排器触发判定）"


async def test_group_at_other_not_mentioned():
    """@ 别人（非机器人）：剥离不掉，mentioned 保持 False，不触发。"""
    bus, adapter = make_adapter()
    got = await _collect(bus)
    await adapter._on_event(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 8888,
            "user_id": 10001,
            "message_id": 556,
            "sender": {"nickname": "张三", "card": "张三"},
            "message": [
                {"type": "at", "data": {"qq": "99999"}},
                {"type": "text", "data": {"text": "一起玩吗"}},
            ],
        }
    )
    assert got[0].mentioned is False
    assert "@" in got[0].raw_text or "99999" in got[0].raw_text or "一起玩吗" in got[0].raw_text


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


async def test_reconnect_refreshes_self_id():
    """reconnect 后用新 client 拉取登录账号（换号场景 @ 剥离/戳一戳判定不失效）。"""
    bus, adapter = make_adapter()
    adapter._self_id = "old_account"
    fake = FakeClient()
    # 模拟 reconnect 后的状态：新 client + get_profile 刷新 self_id
    adapter.client = fake
    profile = await adapter.get_profile()
    assert profile.connected
    assert profile.bot_id == "12345"
    assert adapter._self_id == "12345"  # get_profile 副作用：刷新 _self_id

async def test_voice_segment_maps_to_record():
    """OneBot v11 语音段固定为 record（voice 非法会被 NapCat 忽略）。"""
    from botheart.schemas.message import Segment, SegmentType, text_segment

    bus, adapter = make_adapter()
    onebot = adapter._to_onebot(
        [text_segment("hi"), Segment(type=SegmentType.VOICE, data={"file": "voice.amr"})]
    )
    assert onebot[0] == {"type": "text", "data": {"text": "hi"}}
    assert onebot[1] == {"type": "record", "data": {"file": "voice.amr"}}


class AccountFakeClient:
    """记录账号形象 action 调用参数并返回 ok 的桩。"""

    def __init__(self):
        self.connected = True
        self.calls: list[tuple[str, dict]] = []

    async def call_action(self, action, params=None):
        self.calls.append((action, params or {}))
        return {"status": "ok", "data": {}}


async def test_account_avatar_apis_call_expected_actions():
    """账号形象方法按 NapCat 扩展 API 规范传参：昵称/签名/在线状态/头像。"""
    bus, adapter = make_adapter()
    fake = AccountFakeClient()
    adapter.client = fake

    assert await adapter.set_nickname("心心") is True
    assert await adapter.set_signature("今天也要开心") is True
    assert await adapter.set_online_status(10) is True
    assert await adapter.set_avatar("https://example.com/a.png") is True

    actions = {a: p for a, p in fake.calls}
    assert actions["set_qq_profile"] == {"nickname": "心心"}
    assert actions["set_self_longnick"] == {"longNick": "今天也要开心"}
    assert actions["set_online_status"] == {"status": 10, "ext_status": 0, "battery_status": 0}
    assert actions["set_qq_avatar"] == {"file": "https://example.com/a.png"}


async def test_account_properties_reflect_login_identity():
    """connected/bot_id/bot_name 属性暴露登录态，供状态卡与账号卡读取。"""
    bus, adapter = make_adapter()
    fake = AccountFakeClient()
    adapter.client = fake
    assert adapter.connected is True
    assert adapter.bot_id == ""
    assert adapter.bot_name == ""
    # get_profile 拉取登录态后 bot_id/bot_name 刷新
    adapter._self_id = "520060114"
    adapter._bot_name = "心"
    assert adapter.bot_id == "520060114"
    assert adapter.bot_name == "心"


async def test_account_apis_return_false_on_failure():
    """账号形象 action 失败（非 ok）时返回 False 而非抛异常。"""
    bus, adapter = make_adapter()

    class FailingClient:
        connected = True

        async def call_action(self, action, params=None):
            return {"status": "failed"}

    adapter.client = FailingClient()
    assert await adapter.set_nickname("x") is False
    assert await adapter.set_signature("y") is False
    assert await adapter.set_online_status(10) is False
