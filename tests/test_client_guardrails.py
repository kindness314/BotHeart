"""供应商请求入口的行为测试；仅替换网络传输，使用真实禁令服务。"""
from types import SimpleNamespace

import pytest

from botheart.config import settings
from botheart.guardrails import GuardrailBlocked, get_guardrails
from botheart.core.llm import LLMClient


@pytest.fixture
def guardrails(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "llm_block_pro", False)
    return get_guardrails()


def price(service, provider="http://endpoint/v1", model="m", operation="chat", *, per_request=None):
    service.set_prices([{
        "provider": provider, "model": model, "operation": operation,
        "currency": "CNY", "cny_per_unit": "1",
        "input_per_million": "1000000" if per_request is None else "0",
        "output_per_million": "0", "cached_input_per_million": "0",
        "per_request": per_request,
    }])


class Usage(SimpleNamespace):
    def model_dump(self):
        return vars(self)


def stream(*chunks):
    async def generate():
        for chunk in chunks:
            yield chunk
    return generate()


def client_with_create(create):
    client = LLMClient("http://endpoint/v1", "sk-test")
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return client


async def test_unpriced_chat_never_sends(guardrails):
    sent = []
    async def create(**kwargs):
        sent.append(kwargs)
        return stream()
    client = client_with_create(create)
    with pytest.raises(GuardrailBlocked):
        await client.chat([], model="m")
    assert sent == []
    assert not guardrails.snapshot()["paused"]


@pytest.mark.parametrize("with_tools", [False, True])
async def test_stream_without_usage_locks_and_blocks_next_request(guardrails, monkeypatch, with_tools):
    monkeypatch.setattr(settings, "guardrail_lock_on_unknown_usage", True)
    price(guardrails)
    sent = []
    async def create(**kwargs):
        sent.append(kwargs)
        return stream(SimpleNamespace(usage=None, choices=[]))
    client = client_with_create(create)
    async def invoke():
        if with_tools:
            return [event async for event in client.stream_chat_with_tools([], [], model="m")]
        return await client.chat([], model="m")
    with pytest.raises(GuardrailBlocked):
        await invoke()
    assert guardrails.snapshot()["paused"]
    with pytest.raises(GuardrailBlocked):
        await invoke()
    assert len(sent) == 1


async def test_compatibility_retry_checks_guard_before_second_send(guardrails):
    price(guardrails)
    sent = []
    async def create(**kwargs):
        sent.append(kwargs)
        if len(sent) == 1:
            # 请求失败之后价格被管理员删除，兼容重试必须重新核价。
            guardrails.set_prices([])
            from test_api_spend import unsupported_usage
            raise unsupported_usage()
        return stream()
    client = client_with_create(create)
    with pytest.raises(GuardrailBlocked):
        await client.chat([], model="m")
    assert len(sent) == 1


async def test_stream_usage_above_threshold_locks(guardrails):
    price(guardrails)
    async def create(**kwargs):
        return stream(SimpleNamespace(usage=Usage(prompt_tokens=2, completion_tokens=0), choices=[]))
    with pytest.raises(GuardrailBlocked):
        await client_with_create(create).chat([], model="m")
    assert guardrails.snapshot()["paused"]


async def test_free_mock_does_not_require_prices(guardrails):
    client = LLMClient("", "", mock=True)
    assert await client.chat([])
    assert await client.embed(["离线"])
    assert not guardrails.snapshot()["paused"]


@pytest.mark.parametrize("operation", ["tools", "embed"])
async def test_nonstream_requests_record_usage_and_lock(guardrails, operation):
    price(guardrails, operation="embed" if operation == "embed" else "chat")
    sent = []
    async def create(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(
            usage=Usage(prompt_tokens=2, total_tokens=2, completion_tokens=0),
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=[]))],
            data=[SimpleNamespace(embedding=[0.1])],
        )
    client = client_with_create(create)
    client._embed_client = SimpleNamespace(embeddings=SimpleNamespace(create=create))
    with pytest.raises(GuardrailBlocked):
        if operation == "embed":
            await client.embed(["hi"], model="m")
        else:
            await client.chat_with_tools([], [], model="m")
    assert len(sent) == 1
    assert guardrails.snapshot()["paused"]


