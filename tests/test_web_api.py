"""Web API 工具函数测试：.env 读写（保留注释、原子替换）。"""
from pathlib import Path

from botheart.web.api import _env_read, _env_write


def test_env_roundtrip_preserves_comments(tmp_path):
    """写回 .env 保留注释与无关行，原位更新已有键，追加新键。"""
    p: Path = tmp_path / ".env"
    p.write_text(
        "# 注释行\nBOTHEART_LLM_BASE_URL=https://old/v1\n\nBOTHEART_LLM_MOCK=false\n",
        encoding="utf-8",
    )
    _env_write(p, {"BOTHEART_LLM_BASE_URL": "https://new/v1", "BOTHEART_NEW_KEY": "x"})
    text = p.read_text(encoding="utf-8")
    assert "# 注释行" in text
    assert "BOTHEART_LLM_BASE_URL=https://new/v1" in text
    assert "BOTHEART_LLM_MOCK=false" in text  # 未提交的键保留原值
    assert "BOTHEART_NEW_KEY=x" in text  # 新键追加
    assert _env_read(p)["BOTHEART_LLM_BASE_URL"] == "https://new/v1"
    assert _env_read(p)["BOTHEART_NEW_KEY"] == "x"


def test_env_write_atomic_no_tmp_leftover(tmp_path):
    """原子写：无 .tmp 残留。"""
    p: Path = tmp_path / ".env"
    p.write_text("A=1\n", encoding="utf-8")
    _env_write(p, {"A": "2"})
    assert not (tmp_path / ".env.tmp").exists()
    assert p.read_text(encoding="utf-8").strip() == "A=2"


def test_settings_snapshot_covers_all_editable_keys():
    """快照必须返回 _EDITABLE_KEYS 全部键，面板新增参数不能遗漏。"""
    from botheart.web.api import _EDITABLE_KEYS, _settings_snapshot

    class FakeDeps:
        class Settings:
            pass

        growth = None
        reading = None
        adapters = None
        settings = Settings()
        # 用真实 config 值填充
        from botheart.config import settings as real

        for _key in _EDITABLE_KEYS:
            setattr(settings, _key, getattr(real, _key, None))

    snap = _settings_snapshot(FakeDeps(), {})
    missing = [k for k in _EDITABLE_KEYS if k not in snap]
    assert not missing, f"快照缺键: {missing}"
    # 敏感字段打码
    assert snap["llm_api_key"] == "sk-***"



async def test_sandbox_invoke_retries_on_failure(monkeypatch):
    """沙箱失败按 sandbox_retry_attempts 重试，成功后不再重试。"""
    from botheart.config import settings
    from botheart.sandbox import SandboxManager, SandboxResult

    monkeypatch.setattr(settings, "sandbox_retry_attempts", 2)
    mgr = SandboxManager(enabled=True, image="", pool_size=0, timeout=30)
    calls = {"n": 0}

    async def fake_run(code):
        calls["n"] += 1
        return SandboxResult(ok=True) if calls["n"] >= 3 else SandboxResult(ok=False, error="boom", infra_error=True)

    monkeypatch.setattr(mgr, "run", fake_run)
    out = await mgr.invoke("print(1)")
    assert calls["n"] == 3, "应重试到成功（1 次 + 2 次重试）"
    assert "执行成功" in out


async def test_sandbox_invoke_retry_exhausted(monkeypatch):
    """重试耗尽后返回失败结果。"""
    from botheart.config import settings
    from botheart.sandbox import SandboxManager, SandboxResult

    monkeypatch.setattr(settings, "sandbox_retry_attempts", 1)
    mgr = SandboxManager(enabled=True, image="", pool_size=0, timeout=30)
    calls = {"n": 0}

    async def fake_run(code):
        calls["n"] += 1
        return SandboxResult(ok=False, error="boom", infra_error=True)

    monkeypatch.setattr(mgr, "run", fake_run)
    out = await mgr.invoke("print(1)")
    assert calls["n"] == 2, "1 次 + 1 次重试"
    assert "执行失败" in out and "boom" in out


