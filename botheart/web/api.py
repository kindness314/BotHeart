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
import contextlib
import json
import math
import os
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from datetime import datetime
from typing import Any, Callable, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StrictBool, ValidationError
from botheart.web.body_limits import panel_authorized

from botheart.core.approval import invalidate_approvals_for_messages
from botheart.core.bus import EVENT_PERSONA_CHANGED
from botheart.core.companion_blobs import unlink_attachment_blobs as _unlink_attachment_blobs
from botheart.core.db import loads_json
from botheart.agent.growth import GrowthItemNotFound, GrowthRevisionConflict
from botheart.agent.growth import MAX_PAGE_ITEMS, PAGE_DEFAULT
from botheart.agent.persona_revisions import PersonaRevisionConflict, PersonaRevisionService
from botheart.agent.reading.catalog import filter_catalog
from botheart.agent.reading.schemas import (
    CandidateReview,
    CandidateStatus,
    PersonaCandidate,
    ReviewVerdict,
)
from botheart.agent.reading.service import ReadingService
from botheart.agent.reading.sources import LocalSourceError, LocalSourceNotFound
from botheart.agent.reading.store import (
    CandidateNotFound,
    CandidateRevisionConflict,
    CandidateTransitionError,
    InvalidCursorError,
    ReflectionConflict,
)
from botheart.guardrails import GuardrailBlocked, GuardrailService, get_guardrails
from botheart.guardrails.service import _OFFICIAL_SOURCES
from botheart.config import settings
from botheart.logging import get_logger
from botheart.memory.experience import ExperienceStore
from botheart.memory.continuity_lifecycle import drain_growth_retirements, forget_continuity
from botheart.memory.person_profile import PersonProfile
from botheart.schemas import MemoryKind, Person, PersonaCard, Platform, PlatformBinding
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, text_segment
from botheart.tasks import (
    STATUS_CLAIMED,
    TEMPLATE_MD,
    TaskStore,
    normalize_status,
    normalize_task_id,
    parse_due,
    render_board,
)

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
    "llm_block_pro": "BOTHEART_LLM_BLOCK_PRO",
    "asr_enabled": "BOTHEART_ASR_ENABLED",
    "asr_base_url": "BOTHEART_ASR_BASE_URL",
    "asr_api_key": "BOTHEART_ASR_API_KEY",
    "asr_model": "BOTHEART_ASR_MODEL",
    "vision_model": "BOTHEART_VISION_MODEL",
    "vision_base_url": "BOTHEART_VISION_BASE_URL",
    "vision_api_key": "BOTHEART_VISION_API_KEY",
    "search_provider": "BOTHEART_SEARCH_PROVIDER",
    "search_api_key": "BOTHEART_SEARCH_API_KEY",
    "github_invite_token": "BOTHEART_GITHUB_INVITE_TOKEN",
    "napcat_ws_url": "BOTHEART_NAPCAT_WS_URL",
    "napcat_token": "BOTHEART_NAPCAT_TOKEN",
    "napcat_enabled": "BOTHEART_NAPCAT_ENABLED",
    # QQ 官方机器人
    "qqbot_enabled": "BOTHEART_QQBOT_ENABLED",
    "qqbot_app_id": "BOTHEART_QQBOT_APP_ID",
    "qqbot_app_secret": "BOTHEART_QQBOT_APP_SECRET",
    "qqbot_api_base": "BOTHEART_QQBOT_API_BASE",
    "qqbot_passive_window_s": "BOTHEART_QQBOT_PASSIVE_WINDOW_S",
    "qqbot_passive_max_c2c": "BOTHEART_QQBOT_PASSIVE_MAX_C2C",
    "qqbot_passive_max_group": "BOTHEART_QQBOT_PASSIVE_MAX_GROUP",
    "qqbot_text_chunk_limit": "BOTHEART_QQBOT_TEXT_CHUNK_LIMIT",
    "qqbot_media_inline_max": "BOTHEART_QQBOT_MEDIA_INLINE_MAX",
    # 微信 ClawBot
    "weixin_enabled": "BOTHEART_WEIXIN_ENABLED",
    "weixin_api_base": "BOTHEART_WEIXIN_API_BASE",
    "weixin_cdn_base": "BOTHEART_WEIXIN_CDN_BASE",
    "weixin_channel_version": "BOTHEART_WEIXIN_CHANNEL_VERSION",
    "weixin_bot_agent": "BOTHEART_WEIXIN_BOT_AGENT",
    "weixin_text_chunk_limit": "BOTHEART_WEIXIN_TEXT_CHUNK_LIMIT",
    "weixin_max_media_bytes": "BOTHEART_WEIXIN_MAX_MEDIA_BYTES",
    "weixin_poll_timeout_ms": "BOTHEART_WEIXIN_POLL_TIMEOUT_MS",
    "owner_binding": "BOTHEART_OWNER_BINDING",
    "group_allow": "BOTHEART_GROUP_ALLOW",
    "group_block": "BOTHEART_GROUP_BLOCK",
    "private_policy": "BOTHEART_PRIVATE_POLICY",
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
    # 人格成长
    "growth_enabled": "BOTHEART_GROWTH_ENABLED",
    # 阅读（人工采纳的读书所得作为人格第四层）
    "reading_enabled": "BOTHEART_READING_ENABLED",
    # 沙箱
    "sandbox_backend": "BOTHEART_SANDBOX_BACKEND",
    "sandbox_exec_timeout": "BOTHEART_SANDBOX_EXEC_TIMEOUT",
    "sandbox_timeout": "BOTHEART_SANDBOX_TIMEOUT",
    "sandbox_retry_attempts": "BOTHEART_SANDBOX_RETRY_ATTEMPTS",
    # 主动对话
    "initiator_channel_cooldown_s": "BOTHEART_INITIATOR_CHANNEL_COOLDOWN_S",
}
_RESTART_SETTINGS = {"napcat_enabled", "sandbox_backend", "sandbox_timeout"}
_KEY_EFFECT = {
    **dict.fromkeys((
        "llm_base_url", "llm_api_key", "llm_chat_model", "llm_think_model", "llm_embed_model",
        "llm_temperature", "llm_mock", "llm_block_pro", "asr_enabled", "asr_base_url", "asr_api_key",
        "asr_model", "vision_model", "vision_base_url", "vision_api_key", "search_provider", "search_api_key",
        "github_invite_token", "napcat_ws_url", "napcat_token", "qqbot_enabled", "qqbot_app_id",
        "qqbot_app_secret", "qqbot_api_base", "qqbot_passive_window_s", "qqbot_passive_max_c2c",
        "qqbot_passive_max_group", "qqbot_text_chunk_limit", "qqbot_media_inline_max", "owner_binding",
        "group_allow", "group_block", "private_policy", "admin_token", "initiator_enabled",
        "initiator_interval_min", "initiator_max_per_day", "initiator_wake_hour", "initiator_sleep_hour",
        "agent_tool_rounds", "history_turns", "rate_window_s", "memory_recall_k", "memory_core_max",
        "memory_consolidate_interval_min", "memory_recency_halflife_days", "memory_delete_importance",
        "memory_delete_age_days", "memory_content_max_chars", "growth_enabled", "reading_enabled",
        "sandbox_exec_timeout", "sandbox_retry_attempts", "initiator_channel_cooldown_s",
    ), "live"),
    **dict.fromkeys(_RESTART_SETTINGS | {"napcat_qq"}, "restart"),
    # Retain legacy Weixin keys for callers and existing dotenv files.
    **dict.fromkeys((
        "weixin_enabled", "weixin_api_base", "weixin_cdn_base", "weixin_channel_version", "weixin_bot_agent",
        "weixin_text_chunk_limit", "weixin_max_media_bytes", "weixin_poll_timeout_ms",
    ), "unused"),
}

# 打码占位值：GET 返回打码，PUT 收到打码值说明前端未修改 → 保留原值
_MASK_API_KEY = "sk-***"
_MASK_TOKEN = "***"
_MASKED_KEYS = {
    "llm_api_key", "napcat_token", "admin_token", "asr_api_key", "vision_api_key", "search_api_key",
    "qqbot_app_secret",
    "github_invite_token",
}
# 这些配置改变实际调用的供应商/模型，保存后要立即覆盖自动报价；其他变更不触发网络抓取。
_AUTO_PRICING_KEYS = {
    "llm_base_url", "llm_api_key", "llm_chat_model", "llm_think_model", "llm_embed_model", "llm_mock",
    "vision_model", "vision_base_url", "asr_model", "asr_base_url",
}


def _auto_pricing_report(deps: WebDeps) -> dict | None:
    pricer = getattr(deps, "auto_pricing", None)
    return getattr(pricer, "last_report", None) if pricer is not None else None


async def _refresh_auto_pricing(deps: WebDeps, *, reason: str) -> dict | None:
    """配置/档案生效后刷新一次；失败只留警告，绝不触碰门禁或事故状态。"""
    pricer = getattr(deps, "auto_pricing", None)
    if pricer is None:
        return None
    try:
        return await pricer.refresh(reason=reason)
    except Exception:
        log.warning("自动报价刷新失败（保留上一次有效价格）", exc_info=True)
        return None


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
    napcat_manager: Any = None  # botheart.napcat.NapCatManager（native 模式）
    tasks: Any = None  # botheart.tasks.store.TaskStore（任务板）
    sandbox: Any = None  # SandboxManager：执行统计
    guardrails: Any = None  # 独立禁令服务，不受插件启停影响
    guardrail_recover_fn: Callable[[], Any] | None = None  # 人工处理后重新初始化受阻组件
    auto_pricing: Any = None  # AutoPricingService：配置变更后按新模型刷新官方报价
    growth: Any = None  # botheart.agent.growth.GrowthService（成长记录查看与纠正）
    reading: Any = None  # botheart.agent.reading.service.ReadingService（阅读语料与候选管理）
    experience: Any = None  # botheart.memory.experience.ExperienceStore（删除原文时清经历）
    consolidator: Any = None  # MemoryConsolidator：实际固化服务，不经过对话惰性代理
    initiator: Any = None  # 主动联系调度器，运行时设置变更后唤醒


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
    """值含空白/等号/引号时用双引号包裹。含换行等控制字符直接拒绝(防 .env 键注入)。

    判定须与 _env_read 的 str.splitlines() 一致：U+0085/U+2028/U+2029 等也会断行，
    藏在引号内同样能注入 KEY=VALUE 行（如覆盖 admin_token）。
    """
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value) or any(
        ch in value for ch in "\x85\u2028\u2029"
    ):
        raise HTTPException(status_code=400, detail="配置值不能包含换行或控制字符")
    if any(ch in value for ch in ('"', "'", " ", "=", "#", "\\")):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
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
    text_payload = "\n".join(out) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text_payload)
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        try:
            tmp.replace(path)
        except OSError:
            # Docker 挂载（如 bind mount）不支持原子替换（Device busy）→ 直接覆盖写并删除临时文件
            path.write_text(text_payload, encoding="utf-8")
            tmp.unlink(missing_ok=True)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------- 工具函数

def _mask(value: str, sentinel: str) -> str:
    """非空值打码为占位符，空值原样返回。"""
    return sentinel if value else ""


def _settings_snapshot(deps: WebDeps, pending_restart: dict[str, Any]) -> dict[str, Any]:
    """当前可编辑配置快照（敏感字段打码），覆盖 _EDITABLE_KEYS 全部键。"""
    s = deps.settings
    out: dict[str, Any] = {}
    for key in _EDITABLE_KEYS:
        value = pending_restart.get(key, getattr(s, key, None))
        if key in _MASKED_KEYS:
            value = _mask(value, _MASK_API_KEY if key == "llm_api_key" else _MASK_TOKEN)
        out[key] = value
    out["napcat_qq"] = _env_read(NAPCAT_ENV_PATH).get("NAPCAT_QQ", "")
    effects = _KEY_EFFECT.copy()
    if deps.growth is None and out["growth_enabled"]:
        effects["growth_enabled"] = "restart"
    if deps.reading is None and out["reading_enabled"]:
        effects["reading_enabled"] = "restart"
    if deps.adapters is None or deps.adapters.get(Platform.QQ) is None:
        effects["napcat_ws_url"] = effects["napcat_token"] = "restart"
    out["_effects"] = effects
    return out


def _deep_merge(target: dict, extra: dict) -> None:
    """递归合并状态字典（extra 覆盖 target，嵌套字典逐层合并）。"""
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_merge(target[key], value)
        else:
            target[key] = value


async def _memory_ids_by_source_messages(db: Any, message_ids: list[str]) -> list[str]:
    """按来源消息找记忆：`source_message_id` 可能是逗号拼接的多来源（总结记忆）。

    记忆总结把多条消息 id 用逗号拼进 `source_message_id`（见 `_summarize_channel`），
    所以这里必须按**词元**匹配而不是等值比较，否则删除 m1 时 `m1,m2` 的记忆会漏，
    仍会被召回。词元边界与 `recall_messages` 的 `instr` 口径一致：`m10` 不会被 `m1`
    命中。递归 CTE 在 SQLite 内拆分，不经字符串拼接，参数全部绑定。
    """
    ids = [str(m) for m in dict.fromkeys(message_ids or []) if m]
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    rows = await db.query(
        "WITH RECURSIVE split(id, tok, rest) AS ("
        "  SELECT id, '', source_message_id || ',' FROM memories"
        "   WHERE COALESCE(source_message_id, '') <> ''"
        "  UNION ALL"
        "  SELECT id, SUBSTR(rest, 1, INSTR(rest, ',') - 1), SUBSTR(rest, INSTR(rest, ',') + 1)"
        "   FROM split WHERE rest <> ''"
        ")"
        f" SELECT DISTINCT id FROM split WHERE TRIM(tok) IN ({placeholders})",
        tuple(ids),
    )
    return [row["id"] for row in rows]


def _read_log_tail(path: Path, lines: int) -> str:
    """逆向分块读取日志文件尾部若干行（限制最大 2 MiB，O(N) 拼接，避免全量读入大文件）。"""
    if lines <= 0 or not path.exists():
        return ""
    max_bytes = 2 * 1024 * 1024
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            if pos == 0:
                return ""
            chunk_size = 8192
            chunks: list[bytes] = []
            read_total = 0
            newline_count = 0
            while pos > 0 and newline_count <= lines and read_total < max_bytes:
                step = min(chunk_size, pos, max_bytes - read_total)
                pos -= step
                f.seek(pos)
                chunk = f.read(step)
                chunks.append(chunk)
                read_total += len(chunk)
                newline_count += chunk.count(b"\n")
    except OSError:
        return ""
    buf = b"".join(reversed(chunks))
    parts = buf.decode("utf-8", errors="replace").splitlines()
    return "\n".join(parts[-lines:])


# ---------------------------------------------------------------- 连通性探测


# 部分供应商（如 opencode.ai 套 Cloudflare）按 UA 风控，urllib 默认 UA 会被 403
_HTTP_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"重定向已被拒绝（HTTP {code}）", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler)
_MAX_PROBE_RESPONSE_BYTES = 2 * 1024 * 1024
_SAFE_INLINE_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


