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
import hmac
import ipaddress
import json
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime
from typing import Any, Callable, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from botheart.core.bus import EVENT_PERSONA_CHANGED
from botheart.core.db import loads_json
from botheart.agent.growth import GrowthItemNotFound, GrowthRevisionConflict
from botheart.guardrails import GuardrailBlocked, GuardrailService, get_guardrails
from botheart.config import settings
from botheart.logging import get_logger
from botheart.memory.experience import ExperienceStore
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
    "napcat_ws_url": "BOTHEART_NAPCAT_WS_URL",
    "napcat_token": "BOTHEART_NAPCAT_TOKEN",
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
    # 沙箱
    "sandbox_timeout": "BOTHEART_SANDBOX_TIMEOUT",
    "sandbox_retry_attempts": "BOTHEART_SANDBOX_RETRY_ATTEMPTS",
    # 主动对话
    "initiator_channel_cooldown_s": "BOTHEART_INITIATOR_CHANNEL_COOLDOWN_S",
}
# 打码占位值：GET 返回打码，PUT 收到打码值说明前端未修改 → 保留原值
_MASK_API_KEY = "sk-***"
_MASK_TOKEN = "***"
_MASKED_KEYS = {"llm_api_key", "napcat_token", "admin_token", "asr_api_key", "vision_api_key", "search_api_key"}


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
    guardrails: Any = None  # 独立禁令服务，不受插件启停影响
    guardrail_recover_fn: Callable[[], Any] | None = None  # 人工处理后重新初始化受阻组件
    growth: Any = None  # botheart.agent.growth.GrowthService（成长记录查看与纠正）
    experience: Any = None  # botheart.memory.experience.ExperienceStore（删除原文时清经历）

    sandbox: Any = None  # SandboxManager：执行统计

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


# 部分供应商（如 opencode.ai 套 Cloudflare）按 UA 风控，urllib 默认 UA 会被 403
_HTTP_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


async def _probe_llm(base_url: str, api_key: str, mock: bool) -> tuple[bool, str]:
    """探测 LLM 连通性：GET {base_url}/models（OpenAI 兼容标准端点）。

    同步 HTTP 调用经 asyncio.to_thread 执行，避免阻塞事件循环。
    """
    if mock or not api_key:
        return False, "未配置 API Key，当前为演示模式（mock），保存 Key 后可测试"
    url = base_url.rstrip("/") + "/models"

    def _sync_probe() -> tuple[bool, str]:
        get_guardrails().check_open()
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}", "User-Agent": _HTTP_UA})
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

    async with get_guardrails().request(base_url, operation="models", billable=False):
        return await asyncio.to_thread(_sync_probe)


async def _fetch_llm_models(base_url: str, api_key: str) -> tuple[bool, list[str], str]:
    """拉取供应商模型列表：GET {base_url}/models（OpenAI 兼容标准端点）。"""
    if not api_key:
        return False, [], "未配置 API Key"
    url = base_url.rstrip("/") + "/models"

    def _sync_fetch() -> tuple[bool, list[str], str]:
        get_guardrails().check_open()
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}", "User-Agent": _HTTP_UA})
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return False, [], f"鉴权失败（HTTP {exc.code}）"
            if exc.code == 404:
                return False, [], "该接口不支持 /models 查询"
            return False, [], f"接口返回错误（HTTP {exc.code}）"
        except Exception as exc:
            return False, [], f"连接失败：{exc}"
        models = data.get("data") or []
        ids = [str(m.get("id")) for m in models if isinstance(m, dict) and m.get("id")]
        return True, ids, ""

    async with get_guardrails().request(base_url, operation="models", billable=False):
        return await asyncio.to_thread(_sync_fetch)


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
    """写回档案列表：临时文件 + 原子替换（挂载不支持时直接覆盖写，与 _env_write 同款兜底）。"""
    path = _profiles_path(deps)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"profiles": profiles}, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        tmp.replace(path)
    except OSError:
        path.write_text(text, encoding="utf-8")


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
    # 人格成长运行时开关（前端 SET_FIELD_IDS 有此键；缺声明会被 Pydantic 静默丢弃）
    growth_enabled: bool | None = None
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


def _make_require_auth(deps: WebDeps):
    """构造 Bearer token 鉴权依赖。

    未配置 admin_token 时仅放行回环客户端（本机访问），非回环一律 401，
    防止面板在 0.0.0.0 / 局域网下无鉴权暴露。
    """
    async def require_auth(request: Request) -> None:
        admin_token = deps.settings.admin_token
        if not admin_token:
            client_host = (request.client.host if request.client else "") or ""
            try:
                is_loopback = ipaddress.ip_address(client_host).is_loopback
            except ValueError:
                is_loopback = False
            if is_loopback:
                return
            raise HTTPException(status_code=401, detail="未授权：未配置 admin_token，仅允许本机访问")
        auth = request.headers.get("Authorization", "")
        if not hmac.compare_digest(auth.encode(), f"Bearer {admin_token}".encode()):
            raise HTTPException(status_code=401, detail="未授权：请提供正确的 Bearer Token")

    return require_auth