def test_config_has_embed_local_model():
    """BOTHEART_EMBED_ENGINE=local 装配依赖的字段必须存在（曾缺失导致启动崩溃）。"""
    from botheart.config import settings

    assert hasattr(settings, "embed_local_model")
    assert settings.embed_local_model  # 非空默认

def test_auth_no_token_loopback_allowed_nonloopback_denied():
    """未配置 admin_token 时：回环客户端放行，非回环一律 401（防止 0.0.0.0/LAN 无鉴权暴露）。"""
    import pytest
    from fastapi import HTTPException

    from botheart.web.api import _make_require_auth

    class FakeSettings:
        admin_token = ""

    class FakeDeps:
        settings = FakeSettings()

    require_auth = _make_require_auth(FakeDeps())

    class FakeReq:
        def __init__(self, host):
            self.client = type("C", (), {"host": host})()
            self.scope = {"type": "http", "client": (host, 12345), "headers": []}

    async def call(host):
        try:
            await require_auth(FakeReq(host))
            return "ok"
        except HTTPException:
            return "denied"

    assert asyncio_run(call("127.0.0.1")) == "ok"
    assert asyncio_run(call("::1")) == "ok"
    assert asyncio_run(call("192.168.1.10")) == "denied"


def test_auth_with_token_validates_bearer():
    """已配置 admin_token 时：正确 Bearer 放行，错误/缺失 401。"""
    from fastapi import HTTPException

    from botheart.web.api import _make_require_auth

    class FakeSettings:
        admin_token = "secret123"

    class FakeDeps:
        settings = FakeSettings()

    require_auth = _make_require_auth(FakeDeps())

    class FakeReq:
        def __init__(self, auth):
            self.client = type("C", (), {"host": "10.0.0.5"})()
            self._auth = auth
            hdrs = [(b"authorization", auth.encode("utf-8"))] if auth else []
            self.scope = {"type": "http", "client": ("10.0.0.5", 12345), "headers": hdrs}
            self.headers = {"Authorization": auth}

    async def call(auth):
        try:
            await require_auth(FakeReq(auth))
            return "ok"
        except HTTPException:
            return "denied"

    assert asyncio_run(call("Bearer secret123")) == "ok"
    assert asyncio_run(call("Bearer wrong")) == "denied"
    assert asyncio_run(call("")) == "denied"


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


# ---------------------------------------------------------------- QQ 账号形象端点

def _make_qq_deps(adapter):
    """构造只含 QQ 适配器的最小 WebDeps，用于 /api/qq/account 端点测试。"""
    from botheart.web.api import WebDeps

    class FakeSettings:
        admin_token = "testtoken"

    class FakeRegistry:
        def __init__(self, a):
            self._a = a

        def get(self, platform):
            return self._a

    class FakeDeps:
        db = None
        llm = None
        settings = FakeSettings()
        adapters = FakeRegistry(adapter)
        persona = None
        memory = None
        plugins = None
        identity = None
        orchestrator = None
        status_fn = None
        approval = None
        bus = None

    return FakeDeps()


class _QqAdapter:
    """记录调用并返回 ok 的 QQ 适配器桩。"""

    platform = None  # 由 test 设置

    def __init__(self, connected=True):
        self.connected = connected
        self.bot_id = "520060114"
        self.bot_name = "心"
        self.calls = []

    async def set_nickname(self, v):
        self.calls.append(("nickname", v))
        return True

    async def set_signature(self, v):
        self.calls.append(("signature", v))
        return True

    async def set_online_status(self, v):
        self.calls.append(("online_status", v))
        return True

    async def set_avatar(self, v):
        self.calls.append(("avatar", v))
        return True