async def test_vision_denial_propagates_instead_of_ocr_fallback(guardrails, monkeypatch):
    from botheart.core import vision
    monkeypatch.setattr(settings, "vision_model", "m")
    monkeypatch.setattr(settings, "vision_api_key", "sk-test")
    monkeypatch.setattr(settings, "vision_base_url", "http://endpoint/v1")
    sent = []
    async def create(**kwargs):
        sent.append(kwargs)
    monkeypatch.setattr(vision, "AsyncOpenAI", lambda **kwargs: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    with pytest.raises(GuardrailBlocked):
        await vision.describe_image("https://example.org/image.png")
    assert sent == []


async def test_asr_success_without_usage_pauses(guardrails, monkeypatch):
    from botheart.core import asr
    monkeypatch.setattr(settings, "guardrail_lock_on_unknown_usage", True)
    # asr 需配置 per_request；此处传 1.01 触发超阈暂停（或未配 per_request 直接在请求前阻断）
    price(guardrails, operation="asr", per_request="1.01")
    monkeypatch.setattr(settings, "asr_model", "m")
    monkeypatch.setattr(settings, "asr_base_url", "http://endpoint/v1")
    monkeypatch.setattr(settings, "asr_api_key", "sk-test")
    class Response:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        def raise_for_status(self):
            pass
        async def json(self, **kwargs):
            return {"text": "你好"}
    class Session(Response):
        def __init__(self, *args, **kwargs):
            pass
        def post(self, *args, **kwargs):
            return Response()
    monkeypatch.setattr(asr.aiohttp, "ClientSession", Session)
    with pytest.raises(GuardrailBlocked):
        await asr._transcribe(b"mp3")
    assert guardrails.snapshot()["paused"]


@pytest.mark.parametrize("provider,url", [
    ("bocha", "https://api.bochaai.com/v1"),
    ("tavily", "https://api.tavily.com"),
])
async def test_paid_search_settles_fixed_price_and_propagates_pause(guardrails, monkeypatch, provider, url):
    from botheart.plugins.base import PluginContext
    from botheart.plugins.builtin import web_search
    price(guardrails, provider=url, model="", operation="search", per_request="1.01")
    monkeypatch.setattr(settings, "search_provider", provider)
    monkeypatch.setattr(settings, "search_api_key", "sk-test")
    sent = []
    class StreamResp:
        encoding = "utf-8"
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        def raise_for_status(self):
            return None
        async def aiter_bytes(self, chunk_size=65536):
            yield b"{}"
    class Session:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        def stream(self, method, *args, **kwargs):
            sent.append((method, *args))
            return StreamResp()
        async def post(self, *args, **kwargs):
            sent.append(args)
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {})
    monkeypatch.setattr(web_search.httpx, "AsyncClient", Session)
    ctx = PluginContext(None, None, None, None, None)
    with pytest.raises(GuardrailBlocked):
        await web_search._web_search(ctx, "今日新闻")
    assert guardrails.snapshot()["paused"]
    with pytest.raises(GuardrailBlocked):
        await web_search._web_search(ctx, "今日新闻")
    assert len(sent) == 1