def create_api_router(deps: WebDeps) -> APIRouter:
    """创建管理面板路由（API + 静态页）。"""
    require_auth = _make_require_auth(deps)

    router = APIRouter()
    # 内层 /api 子路由：统一挂 Bearer 鉴权依赖
    api = APIRouter(prefix="/api", dependencies=[Depends(require_auth)])

    def guards() -> GuardrailService:
        service = getattr(deps, "guardrails", None)
        if service is None:
            service = get_guardrails(deps.settings.data_dir)
            deps.guardrails = service
        return service

    def block_pro_enabled() -> bool:
        # settings 按 WebDeps 契约是宽松注入（测试/嵌入方可能只提供部分字段），缺省按配置默认值拦 pro
        return bool(getattr(deps.settings, "llm_block_pro", True))

    @api.get("/guardrails")
    async def get_guardrails_status() -> dict:
        result = guards().snapshot()
        result["block_pro"] = block_pro_enabled()
        return result

    @api.put("/guardrails/cost")
    async def put_guardrail_cost(body: GuardrailCostBody) -> dict:
        guards().set_cost_enabled(body.enabled)
        if deps.guardrail_recover_fn is not None and not guards().snapshot()["paused"]:
            await deps.guardrail_recover_fn()
        return await get_guardrails_status()

    @api.put("/guardrails/prices")
    async def put_guardrail_prices(body: GuardrailPricesBody) -> dict:
        try:
            guards().set_prices(body.prices)
        except GuardrailBlocked:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if deps.guardrail_recover_fn is not None and not guards().snapshot()["paused"]:
            await deps.guardrail_recover_fn()
        return await get_guardrails_status()

    @api.post("/guardrails/prices/preview")
    async def preview_guardrail_prices(body: GuardrailPriceImportBody) -> dict:
        import httpx
        from botheart.guardrails.pricing import fetch_prices

        groups: dict[str, list[tuple[str, str]]] = {}
        for provider, model, operation in (
            (deps.settings.llm_base_url, deps.settings.llm_chat_model, "chat"),
            (deps.settings.llm_base_url, deps.settings.llm_think_model, "chat"),
            (deps.settings.llm_base_url, deps.settings.llm_embed_model, "embed"),
            (deps.settings.vision_base_url or deps.settings.llm_base_url, deps.settings.vision_model, "vision"),
            (deps.settings.asr_base_url or deps.settings.llm_base_url, deps.settings.asr_model, "asr"),
        ):
            if model:
                groups.setdefault(provider.rstrip("/"), []).append((model, operation))
        prices, warnings = [], []
        for provider, models in groups.items():
            try:
                rows, notes = await fetch_prices(provider, models, body.usd_cny)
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
        except GuardrailBlocked:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if deps.guardrail_recover_fn is not None:
            await deps.guardrail_recover_fn()
        return await get_guardrails_status()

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
                "usage": llm.usage_snapshot() if llm is not None else {},
            },
            "napcat": {"connected": False, "ws_url": deps.settings.napcat_ws_url},
            "qdrant": {"available": False},
            "sandbox": {"enabled": deps.settings.sandbox_enabled, "available": False},
            "initiator": {"enabled": deps.settings.initiator_enabled},
        }
        if deps.sandbox is not None:
            services["sandbox"]["usage"] = deps.sandbox.usage_snapshot()
        status: dict[str, Any] = {"services": services, "version": VERSION, "persona_name": ""}
        # 模型自检结果（启动后台探测；未完成时为 None）
        from botheart.core.model_probe import LAST_REPORT as _models_report

        status["models"] = _models_report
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
                    services["napcat"]["bot_id"] = str(getattr(qq, "bot_id", "") or "")
                    services["napcat"]["bot_name"] = str(getattr(qq, "bot_name", "") or "")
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
        status["guardrails"] = await get_guardrails_status()
        return status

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
        current = deps.persona.get()
        provided = card.model_fields_set
        if "principles" in provided and card.principles != current.principles:
            log.warning("忽略面板对人格根基 principles 的修改请求")
        merged = current.model_copy(
            update={name: getattr(card, name) for name in provided if name != "principles"}
        )
        await deps.persona.save(merged)
        if deps.bus is not None:
            try:
                await deps.bus.emit(EVENT_PERSONA_CHANGED, merged)
            except Exception:
                log.exception("广播人设变更事件失败")
        log.info("人设已通过 Web 面板更新")
        return merged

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
        # pro 禁令：开启时拒绝把 pro 级模型写进任何角色（含档案保存路径的间接写入也经此处校验）
        block_pro = updates.get("llm_block_pro", block_pro_enabled())
        for key in ("llm_chat_model", "llm_think_model", "llm_embed_model", "vision_model", "asr_model"):
            if key in updates:
                try:
                    guards().check_model(updates[key], block_pro=block_pro)
                except GuardrailBlocked as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
        env = await asyncio.to_thread(_env_read, ENV_PATH)
        changed: list[str] = []
        for key, value in updates.items():
            env_key = _EDITABLE_KEYS.get(key)
            if env_key is None:
                continue
            # 收到打码占位值说明前端未修改该字段 → 保留原值
            if key in _MASKED_KEYS and isinstance(value, str) and value in (_MASK_API_KEY, _MASK_TOKEN):
                continue
            # 先校验再落盘：validate_assignment 在 setattr 抛 ValidationError，
            # 此时绝不能把该值写进 env（否则下次启动 Settings() 加载即崩溃）
            try:
                setattr(deps.settings, key, value)
            except ValidationError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"配置项 {key} 取值非法：{exc.errors()[0].get('msg', str(exc))}",
                )
            env[env_key] = _env_value_str(value)
            changed.append(key)
        # NapCat 免扫码 QQ：写 docker/.env 的 NAPCAT_QQ（与主 .env 分离），需重建 napcat 容器生效
        if "napcat_qq" in updates:
            qq = (updates["napcat_qq"] or "").strip()
            if qq and not qq.isdigit():
                raise HTTPException(status_code=422, detail="免扫码 QQ 号只能是数字")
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

    @api.get("/settings/llm_models")
    async def list_llm_models(
        base_url: str = "",
        api_key: str = "",
        x_api_key: str = Header(default="", alias="X-Api-Key"),
    ) -> dict:
        """代理拉取供应商模型列表（GET {base_url}/models）。

        参数缺省时回退到当前已保存的 base_url / api_key。
        api_key 优先取 X-Api-Key 头（明文 key 进 URL 会落访问日志/代理缓存）。
        返回 {ok, models, message}，供设置页自动更新模型候选。
        """
        url = (base_url or deps.settings.llm_base_url or "").strip()
        key = (x_api_key or api_key or deps.settings.llm_api_key or "").strip()
        if not url:
            return {"ok": False, "models": [], "message": "未填写接口地址"}
        ok, models, message = await _fetch_llm_models(url, key)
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
                guards().check_model(getattr(body, key, ""), block_pro=block_pro_enabled())
            except GuardrailBlocked as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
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
        for key in ("llm_chat_model", "llm_think_model", "llm_embed_model"):
            try:
                guards().check_model(profile.get(key, ""), block_pro=block_pro_enabled())
            except GuardrailBlocked as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        env = await asyncio.to_thread(_env_read, ENV_PATH)
        for key in _LLM_PROFILE_FIELDS:
            env[_EDITABLE_KEYS[key]] = profile.get(key, "")
            try:
                setattr(deps.settings, key, profile.get(key, ""))
            except Exception:
                log.exception("应用档案字段 %s 失败", key)
        await asyncio.to_thread(_env_write, ENV_PATH, env)
        try:
            deps.llm.reconfigure(
                base_url=deps.settings.llm_base_url,
                api_key=deps.settings.llm_api_key,
                mock=deps.settings.llm_mock or not deps.settings.llm_api_key,
            )
            log.info("LLM 客户端已热更新")
        except Exception:
            log.exception("LLM 热更新失败")
        log.info("已应用 LLM 档案: %s", name)
        return {"ok": True, "applied": name, "settings": _settings_snapshot(deps)}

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
            results["avatar"] = await qq.set_avatar(body.avatar.strip())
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
        return {"chats": chats, "self_id": str(getattr(qq, "bot_id", "") or "")}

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
        """导出全部数据为 JSON 备份。

        人物/绑定/记忆/画像/会话/消息（含版本链全量），以及经历账本与成长四表：
        备份要能还原"为什么会有这条认识"，漏掉经历与证据就只剩不可解释的结论。
        """
        tables = {
            "persons": await deps.db.query("SELECT * FROM persons"),
            "bindings": await deps.db.query("SELECT * FROM bindings"),
            "memories": await deps.db.query("SELECT * FROM memories ORDER BY created_at"),
            "profiles": await deps.db.query("SELECT * FROM person_profiles"),
            "channels": await deps.db.query("SELECT * FROM channels"),
            "messages": await deps.db.query("SELECT * FROM messages ORDER BY ts"),
            "experiences": await deps.db.query("SELECT * FROM experiences ORDER BY occurred_at"),
            "experience_sources": await deps.db.query(
                "SELECT * FROM experience_sources ORDER BY experience_id, message_id"
            ),
            "growth_items": await deps.db.query(
                "SELECT * FROM growth_items ORDER BY created_at, id"
            ),
            "growth_evidence": await deps.db.query(
                "SELECT * FROM growth_evidence ORDER BY added_at, item_id, experience_id"
            ),
            "growth_events": await deps.db.query("SELECT * FROM growth_events ORDER BY id"),
            "growth_reflections": await deps.db.query(
                "SELECT * FROM growth_reflections ORDER BY created_at, id"
            ),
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

    @api.post("/forget")
    async def forget_messages(body: ForgetBody) -> dict:
        """删除原文并清理：消息、来源经历、关联记忆，以及失去全部支持的成长条目。

        与记忆衰减不同，这里是物理删除。只处理 `channel_key` 内被点名的消息：
        id 是局部标识，不核对通道就可能删到别人的内容。记忆按**词元**匹配
        `source_message_id`（总结记忆可能是 `m1,m2` 多来源），删除时连同向量一起清。
        返回各类计数；空输入 422。仍存在的边界：压缩摘要、人物画像与插件派生数据
        （如任务板里存的平台消息 id）需要另行重建/清理，不会被这次删除回溯，
        见 docs/PERSONA_GROWTH.md。
        """
        channel_key = (body.channel_key or "").strip()
        ids = [m for m in dict.fromkeys(body.message_ids or []) if m]
        if not channel_key or not ids:
            raise HTTPException(status_code=422, detail="需要 channel_key 与至少一个 message_id")
        if deps.memory is None:
            raise HTTPException(status_code=503, detail="记忆模块未就绪")

        placeholders = ",".join("?" for _ in ids)
        rows = await deps.db.query(
            f"SELECT id FROM messages WHERE channel_key=? AND id IN ({placeholders})",
            (channel_key, *ids),
        )
        scoped = [row["id"] for row in rows]
        if not scoped:
            return {"messages": 0, "memories": 0, "experiences": 0, "growth_items": 0}

        memory_ids = await _memory_ids_by_source_messages(deps.db, scoped)
        for memory_id in memory_ids:
            await deps.memory.delete(memory_id)  # 记忆：SQLite + 向量一起删
        memory_count = len(memory_ids)

        store = getattr(deps, "experience", None) or ExperienceStore(deps.db)
        experience_ids = await store.forget_messages(scoped)
        growth = getattr(deps, "growth", None)
        retired = await growth.retire_for_deleted(experience_ids) if growth is not None else []

        log.info(
            "删除原文（%s）：消息 %d、记忆 %d、经历 %d、成长条目 %d",
            channel_key,
            len(scoped),
            memory_count,
            len(experience_ids),
            len(retired),
        )
        return {
            "messages": len(scoped),
            "memories": memory_count,
            "experiences": len(experience_ids),
            "growth_items": len(retired),
        }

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
            "(SELECT COUNT(*) FROM messages m WHERE m.channel_key=c.key AND m.archived=0) AS msg_count "
            "FROM channels c ORDER BY c.last_active DESC LIMIT 200"
        )
        return [dict(r) for r in rows]

    @api.get("/messages")
    async def list_messages(channel_key: str, before_ts: float = 0.0, limit: int = 50) -> dict:
        """通道消息分页（时间倒序；before_ts=0 从最新开始）。"""
        limit = max(1, min(limit, 200))
        if before_ts > 0:
            rows = await deps.db.query(
                "SELECT role, content, sender_name, ts, segments_json FROM messages "
                "WHERE channel_key=? AND archived=0 AND ts<? ORDER BY ts DESC LIMIT ?",
                (channel_key, before_ts, limit),
            )
        else:
            rows = await deps.db.query(
                "SELECT role, content, sender_name, ts, segments_json FROM messages "
                "WHERE channel_key=? AND archived=0 ORDER BY ts DESC LIMIT ?",
                (channel_key, limit),
            )
        items = []
        for r in rows:
            item = dict(r)
            item.pop("segments_json", None)
            # 归一化 segments：面板渲染图片/表情等非文本段用
            try:
                raw_segs = loads_json(r.get("segments_json") or "[]")
            except Exception:
                raw_segs = []
            item["segments"] = _normalize_segments(raw_segs)
            items.append(item)
        return {"items": items, "has_more": len(items) == limit}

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
