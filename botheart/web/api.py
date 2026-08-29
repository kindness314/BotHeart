"""Web 管理面板 API — FastAPI 路由与依赖容器（模块 F）。

结构说明：
- ``WebDeps``：面板依赖注入容器，由 main 装配后传入。
- ``create_api_router(deps)``：返回一个顶层 ``APIRouter``，包含：
  * 内层 ``/api`` 子路由（全部端点挂 admin_token Bearer 鉴权）；
  * ``GET /`` 返回前端首页 ``index.html``；
  * ``/static/*`` 挂载静态资源目录。

注意 FastAPI 挂载顺序：先注册全部 API 路由与 ``/`` 首页路由，
最后再 ``mount /static``，避免静态挂载吞掉 API 路径。
"""
from __future__ import annotations
import asyncio
import json
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from botheart.config import settings
from botheart.logging import get_logger
from botheart.schemas import MemoryKind, Person, PersonaCard, Platform, PlatformBinding
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, text_segment

log = get_logger(__name__)

VERSION = "0.1.0"
STATIC_DIR = Path(__file__).parent / "static"
ENV_PATH = Path(".env")  # 项目根目录的 .env 文件
NAPCAT_ENV_PATH = Path("docker") / ".env"  # 容器内由 compose 挂载（宿主机 docker/.env），存 NAPCAT_QQ

# 面板可编辑的配置键 → .env 中的环境变量名
_EDITABLE_KEYS: dict[str, str] = {
    "llm_base_url": "BOTHEART_LLM_BASE_URL",
    "llm_api_key": "BOTHEART_LLM_API_KEY",
    "llm_chat_model": "BOTHEART_LLM_CHAT_MODEL",
    "llm_think_model": "BOTHEART_LLM_THINK_MODEL",
    "llm_embed_model": "BOTHEART_LLM_EMBED_MODEL",
    "llm_temperature": "BOTHEART_LLM_TEMPERATURE",
    "llm_mock": "BOTHEART_LLM_MOCK",
    "napcat_ws_url": "BOTHEART_NAPCAT_WS_URL",
    "napcat_token": "BOTHEART_NAPCAT_TOKEN",
    "owner_binding": "BOTHEART_OWNER_BINDING",
    "admin_token": "BOTHEART_ADMIN_TOKEN",
    "initiator_enabled": "BOTHEART_INITIATOR_ENABLED",
    "initiator_interval_min": "BOTHEART_INITIATOR_INTERVAL_MIN",
    "initiator_max_per_day": "BOTHEART_INITIATOR_MAX_PER_DAY",
    "initiator_wake_hour": "BOTHEART_INITIATOR_WAKE_HOUR",
    "initiator_sleep_hour": "BOTHEART_INITIATOR_SLEEP_HOUR",
    # 对话行为
    "agent_tool_rounds": "BOTHEART_AGENT_TOOL_ROUNDS",
    "history_turns": "BOTHEART_HISTORY_TURNS",
    "rate_window_s": "BOTHEART_RATE_WINDOW_S",
    # 记忆系统
    "memory_recall_k": "BOTHEART_MEMORY_RECALL_K",
    "memory_core_max": "BOTHEART_MEMORY_CORE_MAX",
    "memory_consolidate_interval_min": "BOTHEART_MEMORY_CONSOLIDATE_INTERVAL_MIN",
    "memory_recency_halflife_days": "BOTHEART_MEMORY_RECENCY_HALFLIFE_DAYS",
    "memory_delete_importance": "BOTHEART_MEMORY_DELETE_IMPORTANCE",
    "memory_delete_age_days": "BOTHEART_MEMORY_DELETE_AGE_DAYS",
    "memory_content_max_chars": "BOTHEART_MEMORY_CONTENT_MAX_CHARS",
    # 沙箱
    "sandbox_timeout": "BOTHEART_SANDBOX_TIMEOUT",
    "sandbox_retry_attempts": "BOTHEART_SANDBOX_RETRY_ATTEMPTS",
    # 主动对话
    "initiator_channel_cooldown_s": "BOTHEART_INITIATOR_CHANNEL_COOLDOWN_S",
}
# 打码占位值：GET 返回打码，PUT 收到打码值说明前端未修改 → 保留原值
_MASK_API_KEY = "sk-***"
_MASK_TOKEN = "***"
_MASKED_KEYS = {"llm_api_key", "napcat_token", "admin_token"}