@pytest.mark.parametrize("exit_name", ["bing", "github", "models", "probe", "vision_probe"])
async def test_global_pause_stops_every_free_and_probe_exit(guardrails, monkeypatch, exit_name):
    from botheart.core import model_probe
    from botheart.plugins.base import PluginContext
    from botheart.plugins.builtin import web_search, github_watch
    # 用真实成功计费请求制造持久暂停。
    price(guardrails, per_request="1.01")
    with pytest.raises(GuardrailBlocked):
        async with guardrails.request("http://endpoint/v1", "m", "chat"):
            pass
    sent = []
    class DB:
        async def kv_get(self, key):
            return None
    class Session:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        def get(self, *args, **kwargs):
            sent.append(args)
            raise AssertionError("paused request reached transport")
    monkeypatch.setattr(web_search.httpx, "AsyncClient", Session)
    ctx = PluginContext(None, DB(), None, None, None)
    with pytest.raises(GuardrailBlocked):
        if exit_name == "bing":
            await web_search._search_bing(ctx, "news")
        elif exit_name == "github":
            await github_watch._poll_repo(ctx, Session(), "owner/repo")
        elif exit_name == "models":
            await model_probe.list_models("http://endpoint/v1", "sk-test")
        elif exit_name == "probe":
            await model_probe.model_works("http://endpoint/v1", "sk-test", "m")
        else:
            await model_probe.vision_works("http://endpoint/v1", "sk-test", "m")
    assert sent == []


async def test_stream_closes_response_on_accounting_pause(guardrails, monkeypatch):
    monkeypatch.setattr(settings, "guardrail_lock_on_unknown_usage", True)
    price(guardrails)
    closed = []
    class Response:
        def __aiter__(self):
            return stream(SimpleNamespace(usage=None, choices=[]))
        async def close(self):
            closed.append(True)
    async def create(**kwargs):
        return Response()
    with pytest.raises(GuardrailBlocked):
        await client_with_create(create).chat([], model="m")
    assert closed == [True]


async def test_tool_guardrail_is_not_returned_as_model_retry_text(guardrails):
    from botheart.plugins.base import BotPlugin, PluginContext
    from botheart.plugins.loader import PluginLoader
    ctx = PluginContext(None, None, None, None, None)
    plugin = BotPlugin("guard-test")
    @plugin.tool("blocked")
    async def blocked(ctx):
        raise GuardrailBlocked("paused")
    loader = PluginLoader(None, lambda: ctx)
    loader._plugins[plugin.name] = plugin
    with pytest.raises(GuardrailBlocked):
        await loader.invoke_tool("blocked", "{}")


async def test_orchestrator_returns_pause_without_another_model_attempt(guardrails):
    from botheart.agent.orchestrator import AgentOrchestrator
    orch = object.__new__(AgentOrchestrator)
    orch.db = None
    calls = []
    async def blocked(*args):
        calls.append(True)
        raise GuardrailBlocked("费用未知")
    orch._generate_reply_inner = blocked
    result = await orch._generate_reply(None, SimpleNamespace(id="p"))
    assert "已暂停" in result.text
    assert calls == [True]


def test_openai_clients_disable_internal_retries(guardrails):
    client = LLMClient("http://endpoint/v1", "sk-test")
    assert client._client.max_retries == client._embed_client.max_retries == 0
    client.reconfigure("http://another/v1", "sk-test")
    assert client._client.max_retries == client._embed_client.max_retries == 0


async def test_asr_remote_audio_download_checks_pause_before_transport(guardrails, monkeypatch):
    from botheart.core import asr
    price(guardrails, per_request="1.01")
    with pytest.raises(GuardrailBlocked):
        async with guardrails.request("http://endpoint/v1", "m", "chat"):
            pass
    class OneBot:
        async def call_action(self, *args):
            return {"data": {"url": "https://example.org/voice.mp3"}}
    sent = []
    def session(*args, **kwargs):
        sent.append(True)
        raise AssertionError("audio download reached transport")
    monkeypatch.setattr(asr.aiohttp, "ClientSession", session)
    with pytest.raises(GuardrailBlocked):
        await asr._fetch_audio(OneBot(), "voice-id")
    assert sent == []


