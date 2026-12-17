"""BotHeart 双模分支节点中枢（Phase 3：NodeHub + Direct / UnixSocket / Reverse WS）。

严格遵循 protocol/v1/specification.md：
- 传输层（NodeTransport）与服务执行/权限策略分层，绝不透传任意 URL；
- 显式区分 legacy_http（存量直连）与 managed_node（受管节点，双向权限交集）；
- Reverse WS 维护 session_id + generation 防休眠唤醒旧会话串台，有界并发与字节预算；
- 非幂等请求派发后断连或超时明确返回 OUTCOME_UNKNOWN，严禁自动重试或跨链路重放。
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit

import aiohttp

from botheart.core.sync_bus import sync_bus

_NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_SERVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_AMBIGUOUS_ENCODED_RE = re.compile(r"%(?:2e|2f|5c|00|25)", re.IGNORECASE)
_ALLOWED_NODE_RESP_HEADERS = frozenset({"content-type", "cache-control", "etag"})

_MAX_CONCURRENCY = 8
_MAX_CONTROL_BYTES = 64 * 1024
_MAX_JSON_RESPONSE_BYTES = 1 * 1024 * 1024
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_TIMEOUT_S = 30.0
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "cookie",
    "authorization", "content-length",
})

TrustTier = Literal["legacy_http", "managed_node"]
TransportMode = Literal["direct", "unix_socket", "reverse_ws"]
RouteSemantics = Literal["read_only", "idempotent", "non_idempotent"]


class NodeCallError(RuntimeError):
    """节点调用结构化错误（区分 OUTCOME_UNKNOWN、越权、过载与传输不可达）。"""

    def __init__(self, code: str, message: str, *, outcome_unknown: bool = False) -> None:
        self.code = code
        self.outcome_unknown = outcome_unknown
        super().__init__(message)


def validate_node_id(node_id: str) -> str:
    clean = (node_id or "").strip().lower()
    if not _NODE_ID_RE.fullmatch(clean):
        raise ValueError(f"非法节点 ID：{node_id!r}（仅允许小写字母、数字、-、_，最长 40 字符）")
    return clean


def validate_service_id(service_id: str) -> str:
    clean = (service_id or "").strip().lower()
    if not _SERVICE_ID_RE.fullmatch(clean):
        raise ValueError(f"非法服务 ID：{service_id!r}")
    return clean


def validate_service_path(path: str) -> str:
    """严格路径规范化校验（与 protocol/v1/fixtures/valid_and_invalid.json 完全对齐）。"""
    if not isinstance(path, str) or not path or len(path) > 1024:
        raise NodeCallError("INVALID_PATH", "路径为空或超过 1024 字符上限")
    if not path.startswith("/"):
        raise NodeCallError("INVALID_PATH", "路径必须以 / 开头")
    if "://" in path or "\\" in path or "?" in path or "#" in path or "//" in path or ";" in path:
        raise NodeCallError("INVALID_PATH", "路径包含非法协议、反斜杠、分号、重复斜杠、查询串或片段")
    if any(ord(ch) <= 0x20 or ord(ch) >= 0x7F for ch in path):
        raise NodeCallError("INVALID_PATH", "路径包含非法控制字符、空白或非 ASCII 字符")
    if _AMBIGUOUS_ENCODED_RE.search(path):
        raise NodeCallError("INVALID_PATH", "路径包含有歧义的转义序列（%2e/%2f/%5c/%00/%25）")
    segments = path.split("/")[1:]
    if any(seg in (".", "..") for seg in segments):
        raise NodeCallError("INVALID_PATH", "路径禁止包含 . 或 .. 段")
    return path


def match_route(pattern: str, route_method: str, method: str, path: str) -> bool:
    """精确匹配或完整路径段前缀匹配（/api/v1/*），严禁简单 startswith。"""
    if (route_method or "").strip().upper() != (method or "").strip().upper():
        return False
    validate_service_path(path)
    pat = (pattern or "").strip()
    if not pat.startswith("/"):
        return False
    if pat.endswith("/*"):
        prefix = pat[:-2]
        if not prefix:
            return path != "/"
        return path.startswith(prefix + "/") and len(path) > len(prefix) + 1
    return path == pat


def parse_node_uri(endpoint: str) -> tuple[str, str] | None:
    """解析 ``node://<node_id>/<service_id>`` 节点引用格式；非 node:// 返回 None。"""
    raw = (endpoint or "").strip()
    if not raw.lower().startswith("node://"):
        return None
    rest = raw[7:].strip("/")
    if "/" not in rest:
        raise ValueError(f"无效节点服务地址：{endpoint!r}（应为 node://<node_id>/<service_id>）")
    node_id, service_id = rest.split("/", 1)
    return validate_node_id(node_id), validate_service_id(service_id)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class NodeRouteRule:
    id: str
    method: str
    path: str
    semantics: RouteSemantics = "read_only"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> NodeRouteRule:
        method = str(raw.get("method") or "GET").strip().upper()
        default_sem = "read_only" if method in ("GET", "HEAD") else "non_idempotent"
        sem = str(raw.get("semantics") or default_sem).strip().lower()
        if sem not in ("read_only", "idempotent", "non_idempotent"):
            sem = "non_idempotent"
        return cls(
            id=str(raw.get("id") or "default").strip(),
            method=method,
            path=str(raw.get("path") or "/").strip(),
            semantics=sem,  # type: ignore[arg-type]
        )


@dataclass
class NodeRecord:
    node_id: str
    title: str
    trust_tier: TrustTier = "managed_node"
    transport_mode: TransportMode = "reverse_ws"
    direct_url: str = ""
    unix_socket: str = ""
    direct_host_header: str = ""
    direct_token_env: str = ""
    allowed_services: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    token_hash: str = ""
    enabled: bool = True
    created_at: int = field(default_factory=lambda: int(time.time()))

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "title": self.title,
            "trust_tier": self.trust_tier,
            "transport_mode": self.transport_mode,
            "direct_url": self.direct_url,
            "unix_socket": self.unix_socket,
            "allowed_services": self.allowed_services,
            "has_token": bool(self.token_hash),
            "enabled": self.enabled,
            "created_at": self.created_at,
        }

    def to_storage_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_storage_dict(cls, raw: dict[str, Any]) -> NodeRecord:
        tier = str(raw.get("trust_tier") or "managed_node")
        if tier not in ("legacy_http", "managed_node"):
            tier = "managed_node"
        mode = str(raw.get("transport_mode") or "reverse_ws")
        if mode not in ("direct", "unix_socket", "reverse_ws"):
            mode = "reverse_ws"
        raw_url = str(raw.get("direct_url") or "").strip()
        raw_sock = str(raw.get("unix_socket") or "").strip()
        raw_env = str(raw.get("direct_token_env") or "").strip()
        raw_host_hdr = str(raw.get("direct_host_header") or "").strip()
        return cls(
            node_id=validate_node_id(str(raw.get("node_id") or "")),
            title=str(raw.get("title") or raw.get("node_id") or ""),
            trust_tier=tier,  # type: ignore[arg-type]
            transport_mode=mode,  # type: ignore[arg-type]
            direct_url=_validate_direct_url(raw_url) if raw_url else "",
            unix_socket=_validate_unix_socket(raw_sock) if raw_sock else "",
            direct_host_header=_validate_host_header(raw_host_hdr) if raw_host_hdr else "",
            direct_token_env=_validate_direct_token_env(raw_env) if raw_env else "",
            allowed_services=dict(raw.get("allowed_services") or {}),
            token_hash=str(raw.get("token_hash") or ""),
            enabled=bool(raw.get("enabled", True)),
            created_at=int(raw.get("created_at") or time.time()),
        )


@dataclass
class NodeHttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    route_id: str
    semantics: RouteSemantics
    transport: str

    def json(self) -> Any:
        if len(self.body) > _MAX_JSON_RESPONSE_BYTES:
            raise NodeCallError("RESPONSE_TOO_LARGE", "节点 JSON 响应超过 1 MiB 解析上限")
        return json.loads(self.body.decode("utf-8"))

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class _ReverseWsSession:
    """单个活跃的分支节点 Reverse WS 会话（带代次、有界并发、取消与断连清理）。"""

    def __init__(
        self,
        node_id: str,
        ws: Any,
        *,
        session_id: str,
        generation: int,
        instance_id: str,
        agent_version: str,
        declared_services: dict[str, list[NodeRouteRule]],
        max_concurrency: int = _MAX_CONCURRENCY,
    ) -> None:
        self.node_id = node_id
        self.ws = ws
        self.session_id = session_id
        self.generation = generation
        self.instance_id = instance_id
        self.agent_version = agent_version
        self.declared_services = declared_services
        self.max_concurrency = max(1, int(max_concurrency))
        self.connected_at = time.time()
        self.last_heartbeat_at = time.time()
        self.service_statuses: dict[str, str] = {sid: "unknown" for sid in declared_services}
        self._pending: dict[str, tuple[asyncio.Future[NodeHttpResponse], RouteSemantics, str]] = {}
        self._send_lock = asyncio.Lock()
        self._slot_cond = asyncio.Condition()
        self._active_slots = 0
        self._slot_waiters = 0
        self._closed = False

    @property
    def in_flight(self) -> int:
        return len(self._pending)

    async def send_json(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > _MAX_CONTROL_BYTES:
            raise NodeCallError("BAD_PROTOCOL", "控制消息超过 64 KiB 上限")
        async with self._send_lock:
            if self._closed:
                raise NodeCallError("NODE_OFFLINE", "节点会话已关闭")
            await self.ws.send_text(raw.decode("utf-8"))

    async def dispatch_http(
        self,
        *,
        service: str,
        route: NodeRouteRule,
        method: str,
        path: str,
        query: dict[str, str],
        headers: dict[str, str],
        body: bytes,
        timeout_s: float,
    ) -> NodeHttpResponse:
        if self._closed:
            raise NodeCallError("NODE_OFFLINE", f"节点 {self.node_id} 反向隧道未连接")

        loop = asyncio.get_running_loop()
        total_budget_s = max(0.5, min(float(_MAX_TIMEOUT_S), float(timeout_s)))
        deadline = loop.time() + total_budget_s

        acquired = False
        async with self._slot_cond:
            if self._closed:
                raise NodeCallError("NODE_OFFLINE", f"节点 {self.node_id} 反向隧道未连接")
            if self._active_slots < self.max_concurrency:
                self._active_slots += 1
                acquired = True
            elif route.semantics == "read_only" and self._slot_waiters < self.max_concurrency * 2:
                self._slot_waiters += 1
                try:
                    wait_budget = min(1.5, max(0.2, total_budget_s * 0.3))
                    wait_deadline = min(deadline, loop.time() + wait_budget)
                    while not self._closed and self._active_slots >= self.max_concurrency:
                        rem_wait = wait_deadline - loop.time()
                        if rem_wait <= 0:
                            raise NodeCallError(
                                "OVERLOADED",
                                f"节点 {self.node_id} 并发请求已达上限（{self.max_concurrency}）",
                            )
                        try:
                            await asyncio.wait_for(self._slot_cond.wait(), timeout=rem_wait)
                        except asyncio.TimeoutError:
                            raise NodeCallError(
                                "OVERLOADED",
                                f"节点 {self.node_id} 并发请求已达上限（{self.max_concurrency}）",
                            ) from None
                    if self._closed:
                        raise NodeCallError("NODE_OFFLINE", f"节点 {self.node_id} 反向隧道未连接")
                    self._active_slots += 1
                    acquired = True
                finally:
                    self._slot_waiters -= 1
            else:
                raise NodeCallError("OVERLOADED", f"节点 {self.node_id} 并发请求已达上限（{self.max_concurrency}）")

        req_id = ""
        dispatched = False
        try:
            if self._closed:
                raise NodeCallError("NODE_OFFLINE", f"节点 {self.node_id} 反向隧道未连接")
            remaining_s = deadline - loop.time()
            if remaining_s <= 0.05:
                raise NodeCallError("UPSTREAM_TIMEOUT", f"节点 {self.node_id} 排队后已超出请求截止时间")
            req_id = "req-" + uuid.uuid4().hex[:12]
            fut: asyncio.Future[NodeHttpResponse] = loop.create_future()
            self._pending[req_id] = (fut, route.semantics, route.id)

            timeout_ms = max(50, min(int(_MAX_TIMEOUT_S * 1000), int(remaining_s * 1000)))
            msg = {
                "v": 1,
                "type": "http_request",
                "request_id": req_id,
                "service": service,
                "route_id": route.id,
                "method": method,
                "path": path,
                "query": query,
                "headers": headers,
                "body_b64": base64.b64encode(body).decode("ascii") if body else "",
                "timeout_ms": timeout_ms,
            }

            dispatched = True
            await asyncio.wait_for(self.send_json(msg), timeout=max(0.05, deadline - loop.time()))
            exec_wait = max(0.05, deadline - loop.time())
            return await asyncio.wait_for(fut, timeout=exec_wait)
        except asyncio.TimeoutError:
            if req_id:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        self.send_json({"v": 1, "type": "cancel", "request_id": req_id, "reason": "timeout"}),
                        timeout=1.0,
                    )
            if dispatched and route.semantics == "non_idempotent":
                raise NodeCallError(
                    "OUTCOME_UNKNOWN",
                    "请求已发出但在返回结果前超时，操作可能已经执行，请先检查目标状态后再决定是否重试。",
                    outcome_unknown=True,
                ) from None
            raise NodeCallError("UPSTREAM_TIMEOUT", f"节点 {self.node_id} 响应超时（>{timeout_s:.1f}s）") from None
        except NodeCallError:
            raise
        except Exception as exc:
            if dispatched and route.semantics == "non_idempotent":
                raise NodeCallError(
                    "OUTCOME_UNKNOWN",
                    f"请求已发出但连接中断（{type(exc).__name__}），操作可能已执行，请先核实状态。",
                    outcome_unknown=True,
                ) from None
            raise NodeCallError("UPSTREAM_ERROR", f"节点通信异常：{exc}") from None
        finally:
            if req_id:
                self._pending.pop(req_id, None)
            if acquired:
                async with self._slot_cond:
                    self._active_slots = max(0, self._active_slots - 1)
                    self._slot_cond.notify(1)

    def handle_incoming(self, data: dict[str, Any]) -> None:
        mtype = str(data.get("type") or "")
        if mtype == "heartbeat":
            self.last_heartbeat_at = time.time()
            raw_ss = data.get("service_statuses")
            if isinstance(raw_ss, dict):
                allowed_keys = set(self.declared_services.keys())
                for k, v in list(raw_ss.items())[:32]:
                    sk = str(k)[:64]
                    if sk not in allowed_keys:
                        continue
                    self.service_statuses[sk] = str(v)[:64]
            return

        req_id = str(data.get("request_id") or "")
        entry = self._pending.get(req_id)
        if entry is None:
            return
        fut, semantics, route_id = entry
        if fut.done():
            return

        if mtype == "http_response":
            b64 = data.get("body_b64")
            if b64 is None:
                b64 = ""
            if not isinstance(b64, str) or len(b64) > (_MAX_RESPONSE_BYTES + 2) // 3 * 4:
                fut.set_exception(NodeCallError("RESPONSE_TOO_LARGE", "节点响应编码体超过 8 MiB 上限"))
                return
            try:
                raw_body = base64.b64decode(b64.encode("ascii"), validate=True) if b64 else b""
            except Exception:
                fut.set_exception(NodeCallError("BAD_PROTOCOL", "节点返回了无效的 Base64 响应体"))
                return
            if len(raw_body) > _MAX_RESPONSE_BYTES:
                fut.set_exception(NodeCallError("RESPONSE_TOO_LARGE", "节点响应超过 8 MiB 上限"))
                return
            raw_status = data.get("status", 502)
            try:
                status_int = int(raw_status)
            except (TypeError, ValueError):
                status_int = 502
            if isinstance(raw_status, bool) or not (100 <= status_int <= 599):
                fut.set_exception(NodeCallError("BAD_PROTOCOL", "节点返回了非法 HTTP 状态码"))
                return
            raw_hdrs = data.get("headers") if isinstance(data.get("headers"), dict) else {}
            clean_hdrs: dict[str, str] = {}
            for k, v in list(raw_hdrs.items())[:32]:
                lk = str(k).strip().lower()
                sv = str(v)
                if lk in _ALLOWED_NODE_RESP_HEADERS and "\r" not in sv and "\n" not in sv:
                    clean_hdrs[lk] = sv[:1024]
            ctype = clean_hdrs.get("content-type", "").split(";", 1)[0].strip().lower()
            if (ctype == "application/json" or ctype.endswith("+json")) and len(raw_body) > _MAX_JSON_RESPONSE_BYTES:
                fut.set_exception(NodeCallError("RESPONSE_TOO_LARGE", "节点 JSON 响应超过 1 MiB 上限"))
                return
            fut.set_result(
                NodeHttpResponse(
                    status=status_int,
                    headers=clean_hdrs,
                    body=raw_body,
                    route_id=route_id,
                    semantics=semantics,
                    transport="reverse_ws",
                )
            )
        elif mtype == "error":
            code = str(data.get("code") or "UPSTREAM_ERROR")
            msg = str(data.get("message") or "节点返回错误")
            fut.set_exception(NodeCallError(code, msg, outcome_unknown=(code == "OUTCOME_UNKNOWN")))

    async def close(self, reason: str = "closed") -> None:
        if self._closed:
            return
        async with self._slot_cond:
            self._closed = True
            self._slot_cond.notify_all()
        for req_id, (fut, semantics, _) in list(self._pending.items()):
            if not fut.done():
                if semantics == "non_idempotent":
                    fut.set_exception(
                        NodeCallError(
                            "OUTCOME_UNKNOWN",
                            f"请求在途时节点连接中断（{reason}），操作可能已执行，请先检查实际状态。",
                            outcome_unknown=True,
                        )
                    )
                else:
                    fut.set_exception(NodeCallError("NODE_OFFLINE", f"节点连接断开（{reason}）"))
        self._pending.clear()
        with contextlib.suppress(Exception):
            await self.ws.close(code=1000)


_ALLOWED_DIRECT_TOKEN_ENV_PREFIXES = ("BOTHEART_NODE_", "BOTHEART_AGENTMETER_", "BOTHEART_EXT_")
_HOST_HEADER_RE = re.compile(r"^[A-Za-z0-9._-]+(?::[0-9]{1,5})?$")
_SEMANTICS_RANK: dict[str, int] = {"read_only": 0, "idempotent": 1, "non_idempotent": 2}


def _validate_host_header(raw_host: str) -> str:
    cleaned = (raw_host or "").strip()
    if not cleaned:
        return ""
    if not _HOST_HEADER_RE.fullmatch(cleaned):
        raise ValueError("direct_host_header 格式无效")
    return cleaned


def _validate_direct_url(raw_url: str) -> str:
    import ipaddress

    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    parts = urlsplit(cleaned)
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("direct_url 禁止包含凭据、查询参数或片段")
    if parts.path and parts.path != "/":
        raise ValueError("direct_url 仅允许填写协议与主机端口，禁止带路径")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError("direct_url 缺少合法主机名")
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    is_ts = host.endswith(".ts.net") and len(host) > len(".ts.net")
    if parts.scheme == "https":
        if not (is_loopback or is_ts):
            nat64_wk = ipaddress.IPv6Network("64:ff9b::/96")
            nat64_local = ipaddress.IPv6Network("64:ff9b:1::/48")

            def _check_public_literal(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
                if isinstance(ip_obj, ipaddress.IPv6Address):
                    if ip_obj.scope_id is not None or ip_obj.sixtofour or ip_obj.teredo or ip_obj in nat64_wk or ip_obj in nat64_local:
                        raise ValueError("direct_url 禁止指向内网、NAT64/6to4/Teredo 或元数据 IP")
                    if ip_obj.ipv4_mapped:
                        ip_obj = ip_obj.ipv4_mapped
                if (
                    not ip_obj.is_global
                    or ip_obj.is_private
                    or ip_obj.is_loopback
                    or ip_obj.is_link_local
                    or ip_obj.is_multicast
                    or ip_obj.is_reserved
                    or ip_obj.is_unspecified
                ):
                    raise ValueError("direct_url 禁止指向内网、链路本地、组播或元数据 IP")

            # 拦截点分/纯整数八进制与十六进制 IP 字面量绕过（如 0x7f.0.0.1 / 0177.0.0.1 / 2130706433）
            if re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9a-fx]+))*", host):
                try:
                    ip = ipaddress.ip_address(host.split("%", 1)[0])
                except ValueError:
                    raise ValueError("direct_url 禁止使用非标准数字 IP 字面量") from None
                _check_public_literal(ip)
            else:
                try:
                    ip = ipaddress.ip_address(host.split("%", 1)[0])
                except ValueError:
                    ip = None
                if ip is not None:
                    _check_public_literal(ip)
        return cleaned
    if parts.scheme == "http" and (is_loopback or is_ts):
        return cleaned
    raise ValueError("direct_url 仅允许 https://、回环地址或 *.ts.net Tailscale 内网地址")


def _validate_direct_token_env(raw_env: str) -> str:
    env_name = (raw_env or "").strip()
    if not env_name:
        return ""
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", env_name):
        raise ValueError("direct_token_env 格式无效")
    if not any(env_name.startswith(prefix) for prefix in _ALLOWED_DIRECT_TOKEN_ENV_PREFIXES):
        raise ValueError(
            "direct_token_env 仅允许使用受控前缀（BOTHEART_NODE_ / BOTHEART_AGENTMETER_ / BOTHEART_EXT_），防止读取核心敏感凭据"
        )
    return env_name


def _validate_unix_socket(raw_sock: str) -> str:
    sock = (raw_sock or "").strip()
    if not sock:
        return ""
    if ".." in Path(sock).parts or not os.path.isabs(sock):
        raise ValueError("unix_socket 必须是无路径穿越的绝对路径")
    if os.path.islink(sock):
        raise ValueError("unix_socket 禁止使用符号链接")
    real_sock = os.path.realpath(sock)
    allowed_roots = ("/run/botheart-nodes/", "/tmp/botheart-nodes/", "/app/data/nodes/")
    norm_sock = sock.replace("\\", "/")
    norm_real = real_sock.replace("\\", "/")
    if not any(norm_sock.startswith(r) and norm_real.startswith(r) for r in allowed_roots):
        raise ValueError("unix_socket 必须位于专用节点运行目录（/run/botheart-nodes/、/tmp/botheart-nodes/ 或 /app/data/nodes/）内")
    return sock


class NodeHub:
    """BotHeart 中心分支节点注册与双模调度中枢。"""

    def __init__(self, store_path: Path | None = None) -> None:
        self._store_path: Path | None = store_path
        self._nodes: dict[str, NodeRecord] = {}
        self._sessions: dict[str, _ReverseWsSession] = {}
        self._generations: dict[str, int] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._http_sessions: dict[tuple[str, str], tuple[asyncio.AbstractEventLoop, aiohttp.ClientSession]] = {}
        if store_path is not None:
            self.load(store_path)

    def _schedule_session_close(self, old_loop: asyncio.AbstractEventLoop, sess: aiohttp.ClientSession) -> None:
        if sess.closed:
            return
        try:
            if not old_loop.is_closed() and old_loop.is_running():
                old_loop.call_soon_threadsafe(lambda: old_loop.create_task(sess.close()))
        except RuntimeError:
            pass

    def _get_pooled_session(
        self, pool_key: tuple[str, str], connector_factory
    ) -> aiohttp.ClientSession:
        """按传输目标与事件循环复用 Direct/UnixSocket 连接池，避免每次请求新建连接器（N-09）。"""
        loop = asyncio.get_running_loop()
        entry = self._http_sessions.get(pool_key)
        if entry is not None:
            old_loop, sess = entry
            if old_loop is loop and not sess.closed:
                return sess
            self._http_sessions.pop(pool_key, None)
            self._schedule_session_close(old_loop, sess)
        if len(self._http_sessions) >= 32:
            evict_key = next(iter(self._http_sessions))
            old_loop, old_sess = self._http_sessions.pop(evict_key)
            self._schedule_session_close(old_loop, old_sess)
        connector = connector_factory()
        sess = aiohttp.ClientSession(
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            **({"connector": connector} if connector is not None else {}),
        )
        self._http_sessions[pool_key] = (loop, sess)
        return sess

    async def close(self) -> None:
        """关闭所有池化 HTTP 会话与在途 Reverse WS 会话。"""
        for _, (_, sess) in list(self._http_sessions.items()):
            with contextlib.suppress(Exception):
                if not sess.closed:
                    await sess.close()
        self._http_sessions.clear()
        for sess in list(self._sessions.values()):
            with contextlib.suppress(Exception):
                await sess.close("hub_shutdown")
        self._sessions.clear()

    def configure_store(self, store_path: Path) -> None:
        self._store_path = store_path
        self.load(store_path)

    def load(self, store_path: Path) -> None:
        self._store_path = store_path
        self._nodes.clear()
        if not store_path.is_file():
            return
        try:
            raw = json.loads(store_path.read_text(encoding="utf-8"))
        except Exception:
            return
        items = raw.get("nodes") if isinstance(raw, dict) else []
        if isinstance(items, list):
            for it in items:
                if not isinstance(it, dict):
                    continue
                try:
                    rec = NodeRecord.from_storage_dict(it)
                    self._nodes[rec.node_id] = rec
                except ValueError:
                    continue

    def _persist(self) -> None:
        if self._store_path is None:
            return
        self._store_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "nodes": [n.to_storage_dict() for n in sorted(self._nodes.values(), key=lambda x: x.node_id)],
        }
        fd, tmp = tempfile.mkstemp(prefix=".nodes-", suffix=".json", dir=str(self._store_path.parent))
        os.close(fd)
        tmp_path = Path(tmp)
        try:
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, self._store_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def register_node(
        self,
        *,
        node_id: str,
        title: str = "",
        trust_tier: TrustTier = "managed_node",
        transport_mode: TransportMode = "reverse_ws",
        direct_url: str = "",
        unix_socket: str = "",
        direct_host_header: str = "",
        direct_token_env: str = "",
        allowed_services: dict[str, list[dict[str, Any]]] | None = None,
    ) -> tuple[NodeRecord, str]:
        """注册或更新节点并签发一次性独立节点令牌（仅此次返回明文，存储仅留 SHA-256）。"""
        nid = validate_node_id(node_id)
        if trust_tier not in ("legacy_http", "managed_node"):
            raise ValueError(f"非法 trust_tier: {trust_tier!r}")
        if transport_mode not in ("direct", "unix_socket", "reverse_ws"):
            raise ValueError(f"非法 transport_mode: {transport_mode!r}")
        cleaned_direct_url = _validate_direct_url(direct_url) if direct_url else ""
        cleaned_sock = _validate_unix_socket(unix_socket) if unix_socket else ""
        cleaned_token_env = _validate_direct_token_env(direct_token_env) if direct_token_env else ""
        cleaned_host_hdr = _validate_host_header(direct_host_header) if direct_host_header else ""
        token = "bhn_" + secrets.token_urlsafe(32)
        rec = NodeRecord(
            node_id=nid,
            title=(title or nid).strip(),
            trust_tier=trust_tier,
            transport_mode=transport_mode,
            direct_url=cleaned_direct_url,
            unix_socket=cleaned_sock,
            direct_host_header=cleaned_host_hdr,
            direct_token_env=cleaned_token_env,
            allowed_services=dict(allowed_services or {}),
            token_hash=_hash_token(token),
            enabled=True,
        )
        self._nodes[nid] = rec
        self._persist()
        old = self._sessions.pop(nid, None)
        if old is not None:
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(old.close("node_reregistered"))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
            except RuntimeError:
                old._closed = True
        sync_bus.bump("extension:nodes:state", actor="node_hub")
        return rec, token

    async def rotate_token(self, node_id: str) -> str:
        nid = validate_node_id(node_id)
        lock = self._session_locks.setdefault(nid, asyncio.Lock())
        async with lock:
            rec = self._nodes.get(nid)
            if rec is None:
                raise KeyError(f"节点不存在：{nid}")
            token = "bhn_" + secrets.token_urlsafe(32)
            rec.token_hash = _hash_token(token)
            self._persist()
            old = self._sessions.pop(nid, None)
            if old is not None:
                await old.close("token_rotated")
            sync_bus.bump("extension:nodes:state", actor="node_hub")
            return token

    async def delete_node(self, node_id: str) -> bool:
        nid = validate_node_id(node_id)
        lock = self._session_locks.setdefault(nid, asyncio.Lock())
        async with lock:
            rec = self._nodes.pop(nid, None)
            if rec is None:
                return False
            self._persist()
            old = self._sessions.pop(nid, None)
            if old is not None:
                await old.close("node_revoked")
            if rec.unix_socket:
                sock_key = ("unix", os.path.realpath(rec.unix_socket))
                entry = self._http_sessions.pop(sock_key, None)
                if entry is not None:
                    old_loop, sess = entry
                    if not sess.closed:
                        with contextlib.suppress(Exception):
                            await sess.close()
            sync_bus.bump("extension:nodes:state", actor="node_hub")
            return True

    def authenticate_token(self, token: str) -> NodeRecord | None:
        tok = (token or "").strip()
        if not tok:
            return None
        digest = _hash_token(tok)
        for rec in self._nodes.values():
            if rec.enabled and rec.token_hash and hmac.compare_digest(rec.token_hash, digest):
                return rec
        return None

    async def attach_ws_session(
        self,
        rec: NodeRecord,
        ws: Any,
        *,
        instance_id: str,
        agent_version: str,
        services_raw: list[dict[str, Any]],
        token: str | None = None,
        welcome_limits: dict[str, Any] | None = None,
    ) -> _ReverseWsSession:
        """接管新 WS 会话：复验节点与令牌未在握手窗口内被删/轮换，先完成 welcome 握手再对外发布会话（N-01）。"""
        lock = self._session_locks.setdefault(rec.node_id, asyncio.Lock())
        async with lock:
            current = self._nodes.get(rec.node_id)
            if current is None or not current.enabled:
                raise PermissionError(f"节点 {rec.node_id} 已停用或被删除")
            if token is not None:
                if not token or not hmac.compare_digest(current.token_hash, _hash_token(token)):
                    raise PermissionError(f"节点 {rec.node_id} 令牌已在握手期间轮换")
            elif current.token_hash != rec.token_hash:
                raise PermissionError(f"节点 {rec.node_id} 令牌已在握手期间轮换")
            declared: dict[str, list[NodeRouteRule]] = {}
            for svc in list(services_raw)[:32]:
                if not isinstance(svc, dict):
                    continue
                try:
                    sid = validate_service_id(str(svc.get("id") or ""))
                except ValueError:
                    continue
                rules: list[NodeRouteRule] = []
                for r in list(svc.get("routes") or [])[:64]:
                    if isinstance(r, dict):
                        rules.append(NodeRouteRule.from_dict(r))
                declared[sid] = rules

            gen = self._generations.get(rec.node_id, 0) + 1
            self._generations[rec.node_id] = gen
            sid = "sess-" + uuid.uuid4().hex[:12]

            old = self._sessions.get(rec.node_id)
            sess = _ReverseWsSession(
                rec.node_id,
                ws,
                session_id=sid,
                generation=gen,
                instance_id=instance_id,
                agent_version=agent_version,
                declared_services=declared,
            )
            if welcome_limits is not None:
                try:
                    await asyncio.wait_for(
                        sess.send_json({
                            "v": 1,
                            "type": "welcome",
                            "session_id": sess.session_id,
                            "generation": sess.generation,
                            "limits": welcome_limits,
                        }),
                        timeout=5.0,
                    )
                except BaseException:
                    with contextlib.suppress(Exception):
                        await sess.close("welcome_failed")
                    raise
            # welcome 发送让出事件循环后二次复验节点存在与凭据未轮换，阻断吊销/轮换窗口旧节点复活（P1-6）
            recheck = self._nodes.get(rec.node_id)
            expected_hash = _hash_token(token) if token is not None else rec.token_hash
            if recheck is None or not recheck.enabled or not hmac.compare_digest(recheck.token_hash, expected_hash):
                await sess.close("revoked_during_handshake")
                raise PermissionError(f"节点 {rec.node_id} 在握手期间被删除或令牌已轮换")
            self._sessions[rec.node_id] = sess
            if old is not None:
                await old.close("replaced_by_new_generation")
            sync_bus.bump("extension:nodes:state", actor="node_ws")
            return sess

    async def detach_ws_session(self, sess: _ReverseWsSession, reason: str = "disconnected") -> None:
        # 只有当前仍挂着该 generation 会话时才移除，绝不误删已被新会话取代的条目
        cur = self._sessions.get(sess.node_id)
        if cur is sess:
            self._sessions.pop(sess.node_id, None)
            sync_bus.bump("extension:nodes:state", actor="node_ws")
        await sess.close(reason)

    def get_node(self, node_id: str) -> NodeRecord | None:
        return self._nodes.get((node_id or "").strip().lower())

    def list_nodes_with_status(self) -> list[dict[str, Any]]:
        now = time.time()
        out: list[dict[str, Any]] = []
        for rec in sorted(self._nodes.values(), key=lambda x: x.node_id):
            sess = self._sessions.get(rec.node_id)
            if rec.transport_mode == "reverse_ws":
                if sess is not None and not sess._closed:
                    age = max(0.0, now - sess.last_heartbeat_at)
                    transport_st = "connected"
                    node_st = "ready" if age <= 60.0 else "degraded"
                    runtime = {
                        "transport_status": transport_st,
                        "node_status": node_st,
                        "service_statuses": dict(sess.service_statuses),
                        "session_id": sess.session_id,
                        "generation": sess.generation,
                        "agent_version": sess.agent_version,
                        "in_flight": sess.in_flight,
                        "last_heartbeat_age_s": round(age, 1),
                        "declared_services": list(sess.declared_services.keys()),
                    }
                else:
                    runtime = {
                        "transport_status": "disconnected",
                        "node_status": "offline",
                        "service_statuses": {},
                        "generation": self._generations.get(rec.node_id, 0),
                        "declared_services": [],
                    }
            else:
                runtime = {
                    "transport_status": "configured",
                    "node_status": "ready" if rec.enabled else "disabled",
                    "service_statuses": {},
                    "declared_services": list(rec.allowed_services.keys()),
                }
            out.append({**rec.to_public_dict(), "runtime": runtime})
        return out

    def _resolve_authorized_route(
        self,
        rec: NodeRecord,
        service: str,
        method: str,
        path: str,
        sess: _ReverseWsSession | None,
    ) -> NodeRouteRule:
        """执行中心策略 ∩ 节点声明能力的双向交集授权校验（受管节点默认 fail-closed）。"""
        # 1. 受管节点必须显式配置中心 allowed_services 白名单，禁止空表放行
        if rec.trust_tier != "legacy_http" and not rec.allowed_services:
            raise NodeCallError("FORBIDDEN_ROUTE", f"受管节点 {rec.node_id} 未配置允许的服务路由白名单")
        hub_rules_raw = rec.allowed_services.get(service) if rec.allowed_services else None
        hub_matched: NodeRouteRule | None = None
        if rec.allowed_services:
            if not hub_rules_raw:
                raise NodeCallError("FORBIDDEN_ROUTE", f"中心策略未授权节点 {rec.node_id} 的服务 {service}")
            for raw in hub_rules_raw:
                rule = NodeRouteRule.from_dict(raw)
                if match_route(rule.path, rule.method, method, path):
                    hub_matched = rule
                    break
            if hub_matched is None:
                raise NodeCallError("FORBIDDEN_ROUTE", f"中心策略拒绝 {service} {method} {path}")

        # 2. 对 Reverse WS 受管节点，还必须命中节点实际声明的能力（且不得由节点降级中心声明的更严格语义）
        if sess is not None:
            node_rules = sess.declared_services.get(service)
            if not node_rules:
                raise NodeCallError("FORBIDDEN_ROUTE", f"节点 {rec.node_id} 未声明服务 {service}")
            for rule in node_rules:
                if match_route(rule.path, rule.method, method, path):
                    if hub_matched is not None and _SEMANTICS_RANK.get(hub_matched.semantics, 2) > _SEMANTICS_RANK.get(rule.semantics, 2):
                        return NodeRouteRule(
                            id=rule.id,
                            method=rule.method,
                            path=rule.path,
                            semantics=hub_matched.semantics,
                        )
                    return rule
            raise NodeCallError("FORBIDDEN_ROUTE", f"节点 {rec.node_id} 未开放路由 {service} {method} {path}")

        if hub_matched is not None:
            return hub_matched
        if rec.trust_tier != "legacy_http":
            raise NodeCallError("FORBIDDEN_ROUTE", f"受管节点 {rec.node_id} 未配置允许的服务路由白名单")
        # legacy_http 无显式白名单时按 HTTP 方法保守判定幂等性
        default_sem: RouteSemantics = "read_only" if method in ("GET", "HEAD") else "non_idempotent"
        return NodeRouteRule(id="legacy", method=method, path=path, semantics=default_sem)

    async def call_service(
        self,
        node_id: str,
        service: str,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        json_body: Any = None,
        timeout_s: float = 10.0,
    ) -> NodeHttpResponse:
        """统一节点服务调用入口（透明屏蔽 Direct / UnixSocket / Reverse WS 传输差异）。"""
        nid = validate_node_id(node_id)
        sid = validate_service_id(service)
        m = (method or "GET").strip().upper()
        if m not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            raise NodeCallError("BAD_PROTOCOL", f"不支持的 HTTP 方法：{method!r}")
        clean_path = validate_service_path(path)
        rec = self._nodes.get(nid)
        if rec is None or not rec.enabled:
            raise NodeCallError("NODE_OFFLINE", f"节点 {nid} 未注册或已禁用")

        clean_query = {str(k): str(v) for k, v in (query or {}).items()}
        clean_hdrs: dict[str, str] = {}
        for k, v in (headers or {}).items():
            lk = str(k).strip().lower()
            sv = str(v)
            if lk in _HOP_BY_HOP or "\r" in lk or "\n" in lk or "\r" in sv or "\n" in sv:
                continue
            clean_hdrs[lk] = sv
        payload = body
        if json_body is not None:
            payload = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            clean_hdrs.setdefault("content-type", "application/json")
        eff_timeout = max(0.5, min(_MAX_TIMEOUT_S, float(timeout_s)))

        if rec.transport_mode == "reverse_ws":
            sess = self._sessions.get(nid)
            if sess is None or sess._closed:
                raise NodeCallError("NODE_OFFLINE", f"节点 {nid} 反向隧道当前离线")
            if sess.last_heartbeat_at > 0 and (time.time() - sess.last_heartbeat_at) > 75.0:
                raise NodeCallError("NODE_OFFLINE", f"节点 {nid} 心跳已超时，判定离线")
            route = self._resolve_authorized_route(rec, sid, m, clean_path, sess)
            return await sess.dispatch_http(
                service=sid,
                route=route,
                method=m,
                path=clean_path,
                query=clean_query,
                headers=clean_hdrs,
                body=payload,
                timeout_s=eff_timeout,
            )

        # Direct HTTP(S) / UnixSocket 传输（同一策略与安全红线：禁跟随 3xx、限响应字节、未知结果不重试）
        route = self._resolve_authorized_route(rec, sid, m, clean_path, None)
        if rec.transport_mode == "unix_socket":
            import stat as _stat
            try:
                _validate_unix_socket(rec.unix_socket)
                real_sock = os.path.realpath(rec.unix_socket)
                st = os.lstat(real_sock)
            except (OSError, ValueError):
                real_sock = ""
                st = None
            if not real_sock or st is None or not _stat.S_ISSOCK(st.st_mode):
                raise NodeCallError("NODE_OFFLINE", f"节点 {nid} Unix Socket 不可达或路径校验失败")
            base_url = "http://localhost"
            pool_key = ("unix", real_sock)
            connector_factory = lambda sock=real_sock: aiohttp.UnixConnector(path=sock, limit=16)
            if rec.direct_host_header:
                clean_hdrs["host"] = rec.direct_host_header
            transport_name = "unix_socket"
        else:
            if not rec.direct_url:
                raise NodeCallError("NODE_OFFLINE", f"节点 {nid} 未配置 direct_url")
            base_url = rec.direct_url
            host = (urlsplit(base_url).hostname or "").lower()
            is_loopback = host in ("127.0.0.1", "localhost", "::1")
            is_ts = host.endswith(".ts.net") and len(host) > len(".ts.net")
            if is_loopback or is_ts:
                pool_key = ("direct", "trusted")
                connector_factory = lambda: aiohttp.TCPConnector(limit=32, limit_per_host=8)
            else:
                from botheart.media.images import _PublicResolver
                pool_key = ("direct", "public")
                connector_factory = lambda: aiohttp.TCPConnector(
                    resolver=_PublicResolver(), use_dns_cache=False, limit=32, limit_per_host=8
                )
            transport_name = "direct"

        if rec.direct_token_env:
            tok_val = os.environ.get(rec.direct_token_env, "").strip()
            if not tok_val or "\r" in tok_val or "\n" in tok_val:
                raise NodeCallError("UPSTREAM_ERROR", f"节点 {nid} 环境变量 {rec.direct_token_env} 缺失或包含非法换行")
            clean_hdrs["authorization"] = f"Bearer {tok_val}"

        qs = urlencode(clean_query) if clean_query else ""
        url = f"{base_url}{clean_path}" + (f"?{qs}" if qs else "")
        timeout = aiohttp.ClientTimeout(total=eff_timeout)
        try:
            session = self._get_pooled_session(pool_key, connector_factory)
            async with session.request(
                m,
                url,
                headers=clean_hdrs,
                data=payload if payload else None,
                allow_redirects=False,
                timeout=timeout,
            ) as resp:
                ctype = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                is_json = ctype == "application/json" or ctype.endswith("+json")
                max_bytes = _MAX_JSON_RESPONSE_BYTES if is_json else _MAX_RESPONSE_BYTES
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise NodeCallError(
                            "RESPONSE_TOO_LARGE",
                            "节点 JSON 响应超过 1 MiB 上限" if is_json else "节点响应超过 8 MiB 上限",
                        )
                out_hdrs = {
                    k.lower(): v
                    for k, v in resp.headers.items()
                    if k.lower() in _ALLOWED_NODE_RESP_HEADERS
                }
                return NodeHttpResponse(
                    status=resp.status,
                    headers=out_hdrs,
                    body=bytes(buf),
                    route_id=route.id,
                    semantics=route.semantics,
                    transport=transport_name,
                )
        except NodeCallError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            if route.semantics == "non_idempotent":
                raise NodeCallError(
                    "OUTCOME_UNKNOWN",
                    f"直连请求中断（{type(exc).__name__}），操作可能已执行，请先检查目标状态。",
                    outcome_unknown=True,
                ) from None
            raise NodeCallError("NODE_OFFLINE", f"无法连接节点 {nid}：{exc}") from None

    def clear(self) -> None:
        self._nodes.clear()
        self._sessions.clear()
        self._generations.clear()
        for _, (old_loop, sess) in list(self._http_sessions.items()):
            self._schedule_session_close(old_loop, sess)
        self._http_sessions.clear()


node_hub = NodeHub()