@dataclass
class WebDeps:
    """Web 面板依赖容器 — 由 main 装配后传入。

    说明：persona / memory / plugins / identity / orchestrator 属于并行开发
    的其他模块（契约第 2 节），运行时类型宽松（Any），仅按契约约定的
    方法签名调用，避免交叉 import 未完成模块。
    """

    db: Any  # botheart.core.db.DB
    llm: Any  # botheart.core.llm.LLMClient
    settings: Any = field(default_factory=lambda: settings)  # botheart.config.settings
    persona: Any = None  # botheart.agent.persona.PersonaManager
    memory: Any = None  # botheart.memory.store.MemoryStore
    plugins: Any = None  # botheart.plugins.loader.PluginLoader
    identity: Any = None  # 身份服务（main 注入）
    adapters: Any = None  # botheart.adapters.base.AdapterRegistry
    orchestrator: Any = None  # 编排器：await handle_text(text) -> str
    status_fn: Callable[[], dict] | None = None  # 主程序提供的服务状态（可覆盖默认值）
    approval: Any = None  # ApprovalService：list/decide
    # 扩展字段（不在原契约清单内）：用于 PUT /api/persona 时广播
    # EVENT_PERSONA_CHANGED 事件，见交付说明「需要主开发确认的变更」。
    bus: Any = None  # botheart.core.bus.EventBus


# ---------------------------------------------------------------- .env 读写

def _env_read(path: Path) -> dict[str, str]:
    """读取 .env 文件（只解析 KEY=VALUE 行），返回键值映射。"""
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, _, val = s.partition("=")
        env[key.strip()] = val.strip().strip('"').strip("'")
    return env