def _resolve_and_validate_probe_url(
    raw_url: str,
    *,
    allowed_schemes: set[str],
    allow_loopback: bool = True,
    allowed_internal_hosts: set[str] | None = None,
) -> tuple[bool, str, str]:
    """校验探测目标 URL 并返回已校验的可直连 IP（消除 DNS Rebinding TOCTOU 与组播/内网 SSRF）。"""
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    parsed = urlsplit(raw_url.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in allowed_schemes:
        return False, f"不支持的协议：{scheme or '空'}（仅允许 {'/'.join(sorted(allowed_schemes))}）", ""
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "接口地址缺少有效主机名", ""
    try:
        raw_port = parsed.port
    except ValueError:
        return False, "接口地址端口非法", ""
    if raw_port is not None and not (1 <= raw_port <= 65535):
        return False, "接口地址端口非法", ""
    port = raw_port if raw_port is not None else (443 if scheme in {"https", "wss"} else 80)
    if allowed_internal_hosts and host in allowed_internal_hosts:
        return True, "", host
    if allow_loopback and host in {"localhost", "127.0.0.1", "::1"}:
        return True, "", "127.0.0.1" if host == "localhost" else host
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False, "无法解析目标主机地址", ""
    if not infos:
        return False, "无法解析目标主机地址", ""
    pinned_ip = ""
    for info in infos:
        addr = info[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False, "目标地址格式无效", ""
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        if ip.is_loopback and allow_loopback:
            if not pinned_ip:
                pinned_ip = addr
            continue
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False, "出于安全限制，禁止探测私有内网、组播或云元数据地址", ""
        if not pinned_ip:
            pinned_ip = addr
    return True, "", pinned_ip


def _validate_probe_url(
    raw_url: str,
    *,
    allowed_schemes: set[str],
    allow_loopback: bool = True,
    allowed_internal_hosts: set[str] | None = None,
) -> tuple[bool, str]:
    ok, err, _ip = _resolve_and_validate_probe_url(
        raw_url,
        allowed_schemes=allowed_schemes,
        allow_loopback=allow_loopback,
        allowed_internal_hosts=allowed_internal_hosts,
    )
    return ok, err


def _pinned_http_get_json(
    url: str,
    headers: dict[str, str],
    *,
    allow_loopback: bool = True,
    timeout: float = 8.0,
) -> tuple[int, dict[str, Any]]:
    """直连已校验解析 IP 发起无重定向、无代理、有字节上限的 GET JSON 请求（防 DNS Rebinding 与 OOM）。"""
    import http.client
    import socket
    import ssl
    from urllib.parse import urlsplit

    ok_url, err_msg, pinned_ip = _resolve_and_validate_probe_url(
        url, allowed_schemes={"http", "https"}, allow_loopback=allow_loopback,
    )
    if not ok_url:
        raise ValueError(err_msg)
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip()
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    host_hdr = f"[{host}]" if ":" in host else host
    if parsed.port is not None:
        host_hdr = f"{host_hdr}:{parsed.port}"
    req_headers = {"Host": host_hdr, "Connection": "close", **headers}

    if scheme == "https":
        ssl_ctx = ssl.create_default_context()

        class _PinnedHTTPSConnection(http.client.HTTPSConnection):
            def connect(self) -> None:
                raw_sock = socket.create_connection((pinned_ip, port), self.timeout)
                try:
                    self.sock = ssl_ctx.wrap_socket(raw_sock, server_hostname=host)
                except BaseException:
                    raw_sock.close()
                    raise

        conn: http.client.HTTPConnection = _PinnedHTTPSConnection(host, port, timeout=timeout)
    else:
        conn = http.client.HTTPConnection(pinned_ip, port, timeout=timeout)
    try:
        conn.request("GET", path, headers=req_headers)
        resp = conn.getresponse()
        status = int(resp.status)
        if status in (301, 302, 303, 307, 308):
            raise urllib.error.HTTPError(url, status, f"重定向已被拒绝（HTTP {status}）", resp.headers, None)
        raw = resp.read(_MAX_PROBE_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_PROBE_RESPONSE_BYTES:
            raise ValueError("上游响应体积超过 2 MiB 安全上限")
        if status >= 400:
            raise urllib.error.HTTPError(url, status, resp.reason, resp.headers, None)
        return status, json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


async def _probe_llm(base_url: str, api_key: str, mock: bool) -> tuple[bool, str]:
    """探测 LLM 连通性：GET {base_url}/models（OpenAI 兼容标准端点）。

    同步 HTTP 调用经 asyncio.to_thread 执行，避免阻塞事件循环。
    """
    if mock or not api_key:
        return False, "未配置 API Key，当前为演示模式（mock），保存 Key 后可测试"
    if not base_url.strip():
        return False, "未填写接口地址"
    url = base_url.rstrip("/") + "/models"

    def _sync_probe() -> tuple[bool, str]:
        get_guardrails().check_open()
        try:
            _status, data = _pinned_http_get_json(
                url,
                headers={"Authorization": f"Bearer {api_key}", "User-Agent": _HTTP_UA},
                allow_loopback=True,
                timeout=8.0,
            )
        except ValueError as exc:
            return False, str(exc)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return False, f"鉴权失败（HTTP {exc.code}）：请检查 API Key 是否正确"
            if exc.code == 404:
                return False, "该接口不支持 /models 查询（HTTP 404），可用「测试对话」页直接验证"
            return False, f"接口返回错误（HTTP {exc.code}）"
        except Exception as exc:
            log.warning("探测 LLM 失败: %s", type(exc).__name__)
            return False, f"连接失败（{type(exc).__name__}）"
        models = data.get("data") or []
        names = [str(m.get("id")) for m in models if isinstance(m, dict) and m.get("id")][:5]
        detail = f"：{', '.join(names)}" + ("…" if len(models) > 5 else "") if names else ""
        return True, f"连接成功，共 {len(models)} 个模型{detail}"

    async with get_guardrails().request(base_url, operation="models", billable=False):
        return await asyncio.to_thread(_sync_probe)


async def _fetch_llm_models(base_url: str, api_key: str, *, allow_loopback: bool = True) -> tuple[bool, list[str], str]:
    """拉取供应商模型列表：GET {base_url}/models（OpenAI 兼容标准端点）。"""
    if not api_key:
        return False, [], "未配置 API Key"
    url = base_url.rstrip("/") + "/models"

    def _sync_fetch() -> tuple[bool, list[str], str]:
        get_guardrails().check_open()
        try:
            _status, data = _pinned_http_get_json(
                url,
                headers={"Authorization": f"Bearer {api_key}", "User-Agent": _HTTP_UA},
                allow_loopback=allow_loopback,
                timeout=8.0,
            )
        except ValueError as exc:
            return False, [], str(exc)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return False, [], f"鉴权失败（HTTP {exc.code}）"
            if exc.code == 404:
                return False, [], "该接口不支持 /models 查询"
            return False, [], f"接口返回错误（HTTP {exc.code}）"
        except Exception as exc:
            log.warning("拉取 LLM 模型列表失败: %s", type(exc).__name__)
            return False, [], f"连接失败（{type(exc).__name__}）"
        models = data.get("data") or []
        ids = [str(m.get("id")) for m in models if isinstance(m, dict) and m.get("id")]
        return True, ids, ""

    async with get_guardrails().request(base_url, operation="models", billable=False):
        return await asyncio.to_thread(_sync_fetch)


async def _probe_napcat(ws_url: str, token: str) -> tuple[bool, str]:
    """探测 NapCat：连 WebSocket 并调用 get_login_info（禁重定向/禁环境代理/固定已校验 IP，防 SSRF）。"""
    import websockets

    ok_url, err_msg, pinned_ip = await asyncio.to_thread(
        _resolve_and_validate_probe_url,
        ws_url,
        allowed_schemes={"ws", "wss"},
        allow_loopback=True,
        allowed_internal_hosts={"napcat"},
    )
    if not ok_url:
        return False, err_msg

    try:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        conn = websockets.connect(
            ws_url,
            additional_headers=headers,
            open_timeout=5,
            close_timeout=2,
            proxy=None,
            host=pinned_ip or None,
        )
        # 显式禁止 WS 3xx 重定向，防止公开跳板把 Authorization 头与连接重定向至内网/元数据
        conn.process_redirect = lambda exc: exc  # type: ignore[method-assign]
        async with conn as ws:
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
        log.warning("探测 NapCat 失败: %s", type(exc).__name__)
        return False, f"连接失败（{type(exc).__name__}）"
    if data and data.get("status") == "ok" and data.get("data"):
        info = data["data"]
        return True, f"已连接并登录：{info.get('nickname')}（{info.get('user_id')}）"
    msg = (data or {}).get("msg") or (data or {}).get("message") or ""
    return False, f"连接成功，但登录态异常：{msg}".strip() or "连接成功，但登录态异常"


class SettingsTestBody(BaseModel):
    """连通性测试请求：target 为 "llm" 或 "napcat"。"""

    target: str


# ---------------------------------------------------------------- LLM 配置档案

# 档案包含的字段（与 _EDITABLE_KEYS 中 llm_* 键一一对应）
_LLM_PROFILE_FIELDS = ("llm_base_url", "llm_api_key", "llm_chat_model", "llm_think_model", "llm_embed_model")


class LLMProfile(BaseModel):
    """LLM 配置档案：一套可一键切换的供应商配置（换 key/换供应商免重填）。"""

    name: str = ""
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_chat_model: str = ""
    llm_think_model: str = ""
    llm_embed_model: str = ""


def _profiles_path(deps: WebDeps) -> Path:
    """档案存储路径：data/llm_profiles.json（data/ 已在 .gitignore，key 不入库）。"""
    return Path(deps.settings.data_dir) / "llm_profiles.json"


def _profiles_read(deps: WebDeps) -> list[dict]:
    """读取档案列表；文件缺失或损坏返回空列表（不阻断面板）。"""
    path = _profiles_path(deps)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        log.warning("LLM 档案文件损坏，按空列表处理: %s", path)
        return []
    profiles = data.get("profiles")
    if not isinstance(profiles, list):
        return []
    return [p for p in profiles if isinstance(p, dict) and p.get("name")]


def _profiles_write(deps: WebDeps, profiles: list[dict]) -> None:
    """写回档案列表：同目录唯一临时文件 + 0o600 + 原子替换（防并发写覆盖与权限窗口）。"""
    import tempfile

    path = _profiles_path(deps)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"profiles": profiles}, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            tmp.replace(path)
        except OSError:
            path.write_text(text, encoding="utf-8")
            tmp.unlink(missing_ok=True)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _profile_masked(profile: dict) -> dict:
    """档案脱敏副本：api_key 打码（与设置快照同规则）。"""
    out = {key: profile.get(key, "") for key in ("name",) + _LLM_PROFILE_FIELDS}
    out["llm_api_key"] = _mask(out["llm_api_key"], _MASK_API_KEY)
    return out


# ---------------------------------------------------------------- QQ 管理：请求体与消息归一化

class QQSendBody(BaseModel):
    """面板代发 QQ 消息：文本 + 图片（base64，不含 data: 前缀）+ QQ 小黄脸 id。"""

    text: str = ""
    images: list[str] = []
    faces: list[int] = []


class QQRequestHandleBody(BaseModel):
    """好友/群申请处理：kind=friend|group，approve=True 同意 / False 拒绝。"""

    kind: str
    flag: str
    sub_type: str = ""  # group 专用：add(入群申请) / invite(邀请机器人入群)
    approve: bool
    remark: str = ""  # friend 同意时的备注
    reason: str = ""  # group 拒绝时的理由


_SEGMENT_PLACEHOLDERS = {
    "record": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "json": "[卡片]",
    "xml": "[卡片]",
    "forward": "[合并转发]",
    "location": "[位置]",
    "share": "[链接分享]",
    "poke": "[戳一戳]",
}


def _normalize_segments(message: Any) -> list[dict]:
    """OneBot 消息段 → 面板可渲染结构（text/image/face/at/reply/placeholder）。

    NapCat messagePostFormat=array 时为段列表；字符串（CQ 码）原样按单文本段返回。
    """
    if isinstance(message, str):
        return [{"type": "text", "text": message}] if message else []
    out: list[dict] = []
    if not isinstance(message, list):
        return out
    for seg in message:
        if not isinstance(seg, dict):
            continue
        stype = str(seg.get("type") or "")
        data = seg.get("data") or {}
        if stype == "text":
            out.append({"type": "text", "text": str(data.get("text") or "")})
        elif stype in ("image", "mface"):
            out.append({
                "type": "image",
                "url": str(data.get("url") or data.get("file") or ""),
                "summary": str(data.get("summary") or ""),
            })
        elif stype == "face":
            out.append({"type": "face", "id": str(data.get("id") or "")})
        elif stype == "at":
            out.append({"type": "at", "qq": str(data.get("qq") or "")})
        elif stype == "reply":
            out.append({"type": "reply", "id": str(data.get("id") or "")})
        else:
            label = _SEGMENT_PLACEHOLDERS.get(stype, f"[{stype}]" if stype else "[未知]")
            out.append({"type": "placeholder", "label": label})
    return out


def _normalize_history(messages: list, self_id: str) -> list[dict]:
    """OneBot 历史消息列表 → 面板结构（发送者/时间/是否自己/归一化消息段）。"""
    out: list[dict] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        sender = m.get("sender") or {}
        uid = str(sender.get("user_id") or m.get("user_id") or "")
        out.append({
            "message_id": str(m.get("message_id") or ""),
            "message_seq": m.get("message_seq") or m.get("real_seq") or 0,
            "time": m.get("time") or 0,
            "sender_id": uid,
            "sender_name": str(sender.get("card") or sender.get("nickname") or uid),
            "is_self": bool(uid and uid == self_id) or m.get("post_type") == "message_sent",
            "segments": _normalize_segments(m.get("message")),
        })
    return out


def _req_handled(item: dict) -> bool:
    """申请是否已处理（NapCat 各版本字段不同，宽容判断）。"""
    return bool(
        item.get("checked")
        or item.get("handled")
        or str(item.get("status") or "") in ("handled", "accepted", "refused", "approved")
    )


def _normalize_system_msgs(friend_data: Any, group_data: Any) -> list[dict]:
    """NapCat 系统消息（好友/群申请）→ 统一申请列表（按时间倒序，缺 flag 的丢弃）。

    好友取 data.requests；群取 data.join_requests(入群申请=add) + data.invite_requests(邀请=invite)。
    NapCat 各版本返回结构有差异，字段做多候选宽容归一化。
    """

    def _items(data: Any, key: str) -> list:
        if isinstance(data, dict):
            items = data.get(key)
            if isinstance(items, list):
                return items
        if isinstance(data, list):
            return data
        return []

    out: list[dict] = []
    for it in _items(friend_data, "requests"):
        if not isinstance(it, dict):
            continue
        out.append({
            "kind": "friend",
            "flag": str(it.get("flag") or it.get("request_id") or it.get("id") or ""),
            "user_id": str(it.get("requester_uin") or it.get("user_id") or it.get("uin") or ""),
            "nickname": str(it.get("requester_nick") or it.get("nickname") or it.get("nick") or ""),
            "comment": str(it.get("msg") or it.get("message") or it.get("comment") or it.get("reason") or ""),
            "source": str(it.get("source") or ""),
            "time": it.get("time") or 0,
            "handled": _req_handled(it),
        })
    # NapCat 返回 invited_requests(主) + InvitedRequest(重复镜像)，无 invite_requests；
    # 多候选键 + 末尾 flag 去重覆盖各版本差异
    for sub_type, key in (("add", "join_requests"), ("invite", "invite_requests"), ("invite", "invited_requests"), ("invite", "InvitedRequest")):
        for it in _items(group_data, key):
            if not isinstance(it, dict):
                continue
            out.append({
                "kind": "group",
                "flag": str(it.get("flag") or it.get("request_id") or it.get("id") or ""),
                "sub_type": str(it.get("sub_type") or it.get("type") or sub_type),
                "user_id": str(it.get("requester_uin") or it.get("invitor_uin") or it.get("user_id") or ""),
                "nickname": str(it.get("requester_nick") or it.get("invitor_nick") or it.get("nickname") or ""),
                "group_id": str(it.get("group_id") or ""),
                "group_name": str(it.get("group_name") or ""),
                "comment": str(it.get("msg") or it.get("message") or it.get("comment") or ""),
                "time": it.get("time") or 0,
                "handled": _req_handled(it),
            })
    seen: set[str] = set()
    deduped: list[dict] = []
    for r in out:
        if not r["flag"] or r["flag"] in seen:
            continue
        seen.add(r["flag"])
        deduped.append(r)
    deduped.sort(key=lambda r: r.get("time") or 0, reverse=True)
    return deduped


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
    llm_block_pro: bool | None = None
    vision_model: str | None = None
    vision_base_url: str | None = None
    vision_api_key: str | None = None
    search_provider: str | None = None
    search_api_key: str | None = None
    github_invite_token: str | None = None
    napcat_ws_url: str | None = None
    napcat_token: str | None = None
    napcat_qq: str | None = None  # NapCat 快速登录 QQ 号（写 docker/.env 的 NAPCAT_QQ，空 = 恢复扫码）
    napcat_enabled: bool | None = None
    # QQ 官方机器人 / 微信 ClawBot（与 _EDITABLE_KEYS 同步；缺声明会被 Pydantic 静默丢弃）
    qqbot_enabled: bool | None = None
    qqbot_app_id: str | None = None
    qqbot_app_secret: str | None = None
    qqbot_api_base: str | None = None
    qqbot_passive_window_s: int | None = None
    qqbot_passive_max_c2c: int | None = None
    qqbot_passive_max_group: int | None = None
    qqbot_text_chunk_limit: int | None = None
    qqbot_media_inline_max: int | None = None
    weixin_enabled: bool | None = None
    weixin_api_base: str | None = None
    weixin_cdn_base: str | None = None
    weixin_channel_version: str | None = None
    weixin_bot_agent: str | None = None
    weixin_text_chunk_limit: int | None = None
    weixin_max_media_bytes: int | None = None
    weixin_poll_timeout_ms: int | None = None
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
    # 人格成长运行时开关（前端 SET_FIELD_IDS 有此键；缺声明会被 Pydantic 静默丢弃）
    growth_enabled: bool | None = None
    # 阅读开关：启动时关闭不装配服务，运行中关闭由 select_context 短路
    reading_enabled: bool | None = None
    sandbox_backend: str | None = None
    sandbox_exec_timeout: int | None = None
    sandbox_timeout: int | None = None
    sandbox_retry_attempts: int | None = None
    initiator_channel_cooldown_s: int | None = None
    # 语音转写（ASR）——前端 SET_FIELD_IDS 有这些键，缺声明会被 Pydantic 静默丢弃
    asr_enabled: bool | None = None
    asr_base_url: str | None = None
    asr_api_key: str | None = None
    asr_model: str | None = None
    # 开放范围（私聊策略 / 群黑白名单）
    private_policy: str | None = None
    group_allow: str | None = None
    group_block: str | None = None


class ChatTestBody(BaseModel):
    """测试对话请求体。"""

    text: str


class EvolutionMilestoneBody(BaseModel):
    """人话版自我演变/升级里程碑。"""

    summary: str = Field(min_length=1, max_length=240)
    category: str = "upgrade"


class ReadingPlanBody(BaseModel):
    """读书计划请求：本轮想补的缺口与选书数量上限（None = 用服务默认）。"""

    gaps: list[str] = Field(default_factory=list)
    limit: int | None = None


class ReadingProposeBody(BaseModel):
    """生成候选请求：想补的缺口、证据作品范围与候选数量上限（None = 用服务默认）。"""

    gaps: list[str] = Field(default_factory=list)
    work_ids: list[str] = Field(default_factory=list)
    limit: int | None = None


class ReadingIngestBody(BaseModel):
    """原文入库请求：本轮要抽取的原文段落。"""

    passages: list[str]
    segment_ids: list[str] | None = None


class ReadingReflectionBody(BaseModel):
    topic: str = ""
    question: str = Field(min_length=1, max_length=600)
    context: str = Field(default="", max_length=4000)


class ReadingSummaryDecisionBody(BaseModel):
    status: str = Field(min_length=1, max_length=16)
    note: str = Field(default="", max_length=600)
    expected_revision: int = Field(ge=1)


class PersonaRevisionBody(BaseModel):
    content: str = Field(min_length=1, max_length=20000)
    author: Literal["heart", "admin"] = "heart"
    note: str = Field(default="", max_length=2000)


class PersonaRevisionDecisionBody(BaseModel):
    status: Literal["approved", "rejected"]
    note: str = Field(default="", max_length=600)
    expected_revision: int = Field(ge=1)


class ReadingReanswerBody(BaseModel):
    limit: int = Field(20, ge=1, le=50)
    offset: int = Field(0, ge=0)
    reason: str = Field(min_length=1, max_length=300)


class ReadingWorkRunBody(BaseModel):
    limit: int = Field(10, ge=1, le=20)
    offset: int = Field(0, ge=0)
    claims: int = Field(8, ge=3, le=20)


class ReadingScreenBody(BaseModel):
    limit: int = Field(200, ge=1, le=500)
    offset: int = Field(0, ge=0)
    apply: bool = True


class ReadingRunBody(BaseModel):
    limit: int = Field(3, ge=1, le=20)
    offset: int = Field(0, ge=0)


class ReadingDecisionBody(BaseModel):
    decision: str = Field(min_length=1, max_length=16)
    reason: str = Field(default="", max_length=600)
    expected_revision: int = Field(ge=1)


class ReadingTransitionBody(BaseModel):
    """候选状态迁移请求：乐观并发的 revision 与人工理由。"""

    expected_revision: int
    reason: str = ""


class QQAccountUpdate(BaseModel):
    """QQ 账号形象更新请求体（各字段可空 = 不修改）。"""

    nickname: str | None = None
    signature: str | None = None
    online_status: int | None = None  # 10 在线/30 离开/40 隐身/50 忙碌/60 Q 我吧/70 请勿打扰
    avatar: str | None = None  # 图片 URL


class PersonCreate(BaseModel):
    """新建人物请求体。"""

    name: str
    note: str = ""


class PersonProfileReflectBody(BaseModel):
    channel_key: str = Field(min_length=1)


class CompactionRecoveryBody(BaseModel):
    channel_key: str = Field(min_length=1, max_length=200)
    expected_blocked: int | None = Field(default=None, ge=1)
    preview_token: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


class ChannelPermissionBody(BaseModel):
    """通用会话放行/禁用请求体（key 形如 qqbot:private:OPENID）。"""

    key: str
    denied: bool


class PluginDefaultPolicyBody(BaseModel):
    model_config = {"extra": "forbid"}
    default_allowed: StrictBool


class PluginSessionPolicyBody(BaseModel):
    model_config = {"extra": "forbid"}
    channel_key: str = Field(min_length=1)
    allowed: StrictBool | None


def _gated_channel_key(key: str) -> str:
    """校验通道 key（platform:type:id，受闸门约束的平台）；不合法一律 422，防止改写无关 kv。"""
    parts = (key or "").strip().split(":", 2)
    try:
        if len(parts) != 3 or not parts[2]:
            raise ValueError(key)
        platform, channel_type = Platform(parts[0]), ChannelType(parts[1])
        if platform == Platform.CONSOLE:
            raise ValueError(key)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"未知会话 key: {key}") from None
    return f"{platform.value}:{channel_type.value}:{parts[2]}"


class BindBody(BaseModel):
    """绑定平台账号请求体。"""

    platform: Platform
    external_id: str
    name: str = ""


class TaskCreateBody(BaseModel):
    """面板新建任务。"""

    title: str
    description: str = ""
    priority: str = "normal"
    status: str = "todo"
    assignee: str = ""
    due: str = ""
    tags: list[str] = Field(default_factory=list)
    external_url: str = ""


class TaskUpdateBody(BaseModel):
    """面板更新任务（只更新显式传入的字段）。"""

    title: str | None = None
    description: str | None = None
    priority: str | None = None
    status: str | None = None
    assignee: str | None = None
    due: str | None = None
    tags: list[str] | None = None
    external_url: str | None = None


class TaskImportBody(BaseModel):
    """固定格式 Markdown 导入。"""

    markdown: str



class GuardrailPricesBody(BaseModel):
    prices: list[dict[str, Any]]


class GuardrailCostBody(BaseModel):
    enabled: bool


class GuardrailProviderCostBody(BaseModel):
    provider: str
    enabled: bool


class GuardrailPriceImportBody(BaseModel):
    usd_cny: str | None = None


class GuardrailResumeBody(BaseModel):
    incident_id: str = Field(min_length=1)
    note: str = Field(min_length=1)


class GrowthCorrectBody(BaseModel):
    """纠正请求：必须带界面读到的 revision，旧界面不能静默覆盖新状态。"""

    expected_revision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=200)
    replacement: str | None = Field(default=None, max_length=400)


