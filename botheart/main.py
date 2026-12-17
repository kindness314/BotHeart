"""BotHeart 应用入口：装配所有组件，管理生命周期。

启动流程：数据库 → 身份 → 向量库 → 插件 → 沙箱 → 编排器 → 适配器 → 后台任务。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from botheart.adapters.base import AdapterRegistry
from botheart.adapters.console import ConsoleAdapter
from botheart.adapters.onebot11 import OneBot11Adapter
from botheart.adapters.qqbot import QQBotAdapter
from botheart.agent.emotion import EmotionEngine
from botheart.agent.growth import GrowthService
from botheart.agent.initiator import Initiator
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agent.persona import PersonaManager
from botheart.agent.reading.service import ReadingService
from botheart.agent.reading.auto_reviewer import run_reading_auto_review
from botheart.agent.reading.autonomous_runner import run_autonomous_reading
from botheart.agent.reading.autonomous_scheduler import AutonomousReadingScheduler
from botheart import __version__ as _BOTHEART_VERSION
from botheart.config import settings
from botheart.core.approval import ApprovalService
from botheart.core.bus import EVENT_MESSAGE_RECEIVED, EVENT_MESSAGE_SENT, EventBus
from botheart.core.db import DB
from botheart.core.llm import LLMClient
from botheart.core.scheduler import SchedulerService
from botheart.guardrails import GuardrailBlocked, get_guardrails
from botheart.guardrails.auto_pricing import AutoPricingService
from botheart.identity import IdentityResolver
from botheart.identity.companion import CompanionBusy, CompanionReceipt
from botheart.logging import get_logger, setup_chat_log, setup_logging
from botheart.memory import MemoryConsolidator, MemoryRecallService, MemoryStore, VectorStore
from botheart.memory.continuity_lifecycle import drain_growth_retirements
from botheart.memory.experience import ExperienceStore
from botheart.plugins import PluginLoader
from botheart.sandbox import SandboxManager
from botheart.schemas.message import ChatChannel, ChannelType, Platform, Segment, text_segment
from botheart.tasks import TaskStore
from botheart.web import WebDeps, create_web_app
from botheart.web.body_limits import BodyLimit
from botheart.web.companion import companion_router

setup_logging(settings.data_dir)
log = get_logger("main")
_SHUTDOWN_TIMEOUT = 10.0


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
            "version": _BOTHEART_VERSION,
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
        # 官方报价自动刷新：只写已核验来源的托管条目，人工价格与门禁开关不动。
        self.auto_pricing = AutoPricingService(self.guardrails, settings)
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
        # 阅读：人工采纳的读书所得作为人格第四层（根基 → 初始 → 阅读 → 成长）。
        # 启动时关闭则不装配：不读书、不注入；运行中关闭由 select_context 读开关短路。
        self.reading = (
            ReadingService(self.db, self.llm) if settings.reading_enabled else None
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
        self.reading_scheduler: AutonomousReadingScheduler | None = None
        self.napcat_manager = None
        self._usage_restored = False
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

    async def _notify_guardrail_incident(self) -> None:
        incident = self.guardrails.active_incident()
        if incident is None:
            return
        reason = {
            'over_threshold': '单次费用超过限制', 'unknown_usage': '本次计费用量无法核实',
            'interrupted_requests': '上次退出时仍有请求未结算', 'storage_failure': '禁令存储故障',
        }.get(incident.get('reason'), '费用禁令已触发')
        for platform_name, account in settings.owner_bindings():
            if platform_name not in (Platform.QQ.value, Platform.QQBOT.value, Platform.WEIXIN.value):
                continue
            platform = Platform(platform_name)
            adapter = self.adapters.get(platform)
            if adapter is None or not adapter.connected:
                continue
            channel = ChatChannel(platform=platform, channel_type=ChannelType.PRIVATE, channel_id=account)
            notice_key = f'guardrail-notice:{channel.key()}'
            if await self.db.kv_get(notice_key) == incident['id']:
                continue
            try:
                await adapter.send(channel, [text_segment(
                    f'对外 API 已暂停：{reason}。事故编号 {incident["id"]}。请在管理面板的禁令页核实。',
                )])
                await self.db.kv_set(notice_key, incident['id'])
            except Exception:
                log.warning('费用事故通知结果未确认：%s', incident['id'], exc_info=True)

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
                await self._notify_guardrail_incident()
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
        """每 60s 把 LLM token 用量持久化到 kv 表（崩溃最多丢一分钟用量）；仅当启动恢复成功才覆写（R9-12）。"""
        while True:
            await asyncio.sleep(60)
            if self._usage_restored:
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
            self._usage_restored = True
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
        tmp = token_file.with_suffix(".txt.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(token + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, token_file)
    except OSError as exc:
        log.error(
            "未配置 BOTHEART_ADMIN_TOKEN，自动生成了临时令牌但写入 %s 失败（%s）；请检查目录权限或显式配置环境变量",
            token_file,
            exc,
        )
        return
    log.warning(
        "未配置 BOTHEART_ADMIN_TOKEN，已自动生成并写入 %s（请妥善保管）",
        token_file,
    )


async def _initialize_vector(ctx: AppContext) -> None:
    while True:
        if not ctx.vector.available:
            try:
                await ctx.vector.init()
            except GuardrailBlocked:
                log.info("向量初始化暂停，待费用门禁恢复")
        await asyncio.sleep(60)


async def _maintain_memory(ctx: AppContext) -> None:
    while True:
        if ctx.growth is not None:
            try:
                await drain_growth_retirements(ctx.db, ctx.growth)
            except Exception:
                log.exception('后台成长清理失败')
        if ctx.vector.available:
            try:
                await ctx.memory_store.drain_vector_deletions()
                await ctx.memory_store.backfill_vectors()
            except GuardrailBlocked:
                pass
            except Exception:
                log.exception('后台向量维护失败')
        await asyncio.sleep(60)


async def _backup_database(ctx: AppContext) -> None:
    while True:
        try:
            await ctx.db.backup_daily(settings.data_dir / 'backups')
        except Exception:
            log.exception('数据库快照失败')
        await asyncio.sleep(3600)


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
    try:
        from botheart.core.companion_blobs import sweep_orphan_attachment_blobs
        swept = await sweep_orphan_attachment_blobs(ctx.db, min_age_seconds=0.0)
        if swept:
            log.info("启动回收孤儿伴侣附件文件 %d 个", swept)
    except Exception:
        log.debug("启动回收孤儿伴侣附件失败", exc_info=True)
    await ctx.tasks.init()
    await ctx._restore_usage()
    _ensure_admin_token()
    await ctx.identity.init()
    ctx.plugins.ctx_builder = ctx.make_plugin_ctx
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
        reading=ctx.reading,
    )
    # 适配器（先于插件加载注册，确保插件 setup 与冷启动任务不会遇到 adapter is None）
    ctx.adapters.register(ConsoleAdapter(ctx.bus))
    if settings.napcat_enabled:
        try:
            ctx.adapters.register(OneBot11Adapter(ctx.bus))
            log.info("OneBot v11 适配器已注册: %s", settings.napcat_ws_url)
        except Exception:
            log.exception("OneBot v11 适配器注册失败")
    try:
        ctx.adapters.register(QQBotAdapter(ctx.bus, db=ctx.db))
        log.info("QQ 官方 bot 适配器已注册（enabled=%s）", settings.qqbot_enabled)
    except Exception:
        log.exception("QQ 官方 bot 适配器注册失败")

    await ctx.orchestrator.start()
    await ctx.plugins.load_all()

    # 聊天记录：订阅收发事件写入 data/logs/chat.log（含戳一戳）
    chat_log = setup_chat_log(settings.data_dir, settings.chat_log_retention_days)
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
        runtime_settings=settings,
    )

    for adapter in ctx.adapters.all():
        ctx._tasks.append(asyncio.create_task(_adapter_runner(adapter)))

    # NapCat 进程管理
    # - all-in-one 容器（/opt/QQ/qq 存在）：容器模式，BotHeart 管理 QQ NT/NapCat 进程
    # - Windows native：native 模式，BotHeart 管理 NapCat Shell 进程
    # - BOTHEART_DOCKER 且无内置 QQ：旧三容器模式，NapCat 由独立容器托管，manager 为 None
    _embedded_qq = Path("/opt/QQ/qq").exists()
    if settings.napcat_enabled and (_embedded_qq or not os.environ.get("BOTHEART_DOCKER")):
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
    elif settings.napcat_enabled:
        log.info("Docker 模式：NapCat 由独立容器托管")

    # 沙箱
    if settings.sandbox_enabled:
        try:
            await ctx.sandbox.start()
        except Exception:
            log.exception("沙箱启动失败（可禁用 BOTHEART_SANDBOX_ENABLED）")
    # 主动对话
    await ctx.initiator.start()

    # 定时提醒
    await ctx.scheduler.start()
    if (settings.reading_autonomous_enabled or settings.reading_auto_review_enabled) and ctx.reading is not None:
        async def _reading_cycle() -> None:
            plugin_ctx = ctx.make_plugin_ctx()
            if settings.reading_autonomous_enabled:
                await run_autonomous_reading(plugin_ctx)
            if settings.reading_auto_review_enabled:
                await run_reading_auto_review(plugin_ctx)

        ctx.reading_scheduler = AutonomousReadingScheduler(
            _reading_cycle, interval_seconds=60
        )
        await ctx.reading_scheduler.start()

    def approval_platform_ready(platform: str) -> bool:
        if platform in (Platform.CONSOLE.value, Platform.COMPANION.value):
            return True
        try:
            adapter = ctx.adapters.get(Platform(platform))
        except ValueError:
            return False
        return adapter is not None and adapter.connected

    # 后台任务
    ctx._tasks.append(asyncio.create_task(ctx.approval.run(approval_platform_ready)))
    ctx._tasks.append(asyncio.create_task(_initialize_vector(ctx)))
    ctx._tasks.append(asyncio.create_task(_maintain_memory(ctx)))
    ctx._tasks.append(asyncio.create_task(_backup_database(ctx)))
    ctx._tasks.append(asyncio.create_task(ctx._status_watcher()))
    ctx._tasks.append(asyncio.create_task(ctx._consolidation_loop()))
    ctx._tasks.append(asyncio.create_task(ctx._usage_persist_loop()))
    ctx._tasks.append(asyncio.create_task(ctx.auto_pricing.run()))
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
    """启动自检：先刷新自动报价避免 20s 延迟竞态，再检测模型并回写状态。"""
    from botheart.core.model_probe import probe_and_apply

    try:
        pre_report = await ctx.auto_pricing.refresh(reason="startup")
        for w in pre_report.get("warnings") or []:
            log.warning("自动报价: %s", w)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("启动前自动报价刷新失败（保留原价格）", exc_info=True)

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
    # 自检可能把失效模型换成端点上的实际模型，随后按新配置刷新报价，
    # 避免只给旧模型留价格而让真实请求撞上缺价门禁。
    try:
        pricing_report = await ctx.auto_pricing.refresh(reason="model_probe")
        for w in pricing_report.get("warnings") or []:
            log.warning("自动报价: %s", w)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("模型自检后的自动报价刷新失败（保留原价格）", exc_info=True)


async def _teardown(ctx: AppContext) -> None:
    async def finish(name: str, step: Callable[[], Awaitable[None]]) -> bool:
        try:
            await asyncio.wait_for(step(), timeout=_SHUTDOWN_TIMEOUT)
        except TimeoutError:
            log.error("关停步骤超时：%s", name)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            log.warning("关停步骤被取消：%s", name)
        except Exception:
            log.exception("关停步骤失败：%s", name)
        else:
            return True
        return False

    async def stop_background_tasks() -> None:
        tasks = tuple(ctx._tasks)
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            ctx._tasks.clear()

    try:
        if ctx._tasks:
            await finish('后台任务', stop_background_tasks)
        if ctx.reading_scheduler is not None:
            if not await finish('阅读调度', ctx.reading_scheduler.stop):
                await finish('取消本轮阅读', ctx.reading_scheduler.cancel)
        for name, component in (
            ('主动联系', ctx.initiator),
            ('提醒调度', ctx.scheduler),
            ('会话调度', ctx.orchestrator),
            ('审批派发', ctx.approval),
        ):
            if component is not None:
                await finish(name, component.stop)
        if ctx.plugins is not None:
            await finish('插件', ctx.plugins.shutdown)
        if ctx.sandbox is not None:
            await finish('沙箱', ctx.sandbox.stop)
        if ctx.adapters is not None:
            for adapter in ctx.adapters.all():
                await finish('接入适配器', adapter.stop)
        if ctx.napcat_manager is not None:
            await finish('NapCat', ctx.napcat_manager.stop)
        from botheart.core.nodes import node_hub
        await finish('节点中枢连接池', node_hub.close)
        if getattr(ctx, 'llm', None) is not None and hasattr(ctx.llm, 'aclose'):
            await finish('LLM 客户端', ctx.llm.aclose)
        if ctx._usage_restored:
            await finish('使用记录', ctx._persist_usage)
    finally:
        if ctx.db is not None:
            await finish('数据库', ctx.db.close)


class _OrchestratorRef:
    """编排器惰性引用：create_app 时编排器尚未装配（lifespan 后才就绪），
    请求到来时再解析，避免 WebDeps 持有 None。"""

    def __init__(self, ctx: "AppContext") -> None:
        self._ctx = ctx

    @property
    def emotion(self):
        if self._ctx.emotion is not None:
            return self._ctx.emotion
        orch = self._ctx.orchestrator
        return getattr(orch, "emotion", None) if orch is not None else None

    async def handle_text(self, text: str, *, on_chunk=None) -> str:
        orch = self._ctx.orchestrator
        if orch is None:
            return "(未就绪)"
        if on_chunk is not None:
            return await orch.handle_text(text, on_chunk=on_chunk)
        return await orch.handle_text(text)

    async def handle_companion(
        self, channel: ChatChannel, person_id: str, text: str, *, receipt: CompanionReceipt | None = None,
        attachments: list[Segment] | None = None, paired_qq: ChatChannel | None = None,
        device_id: str = '', screen_context: str = '', allow_phone_actions: bool = False, on_chunk=None,
    ) -> str:
        orch = self._ctx.orchestrator
        if orch is None:
            raise CompanionBusy('编排器尚未就绪')
        kwargs = dict(
            receipt=receipt,
            attachments=attachments,
            paired_qq=paired_qq,
            device_id=device_id,
            screen_context=screen_context,
            allow_phone_actions=allow_phone_actions,
        )
        if on_chunk is not None:
            kwargs['on_chunk'] = on_chunk
        return await orch.handle_companion(channel, person_id, text, **kwargs)

    async def compaction_recovery(self, channel_key: str, *, preview_token: str | None = None) -> dict:
        orch = self._ctx.orchestrator
        if orch is None:
            raise RuntimeError('编排器尚未就绪')
        return await orch.compaction_recovery(channel_key, preview_token=preview_token)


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
        try:
            await _build(ctx)
            deps.initiator = ctx.initiator
            yield
        finally:
            deps.initiator = None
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
        auto_pricing=ctx.auto_pricing,
        growth=ctx.growth,
        reading=ctx.reading,
        experience=ctx.experience,
        consolidator=ctx.consolidator,
    )
    app = create_web_app(deps)
    app.state.ctx = ctx
    app.include_router(companion_router(ctx.db, deps.orchestrator, ctx.scheduler))
    from starlette.middleware.gzip import GZipMiddleware

    app.add_middleware(BodyLimit, admin_token=lambda: settings.admin_token)
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    @app.middleware("http")
    async def _security_headers(request, call_next):
        """面板安全响应头:CSP 抬高存储型 XSS 利用门槛(纵深防御)；对内嵌同源 /ext-console/* 允许 SAMEORIGIN 渲染（R10-03）。"""
        resp = await call_next(request)
        if request.url.path.startswith("/ext-console/"):
            # 强制覆写防上游控制台自发宽泛 frame-ancestors 覆盖点击劫持防护
            resp.headers["Content-Security-Policy"] = "frame-ancestors 'self'; object-src 'none'; base-uri 'self'"
            resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        elif request.url.path.startswith("/ext-panel/"):
            # 沙箱扩展面板强制保留 sandbox allow-scripts 隔离头，绝不放宽为同源执行
            resp.headers.setdefault(
                "Content-Security-Policy",
                "sandbox allow-scripts; default-src 'self'; script-src 'self'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "connect-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'",
            )
            resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        else:
            resp.headers.setdefault("Content-Security-Policy",
                "default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; "
                "script-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'")
            resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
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