@pytest.mark.parametrize("operation", ["chat", "vision"])
async def test_probe_accounts_success_and_does_not_hide_unknown_usage(guardrails, monkeypatch, operation):
    from botheart.core import model_probe
    monkeypatch.setattr(settings, "guardrail_lock_on_unknown_usage", True)
    price(guardrails, operation=operation)
    async def create(**kwargs):
        return SimpleNamespace(usage=None)
    monkeypatch.setattr(model_probe, "AsyncOpenAI", lambda **kwargs: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    invoke = model_probe.model_works if operation == "chat" else model_probe.vision_works
    with pytest.raises(GuardrailBlocked):
        await invoke("http://endpoint/v1", "sk-test", "m")
    assert guardrails.snapshot()["paused"]


@pytest.mark.parametrize("consumer", ["store", "recall", "summary", "plugin_memory", "rule", "asr_adapter"])
async def test_guardrail_reaches_caller_without_failure_fallback(guardrails, consumer):
    from botheart.memory import MemoryStore, MemoryRecallService, MemoryConsolidator
    from botheart.plugins.base import PluginContext, BotPlugin
    from botheart.plugins.loader import PluginLoader
    from botheart.schemas.memory import MemoryEntry, MemoryRecall
    async def blocked(*args, **kwargs):
        raise GuardrailBlocked("暂停")
    vector = SimpleNamespace(available=True, embed_fn=blocked)
    store = MemoryStore(None, vector)
    with pytest.raises(GuardrailBlocked):
        if consumer == "store":
            await store._embed_and_upsert(MemoryEntry(person_id="p", content="记忆"))
        elif consumer == "recall":
            await MemoryRecallService(None, store, vector).recall(MemoryRecall(query="记忆", person_id="p"))
        elif consumer == "summary":
            consolidator = object.__new__(MemoryConsolidator)
            consolidator.llm = SimpleNamespace(chat=blocked)
            async def _noop_exec(*args, **kwargs):
                return 0
            consolidator.db = SimpleNamespace(execute=_noop_exec, execute_mod=_noop_exec)
            async def claimed(*args, **kwargs):
                return True
            consolidator._claim_generation = claimed
            await consolidator._summarize_channel("console:private:x", [{"id":"m","role":"user","content":"记住我喜欢茶"}], "p")
        elif consumer == "plugin_memory":
            ctx = PluginContext(None, None, None, None, SimpleNamespace(add=blocked))
            await ctx.memory_add("p", "记忆")
        elif consumer == "asr_adapter":
            from botheart.adapters.onebot11.adapter import OneBot11Adapter
            from botheart.core import asr
            from botheart.schemas.message import Segment, SegmentType
            # 门禁在 ASR 内触发，适配器不得改写为普通语音占位继续生成。
            original = asr.transcribe_voice
            asr.transcribe_voice = blocked
            try:
                adapter = object.__new__(OneBot11Adapter)
                adapter.client = None
                await adapter._transcribe_voice_segments([Segment(type=SegmentType.VOICE, data={"file": "x"})])
            finally:
                asr.transcribe_voice = original
        else:
            from botheart.schemas.message import ChatMessage, ChatChannel, ChannelType, Platform
            plugin = BotPlugin("blocked-rule")
            plugin.on_message()(blocked)
            ctx = PluginContext(None, None, None, None, None)
            loader = PluginLoader(None, lambda: ctx)
            loader._plugins[plugin.name] = plugin
            msg = ChatMessage(platform=Platform.CONSOLE,
                channel=ChatChannel(platform=Platform.CONSOLE, channel_type=ChannelType.PRIVATE, channel_id="x"),
                sender_id="p", sender_name="p", raw_text="hello")
            await loader.dispatch_message(msg)


async def test_compatibility_retry_settles_second_send_usage(guardrails):
    price(guardrails)
    sent = []
    async def create(**kwargs):
        sent.append(kwargs)
        if len(sent) == 1:
            from test_api_spend import unsupported_usage
            raise unsupported_usage()
        return stream(SimpleNamespace(usage=Usage(prompt_tokens=1, completion_tokens=0), choices=[]))
    assert await client_with_create(create).chat([], model="m") == ""
    assert len(sent) == 2
    assert "stream_options" in sent[0] and "stream_options" not in sent[1]
    assert not guardrails.snapshot()["paused"]
    assert len(guardrails.snapshot()["calls"]) == 2


async def test_cancelling_stream_closes_provider_response(guardrails):
    import asyncio
    price(guardrails)
    reading = asyncio.Event()
    closed = []
    class Response:
        def __aiter__(self):
            return self
        async def __anext__(self):
            reading.set()
            await asyncio.Event().wait()
        async def close(self):
            closed.append(True)
    async def create(**kwargs):
        return Response()
    task = asyncio.create_task(client_with_create(create).chat([], model="m"))
    await reading.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == [True]


async def test_pro_embedding_is_blocked_before_transport(guardrails, monkeypatch):
    monkeypatch.setattr(settings, "llm_block_pro", True)
    sent = []
    async def create(**kwargs):
        sent.append(kwargs)
    client = client_with_create(create)
    client._embed_client = SimpleNamespace(embeddings=SimpleNamespace(create=create))
    with pytest.raises(GuardrailBlocked):
        await client.embed(["hi"], model="embed-pro")
    assert sent == []


async def test_search_token_price_is_rejected_before_transport(guardrails, monkeypatch):
    from botheart.plugins.base import PluginContext
    from botheart.plugins.builtin import web_search
    price(guardrails, provider="https://api.bochaai.com/v1", model="", operation="search")
    sent = []
    def forbidden_transport(*args, **kwargs):
        sent.append(True)
        raise AssertionError("token-priced search reached transport")
    monkeypatch.setattr(web_search.httpx, "AsyncClient", forbidden_transport)
    monkeypatch.setattr(settings, "search_provider", "bocha")
    monkeypatch.setattr(settings, "search_api_key", "sk-test")
    ctx = PluginContext(None, None, None, None, None)
    with pytest.raises(GuardrailBlocked):
        await web_search._web_search(ctx, "news")
    assert not guardrails.snapshot()["paused"]
    assert guardrails.snapshot()["calls"] == []
    assert sent == []


async def test_vision_usage_above_limit_pauses_before_returning_description(guardrails, monkeypatch):
    from botheart.core import vision
    price(guardrails, operation="vision")
    monkeypatch.setattr(settings, "vision_model", "m")
    monkeypatch.setattr(settings, "vision_api_key", "sk-test")
    monkeypatch.setattr(settings, "vision_base_url", "http://endpoint/v1")
    async def create(**kwargs):
        return SimpleNamespace(usage=Usage(prompt_tokens=2, completion_tokens=0),
            choices=[SimpleNamespace(message=SimpleNamespace(content="图片描述"))])
    monkeypatch.setattr(vision, "AsyncOpenAI", lambda **kwargs: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    with pytest.raises(GuardrailBlocked):
        await vision.describe_image("https://example.org/image.png")
    assert guardrails.snapshot()["paused"]


async def test_free_bing_search_works_without_prices(guardrails, monkeypatch):
    from botheart.plugins.base import PluginContext
    from botheart.plugins.builtin import web_search
    class Session:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, *args, **kwargs):
            return SimpleNamespace(raise_for_status=lambda: None,
                text='<li class="b_algo"><h2><a href="https://example.org">新闻</a></h2><p>摘要</p></li>')
    monkeypatch.setattr(web_search.httpx, "AsyncClient", Session)
    ctx = PluginContext(None, None, None, None, None)
    results = await web_search._search_bing(ctx, "news")
    assert results == [("新闻", "摘要", "https://example.org")]
    assert not guardrails.snapshot()["paused"]


async def test_asr_http_failure_preserves_placeholder_fallback_without_cost_incident(guardrails, monkeypatch):
    import aiohttp
    from botheart.core import asr
    price(guardrails, operation="asr", per_request="0.05")
    monkeypatch.setattr(settings, "asr_model", "m")
    monkeypatch.setattr(settings, "asr_base_url", "http://endpoint/v1")
    monkeypatch.setattr(settings, "asr_api_key", "sk-test")
    class Session:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        def post(self, *args, **kwargs):
            return self
        def raise_for_status(self):
            raise aiohttp.ClientError("HTTP 500")
    monkeypatch.setattr(asr.aiohttp, "ClientSession", Session)
    assert await asr._transcribe(b"mp3") is None
    assert not guardrails.snapshot()["paused"]


async def test_asr_gate_ends_current_event_and_accepts_future_messages(guardrails, monkeypatch):
    from botheart.adapters.onebot11.adapter import OneBot11Adapter
    from botheart.core.bus import EventBus, EVENT_MESSAGE_RECEIVED
    monkeypatch.setattr(settings, "asr_enabled", True)
    bus = EventBus()
    adapter = OneBot11Adapter(bus)
    dispatched = []
    async def receive(msg):
        dispatched.append(msg.raw_text)
    bus.subscribe(EVENT_MESSAGE_RECEIVED, receive)
    async def blocked(segments):
        raise GuardrailBlocked("事故暂停")
    monkeypatch.setattr(adapter, "_transcribe_voice_segments", blocked)
    def event(segments):
        return {"post_type": "message", "message_type": "private", "user_id": 42,
            "sender": {"nickname": "测试"}, "message": segments}
    await adapter._on_event(event([{"type": "record", "data": {"file": "voice"}}]))
    assert dispatched == []
    await adapter._on_event(event([{"type": "text", "data": {"text": "新消息"}}]))
    assert dispatched == ["新消息"]


async def test_github_gate_keeps_poll_loop_alive_until_shutdown(guardrails, monkeypatch):
    import asyncio
    from botheart.plugins.base import PluginContext
    from botheart.plugins.builtin import github_watch
    polls = []
    sleeps = []
    async def poll(ctx):
        polls.append(True)
        raise GuardrailBlocked("事故暂停")
    async def sleep(delay):
        sleeps.append(delay)
        if len(sleeps) == 2:
            raise asyncio.CancelledError()
    monkeypatch.setattr(github_watch, "_poll_once", poll)
    monkeypatch.setattr(github_watch.asyncio, "sleep", sleep)
    ctx = PluginContext(None, None, None, None, None)
    with pytest.raises(asyncio.CancelledError):
        await github_watch._loop(ctx)
    assert len(polls) == len(sleeps) == 2


async def test_command_guardrail_propagates_to_message_dispatch_caller(guardrails):
    from botheart.plugins.base import BotPlugin, PluginContext
    from botheart.plugins.loader import PluginLoader
    from botheart.schemas.message import ChatMessage, ChatChannel, ChannelType, Platform
    ctx = PluginContext(None, None, None, None, None)
    plugin = BotPlugin("blocked-command")
    replied = []
    async def reply(*args):
        replied.append(args)
    ctx.reply = reply
    @plugin.command("记住")
    async def remember(ctx, msg, args):
        raise GuardrailBlocked("记忆向量化已暂停")
    loader = PluginLoader(None, lambda: ctx)
    loader._plugins[plugin.name] = plugin
    msg = ChatMessage(platform=Platform.CONSOLE,
        channel=ChatChannel(platform=Platform.CONSOLE, channel_type=ChannelType.PRIVATE, channel_id="x"),
        sender_id="p", sender_name="p", raw_text="/记住 今天的决定")
    with pytest.raises(GuardrailBlocked, match="记忆向量化已暂停"):
        await loader.dispatch_message(msg)
    assert replied == []