def _env_value_str(value: Any) -> str:
    """把配置值序列化为 .env 行值（布尔小写）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _env_quote(value: str) -> str:
    """值含空白/等号/引号时用双引号包裹。"""
    if any(ch in value for ch in ('"', "'", " ", "=")):
        return '"' + value.replace('"', '\\"') + '"'
    return value


def _env_write(path: Path, env: dict[str, str]) -> None:
    """把键值写回 .env：已存在键原位更新，新键追加到末尾，保留注释与空行。

    临时文件 + 原子替换：避免进程崩溃留下半写的 .env。
    """
    lines: list[str] = []
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    seen: set[str] = set()
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            key = s.partition("=")[0].strip()
            if key in env:
                out.append(f"{key}={_env_quote(env[key])}")
                seen.add(key)
                continue
        out.append(line)
    for key, val in env.items():
        if key not in seen:
            out.append(f"{key}={_env_quote(val)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    try:
        tmp.replace(path)
    except OSError:
        # Docker 挂载（如 bind mount）不支持原子替换（Device busy）→ 直接覆盖写
        path.write_text("\n".join(out) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- 工具函数

def _mask(value: str, sentinel: str) -> str:
    """非空值打码为占位符，空值原样返回。"""
    return sentinel if value else ""


def _settings_snapshot(deps: WebDeps) -> dict[str, Any]:
    """当前可编辑配置快照（敏感字段打码），覆盖 _EDITABLE_KEYS 全部键。"""
    s = deps.settings
    out: dict[str, Any] = {}
    for key in _EDITABLE_KEYS:
        value = getattr(s, key, None)
        if key in _MASKED_KEYS:
            value = _mask(value, _MASK_API_KEY if key == "llm_api_key" else _MASK_TOKEN)
        out[key] = value
    out["napcat_qq"] = _env_read(NAPCAT_ENV_PATH).get("NAPCAT_QQ", "")
    return out


def _deep_merge(target: dict, extra: dict) -> None:
    """递归合并状态字典（extra 覆盖 target，嵌套字典逐层合并）。"""
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_merge(target[key], value)
        else:
            target[key] = value


def _read_log_tail(path: Path, lines: int) -> str:
    """读取日志文件尾部若干行（文件不存在或读取失败返回空串）。"""
    if not path.exists():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    parts = text.splitlines()
    return "\n".join(parts[-lines:])


# ---------------------------------------------------------------- 连通性探测


async def _probe_llm(base_url: str, api_key: str, mock: bool) -> tuple[bool, str]:
    """探测 LLM 连通性：GET {base_url}/models（OpenAI 兼容标准端点）。

    同步 HTTP 调用经 asyncio.to_thread 执行，避免阻塞事件循环。
    """
    if mock or not api_key:
        return False, "未配置 API Key，当前为演示模式（mock），保存 Key 后可测试"
    url = base_url.rstrip("/") + "/models"

    def _sync_probe() -> tuple[bool, str]:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}"})
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return False, f"鉴权失败（HTTP {exc.code}）：请检查 API Key 是否正确"
            if exc.code == 404:
                return False, "该接口不支持 /models 查询（HTTP 404），可用「测试对话」页直接验证"
            return False, f"接口返回错误（HTTP {exc.code}）"
        except Exception as exc:
            return False, f"连接失败：{exc}"
        models = data.get("data") or []
        names = [str(m.get("id")) for m in models if isinstance(m, dict) and m.get("id")][:5]
        detail = f"：{', '.join(names)}" + ("…" if len(models) > 5 else "") if names else ""
        return True, f"连接成功，共 {len(models)} 个模型{detail}"

    return await asyncio.to_thread(_sync_probe)


async def _probe_napcat(ws_url: str, token: str) -> tuple[bool, str]:
    """探测 NapCat：连 WebSocket 并调用 get_login_info（验证连通 + token + 登录态）。"""
    import websockets

    try:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with websockets.connect(
            ws_url, additional_headers=headers, open_timeout=5, close_timeout=2
        ) as ws:
            await ws.send(json.dumps({"action": "get_login_info", "params": {}, "echo": "probe"}))
            data: dict | None = None
            async with asyncio.timeout(8):
                while True:
                    raw = await ws.recv()
                    try:
                        data = json.loads(raw)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if data.get("echo") == "probe":
                        break
    except Exception as exc:
        return False, f"连接失败：{exc}"
    if data and data.get("status") == "ok" and data.get("data"):
        info = data["data"]
        return True, f"已连接并登录：{info.get('nickname')}（{info.get('user_id')}）"
    msg = (data or {}).get("msg") or (data or {}).get("message") or ""
    return False, f"连接成功，但登录态异常：{msg}".strip() or "连接成功，但登录态异常"


class SettingsTestBody(BaseModel):
    """连通性测试请求：target 为 "llm" 或 "napcat"。"""

    target: str


# ---------------------------------------------------------------- 路由工厂


class SettingsUpdate(BaseModel):
    """设置更新请求：只包含需要修改的字段（部分更新）。"""

    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_chat_model: str | None = None
    llm_think_model: str | None = None
    llm_embed_model: str | None = None
    llm_temperature: float | None = None
    llm_mock: bool | None = None
    napcat_ws_url: str | None = None
    napcat_token: str | None = None
    napcat_qq: str | None = None  # NapCat 快速登录 QQ 号（写 docker/.env 的 NAPCAT_QQ，空 = 恢复扫码）
    owner_binding: str | None = None
    admin_token: str | None = None
    initiator_enabled: bool | None = None
    initiator_interval_min: int | None = None
    initiator_max_per_day: int | None = None
    initiator_wake_hour: int | None = None
    initiator_sleep_hour: int | None = None
    agent_tool_rounds: int | None = None
    history_turns: int | None = None
    rate_window_s: int | None = None
    memory_recall_k: int | None = None
    memory_core_max: int | None = None
    memory_consolidate_interval_min: int | None = None
    memory_recency_halflife_days: float | None = None
    memory_delete_importance: float | None = None
    memory_delete_age_days: float | None = None
    memory_content_max_chars: int | None = None
    sandbox_timeout: int | None = None
    sandbox_retry_attempts: int | None = None
    initiator_channel_cooldown_s: int | None = None


class ChatTestBody(BaseModel):
    """测试对话请求体。"""

    text: str


class PersonCreate(BaseModel):
    """新建人物请求体。"""

    name: str
    note: str = ""


class BindBody(BaseModel):
    """绑定平台账号请求体。"""

    platform: Platform
    external_id: str
    name: str = ""


def _make_require_auth(deps: WebDeps):
    """构造 Bearer token 鉴权依赖。

    未配置 admin_token 时仅放行回环客户端（本机访问），非回环一律 401，
    防止面板在 0.0.0.0 / 局域网下无鉴权暴露。
    """
    _LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

    async def require_auth(request: Request) -> None:
        admin_token = deps.settings.admin_token
        if not admin_token:
            client_host = (request.client.host if request.client else "") or ""
            if client_host in _LOOPBACK_HOSTS:
                return
            raise HTTPException(status_code=401, detail="未授权：未配置 admin_token，仅允许本机访问")
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {admin_token}":
            raise HTTPException(status_code=401, detail="未授权：请提供正确的 Bearer Token")

    return require_auth


def create_api_router(deps: WebDeps) -> APIRouter:
    """创建管理面板路由（API + 静态页）。"""
    require_auth = _make_require_auth(deps)

    router = APIRouter()
    # 内层 /api 子路由：统一挂 Bearer 鉴权依赖
    api = APIRouter(prefix="/api", dependencies=[Depends(require_auth)])

    # ------------------------------------------------------------ 状态

    @api.get("/status")
    async def get_status() -> dict:
        """运行状态总览。"""
        llm = deps.llm
        services: dict[str, Any] = {
            "llm": {
                "mock": bool(llm.mock) if llm is not None else False,
                "model": deps.settings.llm_chat_model,
                "base_url": llm.base_url if llm is not None else deps.settings.llm_base_url,
            },
            "napcat": {"connected": False, "ws_url": deps.settings.napcat_ws_url},
            "qdrant": {"available": False},
            "sandbox": {"enabled": deps.settings.sandbox_enabled, "available": False},
            "initiator": {"enabled": deps.settings.initiator_enabled},
        }
        status: dict[str, Any] = {"services": services, "version": VERSION, "persona_name": ""}
        # 数据体积（防膨胀告警）
        try:
            db_path = Path(deps.settings.data_dir) / "botheart.db"
            db_size_mb = round(db_path.stat().st_size / 1048576, 2) if db_path.exists() else 0.0
            archived = await deps.db.query_one(
                "SELECT COUNT(*) AS c FROM messages WHERE archived=1"
            )
            memory_count = await deps.db.query_one("SELECT COUNT(*) AS c FROM memories")
            status["data"] = {
                "db_size_mb": db_size_mb,
                "archived_messages": int(archived["c"]) if archived else 0,
                "memories": int(memory_count["c"]) if memory_count else 0,
            }
        except Exception:
            log.exception("读取数据统计失败")
        if deps.persona is not None:
            try:
                status["persona_name"] = deps.persona.get().name
            except Exception:
                log.exception("读取人设失败")
        # 适配器连接状态（模块 A 适配器暴露 connected 属性）
        if deps.adapters is not None:
            try:
                qq = deps.adapters.get(Platform.QQ)
                if qq is not None:
                    services["napcat"]["connected"] = bool(getattr(qq, "connected", False))
            except Exception:
                log.exception("读取 QQ 适配器状态失败")
        # 向量库可用性（记忆存储内部的向量库）
        vector = getattr(deps.memory, "vector", None) if deps.memory is not None else None
        if vector is not None:
            services["qdrant"]["available"] = bool(getattr(vector, "available", False))
        # 主程序注入的 status_fn 可覆盖 / 补充服务状态
        if deps.status_fn is not None:
            try:
                _deep_merge(status, deps.status_fn())
            except Exception:
                log.exception("status_fn 调用失败")
        return status

    # ------------------------------------------------------------ 人设

    @api.get("/persona", response_model=PersonaCard)
    async def get_persona() -> PersonaCard:
        """读取当前人设卡。"""
        if deps.persona is None:
            raise HTTPException(status_code=503, detail="人设模块未就绪")
        return deps.persona.get()

    @api.put("/persona", response_model=PersonaCard)
    async def put_persona(card: PersonaCard) -> PersonaCard:
        """保存人设卡并广播变更事件。"""
        if deps.persona is None:
            raise HTTPException(status_code=503, detail="人设模块未就绪")
        await deps.persona.save(card)
        if deps.bus is not None:
            try:
                await deps.bus.emit(EVENT_PERSONA_CHANGED, card)
            except Exception:
                log.exception("广播人设变更事件失败")
        log.info("人设已通过 Web 面板更新")
        return card

    # ------------------------------------------------------------ 设置

    @api.get("/settings")
    async def get_settings() -> dict:
        """读取当前可编辑配置（敏感字段打码）。"""
        return _settings_snapshot(deps)

    @api.put("/settings")
    async def put_settings(body: SettingsUpdate) -> dict:
        """部分更新配置：写入项目根 .env，LLM 相关变更即时热更新。"""
        updates = body.model_dump(exclude_none=True)
        if not updates:
            return _settings_snapshot(deps)
        env = await asyncio.to_thread(_env_read, ENV_PATH)
        changed: list[str] = []
        for key, value in updates.items():
            env_key = _EDITABLE_KEYS.get(key)
            if env_key is None:
                continue
            # 收到打码占位值说明前端未修改该字段 → 保留原值
            if key in _MASKED_KEYS and isinstance(value, str) and value in (_MASK_API_KEY, _MASK_TOKEN):
                continue
            env[env_key] = _env_value_str(value)
            changed.append(key)
            try:
                setattr(deps.settings, key, value)
            except Exception:
                log.exception("热更新设置字段 %s 失败", key)
        # NapCat 免扫码 QQ：写 docker/.env 的 NAPCAT_QQ（与主 .env 分离），需重建 napcat 容器生效
        if "napcat_qq" in updates:
            qq = (updates["napcat_qq"] or "").strip()
            napcat_env = await asyncio.to_thread(_env_read, NAPCAT_ENV_PATH)
            if qq:
                napcat_env["NAPCAT_QQ"] = qq
            else:
                napcat_env["NAPCAT_QQ"] = ""  # 写空值行而非删键：0 字节写入在 Docker Desktop 挂载上不传播
            # Docker Desktop 单文件 bind mount 不支持 os.replace 原子替换（Device busy），直接覆盖写
            text = "".join(f"{k}={v}\n" for k, v in napcat_env.items())
            await asyncio.to_thread(NAPCAT_ENV_PATH.write_text, text, encoding="utf-8")
            log.info("Web 面板更新 NapCat 免扫码 QQ: %s", qq or "（已清除，恢复扫码）")
        if changed:
            await asyncio.to_thread(_env_write, ENV_PATH, env)
            log.info("Web 面板更新配置: %s", ", ".join(changed))
        # LLM 相关变更 → 客户端热更新（立即生效）
        if any(key.startswith("llm_") for key in changed):
            try:
                deps.llm.reconfigure(
                    base_url=deps.settings.llm_base_url,
                    api_key=deps.settings.llm_api_key,
                    mock=deps.settings.llm_mock or not deps.settings.llm_api_key,
                )
                log.info("LLM 客户端已热更新")
            except Exception:
                log.exception("LLM 热更新失败")
        # NapCat 相关变更 → OneBot 适配器热重连（立即生效）
        if any(key.startswith("napcat_") for key in changed):
            napcat = deps.adapters.get(Platform.QQ) if deps.adapters else None
            if napcat and hasattr(napcat, "reconnect"):
                try:
                    await napcat.reconnect()
                    log.info("NapCat 连接已热重连")
                except Exception:
                    log.exception("NapCat 热重连失败（容器重启后生效）")
        return _settings_snapshot(deps)

    @api.post("/settings/test")
    async def test_settings(body: SettingsTestBody) -> dict:
        """连通性测试：llm → 探测 /models；napcat → 探测 ws 登录态。"""
        s = deps.settings
        if body.target == "llm":
            ok, msg = await _probe_llm(s.llm_base_url, s.llm_api_key, s.llm_mock)
        elif body.target == "napcat":
            ok, msg = await _probe_napcat(s.napcat_ws_url, s.napcat_token)
        else:
            raise HTTPException(status_code=400, detail=f"未知测试目标: {body.target}")
        return {"ok": ok, "message": msg}

    # ------------------------------------------------------------ 测试对话

    @api.post("/chat/test")
    async def chat_test(body: ChatTestBody) -> dict:
        """测试对话：先走插件命令快速通道（/whoami 等可测），未消费再走 LLM。"""
        text = body.text.strip()
        if not text:
            return {"reply": "(请输入要测试的内容)"}
        # 1) 插件命令：构造 CONSOLE 消息走 loader 分发（回复经 console 适配器捕获）
        if deps.plugins is not None and deps.adapters is not None:
            try:
                msg = ChatMessage(
                    platform=Platform.CONSOLE,
                    channel=ChatChannel(
                        platform=Platform.CONSOLE,
                        channel_type=ChannelType.PRIVATE,
                        channel_id="console",
                    ),
                    sender_id="console_user",
                    sender_name="我",
                    segments=[text_segment(text)],
                    raw_text=text,
                )
                console = deps.adapters.get(Platform.CONSOLE)
                before = len(console.last_texts) if console is not None and hasattr(console, "last_texts") else -1
                consumed = await deps.plugins.dispatch_message(msg)
                if consumed and console is not None and before >= 0 and len(console.last_texts) > before:
                    return {"reply": console.last_texts[-1]}
                if consumed:
                    return {"reply": "(命令已执行，无文本回复)"}
            except Exception as exc:
                log.warning("测试对话插件分发失败（回退 LLM）: %s", exc, exc_info=True)
        # 2) 走 LLM
        if deps.orchestrator is None:
            return {"reply": "(未就绪)"}
        try:
            reply = await deps.orchestrator.handle_text(text)
            return {"reply": str(reply) if reply else ""}
        except Exception as exc:
            return {"reply": f"(调用失败：{exc})"}

    @api.get("/memories")
    async def list_memories(
        person_id: str = "global",
        kind: str | None = None,
        status: str = "active",
        limit: int = Query(50, ge=1, le=500),
    ) -> list:
        """记忆列表（默认 global / 全部类型 / active 状态 / 50 条；status=all 可查版本链全量）。"""
        if deps.memory is None:
            raise HTTPException(status_code=503, detail="记忆模块未就绪")

        kind_enum: MemoryKind | None = None
        if kind:
            try:
                kind_enum = MemoryKind(kind)
            except ValueError:
                raise HTTPException(status_code=422, detail=f"未知记忆类型: {kind}")
        status_filter = "" if status == "all" else status
        entries = await deps.memory.query(
            person_id=person_id, kind=kind_enum, limit=limit, status=status_filter
        )
        return [e.model_dump(exclude={"embedding"}) for e in entries]

    @api.get("/export")
    async def export_data() -> Response:
        """导出全部数据为 JSON 备份（人物/绑定/记忆/画像/会话/消息，含版本链全量）。"""
        tables = {
            "persons": await deps.db.query("SELECT * FROM persons"),
            "bindings": await deps.db.query("SELECT * FROM bindings"),
            "memories": await deps.db.query("SELECT * FROM memories ORDER BY created_at"),
            "profiles": await deps.db.query("SELECT * FROM person_profiles"),
            "channels": await deps.db.query("SELECT * FROM channels"),
            "messages": await deps.db.query("SELECT * FROM messages ORDER BY ts"),
            "kv": await deps.db.query("SELECT * FROM kv"),
        }
        payload = {
            "exported_at": datetime.now().isoformat(),
            "version": VERSION,
            **tables,
        }
        body = json.dumps(payload, ensure_ascii=False, indent=1)
        return Response(
            content=body,
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="botheart-backup.json"'},
        )

    @api.delete("/memories/{memory_id}")
    async def delete_memory(memory_id: str) -> dict:
        """删除一条记忆（同步删除向量）。"""
        if deps.memory is None:
            raise HTTPException(status_code=503, detail="记忆模块未就绪")
        await deps.memory.delete(memory_id)
        return {"ok": True}

    # ------------------------------------------------------------ 人物

    @api.get("/persons")
    async def list_persons() -> list:
        """人物列表（含绑定与记忆条数）。"""
        rows = await deps.db.query("SELECT * FROM persons ORDER BY created_at DESC")
        binding_rows = await deps.db.query("SELECT * FROM bindings ORDER BY platform, external_id")
        count_rows = await deps.db.query(
            "SELECT person_id, COUNT(*) AS c FROM memories GROUP BY person_id"
        )
        counts = {r["person_id"]: int(r["c"]) for r in count_rows}
        bindings_by_person: dict[str, list[PlatformBinding]] = {}
        for b in binding_rows:
            try:
                binding = PlatformBinding(
                    platform=Platform(b["platform"]),
                    external_id=b["external_id"],
                    name=b["name"] or "",
                    is_owner=bool(b["is_owner"]),
                )
            except ValueError:
                continue  # 未知平台，跳过
            bindings_by_person.setdefault(b["person_id"], []).append(binding)
        profile_rows = await deps.db.query("SELECT * FROM person_profiles")
        profiles = {p["person_id"]: p for p in profile_rows}
        result: list[dict] = []
        for r in rows:
            person = Person(
                id=r["id"],
                name=r["name"],
                note=r["note"] or "",
                created_at=float(r["created_at"] or 0),
                last_active_at=float(r["last_active_at"] or 0),
            )
            item = person.model_dump()
            item["bindings"] = [b.model_dump() for b in bindings_by_person.get(r["id"], [])]
            item["memory_count"] = counts.get(r["id"], 0)
            prof = profiles.get(r["id"])
            item["profile"] = {
                "summary": (prof["summary"] if prof else "") or "",
                "generated_at": float(prof["generated_at"] or 0) if prof else 0,
            }
            result.append(item)
        return result

    @api.post("/persons")
    async def create_person(body: PersonCreate) -> dict:
        """新建人物。"""
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=422, detail="名字不能为空")
        person = Person(name=name, note=body.note.strip())
        await deps.db.execute(
            "INSERT INTO persons(id, name, note, created_at, last_active_at) VALUES(?, ?, ?, ?, ?)",
            (person.id, person.name, person.note, person.created_at, person.last_active_at),
        )
        return person.model_dump()

    @api.post("/persons/{person_id}/bind")
    async def bind_person(person_id: str, body: BindBody) -> dict:
        """给人物绑定一个平台账号。"""
        existing = await deps.db.query_one("SELECT id FROM persons WHERE id=?", (person_id,))
        if existing is None:
            raise HTTPException(status_code=404, detail="人物不存在")
        external_id = body.external_id.strip()
        if not external_id:
            raise HTTPException(status_code=422, detail="外部 ID 不能为空")
        is_owner = int(f"{body.platform.value}:{external_id}" == deps.settings.owner_binding)
        await deps.db.execute(
            "INSERT INTO bindings(platform, external_id, person_id, name, is_owner) "
            "VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(platform, external_id) DO UPDATE SET "
            "person_id=excluded.person_id, name=excluded.name, is_owner=excluded.is_owner",
            (body.platform.value, external_id, person_id, body.name.strip(), is_owner),
        )
        return {"ok": True, "is_owner": bool(is_owner)}

    @api.delete("/persons/{person_id}/bindings/{platform}/{external_id}")
    async def unbind_person(person_id: str, platform: str, external_id: str) -> dict:
        """解绑平台账号。"""
        try:
            plat = Platform(platform)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"未知平台: {platform}")
        await deps.db.execute(
            "DELETE FROM bindings WHERE platform=? AND external_id=? AND person_id=?",
            (plat.value, external_id, person_id),
        )
        return {"ok": True}

    # ------------------------------------------------------------ 插件

    @api.get("/plugins")
    async def list_plugins() -> list:
        """插件列表。"""
        if deps.plugins is None:
            return []
        return deps.plugins.list_plugins()

    @api.post("/plugins/{name}/toggle")
    async def toggle_plugin(name: str) -> dict:
        """启用 / 禁用插件（热更新）。"""
        if deps.plugins is None:
            raise HTTPException(status_code=503, detail="插件模块未就绪")
        plugins = deps.plugins.list_plugins()
        target = next((p for p in plugins if p.get("name") == name), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"插件不存在: {name}")
        new_enabled = not bool(target.get("enabled", True))
        await deps.plugins.set_enabled(name, new_enabled)
        return {"ok": True, "name": name, "enabled": new_enabled}


    # ------------------------------------------------------------ 审批

    @api.get("/approvals")
    async def list_approvals(
        status: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ) -> list:
        """审批记录（默认全部；status 可过滤 pending/approved/rejected/timeout）。"""
        if deps.approval is None:
            raise HTTPException(status_code=503, detail="审批模块未就绪")
        return await deps.approval.list(status=status, limit=limit)

    @api.post("/approvals/{approval_id}/decide")
    async def decide_approval(
        approval_id: str, body: dict
    ) -> dict:
        """批准/拒绝审批单：{"action": "approve" | "reject"}。"""
        if deps.approval is None:
            raise HTTPException(status_code=503, detail="审批模块未就绪")
        action = (body or {}).get("action")
        if action not in ("approve", "reject"):
            raise HTTPException(status_code=422, detail="action 必须为 approve 或 reject")
        ok = await deps.approval.decide(approval_id, action, "web面板")
        if not ok:
            raise HTTPException(status_code=404, detail=f"审批单 {approval_id} 不存在或已处理")
        return {"ok": True, "id": approval_id, "status": "approved" if action == "approve" else "rejected"}

    # ------------------------------------------------------------ 日志

    @api.get("/logs")
    async def get_logs(lines: int = Query(200, ge=1, le=2000)) -> dict:
        """读取 data/logs/botheart.log 尾部内容。"""
        log_path = Path(deps.settings.data_dir) / "logs" / "botheart.log"
        content = await asyncio.to_thread(_read_log_tail, log_path, lines)
        return {"lines": content}

    @api.get("/logs/chat")
    async def get_chat_logs(lines: int = Query(200, ge=1, le=2000)) -> dict:
        """读取 data/logs/chat.log 尾部内容（聊天记录）。"""
        log_path = Path(deps.settings.data_dir) / "logs" / "chat.log"
        content = await asyncio.to_thread(_read_log_tail, log_path, lines)
        return {"lines": content}

    # ------------------------------------------------------------ 静态页

    router.include_router(api)

    @router.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        """管理面板首页。"""
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8")

    # 先注册完 API 与首页路由，最后再挂载 /static，避免静态挂载吞掉 API 路径
    router.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    return router


__all__ = ["WebDeps", "create_api_router"]