def _qq_client(adapter):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from botheart.web.api import create_api_router

    api_router = create_api_router(_make_qq_deps(adapter))
    app = FastAPI()
    app.include_router(api_router)
    c = TestClient(app)
    c.headers["Authorization"] = "Bearer testtoken"
    return c


def test_qq_account_get_returns_login_identity():
    """GET /api/qq/account 返回 QQ 号/昵称/连接状态。"""
    from botheart.schemas.message import Platform

    adapter = _QqAdapter(connected=True)
    adapter.platform = Platform.QQ
    c = _qq_client(adapter)
    r = c.get("/api/qq/account")
    assert r.status_code == 200
    body = r.json()
    assert body["connected"] is True
    assert body["bot_id"] == "520060114"
    assert body["bot_name"] == "心"


def test_qq_account_put_calls_expected_actions(monkeypatch):
    """PUT /api/qq/account 逐项调用昵称/签名/在线状态/头像 API。"""
    from botheart.schemas.message import Platform
    from botheart.web import api as web_api

    monkeypatch.setattr(web_api, "_validate_probe_url", lambda url, **kw: (True, ""))
    adapter = _QqAdapter(connected=True)
    adapter.platform = Platform.QQ
    c = _qq_client(adapter)
    r = c.put("/api/qq/account", json={
        "nickname": "心心",
        "signature": "新签名",
        "online_status": 40,
        "avatar": "https://e.com/a.png",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["results"] == {"nickname": True, "signature": True, "online_status": True, "avatar": True}
    assert ("nickname", "心心") in adapter.calls
    assert ("signature", "新签名") in adapter.calls
    assert ("online_status", 40) in adapter.calls
    assert ("avatar", "https://e.com/a.png") in adapter.calls


def test_qq_account_put_conflict_when_disconnected():
    """NapCat 未连接时 PUT 返回 409，不调用任何 action。"""
    from botheart.schemas.message import Platform

    adapter = _QqAdapter(connected=False)
    adapter.platform = Platform.QQ
    c = _qq_client(adapter)
    r = c.put("/api/qq/account", json={"nickname": "心心"})
    assert r.status_code == 409
    assert adapter.calls == []


# ---------------------------------------------------------------- LLM 配置档案端点

def _make_profile_deps(tmp_path, monkeypatch):
    """最小 WebDeps：data_dir 指向 tmp（档案文件隔离），.env 写入重定向到 tmp。"""
    from botheart.web import api as web_api

    class FakeSettings:
        admin_token = "testtoken"
        data_dir = str(tmp_path)
        llm_base_url = "https://old/v1"
        llm_api_key = "sk-old"
        llm_chat_model = "old-chat"
        llm_think_model = "old-think"
        llm_embed_model = "old-embed"
        llm_mock = False
        llm_block_pro = False

        def model_copy(self):
            import copy
            return copy.copy(self)

    class FakeLlm:
        def __init__(self):
            self.calls = []

        def reconfigure(self, base_url, api_key, mock=False):
            self.calls.append({"base_url": base_url, "api_key": api_key, "mock": mock})

    class FakeDeps:
        db = None
        settings = FakeSettings()
        llm = FakeLlm()
        persona = memory = plugins = identity = orchestrator = None
        adapters = status_fn = approval = bus = napcat_manager = None
        initiator = growth = reading = sandbox = None

    env_path = tmp_path / ".env"
    env_path.write_text("", encoding="utf-8")
    monkeypatch.setattr(web_api, "ENV_PATH", env_path)
    return FakeDeps()


def _profile_client(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from botheart.web.api import create_api_router

    deps = _make_profile_deps(tmp_path, monkeypatch)
    app = FastAPI()
    app.include_router(create_api_router(deps))
    c = TestClient(app)
    c.headers["Authorization"] = "Bearer testtoken"
    return c, deps


_PROFILE_BODY = {
    "name": "主账号",
    "llm_base_url": "https://new/v1",
    "llm_api_key": "sk-real-secret",
    "llm_chat_model": "new-chat",
    "llm_think_model": "new-think",
    "llm_embed_model": "new-embed",
}


def test_llm_profile_save_and_list_masks_key(tmp_path, monkeypatch):
    """保存档案后：列表 key 打码、任何响应不含明文 key，文件落 data_dir 且含真实 key。"""
    c, _ = _profile_client(tmp_path, monkeypatch)
    r = c.put("/api/llm_profiles/主账号", json=_PROFILE_BODY)
    assert r.status_code == 200
    assert "sk-real-secret" not in r.text

    r = c.get("/api/llm_profiles")
    assert r.status_code == 200
    profiles = r.json()["profiles"]
    assert len(profiles) == 1 and profiles[0]["name"] == "主账号"
    assert profiles[0]["llm_api_key"] == "sk-***"
    assert "sk-real-secret" not in r.text

    saved = (tmp_path / "llm_profiles.json").read_text(encoding="utf-8")
    assert "sk-real-secret" in saved  # 明文只存在服务端 data/ 文件里


def test_llm_profile_update_masked_key_preserves_original(tmp_path, monkeypatch):
    """同名覆盖时 api_key 为打码占位 → 保留该档案原 key（对应前端未重填 key 的场景）。"""
    c, _ = _profile_client(tmp_path, monkeypatch)
    c.put("/api/llm_profiles/主账号", json=_PROFILE_BODY)
    body = {**_PROFILE_BODY, "llm_api_key": "sk-***", "llm_chat_model": "newer-chat"}
    r = c.put("/api/llm_profiles/主账号", json=body)
    assert r.status_code == 200
    saved = (tmp_path / "llm_profiles.json").read_text(encoding="utf-8")
    assert "sk-real-secret" in saved
    assert "newer-chat" in saved


def test_llm_profile_apply_updates_env_settings_and_reconfigures(tmp_path, monkeypatch):
    """应用档案：.env 与 settings 热更新为新配置，LLM 客户端 reconfigure 收到真实 key。"""
    c, deps = _profile_client(tmp_path, monkeypatch)
    c.put("/api/llm_profiles/主账号", json=_PROFILE_BODY)
    r = c.post("/api/llm_profiles/主账号/apply")
    assert r.status_code == 200
    assert "sk-real-secret" not in r.text  # 快照同样打码

    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "BOTHEART_LLM_API_KEY=sk-real-secret" in env_text
    assert "BOTHEART_LLM_BASE_URL=https://new/v1" in env_text
    assert deps.settings.llm_api_key == "sk-real-secret"
    assert deps.settings.llm_chat_model == "new-chat"
    assert deps.llm.calls[-1]["api_key"] == "sk-real-secret"


def test_llm_profile_apply_without_key_rejected(tmp_path, monkeypatch):
    """档案缺 API Key 时拒绝应用（400），不污染当前配置。"""
    c, deps = _profile_client(tmp_path, monkeypatch)
    body = {**_PROFILE_BODY, "llm_api_key": ""}
    c.put("/api/llm_profiles/主账号", json=body)
    r = c.post("/api/llm_profiles/主账号/apply")
    assert r.status_code == 400
    assert deps.settings.llm_api_key == "sk-old"
    assert deps.llm.calls == []


def test_llm_profile_delete_and_missing_404(tmp_path, monkeypatch):
    """删除存在档案成功；删除/应用不存在档案均 404。"""
    c, _ = _profile_client(tmp_path, monkeypatch)
    assert c.post("/api/llm_profiles/不存在/apply").status_code == 404
    assert c.delete("/api/llm_profiles/不存在").status_code == 404
    c.put("/api/llm_profiles/主账号", json=_PROFILE_BODY)
    assert c.delete("/api/llm_profiles/主账号").status_code == 200
    assert c.get("/api/llm_profiles").json()["profiles"] == []


# ---------------------------------------------------------------- QQ 管理端点（会话/申请）

def test_normalize_segments_covers_common_types():
    """消息段归一化：text/image/face/at/reply 保留，其他类型给占位符，CQ 字符串原样透传。"""
    from botheart.web.api import _normalize_segments

    segs = _normalize_segments([
        {"type": "text", "data": {"text": "你好"}},
        {"type": "image", "data": {"url": "https://e.com/a.jpg"}},
        {"type": "mface", "data": {"url": "https://e.com/b.gif", "summary": "[动画表情]"}},
        {"type": "face", "data": {"id": 14}},
        {"type": "at", "data": {"qq": "123"}},
        {"type": "reply", "data": {"id": "99"}},
        {"type": "record", "data": {"file": "x.amr"}},
        {"type": "some_new_type", "data": {}},
    ])
    assert segs[0] == {"type": "text", "text": "你好"}
    assert segs[1] == {"type": "image", "url": "https://e.com/a.jpg", "summary": ""}
    assert segs[2]["url"] == "https://e.com/b.gif" and segs[2]["summary"] == "[动画表情]"
    assert segs[3] == {"type": "face", "id": "14"}
    assert segs[4] == {"type": "at", "qq": "123"}
    assert segs[5] == {"type": "reply", "id": "99"}
    assert segs[6] == {"type": "placeholder", "label": "[语音]"}
    assert segs[7] == {"type": "placeholder", "label": "[some_new_type]"}
    assert _normalize_segments("[CQ:face,id=14]") == [{"type": "text", "text": "[CQ:face,id=14]"}]
    assert _normalize_segments([]) == []


def test_normalize_history_marks_self_and_sender_name():
    """历史消息归一化：自己发的标记 is_self，群名片优先于昵称。"""
    from botheart.web.api import _normalize_history

    msgs = [
        {"message_id": 1, "time": 100, "sender": {"user_id": 520060114, "nickname": "心"},
         "message": [{"type": "text", "data": {"text": "我说的"}}]},
        {"message_id": 2, "time": 101, "sender": {"user_id": 7, "card": "群名片", "nickname": "昵称"},
         "message": [{"type": "text", "data": {"text": "别人说的"}}]},
    ]
    out = _normalize_history(msgs, "520060114")
    assert out[0]["is_self"] is True and out[0]["sender_name"] == "心"
    assert out[1]["is_self"] is False and out[1]["sender_name"] == "群名片"
    assert out[1]["segments"][0]["text"] == "别人说的"


class _FakeOneBotClient:
    """OneBot 客户端桩：按 action 返回预置 data，记录全部调用。"""

    def __init__(self, responses=None):
        self.connected = True
        self.responses = responses or {}
        self.calls = []

    async def call_action(self, action, params=None):
        self.calls.append((action, params))
        data = self.responses.get(action, {})
        if isinstance(data, dict) and "status" in data:
            return data  # 完整响应覆盖（用于模拟失败）
        return {"status": "ok", "retcode": 0, "data": data}


def _qqadmin_client(onebot_client, connected=True, db=None):
    """装配带 QQ 管理端点的 TestClient（适配器暴露 client/connected/bot_id）。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from botheart.schemas.message import Platform
    from botheart.web.api import WebDeps, create_api_router

    class FakeSettings:
        admin_token = "testtoken"

    class FakeAdapter:
        platform = Platform.QQ
        bot_id = "520060114"

        def __init__(self):
            self.client = onebot_client
            self.connected = connected

    class FakeRegistry:
        def get(self, platform):
            return adapter

    class _EmptyDB:
        async def query(self, _sql, _params=()):
            return []

    adapter = FakeAdapter()
    deps = WebDeps(db=db or _EmptyDB(), llm=None, settings=FakeSettings(), adapters=FakeRegistry())
    app = FastAPI()
    app.include_router(create_api_router(deps))
    c = TestClient(app)
    c.headers["Authorization"] = "Bearer testtoken"
    return c, onebot_client


def test_qq_chats_combines_friends_and_groups():
    """会话列表合并好友与群：好友名取备注优先，带 self_id。"""
    client = _FakeOneBotClient({
        "get_friend_list": [{"user_id": 100, "nickname": "小明", "remark": "明明"}],
        "get_group_list": [{"group_id": 200, "group_name": "测试群", "member_count": 42}],
    })
    c, _ = _qqadmin_client(client)
    r = c.get("/api/qq/chats")
    assert r.status_code == 200
    body = r.json()
    assert body["self_id"] == "520060114"
    chats = body["chats"]
    assert {"type": "private", "id": "100", "name": "明明", "denied": True} in chats
    assert {"type": "group", "id": "200", "name": "测试群", "member_count": 42, "denied": True} in chats


def test_qq_chat_history_normalizes_and_passes_seq():
    """聊天记录：调用 get_group_msg_history 并透传翻页 seq，返回归一化消息。"""
    client = _FakeOneBotClient({
        "get_group_msg_history": {"messages": [
            {"message_id": 9, "message_seq": 900, "time": 100,
             "sender": {"user_id": 520060114, "nickname": "心"},
             "message": [{"type": "text", "data": {"text": "早"}}]},
        ]},
    })
    c, fake = _qqadmin_client(client)
    r = c.get("/api/qq/chats/group/200/history?before_seq=900")
    assert r.status_code == 200
    assert ("get_group_msg_history", {"group_id": 200, "message_seq": 900}) in fake.calls
    msgs = r.json()["messages"]
    assert msgs[0]["is_self"] is True and msgs[0]["segments"][0]["text"] == "早"


def test_qq_chat_send_builds_onebot_segments():
    """代发消息：文本+图片+表情组装成 OneBot 段数组，返回 message_id。"""
    client = _FakeOneBotClient({"send_msg": {"message_id": 12345}})
    c, fake = _qqadmin_client(client)
    r = c.post("/api/qq/chats/group/200/send", json={
        "text": "你好", "images": ["QUJD"], "faces": [14],
    })
    assert r.status_code == 200 and r.json()["message_id"] == "12345"
    action, params = fake.calls[-1]
    assert action == "send_msg"
    assert params["message_type"] == "group" and params["group_id"] == 200
    segs = params["message"]
    assert segs[0] == {"type": "image", "data": {"file": "base64://QUJD"}}
    assert segs[1] == {"type": "face", "data": {"id": 14}}
    assert segs[2] == {"type": "text", "data": {"text": "你好"}}
    # 空消息 400
    assert c.post("/api/qq/chats/group/200/send", json={"text": "  "}).status_code == 400


def test_qq_requests_list_and_handle():
    """申请列表归一化（好友+群，时间倒序），处理调用对应 set_*_add_request。"""
    client = _FakeOneBotClient({
        "get_friend_system_msg": {"requests": [
            {"request_id": "f1", "requester_uin": 100, "requester_nick": "小明", "msg": "加个好友", "time": 200},
        ]},
        "get_group_system_msg": {
            "join_requests": [{"request_id": "g1", "requester_uin": 300, "group_id": 200, "group_name": "测试群", "time": 100}],
            # NapCat 实测键名：invited_requests 为主 + InvitedRequest 重复镜像 → 需按 flag 去重
            "invited_requests": [{"request_id": "g2", "invitor_uin": 400, "group_id": 200, "time": 150}],
            "InvitedRequest": [{"request_id": "g2", "invitor_uin": 400, "group_id": 200, "time": 150}],
        },
    })
    c, fake = _qqadmin_client(client)
    r = c.get("/api/qq/requests")
    assert r.status_code == 200
    reqs = r.json()["requests"]
    assert [q["flag"] for q in reqs] == ["f1", "g2", "g1"]  # 时间倒序 + 镜像去重
    assert reqs[1]["kind"] == "group" and reqs[1]["sub_type"] == "invite"
    # 好友同意（带备注）
    r = c.post("/api/qq/requests/handle", json={"kind": "friend", "flag": "f1", "approve": True, "remark": "备注名"})
    assert r.status_code == 200
    assert ("set_friend_add_request", {"flag": "f1", "approve": True, "remark": "备注名"}) in fake.calls
    # 群拒绝（带理由）
    r = c.post("/api/qq/requests/handle", json={"kind": "group", "flag": "g1", "sub_type": "add", "approve": False, "reason": "不通过"})
    assert r.status_code == 200
    assert ("set_group_add_request", {"flag": "g1", "sub_type": "add", "approve": False, "reason": "不通过"}) in fake.calls


def test_qq_requests_merges_local_db(tmp_path):
    """NapCat 不支持好友申请查询(1404)时：事件落库的 pending 申请并入列表，处理后消失。"""
    import asyncio

    from botheart.core.db import DB

    db = DB(tmp_path / "t.db")

    async def _seed():
        await db.init()
        await db.execute(
            "INSERT INTO qq_requests(flag, kind, sub_type, user_id, comment, req_time, status)"
            " VALUES ('lf1', 'friend', '', '500', '求通过', 300, 'pending')"
        )

    asyncio.run(_seed())
    try:
        client = _FakeOneBotClient({
            # NapCat 4.18.x 实测：好友系统消息接口返回 failed → data=None
            "get_friend_system_msg": {"status": "failed", "retcode": 1404, "msg": "不支持的API"},
            "get_group_system_msg": {"join_requests": [], "invited_requests": []},
        })
        c, _ = _qqadmin_client(client, db=db)
        r = c.get("/api/qq/requests")
        assert r.status_code == 200
        reqs = r.json()["requests"]
        assert len(reqs) == 1
        assert reqs[0]["kind"] == "friend" and reqs[0]["flag"] == "lf1"
        assert reqs[0]["user_id"] == "500" and reqs[0]["handled"] is False
        # 处理后：落库记录标记 handled，列表不再出现
        r = c.post("/api/qq/requests/handle", json={"kind": "friend", "flag": "lf1", "approve": True})
        assert r.status_code == 200
        assert c.get("/api/qq/requests").json()["requests"] == []
    finally:
        asyncio.run(db.close())


def test_qq_manage_disconnected_409():
    """NapCat 未连接时 QQ 管理端点一律 409。"""
    client = _FakeOneBotClient()
    c, _ = _qqadmin_client(client, connected=False)
    assert c.get("/api/qq/chats").status_code == 409
    assert c.get("/api/qq/requests").status_code == 409
    assert c.post("/api/qq/chats/group/1/send", json={"text": "x"}).status_code == 409


def test_qq_chat_history_empty_for_never_chatted():
    """从未聊过的会话：NapCat 报"消息…不存在"时返回空列表而非 502（实测私聊回归）。"""
    client = _FakeOneBotClient({
        "get_friend_msg_history": {"status": "failed", "retcode": 1200, "msg": "消息undefined不存在"},
    })
    c, _ = _qqadmin_client(client)
    r = c.get("/api/qq/chats/private/1505661563/history")
    assert r.status_code == 200
    assert r.json() == {"messages": []}



async def test_sandbox_usage_counts_every_attempt_and_restores():
    """沙盒每次执行尝试都计数，结果失败计入 errors；统计可恢复。"""
    from botheart.sandbox import SandboxManager, SandboxResult

    mgr = SandboxManager(enabled=False, image="", pool_size=0, timeout=30)
    await mgr.run("print(1)")
    assert mgr.usage_snapshot() == {"calls": 1, "errors": 1}

    mgr.enabled = True
    mgr._docker = object()
    mgr._containers = {"c1": object(), "c2": object()}
    results = iter([SandboxResult(ok=True), SandboxResult(ok=False, error="boom")])

    async def fake_exec(client, container, task_id, code, timeout):
        return next(results)

    def fake_schedule(client, name, *, retirement=None):
        if retirement is not None:
            _, fut = retirement
            if not fut.done():
                fut.set_result(True)

    mgr._exec = fake_exec
    mgr._schedule_worker = fake_schedule
    assert (await mgr.run("print(1)")).ok is True
    assert (await mgr.run("print(1)")).ok is False
    assert mgr.usage_snapshot() == {"calls": 3, "errors": 2}

    restored = SandboxManager(enabled=False, image="", pool_size=0, timeout=30)
    restored.load_usage(mgr.usage_snapshot())
    assert restored.usage_snapshot() == {"calls": 3, "errors": 2}


def test_status_exposes_sandbox_usage(tmp_path):
    """运行状态接口必须返回真实沙盒调用统计，供顶部指标使用。"""
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from botheart.web.api import WebDeps, create_api_router

    class FakeDB:
        async def query_one(self, _sql):
            return {"c": 0}

    settings = SimpleNamespace(
        admin_token="testtoken", data_dir=tmp_path,
        llm_base_url="http://x/v1", llm_chat_model="m", napcat_ws_url="ws://x",
        sandbox_enabled=True, initiator_enabled=False, llm_block_pro=False,
    )
    sandbox = SimpleNamespace(usage_snapshot=lambda: {"calls": 8, "errors": 2})
    deps = WebDeps(db=FakeDB(), llm=None, settings=settings, sandbox=sandbox)
    app = FastAPI()
    app.include_router(create_api_router(deps))
    client = TestClient(app)
    client.headers["Authorization"] = "Bearer testtoken"

    response = client.get("/api/status")
    assert response.status_code == 200
    assert response.json()["services"]["sandbox"]["usage"] == {"calls": 8, "errors": 2}


# ---------------------------------------------------------------- 人设根基保护


def _persona_client(tmp_path):
    """只装配 persona 的最小 Web 客户端；返回 (client, PersonaManager)。"""
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from botheart.agent.persona import PersonaManager
    from botheart.web.api import WebDeps, create_api_router

    settings = SimpleNamespace(admin_token="testtoken", data_dir=tmp_path)
    manager = PersonaManager(tmp_path / "persona.yaml")
    manager.get()  # 首次读取写入默认卡（含五段根基）
    deps = WebDeps(db=None, llm=None, settings=settings, persona=manager)
    app = FastAPI()
    app.include_router(create_api_router(deps))
    client = TestClient(app)
    client.headers["Authorization"] = "Bearer testtoken"
    return client, manager


def test_persona_put_without_principles_keeps_foundation(tmp_path):
    """面板载荷不带 principles（现有前端）时，保存不得清空根基；其余字段正常更新。"""
    client, manager = _persona_client(tmp_path)
    card = client.get("/api/persona").json()
    assert len(card["principles"]) == 5
    payload = {key: value for key, value in card.items() if key != "principles"}
    payload["name"] = "面板改名"
    payload["likes"] = ["新的爱好"]

    response = client.put("/api/persona", json=payload)
    assert response.status_code == 200
    assert response.json()["principles"] == card["principles"]

    saved = manager.get()
    assert saved.name == "面板改名"
    assert saved.likes == ["新的爱好"]
    assert saved.principles == card["principles"]


def test_persona_put_cannot_change_principles(tmp_path):
    """载荷显式带不同 principles 时忽略修改：根基不由面板路径改写。"""
    client, manager = _persona_client(tmp_path)
    card = client.get("/api/persona").json()
    payload = dict(card, principles=["我要变成另一个人"], speech_style="更简短")

    response = client.put("/api/persona", json=payload)
    assert response.status_code == 200
    assert response.json()["principles"] == card["principles"]

    saved = manager.get()
    assert saved.principles == card["principles"]
    assert saved.speech_style == "更简短"