class ForgetBody(BaseModel):
    """删除原文请求：只处理某个通道内被点名的消息。

    `channel_key` 必填：消息 id 是局部标识，缺了通道语义就没有可核对的删除范围，
    陈旧/跨通道 id 会被误删别人的内容。
    """

    channel_key: str = Field(default="", max_length=200)
    message_ids: list[str] = Field(default_factory=list)


def _make_require_auth(deps: WebDeps, *, require_owner: bool = False):
    """构造 Bearer token 鉴权依赖。

    未配置 admin_token 时仅放行回环客户端（本机访问），非回环一律 401，
    防止面板在 0.0.0.0 / 局域网下无鉴权暴露。
    """
    async def require_auth(request: Request) -> None:
        admin_token = deps.settings.admin_token
        if require_owner and not admin_token:
            raise HTTPException(status_code=401, detail="请配置主人面板 Bearer Token")
        if panel_authorized(request.scope, admin_token):
            return
        if not admin_token:
            raise HTTPException(status_code=401, detail='未授权：未配置 admin_token，仅允许本机访问')
        raise HTTPException(status_code=401, detail='未授权：请提供正确的 Bearer Token')

    return require_auth


def _candidate_payload(
    item: PersonaCandidate, review: CandidateReview | None
) -> dict:
    """候选条目 + 该条的评审摘要（无记录时为 ``None``）。

    ``review`` 的字段固定为 ``id/candidate_id/verdict/reason/failure_kind/created_at``：
    这里刻意排除 ``content``（候选条目本身已有内容），列表与详情共用同一形状。
    历史候选没有评审记录时是 ``None``——「未记录」不等于通过，前端必须按缺失渲染。
    """
    payload = item.model_dump(mode="json")
    payload["review"] = (
        None
        if review is None
        else review.model_dump(mode="json", exclude={"content"})
    )
    return payload


