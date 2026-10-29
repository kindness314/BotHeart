"""BotHeart 应用入口：装配所有组件，管理生命周期。

启动流程：数据库 → 身份 → 向量库 → 插件 → 沙箱 → 编排器 → 适配器 → 后台任务。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from botheart.adapters.base import AdapterRegistry
from botheart.adapters.console import ConsoleAdapter
from botheart.adapters.onebot11 import OneBot11Adapter
from botheart.agent.emotion import EmotionEngine
from botheart.agent.growth import GrowthService
from botheart.agent.initiator import Initiator
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agent.persona import PersonaManager
from botheart.config import settings
from botheart.core.approval import ApprovalService
from botheart.core.bus import EVENT_MESSAGE_RECEIVED, EVENT_MESSAGE_SENT, EventBus
from botheart.core.db import DB
from botheart.core.llm import LLMClient
from botheart.core.scheduler import SchedulerService
from botheart.guardrails import GuardrailBlocked, get_guardrails
from botheart.identity import IdentityResolver
from botheart.logging import get_logger, setup_chat_log, setup_logging
from botheart.memory import MemoryConsolidator, MemoryRecallService, MemoryStore, VectorStore
from botheart.memory.experience import ExperienceStore
from botheart.plugins import PluginLoader
from botheart.sandbox import SandboxManager
from botheart.schemas.message import Platform
from botheart.tasks import TaskStore
from botheart.web import WebDeps, create_web_app

setup_logging(settings.data_dir)
log = get_logger("main")


class ServiceStatus:
    """服务状态缓存（同步读取，供 Web 面板 status 端点）。"""

    def __init__(self) -> None:
        self.llm_mock: bool = True
        self.llm_model: str = settings.llm_chat_model
        self.napcat_connected: bool = False
        self.napcat_ws: str = settings.napcat_ws_url
        self.qdrant_available: bool = False
        self.sandbox_available: bool = False
        self.initiator_enabled: bool = settings.initiator_enabled
        self.persona_name: str = ""

    def to_dict(self) -> dict:
        return {
            "services": {
                "llm": {
                    "mock": self.llm_mock,
                    "model": self.llm_model,
                    "base_url": settings.llm_base_url,
                    "configured": bool(settings.llm_api_key),
                },
                "napcat": {
                    "connected": self.napcat_connected,
                    "ws_url": self.napcat_ws,
                },
                "qdrant": {"available": self.qdrant_available},
                "sandbox": {
                    "enabled": settings.sandbox_enabled,
                    "available": self.sandbox_available,
                },
                "initiator": {"enabled": self.initiator_enabled},
            },
            "version": "0.1.0",
            "persona_name": self.persona_name,
        }


def _ensure_llm_session() -> str:
    """opencode Go 要求的稳定会话 ID(x-opencode-session);首次生成后落盘复用,重启不换。"""
    import secrets

    f = settings.data_dir / "llm_session.txt"
    try:
        if f.exists():
            existing = f.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        sid = secrets.token_hex(16)
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        f.write_text(sid, encoding="utf-8")
        return sid
    except OSError:
        return ""


class AppContext:
    """运行期组件容器。"""

    def __init__(self) -> None:
        self.status = ServiceStatus()
        self.bus = EventBus()
        self.db = DB(settings.data_dir / "botheart.db")
        self.guardrails = get_guardrails()
        self.llm = LLMClient(settings.llm_base_url, settings.llm_api_key, settings.llm_mock, session_id=_ensure_llm_session())
        self.persona = PersonaManager(settings.persona_path)
        self.emotion = EmotionEngine(db=self.db)
        # 嵌入引擎：本地 fastembed（离线）或 LLM 供应商嵌入 API
        embed_fn = lambda texts: self.llm.embed(texts, settings.llm_embed_model)
        if settings.embed_engine == "local":
            from botheart.memory.local_embed import LocalEmbedder

            self.local_embedder = LocalEmbedder(settings.embed_local_model)
            embed_fn = self.local_embedder.embed
        else:
            self.local_embedder = None
        # 本地嵌入首次使用需下载模型（55MB，慢网可能数分钟），探针超时放宽到 10 分钟；
        # API 嵌入保持默认 10s，快速失败降级
        probe_timeout = 600.0 if settings.embed_engine == "local" else 10.0
        self.vector = VectorStore(settings.qdrant_collection, settings.qdrant_url, embed_fn, probe_timeout=probe_timeout)
        self.memory_store = MemoryStore(self.db, self.vector)
        self.recall_svc = MemoryRecallService(self.db, self.memory_store, self.vector)
        # 经历账本：固化时摄取完整互动，编排器登记真实行动结局
        self.experience = ExperienceStore(self.db)
        # 成长：反思形成候选，审查决定 candidate → active(trait) → retired（均为关系内）。
        # 启动时关闭则完全不装配：不反思、不注入；运行中关闭由消费端读开关短路。
        self.growth = (
            GrowthService(self.db, self.llm, experience=self.experience)
            if settings.growth_enabled
            else None
        )
        self.consolidator = MemoryConsolidator(
            self.db, self.memory_store, self.llm, experience=self.experience, growth=self.growth
        )
        self.identity = IdentityResolver(self.db)
        self.approval = ApprovalService(self.db, self.bus)
        self.adapters = AdapterRegistry()
        self.plugins = PluginLoader(self.db, ctx_builder=None)
        self.sandbox = SandboxManager(
            enabled=settings.sandbox_enabled,
            image=settings.sandbox_image,
            pool_size=settings.sandbox_pool_size,
            timeout=settings.sandbox_timeout,
        )
        self.scheduler = SchedulerService(self.db, self.adapters)
        self.tasks = TaskStore(self.db, settings.data_dir / "tasks" / "BOARD.md")
        self.orchestrator: AgentOrchestrator | None = None
        self.initiator: Initiator | None = None
        self._tasks: list[asyncio.Task] = []

    async def recover_guarded_services(self) -> None:
        """人工恢复或补齐价格后重试受阻初始化，不重放业务请求。"""
        try:
            await self.vector.init()
        except GuardrailBlocked as exc:
            log.warning("向量初始化仍被禁令阻止: %s", exc)


    def make_plugin_ctx(self):
        from botheart.plugins.base import PluginContext

        return PluginContext(
            bus=self.bus,
            db=self.db,
            llm=self.llm,
            adapters=self.adapters,
            memory_store=self.memory_store,
            orchestrator=self.orchestrator,
            approval=self.approval,
            consolidator=self.consolidator,
            scheduler=self.scheduler,
            tasks=self.tasks,
        )

    async def _status_watcher(self) -> None:
        """周期性刷新服务状态缓存。"""
        while True:
            try:
                self.status.llm_mock = self.llm.mock
                napcat = self.adapters.get(Platform.QQ)
                if napcat:
                    try:
                        profile = await napcat.get_profile()
                        self.status.napcat_connected = profile.connected
                    except Exception:
                        self.status.napcat_connected = False
                self.status.qdrant_available = self.vector.available
                self.status.sandbox_available = self.sandbox.available
                self.status.persona_name = self.persona.get().name
            except Exception:
                log.debug("状态刷新失败", exc_info=True)
            await asyncio.sleep(10)

    async def _consolidation_loop(self) -> None:
        """定期记忆固化（睡眠整理）。"""
        while True:
            await asyncio.sleep(settings.memory_consolidate_interval_min * 60)
            try:
                await self.consolidator.run_consolidation()
            except Exception:
                log.exception("记忆固化失败")

    async def _usage_persist_loop(self) -> None:
        """每 60s 把 LLM token 用量持久化到 kv 表（崩溃最多丢一分钟用量）。"""
        while True:
            await asyncio.sleep(60)
            await self._persist_usage()

    async def _persist_usage(self) -> None:
        try:
            await self.db.execute(
                "INSERT OR REPLACE INTO kv(key, value) VALUES('llm_usage', ?)",
                (json.dumps(self.llm.usage_snapshot(), ensure_ascii=False),),
            )
            await self.db.execute(
                "INSERT OR REPLACE INTO kv(key, value) VALUES('sandbox_usage', ?)",
                (json.dumps(self.sandbox.usage_snapshot(), ensure_ascii=False),),
            )
        except Exception:
            log.debug("用量持久化失败", exc_info=True)

    async def _restore_usage(self) -> None:
        """启动时从 kv 表恢复累计用量。"""
        try:
            row = await self.db.query_one("SELECT value FROM kv WHERE key='llm_usage'")
            if row and row["value"]:
                self.llm.load_usage(json.loads(row["value"]))
                log.info("LLM 用量已恢复: %d 个模型", len(self.llm.usage))
            row = await self.db.query_one("SELECT value FROM kv WHERE key='sandbox_usage'")
            if row and row["value"]:
                self.sandbox.load_usage(json.loads(row["value"]))
        except Exception:
            log.debug("用量恢复失败", exc_info=True)


def _ensure_admin_token() -> None:
    """安全默认：未配置 admin_token 时，优先复用已有 admin_token.txt，避免每次重启更换 token。"""
    if settings.admin_token:
        return
    import secrets

    token_file = settings.data_dir / "admin_token.txt"
    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        if token_file.exists():
            existing = token_file.read_text(encoding="utf-8").strip()
            if existing:
                settings.admin_token = existing
                return
    except OSError:
        pass
    token = secrets.token_hex(16)
    settings.admin_token = token
    try:
        token_file.write_text(token + "\n", encoding="utf-8")
    except OSError:
        pass
    log.warning(
        "未配置 BOTHEART_ADMIN_TOKEN，已自动生成并写入 %s（请妥善保管）",
        token_file,
    )


async def _build(ctx: AppContext) -> None:
    """异步初始化所有组件。"""
    # 收紧运行时数据目录权限（POSIX 生效；Windows 忽略），防止同机其他用户读取数据库
    try:
        import os

        settings.data_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(settings.data_dir, 0o700)
        for f in ("botheart.db", "admin_token.txt"):
            p = settings.data_dir / f
            if p.exists():
                os.chmod(p, 0o600)
    except OSError:
        pass
    await ctx.db.init()
    await ctx.tasks.init()
    await ctx._restore_usage()
    _ensure_admin_token()
    await ctx.identity.init()
    try:
        await ctx.vector.init()
    except GuardrailBlocked as exc:
        log.warning("向量初始化被禁令暂停，管理面板仍可人工处理: %s", exc)
    ctx.plugins.ctx_builder = ctx.make_plugin_ctx
    await ctx.plugins.load_all()
    ctx.orchestrator = AgentOrchestrator(
        bus=ctx.bus,
        db=ctx.db,
        llm=ctx.llm,
        persona_mgr=ctx.persona,
        emotion=ctx.emotion,
        memory_store=ctx.memory_store,
        recall_svc=ctx.recall_svc,
        consolidator=ctx.consolidator,
        plugins=ctx.plugins,
        sandbox=ctx.sandbox,
        identity=ctx.identity,
        adapters=ctx.adapters,
        approval=ctx.approval,
        experience=ctx.experience,
        growth=ctx.growth,
    )
    await ctx.orchestrator.start()

    # 聊天记录：订阅收发事件写入 data/logs/chat.log（含戳一戳）
    chat_log = setup_chat_log(settings.data_dir)
    bot_name = ctx.persona.get().name

    async def _on_chat_received(msg) -> None:
        chat_log.info("[%s] %s: %s", msg.channel.key(), msg.sender_name, msg.raw_text or "…")

    async def _on_chat_sent(payload) -> None:
        chat_log.info("[%s] %s: %s", payload.get("channel", ""), bot_name, payload.get("text", ""))

    ctx.bus.subscribe(EVENT_MESSAGE_RECEIVED, _on_chat_received)
    ctx.bus.subscribe(EVENT_MESSAGE_SENT, _on_chat_sent)
    ctx.initiator = Initiator(
        run_proactive=ctx.orchestrator.proactive_message,
        interval_min=settings.initiator_interval_min,
        max_per_day=settings.initiator_max_per_day,
        wake_hour=settings.initiator_wake_hour,
        sleep_hour=settings.initiator_sleep_hour,
        db=ctx.db,
    )

    # 适配器
    ctx.adapters.register(ConsoleAdapter(ctx.bus))
    try:
        ctx.adapters.register(OneBot11Adapter(ctx.bus))
        log.info("OneBot v11 适配器已注册: %s", settings.napcat_ws_url)
    except Exception:
        log.exception("OneBot v11 适配器注册失败")
    for adapter in ctx.adapters.all():
        ctx._tasks.append(asyncio.create_task(_adapter_runner(adapter)))

    # NapCat 进程管理
    # - all-in-one 容器（/opt/QQ/qq 存在）：容器模式，BotHeart 管理 QQ NT/NapCat 进程
    # - Windows native：native 模式，BotHeart 管理 NapCat Shell 进程
    # - BOTHEART_DOCKER 且无内置 QQ：旧三容器模式，NapCat 由独立容器托管，manager 为 None
    _embedded_qq = Path("/opt/QQ/qq").exists()
    if _embedded_qq or not os.environ.get("BOTHEART_DOCKER"):
        try:
            from botheart.napcat import NapCatManager

            napcat_dir = Path("/app") if _embedded_qq else settings.data_dir / "napcat_runtime"
            ctx.napcat_manager = NapCatManager(
                install_dir=napcat_dir,
                ws_url=settings.napcat_ws_url,
                token=settings.napcat_token,
                webui_url=os.environ.get("BOTHEART_NAPCAT_WEBUI_URL", "http://127.0.0.1:6099"),
                webui_token=os.environ.get("BOTHEART_NAPCAT_WEBUI_TOKEN", ""),
            )
            log.info("NapCat 管理器已初始化（%s）: %s", "容器模式" if _embedded_qq else "native 模式", napcat_dir)
            # 容器模式自动启动 NapCat（可用 BOTHEART_NAPCAT_AUTOSTART=0 关闭）
            if _embedded_qq and os.environ.get("BOTHEART_NAPCAT_AUTOSTART", "1") != "0":
                try:
                    if await ctx.napcat_manager.ensure_installed():
                        await ctx.napcat_manager.start()
                except Exception:
                    log.exception("NapCat 自动启动失败（可在面板手动启动）")
        except Exception:
            log.exception("NapCat 管理器初始化失败")
            ctx.napcat_manager = None
    else:
        ctx.napcat_manager = None
        log.info("Docker 模式：NapCat 由独立容器托管")

    # 沙箱
    if settings.sandbox_enabled:
        try:
            await ctx.sandbox.start()
        except Exception:
            log.exception("沙箱启动失败（可禁用 BOTHEART_SANDBOX_ENABLED）")
    # 主动对话
    if settings.initiator_enabled:
        await ctx.initiator.start()

    # 定时提醒
    await ctx.scheduler.start()

    # 后台任务
    ctx._tasks.append(asyncio.create_task(ctx._status_watcher()))
    ctx._tasks.append(asyncio.create_task(ctx._consolidation_loop()))
    ctx._tasks.append(asyncio.create_task(ctx._usage_persist_loop()))
    # 模型自检：换供应商后模型名失效时自动适配（后台跑，不阻塞启动）
    if not ctx.llm.mock:
        ctx._tasks.append(asyncio.create_task(_probe_models(ctx)))
    if hasattr(ctx.plugins, "watch"):
        ctx._tasks.append(asyncio.create_task(_safe_watch(ctx.plugins)))

    log.info("BotHeart 启动完成（人设: %s，LLM: %s）", ctx.persona.get().name, "mock" if ctx.llm.mock else "real")


async def _adapter_runner(adapter) -> None:
    try:
        await adapter.start()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("适配器 %s 运行异常退出", adapter.platform.value)


async def _safe_watch(plugins) -> None:
    try:
        await plugins.watch()
    except Exception:
        log.debug("插件热更新监听已停止", exc_info=True)


async def _probe_models(ctx: AppContext) -> None:
    """启动自检：供应商/模型名失效时自动改用端点上的可用模型，并回写状态。"""
    from botheart.core.model_probe import probe_and_apply

    try:
        report = await probe_and_apply(settings)
    except asyncio.CancelledError:
        raise
    except GuardrailBlocked as exc:
        log.warning("模型自检已被禁令阻止: %s", exc)
        return
    except Exception:
        log.warning("模型自检失败（不影响运行）", exc_info=True)
        return
    # 状态面板读的是缓存值，自检后同步一次，避免显示旧模型名
    ctx.status.llm_model = settings.llm_chat_model
    for w in report.get("warnings") or []:
        log.warning("模型自检: %s", w)


async def _teardown(ctx: AppContext) -> None:
    for t in ctx._tasks:
        t.cancel()
    # await 被取消的任务收尾：否则它们的 finally 可能在 db/adapter 关闭后才执行
    if ctx._tasks:
        await asyncio.gather(*ctx._tasks, return_exceptions=True)
        ctx._tasks.clear()
    if ctx.initiator:
        await ctx.initiator.stop()
    await ctx.scheduler.stop()
    if ctx.sandbox:
        try:
            await ctx.sandbox.stop()
        except Exception:
            log.debug("沙箱停止异常", exc_info=True)
    for adapter in ctx.adapters.all():
        try:
            await adapter.stop()
        except Exception:
            log.debug("适配器停止异常", exc_info=True)
    if ctx.napcat_manager is not None:
        try:
            await ctx.napcat_manager.stop()
        except Exception:
            log.debug("NapCat 停止异常", exc_info=True)
    await ctx._persist_usage()  # 关停前最后落盘一次
    await ctx.db.close()


class _OrchestratorRef:
    """编排器惰性引用：create_app 时编排器尚未装配（lifespan 后才就绪），
    请求到来时再解析，避免 WebDeps 持有 None。"""

    def __init__(self, ctx: "AppContext") -> None:
        self._ctx = ctx

    async def handle_text(self, text: str) -> str:
        orch = self._ctx.orchestrator
        if orch is None:
            return "(未就绪)"
        return await orch.handle_text(text)


class _NapCatManagerRef:
    """NapCatManager 惰性引用：create_app 时 NapCat 尚未装配（lifespan 后才就绪）。"""

    def __init__(self, ctx: "AppContext") -> None:
        self._ctx = ctx

    def __getattr__(self, name: str):
        mgr = getattr(self._ctx, 'napcat_manager', None)
        if mgr is None:
            raise RuntimeError("NapCat 管理器未初始化")
        return getattr(mgr, name)


def create_app() -> FastAPI:
    ctx = AppContext()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await _build(ctx)
        yield
        await _teardown(ctx)

    deps = WebDeps(
        db=ctx.db,
        llm=ctx.llm,
        settings=settings,
        persona=ctx.persona,
        memory=ctx.memory_store,
        plugins=ctx.plugins,
        identity=ctx.identity,
        adapters=ctx.adapters,
        orchestrator=_OrchestratorRef(ctx),
        status_fn=ctx.status.to_dict,
        approval=ctx.approval,
        bus=ctx.bus,
        napcat_manager=_NapCatManagerRef(ctx),
        sandbox=ctx.sandbox,
        tasks=ctx.tasks,
        guardrails=ctx.guardrails,
        guardrail_recover_fn=ctx.recover_guarded_services,
        growth=ctx.growth,
        experience=ctx.experience,
    )
    app = create_web_app(deps)

    @app.middleware("http")
    async def _security_headers(request, call_next):
        """面板安全响应头:CSP 抬高度存储型 XSS 利用门槛(纵深防御)。"""
        resp = await call_next(request)
        resp.headers.setdefault("Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; frame-ancestors 'none'")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp
    app.router.lifespan_context = lifespan
    return app


app = create_app()


def _run() -> None:
    """原生运行入口：`python -m botheart.main`，监听 settings.web_host:web_port。"""
    import uvicorn

    uvicorn.run(
        "botheart.main:app",
        host=settings.web_host,
        port=settings.web_port,
        log_level="info",
        # 面板默认不前置代理:不信任 X-Forwarded-For,防伪造回环绕过鉴权
        proxy_headers=False,
    )


if __name__ == "__main__":
    _run()