def create_api_router(deps: WebDeps) -> APIRouter:
    """创建管理面板路由（API + 静态页）。"""
    require_auth = _make_require_auth(deps)

    router = APIRouter()
    # 内层 /api 子路由：统一挂 Bearer 鉴权依赖
    api = APIRouter(prefix="/api", dependencies=[Depends(require_auth)])

    @api.get('/companion/devices', dependencies=[Depends(_make_require_auth(deps, require_owner=True))])
    async def list_companion_devices(response: Response) -> dict:
        from botheart.identity.companion import CompanionDevices

        response.headers['Cache-Control'] = 'no-store'
        return {'devices': await CompanionDevices(deps.db).list_devices()}

    @api.delete('/companion/devices/{device_id}', dependencies=[Depends(_make_require_auth(deps, require_owner=True))])
    async def revoke_companion_device(device_id: str, response: Response) -> dict:
        from botheart.identity.companion import CompanionDevices

        if not await CompanionDevices(deps.db).revoke_device(device_id):
            raise HTTPException(status_code=404, detail='设备不存在或已撤销')
        response.headers['Cache-Control'] = 'no-store'
        return {'ok': True}


    def guards() -> GuardrailService:
        service = getattr(deps, "guardrails", None)
        if service is None:
            service = get_guardrails(deps.settings.data_dir)
            deps.guardrails = service
        return service

    @api.get("/guardrails")
    async def get_guardrails_status() -> dict:
        result = guards().snapshot()
        result["block_pro"] = deps.settings.llm_block_pro
        result["auto_pricing"] = _auto_pricing_report(deps)
        return result

    @api.put("/guardrails/cost")
    async def put_guardrail_cost(body: GuardrailCostBody) -> dict:
        try:
            guards().set_cost_enabled(body.enabled)
        except GuardrailBlocked as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if deps.guardrail_recover_fn is not None and not guards().is_paused():
            await deps.guardrail_recover_fn()
        return await get_guardrails_status()

    @api.put("/guardrails/provider-cost")
    async def put_guardrail_provider_cost(body: GuardrailProviderCostBody) -> dict:
        try:
            guards().set_provider_cost_enabled(body.provider, body.enabled)
        except GuardrailBlocked as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if deps.guardrail_recover_fn is not None and not guards().is_paused():
            await deps.guardrail_recover_fn()
        return await get_guardrails_status()

    @api.put("/guardrails/prices")
    async def put_guardrail_prices(body: GuardrailPricesBody) -> dict:
        try:
            guards().set_prices(body.prices)
        except GuardrailBlocked as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if deps.guardrail_recover_fn is not None and not guards().is_paused():
            await deps.guardrail_recover_fn()
        return await get_guardrails_status()

    @api.post("/guardrails/prices/preview")
    async def preview_guardrail_prices(body: GuardrailPriceImportBody) -> dict:
        from botheart.guardrails.auto_pricing import collect_targets
        from botheart.guardrails.pricing import fetch_prices
        import httpx
        groups = collect_targets(deps.settings)
        prices, warnings = [], []
        for provider, models in groups.items():
            try:
                rows, notes = await fetch_prices(provider, models, body.usd_cny)
                # 仅官方来源行标记为自动条目；无来源的导入行保持人工语义，避免保存时被校验拒绝。
                for row in rows:
                    if row.get("source_url") in _OFFICIAL_SOURCES:
                        row.setdefault("auto", True)
                prices.extend(rows)
                warnings.extend(notes)
            except (ValueError, httpx.HTTPError) as exc:
                warnings.append(provider + "：" + str(exc))
        # 预览合并保留人工报价与其他供应商，管理员明确保存后才改变门禁。
        imported = {(p["provider"], p["model"], p["operation"]) for p in prices}
        preserved = [p for p in guards().snapshot()["prices"]
            if (p["provider"], p["model"], p["operation"]) not in imported]
        return {"prices": preserved + prices, "imported": len(prices), "imported_keys": list(imported), "warnings": warnings}

    @api.post("/guardrails/resume")
    async def resume_guardrails(body: GuardrailResumeBody) -> dict:
        if not body.note.strip():
            raise HTTPException(status_code=422, detail="请填写人工处理说明")
        try:
            guards().resume(body.incident_id, body.note.strip(), "web-admin")
        except GuardrailBlocked as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if deps.guardrail_recover_fn is not None:
            await deps.guardrail_recover_fn()
        return await get_guardrails_status()
    # ------------------------------------------------------------ 状态

    _status_data_cache: dict[str, Any] = {"ts": 0.0, "data": None}
    _status_data_lock = asyncio.Lock()

    @api.get("/status")
    async def get_status() -> dict:
        """运行状态总览。"""
        llm = deps.llm
        services: dict[str, Any] = {
            "llm": {
                "mock": bool(llm.mock) if llm is not None else False,
                "model": deps.settings.llm_chat_model,
                "base_url": llm.base_url if llm is not None else deps.settings.llm_base_url,
                "usage": llm.usage_snapshot() if llm is not None else {},
            },
            "napcat": {"connected": False, "ws_url": deps.settings.napcat_ws_url},
            "qdrant": {"available": False},
            "sandbox": {
                "enabled": deps.settings.sandbox_enabled,
                "available": bool(getattr(deps.sandbox, "available", False)),
                "backend": getattr(deps.sandbox, "backend_name", getattr(deps.settings, "sandbox_backend", "docker")),
                "unavailable_reason": getattr(deps.sandbox, "unavailable_reason", ""),
            },
            "initiator": {"enabled": deps.settings.initiator_enabled},
        }
        if deps.sandbox is not None:
            services["sandbox"]["usage"] = deps.sandbox.usage_snapshot()
        status: dict[str, Any] = {"services": services, "version": VERSION, "persona_name": ""}
        # 模型自检结果（启动后台探测；未完成时为 None）
        from botheart.core.model_probe import LAST_REPORT as _models_report

        status["models"] = _models_report
        # 数据体积（防膨胀告警，2 秒短缓存 + 单飞锁避免冷启动/过期瞬间并发惊群全表 COUNT(*)）
        try:
            now_mono = time.monotonic()
            cached_data = _status_data_cache["data"]
            if cached_data is not None and (now_mono - _status_data_cache["ts"]) < 2.0:
                status["data"] = dict(cached_data)
            else:
                async with _status_data_lock:
                    now_mono = time.monotonic()
                    cached_data = _status_data_cache["data"]
                    if cached_data is not None and (now_mono - _status_data_cache["ts"]) < 2.0:
                        status["data"] = dict(cached_data)
                    else:
                        raw_db_path = getattr(deps.db, "path", "") or ""
                        db_path = (
                            Path(raw_db_path)
                            if raw_db_path and str(raw_db_path) != ":memory:"
                            else Path(deps.settings.data_dir) / "botheart.db"
                        )
                        db_size_mb = round(db_path.stat().st_size / 1048576, 2) if db_path.exists() else 0.0
                        archived = await deps.db.query_one(
                            "SELECT COUNT(*) AS c FROM messages WHERE archived=1"
                        )
                        memory_count = await deps.db.query_one("SELECT COUNT(*) AS c FROM memories")
                        fresh_data = {
                            "db_size_mb": db_size_mb,
                            "archived_messages": int(archived["c"]) if archived else 0,
                            "memories": int(memory_count["c"]) if memory_count else 0,
                        }
                        _status_data_cache["ts"] = time.monotonic()
                        _status_data_cache["data"] = fresh_data
                        status["data"] = dict(fresh_data)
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
                    services["napcat"]["bot_id"] = str(getattr(qq, "bot_id", "") or "")
                    services["napcat"]["bot_name"] = str(getattr(qq, "bot_name", "") or "")
            except Exception:
                log.exception("读取 QQ 适配器状态失败")
            # 全部已注册适配器的连接态（新平台只读这里；napcat 字段保持原结构）
            try:
                adapters_status: dict[str, dict[str, Any]] = {}
                for name, adapter in deps.adapters.by_platform().items():
                    connected = bool(getattr(adapter, "connected", False))
                    state = getattr(adapter, "state", None)
                    adapters_status[name] = {
                        "connected": connected,
                        "state": str(state) if state else ("connected" if connected else "disconnected"),
                    }
                services["adapters"] = adapters_status
            except Exception:
                log.exception("读取适配器状态失败")
        # 向量库可用性（记忆存储内部的向量库）
        vector = getattr(deps.memory, "vector", None) if deps.memory is not None else None
        if vector is not None:
            services["qdrant"]["available"] = bool(getattr(vector, "available", False))
        # 主程序注入的 status_fn 可覆盖 / 补充服务状态
        live_llm = services['llm'].copy()
        if deps.status_fn is not None:
            try:
                _deep_merge(status, deps.status_fn())
            except Exception:
                log.exception("status_fn 调用失败")
        status['services']['llm'].update(live_llm)
        status["guardrails"] = await get_guardrails_status()
        status["auto_pricing"] = _auto_pricing_report(deps)
        return status

    @api.post('/history/compaction/recovery', dependencies=[Depends(_make_require_auth(deps, require_owner=True))])
    async def recover_compaction(body: CompactionRecoveryBody) -> dict:
        if deps.orchestrator is None:
            raise HTTPException(status_code=503, detail='编排器不可用')
        if body.expected_blocked is not None and body.preview_token is None:
            raise HTTPException(status_code=409, detail='阻塞状态需重新预览')
        try:
            result = await deps.orchestrator.compaction_recovery(body.channel_key, preview_token=body.preview_token)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except GuardrailBlocked:
            raise
        except Exception as exc:
            log.warning('手动压缩恢复失败', exc_info=True)
            detail = '压缩模型鉴权失败' if getattr(exc, 'status_code', None) == 401 else '压缩请求失败，已保留原文'
            raise HTTPException(status_code=502, detail=detail) from exc
        if body.preview_token is not None and not result['archived']:
            raise HTTPException(status_code=409, detail='当前配置和历史未取得压缩进展，已保留原文')
        return result

    @api.get("/story")
    async def get_story_facts() -> dict[str, int]:
        """世界画面的真实事实；只聚合可观察记录，不计算亲密度或感情分数。"""
        row = await deps.db.query_one(
            "SELECT "
            "(SELECT COUNT(*) FROM memories WHERE status='active') AS memoryCount, "
            "(SELECT COUNT(*) FROM channels) AS sessionCount, "
            "(SELECT COUNT(*) FROM persons) AS personCount, "
            "(SELECT COUNT(DISTINCT date(ts, 'unixepoch', 'localtime')) FROM messages "
            " WHERE archived=0 AND role='user') AS activeDays, "
            "(SELECT COUNT(*) FROM memories WHERE status='active' AND supersedes_id<>'') AS correctionCount"
        ) or {}
        preference_count = 0
        profiles = await deps.db.query("SELECT profile_json FROM person_profiles")
        for profile_row in profiles:
            profile = loads_json(profile_row.get("profile_json"), default={}) or {}
            preferences = profile.get("preferences", []) if isinstance(profile, dict) else []
            if isinstance(preferences, list):
                preference_count += len(preferences)
        return {
            "memoryCount": int(row.get("memoryCount") or 0),
            "sessionCount": int(row.get("sessionCount") or 0),
            "personCount": int(row.get("personCount") or 0),
            "activeDays": int(row.get("activeDays") or 0),
            "preferenceCount": preference_count,
            "correctionCount": int(row.get("correctionCount") or 0),
        }

    # ------------------------------------------------------------ 人设

    @api.get("/persona", response_model=PersonaCard)
    async def get_persona() -> PersonaCard:
        """读取当前人设卡。"""
        if deps.persona is None:
            raise HTTPException(status_code=503, detail="人设模块未就绪")
        return deps.persona.get()

    @api.put("/persona", response_model=PersonaCard)
    async def put_persona(card: PersonaCard) -> PersonaCard:
        """部分更新人设卡并广播变更事件。

        面板是部分字段更新：只应用载荷里**显式提供**的字段（`model_fields_set`），
        未提供的字段沿用当前卡，避免把未发送的字段清空。

        `principles` 是人格根基：本接口忽略载荷对它的任何修改（显式带不同值也保持
        当前值并告警），根基只能由人工直接编辑人设文件。
        """
        if deps.persona is None:
            raise HTTPException(status_code=503, detail="人设模块未就绪")
        from botheart.agent.persona_revisions import persona_file_lock

        async with persona_file_lock(deps.persona.path):
            current = deps.persona.get()
            provided = card.model_fields_set
            if "principles" in provided and card.principles != current.principles:
                log.warning("忽略面板对人格根基 principles 的修改请求")
            merged = current.model_copy(
                update={name: getattr(card, name) for name in provided if name != "principles"}
            )
            await deps.persona.save(merged)
            if deps.db is not None:
                try:
                    await persona_revisions().record_applied(merged, author="admin", note="面板直接编辑")
                except Exception:
                    log.exception("记录人设修订失败")
        if deps.bus is not None:
            try:
                await deps.bus.emit(EVENT_PERSONA_CHANGED, merged)
            except Exception:
                log.exception("广播人设变更事件失败")
        log.info("人设已通过 Web 面板更新")
        return merged

    def persona_revisions() -> PersonaRevisionService:
        if deps.persona is None or deps.db is None:
            raise HTTPException(status_code=503, detail="人设模块未就绪")
        return PersonaRevisionService(deps.db, deps.persona)

    @api.get("/persona/revisions")
    async def list_persona_revisions(
        status: Literal["", "pending", "approved", "rejected", "archived"] = "",
        limit: int = Query(20, ge=1, le=100),
    ) -> dict:
        """人设修订记录（完整 YAML、作者、状态），最新在前。"""
        return {"items": await persona_revisions().list(status=status, limit=limit)}

    @api.post("/persona/revisions")
    async def propose_persona_revision(body: PersonaRevisionBody) -> dict:
        """提议一版人设：只登记为 pending，人设文件不变，须人工批准。"""
        try:
            row = await persona_revisions().propose(
                content=body.content, author=body.author, note=body.note
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"item": row}

    @api.post("/persona/revisions/{revision_id}/decide")
    async def decide_persona_revision(revision_id: str, body: PersonaRevisionDecisionBody) -> dict:
        """人工批准（落盘并广播）或否决一份人设修订。"""
        try:
            row = await persona_revisions().decide(
                revision_id,
                status=body.status,
                note=body.note,
                expected_revision=body.expected_revision,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"修订不存在：{revision_id}") from exc
        except PersonaRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if row["status"] == "approved" and deps.bus is not None:
            try:
                await deps.bus.emit(EVENT_PERSONA_CHANGED, deps.persona.get())
            except Exception:
                log.exception("广播人设变更事件失败")
        return {"item": row}

    # ------------------------------------------------------------ 成长记录

    def growth_service():
        service = getattr(deps, "growth", None)
        if service is None:
            raise HTTPException(status_code=503, detail="成长模块未就绪")
        return service

    @api.get("/growth")
    async def list_growth(
        status: Literal["", "candidate", "active", "retired"] = "",
        person_id: str = "",
        cursor: str = "",
        limit: int = Query(20, ge=1),
    ) -> dict:
        """成长条目分页列表（管理端）。

        只给条目本身与证据**条数**：证据原文只在单条详情里出现。列表按
        `created_at, id` 稳定倒序，游标翻页不重复、不遗漏；limit 超过 100 按 100 截断。
        """
        try:
            items, next_cursor = await growth_service().list_items(
                status=status, person_id=person_id, cursor=cursor, limit=limit
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        counts = await growth_service().evidence_counts([item.id for item in items])
        payload = []
        for item in items:
            row = item.model_dump(mode="json")
            bucket = counts.get(item.id, {"support": 0, "counter": 0})
            row["evidence_count"] = bucket["support"]
            row["counter_count"] = bucket["counter"]
            payload.append(row)
        return {"items": payload, "next_cursor": next_cursor}

    @api.get("/growth/{item_id}")
    async def get_growth(item_id: str) -> dict:
        """单条详情：状态、适用关系、revision、证据（原文/来源时间）与变更事件。

        该路由整体挂在 Bearer 鉴权下，未认证请求在进入这里之前就被拒绝（401），
        因此证据原文不会流到未授权方；它也不会出现在对话/提示词里。
        """
        try:
            result = await growth_service().detail(item_id)
        except GrowthItemNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        result["item"] = result["item"].model_dump(mode="json")
        return result

    @api.post("/growth/{item_id}/correct")
    async def correct_growth(item_id: str, body: GrowthCorrectBody) -> dict:
        """用户纠正：把条目显式退役，可附一条待检验的替代认识（candidate）。"""
        try:
            item = await growth_service().correct(
                item_id,
                body.expected_revision,
                reason=body.reason,
                replacement=body.replacement,
            )
        except GrowthItemNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except GrowthRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        log.info("成长条目已由管理端纠正: %s", item_id)
        return {"item": item.model_dump(mode="json")}

    # ------------------------------------------------------------ 阅读

    def reading_service() -> ReadingService:
        """取阅读服务；启动时未开启阅读则不装配，面板明确回 503。"""
        service = getattr(deps, "reading", None)
        if service is None:
            raise HTTPException(status_code=503, detail="阅读服务未启用")
        return service

    async def _candidate_transition(
        action: str, candidate_id: str, body: ReadingTransitionBody
    ) -> dict:
        """候选迁移的统一异常映射：不存在 404、旧 revision 409、非法迁移 422。"""
        method = getattr(reading_service(), action)
        try:
            item = await method(
                candidate_id,
                expected_revision=body.expected_revision,
                reason=body.reason,
            )
        except CandidateNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except CandidateRevisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except CandidateTransitionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"item": item.model_dump(mode="json")}

    @api.get("/reading/catalog")
    async def list_reading_catalog(kind: str = "", tag: str = "", risk: str = "") -> dict:
        """书目列表：组内任一命中、组间同时满足；空参数不约束。"""
        works = filter_catalog(
            reading_service().catalog,
            kinds=(kind,) if kind else (),
            tags=(tag,) if tag else (),
            risks=(risk,) if risk else (),
        )
        return {"works": [work.model_dump(mode="json") for work in works]}

    @api.post("/reading/plan")
    async def plan_reading(body: ReadingPlanBody) -> dict:
        """让模型按缺口挑一份读书计划；目录外 id 或违反选书规则 → 422。"""
        service = reading_service()
        try:
            if body.limit is None:
                works = await service.plan(gaps=body.gaps)
            else:
                works = await service.plan(gaps=body.gaps, limit=body.limit)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"works": [work.model_dump(mode="json") for work in works]}

    @api.post("/reading/propose")
    async def propose_reading(body: ReadingProposeBody) -> dict:
        """生成候选（进入 observing，需人工采纳）；门禁拒绝与解析失败只记事件、不报错。"""
        try:
            items = await reading_service().propose(
                gaps=body.gaps or None,
                work_ids=body.work_ids or None,
                limit=body.limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        log.info("阅读候选生成: 新增=%d", len(items))
        return {"items": [item.model_dump(mode="json") for item in items]}

    @api.post("/reading/propose_tensions")
    async def propose_reading_tensions(body: ReadingProposeBody) -> dict:
        """从张力卡归纳候选（进入 observing，需人工采纳）；失败只记事件、不报错。"""
        try:
            items = await reading_service().propose_from_tensions(
                gaps=body.gaps or None,
                work_ids=body.work_ids or None,
                limit=body.limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        log.info("阅读张力候选生成: 新增=%d", len(items))
        return {"items": [item.model_dump(mode="json") for item in items]}

    @api.post("/reading/works/{work_id}/ingest")
    async def ingest_reading(work_id: str, body: ReadingIngestBody) -> dict:
        """原文入库：逐段抽取作品卡/观点卡/张力卡，返回实际写入的 id。"""
        try:
            result = await reading_service().ingest(work_id, body.passages, segment_ids=body.segment_ids)
        except KeyError as exc:
            # 目录是只读文件，work_id 不在目录里属于「找不到」，不是服务端故障
            raise HTTPException(status_code=404, detail=f"书目不存在：{work_id}") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        log.info(
            "阅读入库: work=%s 观点=%d 张力=%d 失败段=%d",
            work_id,
            len(result["viewpoint_ids"]),
            len(result["tension_ids"]),
            result["failed"],
        )
        return result

    @api.post("/reading/works/{work_id}/ingest-local")
    async def ingest_local_reading(work_id: str) -> dict:
        """从用户自备原文目录导入：只读 ``<data_dir>/reading/<work_id>/*.txt``。

        路径不从请求里取，作品 id 只作为单段目录名使用。只有书目 ``text`` 为
        ``user_provided`` 的作品可以导入；``summary_only`` / ``public_domain`` 在读目录、
        调模型之前就 422。目录不存在、没有 ``.txt`` 或内容全空 → 404；
        作品 id/路径/编码/大小非法 → 422。返回形状与 ``/ingest`` 相同，另含
        ``passages``（段落数）与 ``sources``（来源文件名，不回显全文）。
        """
        try:
            result = await reading_service().ingest_local(work_id)
        except KeyError as exc:
            # 目录是只读文件，work_id 不在目录里属于「找不到」，不是服务端故障
            raise HTTPException(status_code=404, detail=f"书目不存在：{work_id}") from exc
        except LocalSourceNotFound as exc:
            # 没有可导入的原文与「书目不存在」同属找不到资源；它必须排在基类之前
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LocalSourceError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ValueError as exc:
            # 使用策略标签不允许本地导入
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        log.info(
            "阅读本地导入: work=%s 文件=%d 段落=%d 观点=%d 失败段=%d",
            work_id,
            len(result["sources"]),
            result["passages"],
            len(result["viewpoint_ids"]),
            result["failed"],
        )
        return result

    @api.get("/reading/works/{work_id}")
    async def get_reading_work(work_id: str) -> dict:
        """单部作品的阅读档案：作品行、笔记、观点、张力与关联事件（未入库 404）。

        事件只含真正挂在这部作品上的行（入库的 ``failed``/``truncated`` 等）：
        提案门禁拒绝（``gate_rejected``）、提案/选书失败（``propose_failed``/
        ``plan_failed``）这类全局事件不带 ``work_id``，不在本接口里，
        用 ``GET /reading/events`` 查。
        """
        store = reading_service().store
        work = await store.get_work(work_id)
        if work is None:
            raise HTTPException(status_code=404, detail=f"书目未入库：{work_id}")
        return {
            "work": work,
            "note": await store.get_note(work_id) or {},
            "viewpoints": await store.list_viewpoints(work_id),
            "tensions": await store.list_tensions(work_id),
            "events": await store.events(work_id=work_id, limit=50),
        }

    @api.get("/reading/events")
    async def list_reading_events(
        candidate_id: str = "",
        work_id: str = "",
        limit: int = Query(PAGE_DEFAULT, ge=1),
    ) -> dict:
        """阅读事件流：按候选/作品过滤，两个条件同时给出时取交集。

        都不给时返回全局最近事件：``gate_rejected`` / ``propose_failed`` 这类
        不挂在具体作品或候选上的事件只在这里看得到。``limit`` 超过单页上限时
        按 ``MAX_PAGE_ITEMS`` 截断，不报错。返回顺序为发生顺序（旧→新）。
        """
        items = await reading_service().store.events(
            candidate_id=candidate_id,
            work_id=work_id,
            limit=min(limit, MAX_PAGE_ITEMS),
        )
        return {"items": items}

    @api.get("/reading/materials")
    async def get_reading_materials(limit: int = Query(20, ge=1)) -> dict:
        """最近生成的材料包（只读）：覆盖率与簇摘要；文件不存在时 404。"""
        import json as _json
        from pathlib import Path as _Path

        path = _Path(deps.settings.data_dir) / "reading-full-round1" / "MATERIALS.json"
        if not path.exists():
            raise HTTPException(status_code=404, detail="还没有生成材料包")
        payload = _json.loads(path.read_text(encoding="utf-8"))
        clusters = payload.get("clusters", [])[:limit]
        return {
            "coverage": payload.get("coverage", {}),
            "meta": payload.get("meta", {}),
            "clusters": [
                {
                    "label": item.get("label", ""),
                    "thesis": item.get("thesis", ""),
                    "tension": item.get("tension", ""),
                    "size": item.get("size", 0),
                    "works": item.get("works", []),
                    "provenance": item.get("provenance", {}),
                    "members": item.get("members", [])[:50],
                }
                for item in clusters
            ],
        }

    @api.get("/reading/reflections")
    async def list_reading_reflections(
        status: str = "",
        decision: str = "",
        limit: int = Query(PAGE_DEFAULT, ge=1),
        offset: int = Query(0, ge=0),
    ) -> dict:
        """心的回应列表：问题、心的原话、人工决定，只读。

        decision 传 none 只看未决定的；传 adopt / reject / retire 只看对应决定。
        """
        store = reading_service().store
        rows = await store.list_reflections(
            limit=limit, status=status, offset=offset, decision=decision
        )
        return {"items": rows, "offset": offset}

    @api.get("/reading/self-summaries")
    async def list_self_summaries(limit: int = Query(20, ge=1)) -> dict:
        """心的自我总结列表（只读）。"""
        rows = await reading_service().store.list_self_summaries(limit=limit)
        return {"items": rows}

    @api.post("/reading/self-summaries")
    async def create_self_summary() -> dict:
        """让心用自己的话总结此前的回应。"""
        try:
            row = await reading_service().summarize_self()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"item": row}

    @api.post("/reading/self-summaries/{summary_id}/decide")
    async def decide_self_summary(summary_id: str, body: ReadingSummaryDecisionBody) -> dict:
        """人工确认自我总结：approved / rejected；确认也不自动进提示词。"""
        try:
            row = await reading_service().decide_self_summary(
                summary_id,
                status=body.status,
                note=body.note,
                expected_revision=body.expected_revision,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"总结不存在：{summary_id}") from exc
        except ReflectionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"item": row}

    @api.post("/reading/reflections/screen")
    async def screen_reading_reflections(body: ReadingScreenBody) -> dict:
        """筛争议：无争议的回应直接入库，有争议的返回给人工复核。"""
        result = await reading_service().screen_reflections(
            limit=body.limit, offset=body.offset, apply=body.apply
        )
        return {
            "adopted": result["adopted"],
            "scanned": result["scanned"],
            "controversial": [
                {
                    "id": row["id"],
                    "topic": row["topic"],
                    "answer": row["answer"],
                    "revision": row["revision"],
                }
                for row in result["controversial"]
            ],
        }

    @api.post("/reading/reflections/reanswer")
    async def reanswer_reading_reflections(body: ReadingReanswerBody) -> dict:
        """人格变更后重答：旧回答归档、决定清空，按当前人格根基重答。"""
        try:
            rows = await reading_service().reanswer_reflections(
                limit=body.limit, offset=body.offset, reason=body.reason
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ReflectionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "offset": body.offset,
            "count": len(rows),
            "failed": sum(1 for row in rows if row["status"] == "failed"),
            "items": rows,
        }

    @api.post("/reading/reflections/run-works")
    async def run_reading_reflections_by_work(body: ReadingWorkRunBody) -> dict:
        """逐本作品提问并让心先回答（同一部书只问一次）。"""
        try:
            rows = await reading_service().reflect_on_works(
                limit=body.limit, offset=body.offset, claims=body.claims
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"items": rows, "offset": body.offset, "count": len(rows)}

    @api.post("/reading/reflections/run")
    async def run_reading_reflections(body: ReadingRunBody) -> dict:
        """按材料包逐簇提问并让心先回答；由人随后复核。"""
        try:
            rows = await reading_service().reflect_on_materials(
                limit=body.limit, cluster_offset=body.offset
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"items": rows}

    @api.post("/reading/reflections")
    async def create_reading_reflection(body: ReadingReflectionBody) -> dict:
        """登记一个开放问题（不生成回答）。"""
        try:
            row = await reading_service().ask_reflection(
                topic=body.topic, question=body.question, context=body.context
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"item": row}

    @api.post("/reading/reflections/{reflection_id}/answer")
    async def answer_reading_reflection(reflection_id: str) -> dict:
        """请心回应：一次模型调用；失败也落库并回 200 附 error。"""
        try:
            row = await reading_service().answer_reflection(reflection_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"问题不存在：{reflection_id}") from exc
        return {"item": row}

    @api.post("/reading/reflections/{reflection_id}/decide")
    async def decide_reading_reflection(reflection_id: str, body: ReadingDecisionBody) -> dict:
        """人工决定：adopt / reject / defer，需带 revision。"""
        try:
            row = await reading_service().decide_reflection(
                reflection_id,
                decision=body.decision,
                reason=body.reason,
                expected_revision=body.expected_revision,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"问题不存在：{reflection_id}") from exc
        except ReflectionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"item": row}

    @api.get("/reading/candidates")
    async def list_reading_candidates(
        status: str = "",
        cursor: str = "",
        limit: int = Query(PAGE_DEFAULT, ge=1),
    ) -> dict:
        """候选倾向列表：可按状态筛选，按创建时间倒序的游标分页。

        排序键是不可变的 `(created_at, id)`，翻页中途采纳/拒绝不会造成重复或遗漏。
        游标只含 `(created_at, id)`，与 `status` 正交（换状态仍从游标处继续）。
        `limit` 与成长侧同族约定一致：超过单页上限按 `MAX_PAGE_ITEMS` 截断，不报错。
        坏游标 400（不静默从头开始），未知 `status` 仍 422。只有 ``InvalidCursorError``
        转 400：库中读出坏行（状态/字段非法）是数据或代码故障，必须以 500 暴露，
        不能伪装成「客户端给错了游标」。
        """
        if status and status not in {item.value for item in CandidateStatus}:
            raise HTTPException(status_code=422, detail=f"未知的候选状态：{status}")
        store = reading_service().store
        try:
            items, next_cursor = await store.list_candidates_page(
                status=status or None,
                cursor=cursor or None,
                limit=min(limit, MAX_PAGE_ITEMS),
            )
        except InvalidCursorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # 一页候选的评审记录一次批量取回：逐条再查是 N+1，翻页越大越慢
        reviews = await store.reviews_for_candidates([item.id for item in items])
        return {
            "items": [
                _candidate_payload(item, reviews.get(item.id)) for item in items
            ],
            "next_cursor": next_cursor,
        }

    @api.get("/reading/candidates/{candidate_id}")
    async def get_reading_candidate(candidate_id: str) -> dict:
        """单条候选的完整档案：条目、来源观点、来源作品、事件与人格根基（不存在 404）。

        证据按候选里记录的 id 逐条回库读**真实行**，不用候选文本补位：库里已经没有的
        id 分别进 ``missing_viewpoints`` / ``missing_works``，接口仍回 200（引用失效
        是数据事实，不是服务端故障）。``works`` 是被引观点所属作品的去重并集（并上
        候选 ``support_works`` 里已不产生观点的作品，避免悬空引用被静默吞掉）。
        ``principles`` 是当前人格卡根基段的副本，只读，不回写人格。
        """
        store = reading_service().store
        candidate = await store.get_candidate(candidate_id)
        if candidate is None:
            raise HTTPException(status_code=404, detail=f"候选不存在：{candidate_id}")

        viewpoints = await store.get_viewpoints(candidate.support_viewpoints)
        found = {row["id"] for row in viewpoints}
        missing_viewpoints = [
            viewpoint_id
            for viewpoint_id in dict.fromkeys(candidate.support_viewpoints)
            if viewpoint_id not in found
        ]

        works: list[dict] = []
        missing_works: list[str] = []
        cited = [row["work_id"] for row in viewpoints] + list(candidate.support_works)
        for work_id in dict.fromkeys(cited):
            work = await store.get_work(work_id)
            if work is None:
                missing_works.append(work_id)
            else:
                works.append(work)

        persona = deps.persona
        principles = list(persona.get().principles) if persona is not None else []

        reviews = await store.reviews_for_candidates([candidate_id])
        evidence = await store.resolve_evidence(candidate.support_viewpoints)
        return {
            "item": _candidate_payload(candidate, reviews.get(candidate_id)),
            "viewpoints": viewpoints,
            "evidence": evidence["items"],
            "evidence_counts": evidence["counts"],
            "works": works,
            "events": await store.events(candidate_id=candidate_id, limit=50),
            "principles": principles,
            "missing_viewpoints": missing_viewpoints,
            "missing_works": missing_works,
        }

    @api.get("/reading/reviews")
    async def list_reading_reviews(
        verdict: str = "",
        cursor: str = "",
        limit: int = Query(PAGE_DEFAULT, ge=1),
    ) -> dict:
        """评审记录（模型意见）分页：按创建时间倒序的游标分页，只读。

        ``verdict`` 取 ``allow`` / ``review`` / ``reject``，未知值 422（与候选 ``status``
        同一口径）；``review`` 里既有模型自己说不确定的记录，也有执行失败的记录，
        二者靠 ``failure_kind`` 区分（空串＝模型真实结论）。
        语义拒绝记录没有 ``candidate_id``（不建立候选），照常出现在列表里且不可采纳。
        坏游标 400，``limit`` 超上限按 ``MAX_PAGE_ITEMS`` 截断；阅读服务未启用 503。
        """
        if verdict and verdict not in {item.value for item in ReviewVerdict}:
            raise HTTPException(status_code=422, detail=f"未知的评审结论：{verdict}")
        try:
            items, next_cursor = await reading_service().store.reviews_page(
                verdict=verdict or None,
                cursor=cursor or None,
                limit=min(limit, MAX_PAGE_ITEMS),
            )
        except InvalidCursorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "items": [item.model_dump(mode="json") for item in items],
            "next_cursor": next_cursor,
        }

    @api.post("/reading/candidates/{candidate_id}/adopt")
    async def adopt_reading_candidate(
        candidate_id: str, body: ReadingTransitionBody
    ) -> dict:
        """人工采纳：采纳后才进入提示词注入。"""
        result = await _candidate_transition("adopt", candidate_id, body)
        log.info("阅读候选已采纳: %s", candidate_id)
        return result

    @api.post("/reading/candidates/{candidate_id}/reject")
    async def reject_reading_candidate(
        candidate_id: str, body: ReadingTransitionBody
    ) -> dict:
        """人工拒绝：保留记录与理由，不进入注入。"""
        result = await _candidate_transition("reject", candidate_id, body)
        log.info("阅读候选已拒绝: %s", candidate_id)
        return result

    @api.post("/reading/candidates/{candidate_id}/retire")
    async def retire_reading_candidate(
        candidate_id: str, body: ReadingTransitionBody
    ) -> dict:
        """人工撤回：采纳过的倾向停止注入，理由留档。"""
        result = await _candidate_transition("retire", candidate_id, body)
        log.info("阅读候选已撤回: %s", candidate_id)
        return result

    # ------------------------------------------------------------ 设置

    settings_lock = asyncio.Lock()
    profiles_lock = asyncio.Lock()
    pending_restart: dict[str, Any] = {}

    @api.get("/settings")
    async def get_settings() -> dict:
        """读取当前可编辑配置（敏感字段打码）。"""
        return _settings_snapshot(deps, pending_restart)

    @api.put("/settings")
    async def put_settings(body: SettingsUpdate) -> dict:
        """校验并保存部分配置，返回各配置的生效方式。"""
        return await save_settings(body.model_dump(exclude_none=True))

    async def save_settings(updates: dict, *, pricing_reason: str = "settings_change") -> dict:
        async with settings_lock:
            # Validate the entire patch before either dotenv file changes.
            block_pro = updates.get("llm_block_pro", deps.settings.llm_block_pro)
            for key in ("llm_chat_model", "llm_think_model", "llm_embed_model", "vision_model", "asr_model"):
                if key in updates:
                    try:
                        guards().check_model(updates[key], block_pro=block_pro)
                    except GuardrailBlocked as exc:
                        raise HTTPException(status_code=422, detail=str(exc)) from exc

            qq = updates.get("napcat_qq")
            if qq is not None:
                qq = qq.strip()
                if qq and not (qq.isascii() and qq.isdigit()):
                    raise HTTPException(status_code=422, detail="免扫码 QQ 号只能是数字")

            validated = deps.settings.model_copy()
            changed: dict[str, Any] = {}
            env: dict[str, str] = {}
            for key, value in updates.items():
                if key not in _EDITABLE_KEYS:
                    continue
                if pricing_reason == "settings_change" and key in _MASKED_KEYS and value in (_MASK_API_KEY, _MASK_TOKEN):
                    continue
                if key == "admin_token":
                    value = value.strip()
                    if len(value) < 16:
                        raise HTTPException(status_code=422, detail="面板令牌至少需要 16 个字符")
                _env_quote(_env_value_str(value))
                try:
                    setattr(validated, key, value)
                except ValidationError as exc:
                    raise HTTPException(
                        status_code=422,
                        detail=f"配置项 {key} 取值非法：{exc.errors()[0].get('msg', str(exc))}",
                    ) from exc
                changed[key] = getattr(validated, key)
                env[_EDITABLE_KEYS[key]] = _env_value_str(changed[key])

            # Keep these small file writes and the in-process update in one cancellation-free section.
            # Separate Compose and application dotenv files cannot be replaced atomically together.
            if qq is not None:
                old_napcat = NAPCAT_ENV_PATH.read_bytes() if NAPCAT_ENV_PATH.exists() else None
                _env_write(NAPCAT_ENV_PATH, {"NAPCAT_QQ": qq})
            if env:
                try:
                    _env_write(ENV_PATH, env)
                except OSError:
                    if qq is not None:
                        try:
                            if old_napcat is None:
                                NAPCAT_ENV_PATH.unlink(missing_ok=True)
                            else:
                                NAPCAT_ENV_PATH.write_bytes(old_napcat)
                        except OSError:
                            log.exception("恢复 NapCat 配置失败")
                    raise
                for key, value in changed.items():
                    if key in _RESTART_SETTINGS:
                        pending_restart[key] = value
                    else:
                        setattr(deps.settings, key, value)
                log.info("Web 面板更新配置: %s", ", ".join(changed))

            if deps.initiator is not None and any(key.startswith("initiator_") for key in changed):
                deps.initiator.kick()
            if "owner_binding" in changed and deps.identity is not None:
                await deps.identity.reconcile_owners(deps.settings.owner_bindings())
            if any(key.startswith("llm_") for key in changed):
                try:
                    deps.llm.reconfigure(
                        base_url=deps.settings.llm_base_url,
                        api_key=deps.settings.llm_api_key,
                        mock=deps.settings.llm_mock or not deps.settings.llm_api_key,
                    )
                    log.info("LLM 客户端已热更新")
                except Exception as exc:
                    log.exception("LLM 热更新失败")
                    detail = "配置已保存，但 LLM 客户端热更新失败；请检查服务端日志并重试保存，或重启服务。"
                    if pricing_reason == "profile_apply":
                        detail = "档案配置已保存，但 LLM 客户端热更新失败；请检查服务端日志并重新应用，或重启服务。"
                    raise HTTPException(status_code=500, detail=detail) from exc

            reconnect_keys = {"napcat_ws_url", "napcat_token"} & changed.keys()
            qqbot_keys = {key for key in changed if key.startswith("qqbot_")}
            failed_live = set()
            if reconnect_keys:
                napcat = deps.adapters.get(Platform.QQ) if deps.adapters else None
                if napcat is not None and hasattr(napcat, "reconnect"):
                    try:
                        await napcat.reconnect()
                    except Exception:
                        log.exception("NapCat 热重连失败（容器重启后生效）")
                        failed_live.update(reconnect_keys)
            if qqbot_keys:
                qqbot = deps.adapters.get(Platform.QQBOT) if deps.adapters else None
                if qqbot is not None and hasattr(qqbot, "reload"):
                    try:
                        await qqbot.reload()
                    except Exception:
                        log.exception("QQ 官方 bot 热重载失败（重启后生效）")
                        failed_live.update(qqbot_keys)
            if _AUTO_PRICING_KEYS & changed.keys():
                await _refresh_auto_pricing(deps, reason=pricing_reason)

            result = _settings_snapshot(deps, pending_restart)
            result["_effects"].update(dict.fromkeys(failed_live, "restart"))
            return result

    @api.get("/settings/llm_models")
    async def list_llm_models(
        base_url: str = "",
        x_api_key: str = Header(default="", alias="X-Api-Key"),
    ) -> dict:
        """代理拉取供应商模型列表（GET {base_url}/models）。

        参数缺省时回退到当前已保存的 base_url / api_key。
        api_key 仅接受 X-Api-Key 请求头（禁止进 URL Query，避免落访问日志/代理缓存）。
        返回 {ok, models, message}，供设置页自动更新模型候选。
        """
        saved_url = (deps.settings.llm_base_url or "").strip()
        custom_url = (base_url or "").strip()
        url = custom_url or saved_url
        if not url:
            return {"ok": False, "models": [], "message": "未填写接口地址"}
        # 安全：自定义外部探测地址时禁止附带已保存的 llm_api_key，并禁止探测本机/内网回环地址
        same_origin = bool(saved_url and url.rstrip("/").lower() == saved_url.rstrip("/").lower())
        if custom_url and not same_origin:
            key = (x_api_key or "").strip()
            ok, models, message = await _fetch_llm_models(url, key, allow_loopback=False)
        else:
            key = (x_api_key or deps.settings.llm_api_key or "").strip()
            ok, models, message = await _fetch_llm_models(url, key, allow_loopback=True)
        return {"ok": ok, "models": models, "message": message}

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

    # ------------------------------------------------------------ LLM 配置档案

    @api.get("/llm_profiles")
    async def list_llm_profiles() -> dict:
        """档案列表（api_key 打码，不回传明文）。"""
        profiles = await asyncio.to_thread(_profiles_read, deps)
        return {"profiles": [_profile_masked(p) for p in profiles]}

    @api.put("/llm_profiles/{name}")
    async def put_llm_profile(name: str, body: LLMProfile) -> dict:
        """保存/更新档案（同名覆盖）；api_key 为打码占位值时保留该档案原 key。"""
        name = name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="档案名不能为空")
        for key in ("llm_chat_model", "llm_think_model", "llm_embed_model"):
            try:
                guards().check_model(getattr(body, key, ""), block_pro=deps.settings.llm_block_pro)
            except GuardrailBlocked as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        async with profiles_lock:
            profiles = await asyncio.to_thread(_profiles_read, deps)
            existing = next((p for p in profiles if p["name"] == name), None)
            record: dict[str, str] = {"name": name}
            for key in _LLM_PROFILE_FIELDS:
                value = getattr(body, key)
                if key == "llm_api_key" and value == _MASK_API_KEY:
                    value = (existing or {}).get(key, "")
                record[key] = value
            profiles = [p for p in profiles if p["name"] != name] + [record]
            await asyncio.to_thread(_profiles_write, deps, profiles)
        log.info("LLM 档案已保存: %s", name)
        return {"ok": True, "profile": _profile_masked(record)}

    @api.delete("/llm_profiles/{name}")
    async def delete_llm_profile(name: str) -> dict:
        """删除档案；不存在返回 404。"""
        async with profiles_lock:
            profiles = await asyncio.to_thread(_profiles_read, deps)
            remaining = [p for p in profiles if p["name"] != name]
            if len(remaining) == len(profiles):
                raise HTTPException(status_code=404, detail=f"档案不存在: {name}")
            await asyncio.to_thread(_profiles_write, deps, remaining)
        log.info("LLM 档案已删除: %s", name)
        return {"ok": True}

    @api.post("/llm_profiles/{name}/apply")
    async def apply_llm_profile(name: str) -> dict:
        """应用档案：llm_* 写入 .env 并热更新 LLM 客户端（与设置保存同路径，即时生效）。"""
        profiles = await asyncio.to_thread(_profiles_read, deps)
        profile = next((p for p in profiles if p["name"] == name), None)
        if profile is None:
            raise HTTPException(status_code=404, detail=f"档案不存在: {name}")
        if not profile.get("llm_api_key"):
            raise HTTPException(status_code=400, detail="档案缺少 API Key，无法应用")
        updated = await save_settings(
            {key: profile.get(key, "") for key in _LLM_PROFILE_FIELDS}, pricing_reason="profile_apply",
        )
        updated.pop("_effects")
        log.info("已应用 LLM 档案: %s", name)
        return {"ok": True, "applied": name, "settings": updated}

    # ------------------------------------------------------------ QQ 账号形象

    @api.get("/qq/account")
    async def get_qq_account() -> dict:
        """读取当前 QQ 登录态（QQ 号/昵称/连接状态），供账号形象卡显示。"""
        if deps.adapters is None:
            raise HTTPException(status_code=503, detail="适配器未就绪")
        qq = deps.adapters.get(Platform.QQ)
        if qq is None:
            raise HTTPException(status_code=503, detail="QQ 适配器未注册")
        return {
            "connected": bool(getattr(qq, "connected", False)),
            "bot_id": str(getattr(qq, "bot_id", "") or ""),
            "bot_name": str(getattr(qq, "bot_name", "") or ""),
        }

    @api.put("/qq/account")
    async def put_qq_account(body: QQAccountUpdate) -> dict:
        """修改 QQ 账号形象（昵称/签名/在线状态/头像），逐项调用 OneBot API。"""
        if deps.adapters is None:
            raise HTTPException(status_code=503, detail="适配器未就绪")
        qq = deps.adapters.get(Platform.QQ)
        if qq is None:
            raise HTTPException(status_code=503, detail="QQ 适配器未注册")
        if not bool(getattr(qq, "connected", False)):
            raise HTTPException(status_code=409, detail="NapCat 未连接，无法修改账号形象")
        results: dict[str, bool] = {}
        if body.nickname:
            results["nickname"] = await qq.set_nickname(body.nickname.strip())
        if body.signature is not None:
            results["signature"] = await qq.set_signature(body.signature)
        if body.online_status is not None:
            results["online_status"] = await qq.set_online_status(body.online_status)
        if body.avatar:
            avatar_url = body.avatar.strip()
            if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in avatar_url):
                raise HTTPException(status_code=400, detail="头像链接包含非法控制字符")
            parsed_avatar = urlsplit(avatar_url)
            if parsed_avatar.username is not None or parsed_avatar.password is not None:
                raise HTTPException(status_code=400, detail="头像链接禁止包含凭据")
            ok_url, err_msg = await asyncio.to_thread(
                _validate_probe_url,
                avatar_url,
                allowed_schemes={"http", "https"},
                allow_loopback=False,
            )
            if not ok_url:
                raise HTTPException(status_code=400, detail=err_msg)
            results["avatar"] = await qq.set_avatar(avatar_url)
        if not results:
            raise HTTPException(status_code=400, detail="没有要修改的字段")
        return {"ok": all(results.values()), "results": results}

    # ------------------------------------------------------------ QQ 管理（会话聊天 + 申请处理）

    def _require_qq():
        """取已连接的 QQ 适配器与 OneBot 客户端；未就绪 503 / 未连接 409。"""
        if deps.adapters is None:
            raise HTTPException(status_code=503, detail="适配器未就绪")
        qq = deps.adapters.get(Platform.QQ)
        if qq is None:
            raise HTTPException(status_code=503, detail="QQ 适配器未注册")
        if not bool(getattr(qq, "connected", False)):
            raise HTTPException(status_code=409, detail="NapCat 未连接，QQ 管理不可用")
        client = getattr(qq, "client", None)
        if client is None:
            raise HTTPException(status_code=503, detail="QQ 客户端未就绪")
        return qq, client

    async def _call_or_502(client: Any, action: str, params: dict) -> Any:
        """调用 OneBot action；无响应/非 ok 抛 502，返回 data。"""
        resp = await client.call_action(action, params)
        if resp is None:
            raise HTTPException(status_code=502, detail=f"NapCat 无响应: {action}")
        if resp.get("status") != "ok":
            reason = resp.get("msg") or resp.get("wording") or f"retcode={resp.get('retcode')}"
            raise HTTPException(status_code=502, detail=f"NapCat 返回错误（{action}）：{reason}")
        return resp.get("data")

    async def _qq_chat_denied_map(chats: list[dict]) -> dict[str, bool]:
        """批量读会话权限：key=qq:{type}:{id}，存 "0" 才是允许，无记录/其他值都视为禁用。"""
        keys = list(dict.fromkeys(f"qq:{c['type']}:{c['id']}" for c in chats))
        if not keys:
            return {}
        allowed: set[str] = set()
        for start in range(0, len(keys), 500):
            batch = keys[start : start + 500]
            placeholders = ",".join("?" * len(batch))
            rows = await deps.db.query(
                f"SELECT key, value FROM kv WHERE key IN ({placeholders})",
                tuple(batch),
            )
            for row in rows:
                if row["value"] == "0":
                    allowed.add(row["key"])
        return {k: k not in allowed for k in keys}

    @api.get("/qq/chats")
    async def list_qq_chats() -> dict:
        """会话列表：好友 + 群。单侧超时降级为空列表（不整体 502）。"""
        qq, client = _require_qq()
        friends, groups = await asyncio.gather(
            client.call_action("get_friend_list"),
            client.call_action("get_group_list"),
        )
        chats: list[dict] = []
        for f in (((friends or {}).get("data")) or []):
            if not isinstance(f, dict):
                continue
            uid = str(f.get("user_id") or "")
            chats.append({"type": "private", "id": uid, "name": str(f.get("remark") or f.get("nickname") or uid)})
        for g in (((groups or {}).get("data")) or []):
            if not isinstance(g, dict):
                continue
            gid = str(g.get("group_id") or "")
            chats.append({
                "type": "group",
                "id": gid,
                "name": str(g.get("group_name") or gid),
                "member_count": g.get("member_count"),
            })
        denied = await _qq_chat_denied_map(chats)
        for c in chats:
            c["denied"] = denied[f"qq:{c['type']}:{c['id']}"]
        return {"chats": chats, "self_id": str(getattr(qq, "bot_id", "") or "")}

    @api.get("/qq/chats/{chat_type}/{chat_id}/permission")
    async def qq_chat_permission_get(chat_type: str, chat_id: str) -> dict:
        """单会话权限：存 "0" 才是允许，无记录/其他值都视为禁用（默认禁止）。"""
        if chat_type not in ("private", "group"):
            raise HTTPException(status_code=400, detail=f"未知会话类型: {chat_type}")
        key = f"qq:{chat_type}:{chat_id}"
        return {"denied": (await deps.db.kv_get(key)) != "0"}

    @api.put("/qq/chats/{chat_type}/{chat_id}/permission")
    async def qq_chat_permission_put(chat_type: str, chat_id: str, body: dict) -> dict:
        """设置单会话权限：body {"denied": bool} → kv 存 "1"/"0"。"""
        if chat_type not in ("private", "group"):
            raise HTTPException(status_code=400, detail=f"未知会话类型: {chat_type}")
        denied = body.get("denied")
        if not isinstance(denied, bool):
            raise HTTPException(status_code=422, detail="body 需要 {\"denied\": bool}")
        await deps.db.kv_set(f"qq:{chat_type}:{chat_id}", "1" if denied else "0")
        return {"ok": True, "denied": denied}

    @api.get("/qq/chats/{chat_type}/{chat_id}/history")
    async def qq_chat_history(chat_type: str, chat_id: str, before_seq: int = 0) -> dict:
        """聊天记录（返回顺序由 NapCat 决定，前端自行按 seq 排序）；before_seq 传最旧一条的 seq 向上翻页。"""
        qq, client = _require_qq()
        try:
            cid = int(chat_id)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"非法会话 id: {chat_id}")
        if chat_type == "group":
            action, params = "get_group_msg_history", {"group_id": cid}
        elif chat_type == "private":
            action, params = "get_friend_msg_history", {"user_id": cid}
        else:
            raise HTTPException(status_code=400, detail=f"未知会话类型: {chat_type}")
        if before_seq:
            params["message_seq"] = before_seq
        resp = await client.call_action(action, params)
        if resp is None:
            raise HTTPException(status_code=502, detail=f"NapCat 无响应: {action}")
        if resp.get("status") != "ok":
            reason = str(resp.get("msg") or resp.get("wording") or f"retcode={resp.get('retcode')}")
            # 从未聊过的会话：NapCat 报"消息…不存在"，按空历史处理而非报错
            if "不存在" in reason:
                return {"messages": []}
            raise HTTPException(status_code=502, detail=f"NapCat 返回错误（{action}）：{reason}")
        messages = ((resp.get("data")) or {}).get("messages") or []
        self_id = str(getattr(qq, "bot_id", "") or "")
        return {"messages": _normalize_history(messages, self_id)}

    @api.post("/qq/chats/{chat_type}/{chat_id}/send")
    async def qq_chat_send(chat_type: str, chat_id: str, body: QQSendBody) -> dict:
        """面板代发消息：文本 + 图片（base64）+ QQ 小黄脸，经 send_msg 直发（不过 BotHeart 回复管线）。"""
        _, client = _require_qq()
        text = body.text.strip()
        if not text and not body.images and not body.faces:
            raise HTTPException(status_code=400, detail="消息不能为空")
        if len(body.images) > 5:
            raise HTTPException(status_code=400, detail="一次最多发 5 张图片")
        if sum(len(b) for b in body.images) > 20_000_000:
            raise HTTPException(status_code=400, detail="图片总大小超限")
        try:
            cid = int(chat_id)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"非法会话 id: {chat_id}")
        segments: list[dict] = []
        for b64 in body.images:
            segments.append({"type": "image", "data": {"file": f"base64://{b64}"}})
        for face_id in body.faces:
            segments.append({"type": "face", "data": {"id": face_id}})
        if text:
            segments.append({"type": "text", "data": {"text": text}})
        if chat_type == "group":
            params = {"message_type": "group", "group_id": cid, "message": segments}
        elif chat_type == "private":
            params = {"message_type": "private", "user_id": cid, "message": segments}
        else:
            raise HTTPException(status_code=400, detail=f"未知会话类型: {chat_type}")
        data = await _call_or_502(client, "send_msg", params)
        return {"ok": True, "message_id": str((data or {}).get("message_id") or "")}

    @api.get("/qq/requests")
    async def list_qq_requests() -> dict:
        """好友/群申请列表：NapCat 系统消息 + 本地落库的申请事件合并。

        NapCat 4.18.x 不支持 get_friend_system_msg(1404) → 好友申请只能靠
        bot 在线期间 request 事件落库（qq_requests 表）覆盖；群申请两边都有时按 flag 去重。
        """
        _, client = _require_qq()
        friend_resp, group_resp = await asyncio.gather(
            client.call_action("get_friend_system_msg"),
            client.call_action("get_group_system_msg"),
        )
        friend_data = (friend_resp or {}).get("data")
        group_data = (group_resp or {}).get("data")
        requests = _normalize_system_msgs(friend_data, group_data)
        known = {r["flag"] for r in requests}
        try:
            rows = await deps.db.query(
                "SELECT * FROM qq_requests WHERE status='pending' ORDER BY req_time DESC"
            )
        except Exception:
            rows = []
            log.warning("读取本地申请记录失败", exc_info=True)
        for row in rows or []:
            flag = str(row["flag"])
            if flag in known:
                continue
            req: dict[str, Any] = {
                "kind": str(row["kind"] or "friend"),
                "flag": flag,
                "user_id": str(row["user_id"] or ""),
                "nickname": str(row["nickname"] or ""),
                "comment": str(row["comment"] or ""),
                "source": "事件落库",
                "time": row["req_time"] or 0,
                "handled": False,
            }
            if req["kind"] == "group":
                req["sub_type"] = str(row["sub_type"] or "add")
                req["group_id"] = str(row["group_id"] or "")
                req["group_name"] = ""
            requests.append(req)
        requests.sort(key=lambda r: r.get("time") or 0, reverse=True)
        return {"requests": requests}

    @api.post("/qq/requests/handle")
    async def handle_qq_request(body: QQRequestHandleBody) -> dict:
        """处理申请：好友 set_friend_add_request / 群 set_group_add_request。"""
        _, client = _require_qq()
        if not body.flag:
            raise HTTPException(status_code=400, detail="缺少申请 flag")
        if body.kind == "friend":
            params: dict[str, Any] = {"flag": body.flag, "approve": body.approve}
            if body.approve and body.remark:
                params["remark"] = body.remark
            await _call_or_502(client, "set_friend_add_request", params)
        elif body.kind == "group":
            params = {
                "flag": body.flag,
                "sub_type": body.sub_type or "add",
                "approve": body.approve,
            }
            if not body.approve and body.reason:
                params["reason"] = body.reason
            await _call_or_502(client, "set_group_add_request", params)
        else:
            raise HTTPException(status_code=400, detail=f"未知申请类型: {body.kind}")
        log.info("面板处理 QQ 申请: kind=%s approve=%s", body.kind, body.approve)
        try:
            note = body.remark or body.reason or ""
            await deps.db.execute(
                "UPDATE qq_requests SET status='handled', note=? WHERE flag=? AND status='pending'",
                (note, body.flag),
            )
        except Exception:
            log.warning("申请状态标记失败: %s", body.flag, exc_info=True)
        return {"ok": True}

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
            except GuardrailBlocked:
                raise
            except Exception as exc:
                log.warning("测试对话插件分发失败（回退 LLM）: %s", exc, exc_info=True)
        # 2) 走 LLM
        if deps.orchestrator is None:
            return {"reply": "(未就绪)"}
        try:
            reply = await deps.orchestrator.handle_text(text)
            return {"reply": str(reply) if reply else ""}
        except GuardrailBlocked:
            raise
        except Exception as exc:
            from botheart.memory.experience import redact_secrets
            return {"reply": f"(调用失败：{redact_secrets(str(exc))})"}

    @api.post("/chat/stream")
    async def chat_stream(body: ChatTestBody):
        """流式测试对话（NDJSON）：首字即时输出，工具轮与核验修正自动同步到前端。"""
        text = body.text.strip()

        async def event_stream():
            def _line(payload: dict) -> str:
                return json.dumps(payload, ensure_ascii=False) + "\n"

            if not text:
                yield _line({"type": "done", "reply": "(请输入要测试的内容)"})
                return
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
                        yield _line({"type": "done", "reply": console.last_texts[-1]})
                        return
                    if consumed:
                        yield _line({"type": "done", "reply": "(命令已执行，无文本回复)"})
                        return
                except GuardrailBlocked as exc:
                    yield _line({"type": "error", "detail": str(exc)})
                    return
                except Exception as exc:
                    log.warning("流式测试对话插件分发失败（回退 LLM）: %s", exc, exc_info=True)
            if deps.orchestrator is None:
                yield _line({"type": "done", "reply": "(未就绪)"})
                return

            queue: asyncio.Queue[dict | None] = asyncio.Queue(maxsize=256)

            async def _on_chunk(kind: str, content: str) -> None:
                if kind == "preview":
                    # 工具轮及审核前预览映射为 delta，保障 Web 测试台首字即时输出（R5-03）
                    await queue.put({"type": "delta", "text": content})
                    return
                if kind in ("commit", "commit_tool"):
                    # 内部断流持久化提交标记无需向 Web 客户端重复推送正文
                    return
                await queue.put({"type": kind, "text": content})

            async def _producer() -> None:
                cancelled = False
                try:
                    reply = await deps.orchestrator.handle_text(text, on_chunk=_on_chunk)
                    await queue.put({"type": "done", "reply": str(reply) if reply else ""})
                except asyncio.CancelledError:
                    cancelled = True
                    raise
                except GuardrailBlocked as exc:
                    await queue.put({"type": "error", "detail": str(exc)})
                except Exception as exc:
                    from botheart.memory.experience import redact_secrets
                    await queue.put({"type": "error", "detail": f"调用失败：{redact_secrets(str(exc))}"})
                finally:
                    if not cancelled:
                        await queue.put(None)

            task = asyncio.create_task(_producer())
            try:
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=20.0)
                    except asyncio.TimeoutError:
                        yield _line({"type": "ping"})
                        continue
                    if item is None:
                        break
                    yield _line(item)
            finally:
                if not task.done():
                    task.cancel()
                    while not queue.empty():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            queue.get_nowait()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task

        return StreamingResponse(
            event_stream(),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @api.get("/evolution")
    async def get_evolution() -> dict:
        """查看心的自我演变状态与近期人话里程碑。"""
        from botheart.agent.evolution import SelfEvolution
        if deps.db is None:
            return {"fluency": {}, "growth": {}, "recent_milestones": [], "felt": ""}
        evo = SelfEvolution(deps.db)
        summary = await evo.status_summary()
        summary["felt"] = await evo.felt_context()
        return summary

    @api.post("/evolution/milestones")
    async def add_evolution_milestone(body: EvolutionMilestoneBody) -> dict:
        """记录一条人话版自我升级/成长里程碑，供心在聊天中自然感知自己的变化。"""
        from botheart.agent.evolution import SelfEvolution
        if deps.db is None:
            raise HTTPException(503, "数据库未就绪")
        evo = SelfEvolution(deps.db)
        try:
            item = await evo.add_milestone(body.summary, category=body.category, source="owner")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        orch = getattr(deps.orchestrator, "_ctx", None)
        real_orch = getattr(orch, "orchestrator", None) if orch is not None else deps.orchestrator
        if getattr(real_orch, "evolution", None) is not None:
            real_orch.evolution.invalidate_cache()
        return item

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
        """流式导出一致的 SQLite 快照，结束标记用于识别截断。"""
        ordered = {
            'persons': '', 'bindings': '', 'memories': 'created_at', 'person_profiles': '',
            'channels': '', 'messages': 'ts', 'experiences': 'occurred_at',
            'experience_sources': 'experience_id,message_id', 'growth_items': 'created_at,id',
            'growth_evidence': 'added_at,item_id,experience_id', 'growth_events': 'id',
            'growth_reflections': 'created_at,id', 'growth_progress': 'updated_at,experience_id',
            'reading_works': 'id', 'reading_work_notes': 'work_id', 'reading_viewpoints': 'created_at,rowid',
            'reading_tensions': 'created_at,id', 'reading_candidates': 'created_at,id', 'reading_events': 'id',
            'reading_reviews': 'created_at,id', 'reading_ingest_segments': 'work_id,segment_id',
            'reading_ingested_chunks': 'work_id,text_hash', 'kv': '',
        }
        excluded = {'companion_pairings', 'companion_devices', 'companion_attachments', 'identity_link_requests'}

        async def chunks():
            async with deps.db.snapshot() as reader:
                async with reader.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name") as cursor:
                    present = {row['name'] async for row in cursor if not row['name'].startswith('sqlite_')}
                present -= excluded
                header = {'exported_at': datetime.now().isoformat(), 'version': VERSION}
                yield json.dumps(header, ensure_ascii=False)[:-1]
                for table in [name for name in ordered if name in present] + sorted(present - ordered.keys()):
                    key = 'profiles' if table == 'person_profiles' else table
                    yield ',' + json.dumps(key) + ':['
                    quoted_table = '"' + table.replace('"', '""') + '"'
                    ordering = ordered.get(table)
                    query = f'SELECT * FROM {quoted_table}' + (f' ORDER BY {ordering}' if ordering else '')
                    async with reader.execute(query) as cursor:
                        separator = ''
                        while rows := await cursor.fetchmany(500):
                            yield separator + ','.join(json.dumps(dict(row), ensure_ascii=False) for row in rows)
                            separator = ','
                    yield ']'
                yield ',"complete":true}'

        return StreamingResponse(chunks(), media_type='application/json', headers={
            'Content-Disposition': 'attachment; filename="botheart-backup.json"', 'Cache-Control': 'no-store',
        })

    @api.get('/export/sqlite', dependencies=[Depends(_make_require_auth(deps, require_owner=True))])
    async def export_database() -> Response:
        """导出含业务数据的 SQLite 快照（剔除伴侣凭据、配对码与身份关联请求表）。"""
        import aiosqlite

        directory = Path(deps.settings.data_dir)
        with NamedTemporaryFile(dir=directory, prefix='export-', suffix='.sqlite3', delete=False) as staged:
            target = Path(staged.name)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        try:
            await deps.db.copy_snapshot(target)
            sensitive_tables = ('companion_pairings', 'companion_devices', 'identity_link_requests')
            async with aiosqlite.connect(target, isolation_level=None) as conn:
                async with conn.execute("SELECT name FROM sqlite_master WHERE type='table'") as cur:
                    existing = {row[0] async for row in cur}
                await conn.execute('BEGIN')
                for tbl in sensitive_tables:
                    if tbl in existing:
                        await conn.execute(f'DELETE FROM "{tbl}"')
                await conn.execute('COMMIT')
                await conn.execute('VACUUM')
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return FileResponse(target, media_type='application/vnd.sqlite3', filename='botheart.sqlite3',
                            headers={'Cache-Control': 'no-store'},
                            background=BackgroundTask(target.unlink, missing_ok=True))

    @api.post('/backup', dependencies=[Depends(_make_require_auth(deps, require_owner=True))])
    async def save_database_backup() -> dict:
        """Create or replace the latest on-demand SQLite backup on the server."""
        target = await deps.db.backup_manual(Path(deps.settings.data_dir) / 'backups')
        return {'file': target.name}

    @api.delete("/memories/{memory_id}")
    async def delete_memory(memory_id: str) -> dict:
        """删除一条记忆（同步删除向量）。"""
        if deps.memory is None:
            raise HTTPException(status_code=503, detail="记忆模块未就绪")
        await deps.memory.delete(memory_id)
        return {"ok": True}

    @api.post("/memories/{memory_id}/restore", dependencies=[Depends(_make_require_auth(deps, require_owner=True))])
    async def restore_memory(memory_id: str) -> dict:
        """恢复归档记忆，保留内容、重要性和来源。"""
        if deps.memory is None:
            raise HTTPException(status_code=503, detail="记忆模块未就绪")
        if not await deps.memory.restore(memory_id):
            if await deps.memory.get(memory_id) is None:
                raise HTTPException(status_code=404, detail="记忆不存在")
            raise HTTPException(status_code=409, detail="只能恢复已归档的记忆")
        return {"ok": True}

    async def withdraw_messages(body: ForgetBody, *, retain: bool) -> dict:
        """Withdraw scoped messages and their derived evidence."""
        channel_key = (body.channel_key or "").strip()
        ids = [m for m in dict.fromkeys(body.message_ids or []) if m]
        if not channel_key or not ids:
            raise HTTPException(status_code=422, detail="需要 channel_key 与至少一个 message_id")
        if deps.memory is None:
            raise HTTPException(status_code=503, detail="记忆模块未就绪")

        async with deps.db.transaction():
            placeholders = ",".join("?" for _ in ids)
            rows = await deps.db.query(
                f"SELECT id,role,content,sender_id,sender_name,segments_json,ts,platform_msg_id,"
                f"recalled_at,plugin_derived,origin FROM messages WHERE channel_key=? AND id IN ({placeholders})",
                (channel_key, *ids),
            )
            scoped = [row['id'] for row in rows]
            att_ids: list[str] = []
            if scoped:
                s_ph = ",".join("?" for _ in scoped)
                att_rows = await deps.db.query(
                    f"SELECT id FROM companion_attachments WHERE message_id IN ({s_ph})",
                    tuple(scoped),
                )
                att_ids = [str(r["id"]) for r in att_rows if r.get("id")]
            deleted_at = time.time()
            await deps.db.execute_many(
                'INSERT INTO message_trash(id,channel_key,role,sender_id,platform_msg_id,deleted_at,recalled_at,snapshot) '
                'VALUES (?,?,?,?,?,?,?,?)',
                [(row['id'], channel_key, row['role'], row['sender_id'], row['platform_msg_id'] or '', deleted_at,
                  row['recalled_at'] or 0, json.dumps(row, ensure_ascii=False) if retain else None) for row in rows],
            )
            purged = 0 if retain else await deps.db.execute_mod(
                f'UPDATE message_trash SET snapshot=NULL WHERE channel_key=? AND snapshot IS NOT NULL '
                f'AND id IN ({placeholders})', (channel_key, *ids),
            )
            memory_ids = await _memory_ids_by_source_messages(deps.db, scoped) if scoped else []
            if scoped:
                # 同步失效本通道的累积压缩摘要记忆与压缩尝试来源，防止已删消息借 compaction 记忆复活
                comp_rows = await deps.db.query(
                    "SELECT id FROM memories WHERE source_type='compaction' AND source_channel=?",
                    (channel_key,),
                )
                for row in comp_rows:
                    mid = row["id"]
                    if mid not in memory_ids:
                        memory_ids.append(mid)
                await deps.db.execute(
                    "DELETE FROM compaction_attempt_sources WHERE channel_key=?",
                    (channel_key,),
                )
                # 同步清理压缩尝试指纹，防止删除无关消息后指纹残留却无来源标记导致恢复受阻（P1-LIFE-1）
                await deps.db.execute(
                    "DELETE FROM memory_generation_attempts WHERE kind='compaction' AND scope=?",
                    (channel_key,),
                )
                await invalidate_approvals_for_messages(deps.db, channel_key, scoped)
            memory_count = await deps.memory.delete_rows(memory_ids)
            store = deps.experience or ExperienceStore(deps.db)
            experience_ids = await store.forget_messages(scoped) if scoped else []
            await forget_continuity(deps.db, channel_key, scoped, experience_ids)
            await deps.db.execute_many(
                'INSERT OR IGNORE INTO pending_growth_retirements VALUES (?)',
                [(experience_id,) for experience_id in experience_ids],
            )

        if att_ids:
            try:
                await asyncio.to_thread(_unlink_attachment_blobs, deps.db, att_ids)
            except Exception:
                log.warning('伴侣附件磁盘原件清理失败: %s', channel_key, exc_info=True)
        retired = []
        if deps.growth is not None and experience_ids:
            try:
                retired = await drain_growth_retirements(deps.db, deps.growth, ids=experience_ids)
            except Exception:
                log.exception('成长条目待后台清理')
        if memory_ids:
            try:
                await deps.memory.drain_vector_deletions(ids=memory_ids)
            except Exception:
                log.exception('记忆向量待后台清理')

        log.info(
            "删除原文（%s）：消息 %d、记忆 %d、经历 %d、成长条目 %d",
            channel_key,
            len(scoped) + purged,
            memory_count,
            len(experience_ids),
            len(retired),
        )
        return {
            "messages": len(scoped) + purged,
            "memories": memory_count,
            "experiences": len(experience_ids),
            "growth_items": len(retired),
        }

    @api.post('/forget')
    async def forget_messages(body: ForgetBody) -> dict:
        return await withdraw_messages(body, retain=False)

    @api.post("/message-trash", dependencies=[Depends(_make_require_auth(deps, require_owner=True))])
    async def trash_messages(body: ForgetBody) -> dict:
        return await withdraw_messages(body, retain=True)

    @api.get("/message-trash", dependencies=[Depends(_make_require_auth(deps, require_owner=True))])
    async def list_trashed_messages(
        channel_key: str, offset: int | None = None,
        before_deleted_at: float | None = None, before_id: str | None = None,
    ) -> dict:
        """以删除时间和 ID 分页，保留旧客户端的 offset 参数。"""
        condition = "channel_key=? AND snapshot IS NOT NULL"
        params: list[str | float] = [channel_key]
        if before_deleted_at is not None or before_id is not None:
            if before_deleted_at is None or not math.isfinite(before_deleted_at) or not before_id or offset is not None:
                raise HTTPException(
                    status_code=422, detail="需要有效的 before_deleted_at 与 before_id，且不能同时使用 offset",
                )
            condition += " AND (deleted_at < ? OR (deleted_at = ? AND id > ?))"
            params.extend((before_deleted_at, before_deleted_at, before_id))
        rows = await deps.db.query(
            f"SELECT id,snapshot,deleted_at,recalled_at FROM message_trash WHERE {condition} "
            "ORDER BY deleted_at DESC,id ASC LIMIT 51 OFFSET ?",
            (*params, max(0, offset or 0)),
        )
        items = []
        for row in rows[:50]:
            item = loads_json(row["snapshot"])
            items.append({"id": item["id"], "role": item["role"], "content": item["content"],
                          "sender_name": item["sender_name"], "ts": item["ts"], "deleted_at": row["deleted_at"],
                          "recalled_at": row["recalled_at"], "segments": _normalize_segments(loads_json(item["segments_json"] or "[]"))})
        has_more = len(rows) > 50
        next_cursor = None
        if has_more:
            last = rows[49]
            next_cursor = {"before_deleted_at": last["deleted_at"], "before_id": last["id"]}
        return {"items": items, "has_more": has_more, "next_cursor": next_cursor, "can_manage": True}

    @api.post("/message-trash/restore", dependencies=[Depends(_make_require_auth(deps, require_owner=True))])
    async def restore_trashed_messages(body: ForgetBody) -> dict:
        channel_key = body.channel_key.strip()
        ids = list(dict.fromkeys(m for m in body.message_ids if m))
        if not channel_key or not ids:
            raise HTTPException(status_code=422, detail="需要 channel_key 与至少一个 message_id")
        marks = ",".join("?" for _ in ids)
        async with deps.db.transaction():
            rows = await deps.db.query(
                f"SELECT id,snapshot,recalled_at FROM message_trash WHERE channel_key=? "
                f"AND snapshot IS NOT NULL AND id IN ({marks})", (channel_key, *ids),
            )
            for row in rows:
                msg = loads_json(row["snapshot"])
                await deps.db.execute(
                    "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,"
                    "platform_msg_id,recalled_at,archived,experience_skip,restored_at,plugin_derived,inbound_phase,origin) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,1,1,?,?,'done',?)",
                    (row["id"], channel_key, msg["role"], msg["content"], msg["sender_id"], msg["sender_name"],
                     msg["segments_json"], msg["ts"], msg["platform_msg_id"], row["recalled_at"],
                     time.time(), msg["plugin_derived"], msg.get("origin", "")),
                )
                await deps.db.execute("DELETE FROM message_trash WHERE id=?", (row["id"],))
        return {"messages": len(rows)}

    # ------------------------------------------------------------ QQ 官方 bot

    @api.get("/qqbot/status")
    async def qqbot_status() -> dict:
        """QQ 官方 bot 连接状态（面板 QQ 接入页读取）。

        state：disabled / connecting / online / fatal（4914/4915 等终态，原因见
        last_error）/ error。适配器未注册时如实报 error，不伪装成 disabled。
        """
        s = deps.settings
        status: dict[str, Any] = {
            "enabled": bool(getattr(s, "qqbot_enabled", False)),
            "configured": bool(getattr(s, "qqbot_app_id", "") and getattr(s, "qqbot_app_secret", "")),
            "state": "error",
            "connected": False,
            "bot_id": "",
            "bot_name": "",
            "last_error": "QQ 官方 bot 适配器未注册",
            "passive_window_s": int(getattr(s, "qqbot_passive_window_s", 0) or 0),
        }
        adapter = deps.adapters.get(Platform.QQBOT) if deps.adapters else None
        if adapter is not None:
            status.update(
                state=str(getattr(adapter, "state", "") or "error"),
                connected=bool(getattr(adapter, "connected", False)),
                bot_id=str(getattr(adapter, "bot_id", "") or ""),
                bot_name=str(getattr(adapter, "bot_name", "") or ""),
                last_error=str(getattr(adapter, "last_error", "") or ""),
            )
        return status

    @api.post("/qqbot/reload")
    async def qqbot_reload() -> dict:
        """按最新配置重建 QQ 官方 bot 的客户端与网关（等价 adapter.reload()）。"""
        adapter = deps.adapters.get(Platform.QQBOT) if deps.adapters else None
        if adapter is None or not hasattr(adapter, "reload"):
            raise HTTPException(status_code=503, detail="QQ 官方 bot 适配器未注册")
        try:
            await adapter.reload()
        except Exception as exc:
            log.exception("QQ 官方 bot 重载失败")
            raise HTTPException(status_code=500, detail="重载失败，详情见服务端日志") from exc
        return {"ok": True}

    # ------------------------------------------------------------ 人物

    def _get_napcat_mgr():
        """获取 NapCat 管理器；未初始化（Docker 模式）时返回 None。"""
        mgr = deps.napcat_manager
        if mgr is None:
            return None
        try:
            # 触发惰性引用的 __getattr__，未初始化会抛 RuntimeError
            _ = mgr.status
            return mgr
        except RuntimeError:
            return None

    def _napcat_adapter_state() -> dict:
        """从 QQ 适配器读连接态（docker 独立容器模式的唯一状态源）。"""
        if deps.adapters is None:
            return {"connected": False, "bot_id": "", "bot_name": ""}
        try:
            qq = deps.adapters.get(Platform.QQ)
            if qq is None:
                return {"connected": False, "bot_id": "", "bot_name": ""}
            return {
                "connected": bool(getattr(qq, "connected", False)),
                "bot_id": str(getattr(qq, "bot_id", "") or ""),
                "bot_name": str(getattr(qq, "bot_name", "") or ""),
            }
        except Exception:
            return {"connected": False, "bot_id": "", "bot_name": ""}

    @api.get("/napcat/status")
    async def napcat_status() -> dict:
        """NapCat 聚合状态（面板唯一状态源）。

        统一返回：mode / phase / running / pid / connected / login_info / error / status_text。
        phase 状态机：stopped → starting → connected → online（error 为异常分支）。
        docker 独立容器模式（manager 缺席）：从 QQ 适配器推导 phase。
        """
        mgr = _get_napcat_mgr()
        if mgr is None:
            ad = _napcat_adapter_state()
            phase = "online" if (ad["connected"] and ad["bot_id"]) else ("connected" if ad["connected"] else "stopped")
            text = {"online": f"已登录 {ad['bot_name']} ({ad['bot_id']})", "connected": "已连接，未登录", "stopped": "未连接"}[phase]
            return {
                "mode": "docker", "phase": phase,
                "running": ad["connected"], "pid": None,
                "connected": ad["connected"],
                "login_info": {"user_id": ad["bot_id"], "nickname": ad["bot_name"]} if ad["bot_id"] else None,
                "error": "", "status_text": f"容器托管：{text}",
            }
        mgr = deps.napcat_manager
        status = mgr.status
        phase = await mgr.get_phase()  # 内部已探测 WS 与登录信息
        return {
            "mode": mgr.mode,
            "phase": phase,
            "running": status.running,
            "pid": status.pid,
            "connected": status.connected,
            "login_info": status.login_info,
            "error": status.error,
            "status_text": await mgr.get_status_text(),
        }

    @api.post("/napcat/start")
    async def napcat_start() -> dict:
        """启动 NapCat 进程（native 模式）。"""
        mgr = _get_napcat_mgr()
        if mgr is None:
            raise HTTPException(status_code=400, detail="Docker 模式，请用 docker compose 管理")
        # 确保已安装
        if not await mgr.ensure_installed():
            return {"ok": False, "message": mgr.status.error or "安装失败"}
        ok = await mgr.start()
        return {"ok": ok, "pid": mgr.status.pid, "error": mgr.status.error}

    @api.post("/napcat/stop")
    async def napcat_stop() -> dict:
        """停止 NapCat 进程。"""
        mgr = _get_napcat_mgr()
        if mgr is None:
            raise HTTPException(status_code=400, detail="Docker 模式，请用 docker compose 管理")
        await mgr.stop()
        return {"ok": True}

    @api.post("/napcat/restart")
    async def napcat_restart() -> dict:
        """重启 NapCat 进程。"""
        mgr = _get_napcat_mgr()
        if mgr is None:
            raise HTTPException(status_code=400, detail="Docker 模式，请用 docker compose 管理")
        ok = await mgr.restart()
        return {"ok": ok, "error": mgr.status.error}

    @api.get("/napcat/friends")
    async def napcat_friends() -> list[dict]:
        """获取好友列表。"""
        mgr = _get_napcat_mgr()
        if mgr is None:
            raise HTTPException(status_code=400, detail="Docker 模式，请用 OneBot API")
        if not await mgr.check_health():
            raise HTTPException(status_code=503, detail="NapCat 未连接")
        friends = await mgr.get_friend_list()
        return friends

    @api.get("/napcat/groups")
    async def napcat_groups() -> list[dict]:
        """获取群列表。"""
        mgr = _get_napcat_mgr()
        if mgr is None:
            raise HTTPException(status_code=400, detail="Docker 模式，请用 OneBot API")
        if not await mgr.check_health():
            raise HTTPException(status_code=503, detail="NapCat 未连接")
        groups = await mgr.get_group_list()
        return groups

    @api.get("/napcat/qrcode")
    async def napcat_qrcode() -> dict:
        """获取 QQ 登录二维码。"""
        mgr = _get_napcat_mgr()
        if mgr is None:
            raise HTTPException(status_code=400, detail="Docker 模式，请用 NapCat WebUI")
        data = await mgr.get_qrcode()
        if data is None:
            raise HTTPException(status_code=503, detail="获取二维码失败，请确认 NapCat 已启动且 WebUI 可用")
        return data

    @api.get("/napcat/login_status")
    async def napcat_login_status() -> dict:
        """检查登录状态。"""
        mgr = _get_napcat_mgr()
        if mgr is None:
            raise HTTPException(status_code=400, detail="Docker 模式")
        status = await mgr.check_login_status()
        if status is None:
            raise HTTPException(status_code=503, detail="NapCat WebUI 不可用")
        return status

    @api.post("/napcat/refresh_qrcode")
    async def napcat_refresh_qrcode() -> dict:
        """刷新二维码。"""
        mgr = _get_napcat_mgr()
        if mgr is None:
            raise HTTPException(status_code=400, detail="Docker 模式")
        ok = await mgr.refresh_qrcode()
        return {"ok": ok}

    @api.get("/channels")
    async def list_channels() -> list[dict]:
        """会话通道列表（按最近活跃倒序，含消息数）——会话记录页用。"""
        rows = await deps.db.query(
            "SELECT c.key, c.platform, c.channel_type, c.channel_id, c.last_active, "
            '(SELECT COUNT(*) FROM messages m WHERE m.channel_key=c.key AND (m.archived=0 OR m.restored_at>0)) AS msg_count, '
            "CASE WHEN c.channel_type='private' THEN "
            "(SELECT COALESCE(NULLIF(p.name,''),b.name,'') FROM bindings b "
            "LEFT JOIN persons p ON p.id=b.person_id WHERE b.platform=c.platform AND b.external_id=c.channel_id) "
            "ELSE '' END AS name "
            "FROM channels c ORDER BY c.last_active DESC LIMIT 200"
        )
        keys = [str(r["key"]) for r in rows if r["platform"] != Platform.CONSOLE.value]
        kv_map: dict[str, str] = {}
        if keys:
            placeholders = ",".join("?" for _ in keys)
            kv_rows = await deps.db.query(f"SELECT key, value FROM kv WHERE key IN ({placeholders})", tuple(keys))
            kv_map = {str(kr["key"]): str(kr["value"]) for kr in kv_rows}
        out = []
        for r in rows:
            item = dict(r)
            # 与编排器闸门同一判据：console 不受控；其余 kv 未显式放行（"0"）即禁用
            item["denied"] = item["platform"] != Platform.CONSOLE.value and kv_map.get(item["key"]) != "0"
            out.append(item)
        return out

    @api.get("/channels/permission")
    async def channel_permission_get(key: str) -> dict:
        """查询任一平台会话是否被禁用（默认禁用）。"""
        return {"denied": (await deps.db.kv_get(_gated_channel_key(key))) != "0"}

    @api.put("/channels/permission")
    async def channel_permission_put(body: ChannelPermissionBody) -> dict:
        """放行/禁用任一平台会话（key 放 body，避免路径里含冒号）。"""
        await deps.db.kv_set(_gated_channel_key(body.key), "1" if body.denied else "0")
        return {"ok": True}

    @api.get("/messages")
    async def list_messages(channel_key: str, before_ts: float = 0.0, limit: int = 50,
                            before_id: str | None = None) -> dict:
        """按时间与消息 ID 倒序分页，旧时间游标仍使用严格时间边界。"""
        limit = max(1, min(limit, 200))
        condition = 'channel_key=? AND (archived=0 OR restored_at>0)'
        params: list = [channel_key]
        if before_id is not None:
            condition += ' AND (COALESCE(ts,0), id) < (?, ?)'
            params.extend((before_ts, before_id))
        elif before_ts > 0:
            condition += ' AND ts<?'
            params.append(before_ts)
        rows = await deps.db.query(
            'SELECT id,role,content,sender_name,COALESCE(ts,0) AS ts,segments_json,origin,restored_at FROM messages '
            f'WHERE {condition} ORDER BY COALESCE(ts,0) DESC, id DESC LIMIT ?', (*params, limit + 1),
        )
        items = []
        for r in rows[:limit]:
            item = dict(r)
            item.pop("segments_json", None)
            # 归一化 segments：面板渲染图片/表情等非文本段用
            try:
                raw_segs = loads_json(r.get("segments_json") or "[]")
            except Exception:
                raw_segs = []
            item["segments"] = _normalize_segments(raw_segs)
            items.append(item)
        return {'items': items, 'has_more': len(rows) > limit, 'can_manage': bool(deps.settings.admin_token)}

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
        profile_service = PersonProfile(deps.db)
        scopes = await deps.db.query(
            "SELECT person_id,channel_key FROM person_profile_versions GROUP BY person_id,channel_key"
        )
        self_profiles: dict[str, list[dict]] = {}
        for scope in scopes:
            try:
                record = await profile_service.get(scope["person_id"], scope["channel_key"])
            except ValueError:
                continue  # 来源失效的画像不再展示，也不回退到旧版本。
            if record is not None:
                self_profiles.setdefault(scope["person_id"], []).append(record)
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
            item["legacy_profile"] = {
                "summary": (prof["summary"] if prof else "") or "",
                "generated_at": float(prof["generated_at"] or 0) if prof else 0,
                "origin": "legacy_assistant",
            }
            authored = sorted(self_profiles.get(r["id"], []), key=lambda p: p["created_at"], reverse=True)
            item["profiles"] = authored
            latest = authored[0] if authored else None
            summary = "\n".join(
                label + "：" + entry["content"]
                for layer, label in (("facts", "明确事实"), ("judgments", "我的判断"), ("relationship_notes", "关系笔记"))
                for entry in (latest["profile"][layer] if latest else [])
            )
            item["profile"] = {
                "summary": summary,
                "generated_at": latest["created_at"] if latest else 0,
                "origin": "self_authored" if latest else "none",
                "channel_key": latest["channel_key"] if latest else "",
                "revision": latest["revision"] if latest else 0,
            }
            result.append(item)
        return result

    @api.post("/persons/{person_id}/profile/reflect")
    async def reflect_person_profile(person_id: str, body: PersonProfileReflectBody) -> dict:
        if await deps.db.query_one("SELECT id FROM persons WHERE id=?", (person_id,)) is None:
            raise HTTPException(status_code=404, detail="人物不存在")
        if deps.consolidator is None:
            raise HTTPException(status_code=503, detail="画像生成服务未装配")
        try:
            generated = await deps.consolidator.update_profiles(
                [person_id], channel_key=body.channel_key, strict=True
            )
            profile = await PersonProfile(deps.db).get(person_id, body.channel_key)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if profile is None:
            raise HTTPException(status_code=422, detail="没有生成可用画像，请检查原始记录及生成日志")
        return {"ok": True, "updated": bool(generated), "profile": profile}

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
        is_owner = int(deps.settings.matches_owner(body.platform.value, external_id))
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
    async def toggle_plugin(name: str, enabled: bool | None = None) -> dict:
        """切换插件，或显式设置启用状态以重试初始化。"""
        if deps.plugins is None:
            raise HTTPException(status_code=503, detail="插件模块未就绪")
        plugins = deps.plugins.list_plugins()
        target = next((p for p in plugins if p.get("name") == name), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"插件不存在: {name}")
        new_enabled = not bool(target.get("enabled", True)) if enabled is None else enabled
        try:
            await deps.plugins.set_enabled(name, new_enabled)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "name": name, "enabled": new_enabled}

    def _plugin_policy_target(name: str) -> dict:
        if deps.plugins is None:
            raise HTTPException(status_code=503, detail="插件模块未就绪")
        target = next((p for p in deps.plugins.list_plugins() if p["name"] == name), None)
        if target is None:
            raise HTTPException(status_code=404, detail="插件不存在")
        return target

    @api.put("/plugins/{name}/policy")
    async def set_plugin_default_policy(name: str, body: PluginDefaultPolicyBody) -> dict:
        _plugin_policy_target(name)
        await deps.plugins.session_policy.set_default(name, body.default_allowed)
        return _plugin_policy_target(name)

    @api.put("/plugins/{name}/sessions")
    async def set_plugin_session_policy(name: str, body: PluginSessionPolicyBody) -> dict:
        _plugin_policy_target(name)
        try:
            await deps.plugins.session_policy.set_override(name, body.channel_key, body.allowed)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _plugin_policy_target(name)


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
        ok = await deps.approval.decide(approval_id, action, 'web面板', defer=True)
        if not ok:
            raise HTTPException(status_code=404, detail=f"审批单 {approval_id} 不存在或已处理")
        return {"ok": True, "id": approval_id, "status": "approved" if action == "approve" else "rejected"}

    # ------------------------------------------------------------ 任务板

    async def _get_task_store() -> TaskStore:
        store = deps.tasks
        if not isinstance(store, TaskStore):
            store = TaskStore(deps.db, Path(deps.settings.data_dir) / "tasks" / "BOARD.md")
            deps.tasks = store
        await store.init()
        return store

    @api.get("/tasks")
    async def list_tasks(
        status: str = Query("", description="状态筛选，留空=全部"),
        assignee: str = Query("", description="按 person_id 筛选"),
        q: str = Query("", description="标题/描述/编号搜索"),
        include_cancelled: bool = Query(True),
        limit: int = Query(200, ge=1, le=1000),
    ) -> dict:
        store = await _get_task_store()
        tasks = await store.list_tasks(
            status=status or None,
            assignee_person_id=assignee or None,
            query_text=q,
            include_cancelled=include_cancelled,
            limit=limit,
        )
        return {"tasks": tasks, "stats": await store.stats()}

    @api.get("/tasks/template.md")
    async def get_task_template() -> Response:
        return Response(
            content=TEMPLATE_MD,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="TASKS_TEMPLATE.md"'},
        )

    @api.get("/tasks/board.md")
    async def get_task_board() -> Response:
        store = await _get_task_store()
        tasks = await store.list_tasks(limit=100000)
        return Response(
            content=render_board(tasks),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="BOARD.md"'},
        )

    @api.post("/tasks")
    async def create_task(body: TaskCreateBody) -> dict:
        store = await _get_task_store()
        due_ts, due_err = parse_due(body.due)
        if due_err:
            raise HTTPException(status_code=400, detail=due_err)
        try:
            task = await store.create(
                body.title,
                description=body.description,
                priority=body.priority,
                status=body.status,
                assignee=body.assignee,
                created_by="web",
                created_by_name="面板主人",
                source="Web 面板",
                source_channel="console:private:console",
                tags=body.tags,
                due_at=due_ts,
                external_url=body.external_url,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "task": task}

    @api.post("/tasks/import")
    async def import_tasks(body: TaskImportBody) -> dict:
        store = await _get_task_store()
        result = await store.import_markdown(body.markdown, "web", "面板主人")
        return {"ok": not result["errors"], **result}

    @api.patch("/tasks/{task_id}")
    async def update_task(task_id: str, body: TaskUpdateBody) -> dict:
        store = await _get_task_store()
        tid = normalize_task_id(task_id)
        task = await store.get(tid) if tid else None
        if task is None:
            raise HTTPException(status_code=404, detail=f"任务 {task_id} 不存在")
        data = body.model_dump(exclude_unset=True)
        target_status = None
        if "status" in data:
            target_status = normalize_status(str(data.pop("status") or ""), default="")
            if not target_status:
                raise HTTPException(status_code=400, detail="状态不能为空或未知")
            if target_status == STATUS_CLAIMED:
                if "assignee" in data:
                    raw_assignee = data["assignee"]
                    if not isinstance(raw_assignee, str) or not raw_assignee.strip():
                        raise HTTPException(status_code=400, detail="状态为已认领时必须填写认领人")
                    assignee_id, assignee_name = await store.resolve_assignee(raw_assignee)
                    if not (assignee_id or assignee_name):
                        raise HTTPException(status_code=400, detail="认领人无法解析")
                elif not (task["assignee_person_id"] or task["assignee_name"]):
                    raise HTTPException(status_code=400, detail="状态为已认领时必须填写认领人")
        if "due" in data:
            due_ts, due_err = parse_due(str(data.pop("due") or ""))
            if due_err:
                raise HTTPException(status_code=400, detail=due_err)
            data["due_at"] = due_ts
        if data:
            ok, msg = await store.update_fields(
                tid, data, "web", "面板主人", action="web", detail="面板编辑"
            )
            if not ok:
                raise HTTPException(status_code=400, detail=msg)
        if target_status is not None:
            ok, msg = await store.update_status(
                tid, target_status, "web", "面板主人", is_owner=True
            )
            if not ok:
                raise HTTPException(status_code=400, detail=msg)
        return {"ok": True, "task": await store.get(tid)}

    @api.delete("/tasks/{task_id}")
    async def delete_task(task_id: str) -> dict:
        store = await _get_task_store()
        tid = normalize_task_id(task_id)
        if not tid:
            raise HTTPException(status_code=404, detail=f"任务 {task_id} 不存在")
        ok, msg = await store.delete(tid, "web", "面板主人")
        if not ok:
            raise HTTPException(status_code=404, detail=msg)
        return {"ok": True}

    # ------------------------------------------------------------ 日志

    @api.get("/logs")
    async def get_logs(lines: int = Query(200, ge=1, le=2000)) -> dict:
        """读取 data/logs/botheart.log 尾部内容。"""
        log_path = Path(deps.settings.data_dir) / "logs" / "botheart.log"
        content = await asyncio.to_thread(_read_log_tail, log_path, lines)
        return {"lines": content}

    from botheart.web.extensions_routes import register_extension_routes

    register_extension_routes(router, api, deps, _make_require_auth(deps, require_owner=True))

    @api.get("/logs/chat")
    async def get_chat_logs(lines: int = Query(200, ge=1, le=2000)) -> dict:
        """读取 data/logs/chat.log 尾部内容（聊天记录）。"""
        log_path = Path(deps.settings.data_dir) / "logs" / "chat.log"
        content = await asyncio.to_thread(_read_log_tail, log_path, lines)
        return {"lines": content}

    # ------------------------------------------------------------ 静态页与版本化资源

    def _compute_release_id() -> str:
        import hashlib

        h = hashlib.sha256()
        for rel in (
            "index.html",
            "style.css",
            "navigation.js",
            "app.js",
            "panel-extensions.js",
            "core/host.js",
            "core/sync.js",
            "features/declarative-card.js",
            "features/feature-center.js",
        ):
            p = STATIC_DIR / rel
            if p.is_file():
                try:
                    st = p.stat()
                    h.update(f"{rel}:{st.st_size}:{st.st_mtime_ns};".encode("utf-8"))
                except OSError:
                    pass
        return "r-" + h.hexdigest()[:10]

    @router.get("/api/panel/meta", include_in_schema=False)
    async def panel_meta() -> Response:
        """桌面薄壳与前端轻量身份/版本握手端点（只含非敏感元信息，Cache-Control: no-store）。"""
        payload = {
            "product": "BotHeart",
            "panel_release": _compute_release_id(),
            "api_version": 2,
            "bridge_min_version": 1,
        }
        return Response(
            content=json.dumps(payload, ensure_ascii=False),
            media_type="application/json; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @api.get("/sandbox/outputs/{file_id}")
    async def download_sandbox_output(file_id: str) -> Response:
        """下载 Web 对话中沙盒生成的图表/文档产物（需管理员鉴权）。"""
        from fastapi.responses import FileResponse
        import re as _re
        from urllib.parse import quote

        if not _re.fullmatch(r"[0-9a-f]{32}", file_id or ""):
            raise HTTPException(status_code=400, detail="非法文件编号")
        out_dir = (Path(deps.settings.data_dir) / "sandbox_outputs").resolve()
        raw_meta = out_dir / f"{file_id}.json"
        raw_bin = out_dir / f"{file_id}.bin"
        if raw_meta.is_symlink() or raw_bin.is_symlink():
            raise HTTPException(status_code=404, detail="产物不存在或已过期")
        meta_path = raw_meta.resolve()
        bin_path = raw_bin.resolve()
        if meta_path.parent != out_dir or bin_path.parent != out_dir or not meta_path.is_file() or not bin_path.is_file():
            raise HTTPException(status_code=404, detail="产物不存在或已过期")
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise HTTPException(status_code=404, detail="产物元数据无效")
        fname = _re.sub(r"[/\\\x00-\x1f\x7f]+", "_", str(meta.get("name") or f"{file_id}.bin")).strip() or f"{file_id}.bin"
        mime = str(meta.get("mime") or "application/octet-stream").split(";", 1)[0].strip().lower()
        is_safe_inline = mime in _SAFE_INLINE_IMAGE_MIMES
        quoted = quote(fname, safe="")
        disposition = f"inline; filename*=UTF-8''{quoted}" if is_safe_inline else f"attachment; filename*=UTF-8''{quoted}"
        return FileResponse(
            path=bin_path,
            media_type=mime if is_safe_inline else "application/octet-stream",
            headers={
                "Content-Disposition": disposition,
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )

    router.include_router(api)

    @router.get("/", include_in_schema=False)
    async def index() -> Response:
        """管理面板首页（no-store + 版本化静态资源前缀，防止 WebView2/浏览器混用新旧 ES Module）。"""
        rel_id = _compute_release_id()
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        versioned = html.replace('"/static/', f'"/static/releases/{rel_id}/').replace(
            "'/static/", f"'/static/releases/{rel_id}/"
        )
        return HTMLResponse(
            content=versioned,
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/static/releases/{release_id}/{asset_path:path}", include_in_schema=False)
    async def versioned_static(release_id: str, asset_path: str) -> Response:
        """版本化静态资源路由（immutable 强缓存，严防路径穿越）。"""
        import mimetypes

        if not release_id or "/" in release_id or "\\" in release_id or ".." in release_id:
            raise HTTPException(status_code=404, detail="Not Found")
        base = STATIC_DIR.resolve()
        candidate = (base / asset_path).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            raise HTTPException(status_code=404, detail="Not Found") from None
        if not candidate.is_file():
            raise HTTPException(status_code=404, detail="Not Found")
        ctype, _ = mimetypes.guess_type(str(candidate))
        return FileResponse(
            candidate,
            media_type=ctype or "application/octet-stream",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    # 先注册完 API、首页与版本化静态路由，最后再挂载 /static 兼容路径
    router.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    return router


__all__ = ["WebDeps", "create_api_router"]
