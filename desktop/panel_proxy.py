"""本地面板静态服务 + `/api` 流式反向代理。

面板（pywebview）在用户本机加载静态页面，业务请求仍打到远端 BotHeart：
本模块把 `127.0.0.1:<port>` 暴露给 webview，`/api` 与 `/api/...` 原样转发到
`api_url`（通常是 SSH 隧道后的生产后端）；`/` 返回本地 `index.html`，
`/static/*` 映射静态目录（页面里的资源就是这些绝对路径），其余路径 404。

设计约束（见 docs/superpowers/plans/2026-10-27-local-panel-remote-api.md）：

- 只监听回环地址，绝不对外暴露；
- `api_url` 只接受无凭据、无 query、无 fragment、无路径的 http/https origin；
- 只转发 `/api`，方法/原始路径/原始 query/请求体/授权头忠实传递，不重试；
- 上游状态码（含 401/409/500）与响应体原样返回，不包装成 200；
- 响应按 64 KiB 分块下传，首块不必等上游结束，绝不整包缓冲；
- 响应头已发出后上游中断：截断流，不改写为 502；
- 上游提前回包（401/413 等）时立刻流式下传，不排空剩余请求体，并告知下游关连接；
- 断连监听先让位给上传写任务（两者共用同一个 ASGI `receive()`），避免互抢消息；
- 上游连接只在「请求体完整写出 + 响应体读完」时才回池，否则一律关闭；
- 剔除 hop-by-hop 头（含 Connection 头里点名的自定义头）；
- 连接超时 10s、读取超时 300s；
- 生命周期：专用线程跑 Uvicorn，`start()` 等就绪，`stop()` join 并关闭上游会话。
"""

from __future__ import annotations

import json

import asyncio
import contextlib
import hmac
import html as _html
import ipaddress
import logging
import secrets
import socket
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import uvicorn
import yarl
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.responses import StreamingResponse
from starlette.staticfiles import StaticFiles

logger = logging.getLogger(__name__)

CHUNK_SIZE = 64 * 1024
CONNECT_TIMEOUT = 10.0
READ_TIMEOUT = 300.0
# 掐断未完成上传时等待写任务收尾的上限；正常情况立即返回。
UPLOAD_ABORT_TIMEOUT = 5.0

# RFC 7230 §6.1 的逐跳头：不得跨代理转发。
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

PROXY_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]


def normalize_api_url(api_url: str) -> str:
    """校验并归一化上游地址，只保留 `scheme://host[:port]`。

    拒绝：非 http/https、无主机、带 userinfo、带 query/fragment、带路径。
    """
    text = (api_url or "").strip()
    if not text:
        raise ValueError("api_url 不能为空")
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"api_url 只支持 http/https，收到 {api_url!r}")
    if not parts.hostname:
        raise ValueError(f"api_url 缺少主机名：{api_url!r}")
    if parts.username is not None or parts.password is not None:
        raise ValueError("api_url 不得包含用户名或密码（token 只放在 Authorization 头）")
    if parts.query or parts.fragment:
        raise ValueError("api_url 不得包含查询串或片段")
    if parts.path not in ("", "/"):
        raise ValueError("api_url 不得包含路径（代理固定转发 /api）")
    try:
        port = parts.port
    except ValueError as exc:  # 端口非数字 / 越界
        raise ValueError(f"api_url 端口非法：{api_url!r}") from exc
    host = parts.hostname
    if parts.scheme == "http":
        is_loopback = host.lower() == "localhost"
        if not is_loopback:
            try:
                is_loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                is_loopback = False
        if not is_loopback:
            raise ValueError("非本机回环 api_url 必须使用 https（禁止明文 HTTP 传输管理员令牌）")
    if ":" in host:  # IPv6 字面量
        host = f"[{host}]"
    return f"{parts.scheme}://{host}:{port}" if port is not None else f"{parts.scheme}://{host}"


def normalize_loopback_host(host: str) -> str:
    """只允许回环地址；`localhost` 归一化为 127.0.0.1。"""
    text = (host or "").strip()
    if not text:
        raise ValueError("host 不能为空")
    if text.lower() == "localhost":
        return "127.0.0.1"
    try:
        ip = ipaddress.ip_address(text)
    except ValueError as exc:
        raise ValueError(f"host 必须是回环地址，收到 {host!r}") from exc
    if ip.version != 4 or not ip.is_loopback:
        raise ValueError(f"面板代理只能监听 IPv4 回环地址，拒绝 {host!r}")
    return str(ip)


def _connection_tokens(source) -> list[str]:
    """取出所有 Connection 头的值（aiohttp multidict / starlette Headers 各有 API）。"""
    getall = getattr(source, "getall", None)
    if callable(getall):
        values = getall("connection", [])
    else:
        getlist = getattr(source, "getlist", None)
        values = getlist("connection") if callable(getlist) else [source.get("connection") or ""]
    return [v for v in values if v]


def _drop_headers(source, extra: Sequence[str] = ()) -> set[str]:
    """逐跳头 + Connection 头点名的头 + 额外头，统一小写。"""
    drop = set(HOP_BY_HOP) | {name.lower() for name in extra}
    for value in _connection_tokens(source):
        for token in value.split(","):
            token = token.strip().lower()
            if token:
                drop.add(token)
    return drop


async def _block_redirect(_session, _trace_config_ctx, _params) -> None:
    raise aiohttp.ClientError("上游 3xx 重定向已阻断")


def _no_redirect_trace_config() -> aiohttp.TraceConfig:
    tc = aiohttp.TraceConfig()
    tc.on_request_redirect.append(_block_redirect)
    return tc


class _ProxyStream(StreamingResponse):
    """流式回传上游响应，并保留原始响应头（含重复 `Set-Cookie`）。

    Starlette 的 `Response.init_headers` 只接受 Mapping，会丢掉重复头，所以构造后
    直接覆盖 `raw_headers`。

    上传写任务（aiohttp 把下游请求体写给上游）同样在 `receive()` 上取数据，与
    `StreamingResponse` 的断连监听是两个消费者；所以断连监听必须先等写任务收手，
    否则会互抢 ASGI 消息（body 被监听吞掉、或 disconnect 被写任务吞掉）。
    """

    def __init__(
        self,
        status_code: int,
        raw_headers: list[tuple[bytes, bytes]],
        chunks: AsyncIterator[bytes],
        upload_writer: asyncio.Task | None = None,
        finish: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(content=chunks, status_code=status_code, media_type=None)
        self.raw_headers = list(raw_headers)
        self._upload_writer = upload_writer
        self._finish = finish

    async def listen_for_disconnect(self, receive) -> None:
        writer = self._upload_writer
        if writer is not None and not writer.done():
            # 先等上传写任务结束（`asyncio.wait` 不会取消它），再监听断连。
            await asyncio.wait({writer})
        await super().listen_for_disconnect(receive)

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # 收尾：还连接 / 掐断未完成上传，再关流生成器；三者都幂等。
            if self._finish is not None:
                with contextlib.suppress(Exception):
                    await self._finish()
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(RuntimeError):
                    await aclose()


async def _aclose_body(body: AsyncIterator[bytes] | None) -> None:
    """关掉请求体生成器；它正被上传写任务占用时 `aclose` 会抛 RuntimeError。"""
    aclose = getattr(body, "aclose", None) if body is not None else None
    if aclose is not None:
        with contextlib.suppress(RuntimeError):
            await aclose()


def _uploaded(writer: asyncio.Task | None) -> bool:
    """上传写任务正常结束 = 请求体已按 Content-Length 全部写给上游。

    写任务被取消（客户端中途断开）或抛异常（含 `ClientDisconnect`）都意味着请求体
    只发出了一部分。这里顺带取走写任务的异常，避免 asyncio 打
    "Task exception was never retrieved" 噪音日志。
    """
    return (
        writer is not None
        and writer.done()
        and not writer.cancelled()
        and writer.exception() is None
    )


class _LogCapture(logging.Handler):
    """抓取 Uvicorn 启动期日志，用于把绑定失败等原因带进异常信息。"""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        with contextlib.suppress(Exception):
            self.records.append(record.getMessage())

    def text(self) -> str:
        return "；".join(self.records[-3:])


_DESKTOP_SESSION_COOKIE = "bh_desktop_session"


def _strip_cookie_key(cookie_header: str, drop_key: str) -> str:
    """从 Cookie 请求头中剔除本地桌面会话键，避免本地网关凭据泄露到上游。"""
    if not cookie_header:
        return ""
    kept: list[str] = []
    for part in cookie_header.split(";"):
        piece = part.strip()
        if not piece:
            continue
        k = piece.split("=", 1)[0].strip()
        if k == drop_key:
            continue
        kept.append(piece)
    return "; ".join(kept)


def _render_recovery_html(
    *,
    reason_code: str,
    title: str,
    detail: str,
    api_url: str,
) -> str:
    safe_code = _html.escape(reason_code or "offline")
    safe_title = _html.escape(title or "暂时无法连接到 BotHeart 中心")
    safe_detail = _html.escape(detail or "请确认网络连接或 SSH 隧道正常后点击重试。")
    safe_target = _html.escape(api_url)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>BotHeart 桌面恢复模式</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    background: #0b0e14; color: #e6ebf5; font: 14px/1.6 system-ui, -apple-system, "Segoe UI", sans-serif;
  }}
  .box {{
    width: min(520px, 90vw); padding: 24px 28px; border-radius: 14px;
    background: #131823; border: 1px solid #263147; box-shadow: 0 18px 48px rgba(0,0,0,.45);
  }}
  .tag {{
    display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 12px;
    background: rgba(235, 168, 52, .16); color: #f6c25b; border: 1px solid rgba(235, 168, 52, .35);
  }}
  h1 {{ margin: 12px 0 6px; font-size: 20px; }}
  p {{ margin: 6px 0; color: #aab6cc; }}
  code {{ font-family: ui-monospace, Consolas, monospace; color: #cfe2ff; }}
  .actions {{ margin-top: 18px; display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }}
  button {{
    cursor: pointer; padding: 8px 16px; border-radius: 8px; border: 1px solid #39629c;
    background: #23508f; color: #fff; font-weight: 600;
  }}
  button:disabled {{ opacity: .55; cursor: wait; }}
  #probeMsg {{ font-size: 12px; color: #9db0ce; }}
</style>
</head>
<body>
  <main class="box" role="main">
    <span class="tag">RECOVERY · {safe_code}</span>
    <h1>{safe_title}</h1>
    <p>{safe_detail}</p>
    <p>目标中心：<code>{safe_target}</code>（仅允许已验证可信连接，绝不自动降级）</p>
    <div class="actions">
      <button id="btnRetry" type="button">重新检测并连接</button>
      <span id="probeMsg" role="status" aria-live="polite"></span>
    </div>
  </main>
  <script>
  (function () {{
    const btn = document.getElementById("btnRetry");
    const msg = document.getElementById("probeMsg");
    async function probe() {{
      btn.disabled = true;
      msg.textContent = "正在校验中心连接与身份…";
      try {{
        const res = await fetch("/__desktop/probe", {{ method: "POST", cache: "no-store" }});
        const data = await res.json().catch(() => ({{}}));
        if (res.ok && data.ok) {{
          msg.textContent = "连接已恢复，正在进入面板…";
          window.location.replace("/");
          return;
        }}
        msg.textContent = data.detail || ("中心仍不可用（HTTP " + res.status + "）");
      }} catch (e) {{
        msg.textContent = "本地网关探测失败：" + String(e);
      }} finally {{
        btn.disabled = false;
      }}
    }}
    btn.addEventListener("click", probe);
  }})();
  </script>
</body>
</html>"""


class PanelProxy:
    """本地面板安全网关：支持 Server-First 远端静态代理、短期桌面会话隔离与本地恢复界面。"""

    def __init__(
        self,
        static_dir: Path | None,
        api_url: str,
        host: str = "127.0.0.1",
        port: int = 8765,
        *,
        server_first: bool = False,
        upstream_token: str = "",
        require_desktop_session: bool = False,
        initial_recovery: dict[str, str] | None = None,
    ) -> None:
        self.static_dir = Path(static_dir) if static_dir is not None else None
        self.api_url = normalize_api_url(api_url)
        self.host = normalize_loopback_host(host)
        if isinstance(port, bool) or not isinstance(port, int):
            raise ValueError(f"port 必须是整数，收到 {port!r}")
        if not 0 <= port <= 65535:
            raise ValueError(f"port 超出范围：{port}")
        self.port = port
        self.server_first = bool(server_first)
        self._upstream_token = (upstream_token or "").strip()
        self.require_desktop_session = bool(require_desktop_session)
        self._session_id = secrets.token_urlsafe(32)
        self._boot_ticket: str | None = secrets.token_urlsafe(32)
        self._recovery_state: dict[str, str] = dict(initial_recovery or {})
        self.start_timeout = 15.0
        self.stop_timeout = 15.0

        self._api_base = self.api_url.rstrip("/")
        self._bound_port: int | None = None
        self._thread: threading.Thread | None = None
        self._server: uvicorn.Server | None = None
        self._session: aiohttp.ClientSession | None = None
        self._thread_error: BaseException | None = None
        self._log_capture: _LogCapture | None = None
        self._app: FastAPI | None = None

    # ---- 生命周期 -------------------------------------------------------

    @property
    def url(self) -> str:
        """面板地址；`port=0` 时 `start()` 之后才是实际端口。"""
        port = self._bound_port if self._bound_port is not None else self.port
        return f"http://{self.host}:{port}"

    @property
    def boot_url(self) -> str:
        """一次性桌面会话引导 URL（仅供 pywebview 启动时加载一次，消费后即销毁）。"""
        if not self.require_desktop_session or not self._boot_ticket:
            return self.url + "/"
        return f"{self.url}/__desktop/boot?ticket={self._boot_ticket}"

    @property
    def recovery_url(self) -> str:
        return f"{self.url}/__desktop/recovery"

    def set_recovery_state(self, *, code: str, title: str, detail: str) -> None:
        self._recovery_state = {"code": code, "title": title, "detail": detail}

    def clear_recovery_state(self) -> None:
        self._recovery_state = {}

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> None:
        """在专用线程启动 Uvicorn 并等待就绪；失败抛 RuntimeError。"""
        if self.running:
            raise RuntimeError("面板代理已在运行")
        if not self.server_first:
            if self.static_dir is None or not self.static_dir.is_dir():
                raise ValueError(f"静态目录不存在：{self.static_dir}")
            if not (self.static_dir / "index.html").is_file():
                raise ValueError(f"静态目录缺少 index.html：{self.static_dir}")
        if self.port:
            self._assert_port_free()

        self._thread_error = None
        self._bound_port = None
        app = self._build_app()
        self._app = app

        capture = _LogCapture()
        self._log_capture = capture
        loggers = [logging.getLogger("uvicorn"), logging.getLogger("uvicorn.error")]
        for lg in loggers:
            lg.addHandler(capture)

        thread = threading.Thread(
            target=self._serve, args=(app,), name="panel-proxy", daemon=True
        )
        self._thread = thread
        thread.start()

        deadline = time.monotonic() + self.start_timeout
        try:
            while True:
                if self._thread_error is not None:
                    raise RuntimeError(f"面板代理启动失败：{self._failure_detail()}")
                server = self._server
                if server is not None and server.started:
                    self._bound_port = self._detect_bound_port(server)
                    # 启动期日志只用于诊断失败原因；成功后再挂着会随会话无界累积。
                    self._detach_capture()
                    return
                if not thread.is_alive():
                    raise RuntimeError(f"面板代理启动失败：{self._failure_detail()}")
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"面板代理启动超时（{self.start_timeout:.0f}s 内未就绪）"
                    )
                time.sleep(0.02)
        except BaseException:
            self._reset_after_failure()
            raise

    def stop(self) -> None:
        """停止服务、join 线程；lifespan 关闭时释放上游会话。"""
        server, thread = self._server, self._thread
        self._server = None
        self._thread = None
        self._bound_port = None
        self._app = None
        self._detach_capture()
        if server is None or thread is None:
            return
        server.should_exit = True
        thread.join(timeout=self.stop_timeout)
        if thread.is_alive():
            server.force_exit = True
            thread.join(timeout=5.0)
        if thread.is_alive():
            raise RuntimeError("面板代理未能停止（线程仍在运行）")

    # ---- 内部 -----------------------------------------------------------

    def _serve(self, app: FastAPI) -> None:
        config = uvicorn.Config(
            app,
            host=self.host,
            port=self.port,
            log_level="warning",
            log_config=None,
            access_log=False,
            lifespan="on",
            timeout_graceful_shutdown=5,
        )
        server = uvicorn.Server(config)
        self._server = server
        try:
            server.run()
        except BaseException as exc:  # noqa: BLE001 - 线程内启动失败要回传 start()
            self._thread_error = exc

    def _failure_detail(self) -> str:
        parts: list[str] = []
        exc = self._thread_error
        if exc is not None:
            parts.append(f"{type(exc).__name__}({exc})")
        capture = self._log_capture
        if capture is not None and capture.text():
            parts.append(capture.text())
        return "；".join(parts) or "服务线程已退出"

    def _reset_after_failure(self) -> None:
        thread, server = self._thread, self._server
        self._thread = None
        self._server = None
        self._bound_port = None
        self._app = None
        self._detach_capture()
        if thread is not None and thread.is_alive():
            # 启动超时 / 启动失败：让线程尽快退出，避免残留监听。
            if server is not None:
                server.should_exit = True
            thread.join(timeout=5.0)
            if thread.is_alive() and server is not None:
                server.force_exit = True
                thread.join(timeout=5.0)

    def _detach_capture(self) -> None:
        capture, self._log_capture = self._log_capture, None
        if capture is None:
            return
        for name in ("uvicorn", "uvicorn.error"):
            logging.getLogger(name).removeHandler(capture)

    def _detect_bound_port(self, server: uvicorn.Server) -> int:
        servers = getattr(server, "servers", None) or []
        for srv in servers:
            for sock in srv.sockets or ():
                addr = sock.getsockname()
                if isinstance(addr, tuple) and len(addr) >= 2:
                    return int(addr[1])
        return self.port

    def _assert_port_free(self) -> None:
        """显式探测端口占用，给出明确失败而不是等线程神秘退出。"""
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                probe.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            probe.bind((self.host, self.port))
        except OSError as exc:
            raise RuntimeError(
                f"面板代理端口 {self.host}:{self.port} 不可用：{exc}"
            ) from exc
        finally:
            probe.close()

    # ---- FastAPI 应用 ---------------------------------------------------

    def _allowed_hosts(self) -> set[str]:
        port = self._bound_port if self._bound_port is not None else self.port
        return {f"{self.host}:{port}", f"localhost:{port}", f"127.0.0.1:{port}"}

    def _allowed_origins(self) -> set[str]:
        return {f"http://{h}" for h in self._allowed_hosts()}

    def _check_gateway_security(
        self,
        request: Request,
        *,
        require_session: bool,
        allow_null_origin: bool = False,
    ) -> JSONResponse | None:
        """校验本地回环网关安全边界：防 DNS Rebinding、跨站 CSRF 与外部本地进程借用。"""
        if not self.require_desktop_session:
            return None
        host_hdr = (request.headers.get("host") or "").strip().lower()
        if not host_hdr or host_hdr not in self._allowed_hosts():
            return JSONResponse({"detail": "拒绝缺失或非本机回环 Host 请求"}, status_code=403)
        origin = (request.headers.get("origin") or "").strip().lower()
        if origin and origin not in self._allowed_origins():
            if not (allow_null_origin and origin == "null"):
                return JSONResponse({"detail": "拒绝跨源请求"}, status_code=403)
        if require_session:
            supplied = request.cookies.get(_DESKTOP_SESSION_COOKIE, "")
            if not supplied or not hmac.compare_digest(supplied, self._session_id):
                return JSONResponse({"detail": "需要有效的桌面会话认证"}, status_code=401)
        return None

    def _build_app(self) -> FastAPI:
        app = FastAPI(
            title="BotHeart 本地面板安全网关",
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
            lifespan=self._lifespan,
        )

        @app.get("/__desktop/boot", include_in_schema=False)
        async def desktop_boot(request: Request, ticket: str = "") -> Response:
            if not self.require_desktop_session:
                return RedirectResponse("/", status_code=302)
            err = self._check_gateway_security(request, require_session=False)
            if err is not None:
                return err
            expected = self._boot_ticket
            if not expected or not ticket or not hmac.compare_digest(ticket, expected):
                return JSONResponse({"detail": "无效或已消费的桌面引导票据"}, status_code=403)
            # 一次性消费，防止重复借用
            self._boot_ticket = None
            target = "/__desktop/recovery" if self._recovery_state else "/"
            resp = RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})
            resp.set_cookie(
                key=_DESKTOP_SESSION_COOKIE,
                value=self._session_id,
                httponly=True,
                samesite="strict",
                path="/",
            )
            return resp

        @app.get("/__desktop/recovery", include_in_schema=False)
        async def desktop_recovery(request: Request) -> Response:
            err = self._check_gateway_security(request, require_session=True)
            if err is not None:
                return err
            st = self._recovery_state or {
                "code": "offline",
                "title": "暂时无法连接到 BotHeart 中心",
                "detail": "远程中心暂不可达，请确认 SSH 隧道或 Tailscale 连接正常后点击重试。",
            }
            html = _render_recovery_html(
                reason_code=st.get("code", "offline"),
                title=st.get("title", "暂时无法连接到 BotHeart 中心"),
                detail=st.get("detail", ""),
                api_url=self.api_url,
            )
            return HTMLResponse(
                content=html,
                status_code=200,
                headers={
                    "Cache-Control": "no-store",
                    "Content-Security-Policy": "default-src 'self' 'unsafe-inline'; object-src 'none'; frame-ancestors 'none'",
                },
            )

        @app.post("/__desktop/probe", include_in_schema=False)
        async def desktop_probe(request: Request) -> Response:
            err = self._check_gateway_security(request, require_session=True)
            if err is not None:
                return err
            session = self._session
            if session is None:
                return JSONResponse({"ok": False, "detail": "本地网关尚未就绪"}, status_code=503)
            try:
                async with session.get(
                    f"{self._api_base}/api/panel/meta",
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=8.0),
                ) as resp:
                    if resp.status == 200:
                        buf = bytearray()
                        if hasattr(resp.content, "iter_chunked"):
                            async for chunk in resp.content.iter_chunked(4096):
                                buf.extend(chunk)
                                if len(buf) > 16384:
                                    return JSONResponse({"ok": False, "detail": "中心元数据超出大小上限"}, status_code=502)
                        else:
                            buf.extend(await resp.content.read(16385))
                            if len(buf) > 16384:
                                return JSONResponse({"ok": False, "detail": "中心元数据超出大小上限"}, status_code=502)
                        raw_meta = bytes(buf)
                        try:
                            data = json.loads(raw_meta.decode("utf-8"))
                        except (ValueError, UnicodeDecodeError):
                            return JSONResponse({"ok": False, "detail": "中心元数据格式无效"}, status_code=502)
                        if isinstance(data, dict) and data.get("product") == "BotHeart":
                            raw_min = data.get("bridge_min_version")
                            if raw_min is None:
                                min_bridge = 1
                            elif isinstance(raw_min, bool):
                                return JSONResponse({"ok": False, "detail": "中心元数据版本号无效"}, status_code=502)
                            else:
                                try:
                                    min_bridge = int(raw_min)
                                except (TypeError, ValueError):
                                    return JSONResponse({"ok": False, "detail": "中心元数据版本号无效"}, status_code=502)
                            if min_bridge > 1:
                                return JSONResponse(
                                    {"ok": False, "detail": f"中心要求桌面 Bridge v{min_bridge}，请更新 BotHeart.exe"},
                                    status_code=426,
                                )
                            self.clear_recovery_state()
                            return JSONResponse({"ok": True, "meta": data}, headers={"Cache-Control": "no-store"})
                        return JSONResponse(
                            {"ok": False, "detail": "目标地址身份校验未通过（非 BotHeart 中心）"},
                            status_code=502,
                        )
                    return JSONResponse({"ok": False, "detail": f"中心返回异常状态 HTTP {resp.status}"}, status_code=502)
            except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                return JSONResponse({"ok": False, "detail": f"中心暂不可达（{type(exc).__name__}）"}, status_code=502)

        @app.get("/", include_in_schema=False)
        async def index(request: Request) -> Response:
            err = self._check_gateway_security(request, require_session=True)
            if err is not None:
                return err
            if self._recovery_state:
                return RedirectResponse("/__desktop/recovery", status_code=302, headers={"Cache-Control": "no-store"})
            if self.server_first:
                resp = await self._forward(request, inject_auth=False, fallback_recovery=True)
                return resp
            assert self.static_dir is not None
            return FileResponse(self.static_dir / "index.html", media_type="text/html; charset=utf-8")

        @app.api_route("/api", methods=PROXY_METHODS)
        async def api_root(request: Request) -> Response:
            err = self._check_gateway_security(request, require_session=True)
            if err is not None:
                return err
            if self._recovery_state:
                return JSONResponse({"detail": "中心未通过身份校验，已阻断转发"}, status_code=503)
            return await self._forward(request, inject_auth=True)

        @app.api_route("/api/{path:path}", methods=PROXY_METHODS)
        async def api_path(request: Request, path: str) -> Response:
            err = self._check_gateway_security(request, require_session=True)
            if err is not None:
                return err
            if self._recovery_state:
                return JSONResponse({"detail": "中心未通过身份校验，已阻断转发"}, status_code=503)
            if not self._is_safe_prefix_path(request, "/api"):
                return JSONResponse({"detail": "拒绝非法路径穿越"}, status_code=400)
            return await self._forward(request, inject_auth=True)

        @app.websocket("/ext-console/{path:path}")
        async def ext_console_ws(ws: WebSocket, path: str) -> None:
            if self.require_desktop_session:
                host_hdr = (ws.headers.get("host") or "").strip().lower()
                if not host_hdr or host_hdr not in self._allowed_hosts():
                    await ws.close(code=1008)
                    return
                origin = (ws.headers.get("origin") or "").strip().lower()
                if origin and origin not in self._allowed_origins():
                    await ws.close(code=1008)
                    return
                supplied = ws.cookies.get(_DESKTOP_SESSION_COOKIE, "")
                if not supplied or not hmac.compare_digest(supplied, self._session_id):
                    await ws.close(code=1008)
                    return
            if self._recovery_state:
                await ws.close(code=1008)
                return
            if not self._is_safe_prefix_path(ws, "/ext-console"):
                await ws.close(code=1008)
                return
            await self._forward_ws(ws)

        @app.api_route("/ext-console/{path:path}", methods=PROXY_METHODS)
        async def ext_console_path(request: Request, path: str) -> Response:
            err = self._check_gateway_security(request, require_session=True)
            if err is not None:
                return err
            if self._recovery_state:
                return JSONResponse({"detail": "中心未通过身份校验，已阻断转发"}, status_code=503)
            if not self._is_safe_prefix_path(request, "/ext-console"):
                return JSONResponse({"detail": "拒绝非法路径穿越"}, status_code=400)
            # /ext-console/* 明确不注入全局管理员 Authorization（与主面板认证隔离，只走其受限 bh_ext_console Cookie）
            return await self._forward(request, inject_auth=False)

        @app.get("/ext-panel/{path:path}", include_in_schema=False)
        async def ext_panel_path(request: Request, path: str) -> Response:
            # 沙箱 iframe 为不透明源（可能携带 Origin: null），无法携带桌面 Cookie；凭据由 Hub 短期绑定票据校验，绝不注入管理员 Authorization
            err = self._check_gateway_security(request, require_session=False, allow_null_origin=True)
            if err is not None:
                return err
            if self._recovery_state:
                return JSONResponse({"detail": "中心未通过身份校验，已阻断转发"}, status_code=503)
            if not self._is_safe_prefix_path(request, "/ext-panel"):
                return JSONResponse({"detail": "拒绝非法路径穿越"}, status_code=400)
            return await self._forward(request, inject_auth=False)

        if self.server_first:
            @app.get("/static/{path:path}", include_in_schema=False)
            async def remote_static(request: Request, path: str) -> Response:
                err = self._check_gateway_security(request, require_session=True)
                if err is not None:
                    return err
                if self._recovery_state:
                    return JSONResponse({"detail": "中心未通过身份校验，已阻断转发"}, status_code=503)
                if not self._is_safe_prefix_path(request, "/static"):
                    return JSONResponse({"detail": "拒绝非法路径穿越"}, status_code=400)
                # 静态资源绝不附带管理员令牌
                return await self._forward(request, inject_auth=False)
        else:
            assert self.static_dir is not None
            app.mount(
                "/static", StaticFiles(directory=str(self.static_dir)), name="static"
            )
        return app

    @contextlib.asynccontextmanager
    async def _lifespan(self, app: FastAPI):
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(
                total=None, sock_connect=CONNECT_TIMEOUT, sock_read=READ_TIMEOUT
            ),
            # 逐字节透明转发：不解压，避免 Content-Encoding 与实际内容不符。
            auto_decompress=False,
            # 上游 Cookie 不落本地会话，避免跨请求/跨用户污染。
            cookie_jar=aiohttp.DummyCookieJar(),
            # 拦截 aiohttp（含 ws_connect）的任意 3xx 重定向，防止 SSRF 与凭据跨站泄露。
            trace_configs=[_no_redirect_trace_config()],
        )
        try:
            yield
        finally:
            session, self._session = self._session, None
            if session is not None:
                await session.close()

    @staticmethod
    def _is_safe_prefix_path(request: Request, prefix: str) -> bool:
        """拦截含 .. / %2e / %2f / %5c / \\ 的路径穿越，防止绕过前缀与鉴权隔离（R6-05）。"""
        import posixpath
        from urllib.parse import unquote

        raw_path = request.scope.get("raw_path") or b""
        raw = raw_path.decode("latin-1") if raw_path else request.url.path
        low = raw.lower()
        if any(tok in low for tok in ("%2e", "%2f", "%5c", "%25", "\\")):
            return False
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
            return False
        decoded = unquote(raw)
        if any(seg in (".", "..") for seg in decoded.split("/")):
            return False
        norm = posixpath.normpath(decoded)
        return norm == prefix or norm.startswith(prefix + "/")

    def _upstream_url(self, request: Request) -> "yarl.URL":
        """用原始 raw_path / raw query 拼目标 URL，避免二次编解码。

        `encoded=True` 必须保留：否则 yarl 会把 query 里的 `%2F` 还原成 `/`，
        路径里的 `%20` 也被重排，后端看到的就不再是原请求。
        """
        raw_path = request.scope.get("raw_path") or b""
        suffix = raw_path.decode("latin-1") if raw_path else request.url.path
        if not suffix.startswith("/"):
            suffix = "/" + suffix
        url = f"{self._api_base}{suffix}"
        query = request.url.query
        return yarl.URL(f"{url}?{query}" if query else url, encoded=True)

    def _upstream_headers(self, request: Request, *, inject_auth: bool = False) -> dict[str, str]:
        # 只剔 host：Content-Length 由 Uvicorn 校验过请求体帧，原样带上才能和
        # `request.stream()` 的字节数一致；Transfer-Encoding 属逐跳头会被剔掉。
        drop = _drop_headers(request.headers, extra=("host",))
        out: dict[str, str] = {}
        has_auth = False
        cookie_parts: list[str] = []
        allowed_origins = self._allowed_origins()
        for name, value in request.headers.items():
            low = name.lower()
            if low in drop:
                continue
            if low == "cookie":
                cleaned = _strip_cookie_key(value, _DESKTOP_SESSION_COOKIE)
                if cleaned:
                    cookie_parts.append(cleaned)
                continue
            if low == "origin":
                if value.strip().lower() in allowed_origins:
                    out[name] = self._api_base
                    continue
            if low == "referer":
                ref_parts = urlsplit(value.strip())
                ref_origin = f"{ref_parts.scheme.lower()}://{ref_parts.netloc.lower()}" if ref_parts.scheme and ref_parts.netloc else ""
                if ref_origin in allowed_origins:
                    ref_tail = ref_parts.path or "/"
                    if ref_parts.query:
                        ref_tail = f"{ref_tail}?{ref_parts.query}"
                    out[name] = f"{self._api_base}{ref_tail}"
                    continue
            if low == "authorization":
                has_auth = True
            out[name] = value
        if cookie_parts:
            out["Cookie"] = "; ".join(cookie_parts)
        if inject_auth and self._upstream_token:
            # 桌面网关托管上游令牌时强制覆盖，避免前端残留旧 Authorization 头遮蔽正确令牌
            for existing in [k for k in out if k.lower() == "authorization"]:
                del out[existing]
            out["Authorization"] = f"Bearer {self._upstream_token}"
        return out

    @staticmethod
    def _has_body(request: Request) -> bool:
        """是否需要把请求体流给上游（避免给 GET 凭空加 chunked 体）。"""
        length = request.headers.get("content-length")
        if length is not None:
            digits = length.strip()
            return not (digits.isdigit() and int(digits) == 0)
        return "chunked" in request.headers.get("transfer-encoding", "").lower()

    async def _body(self, request: Request, completed: list[bool]) -> AsyncIterator[bytes]:
        """边读边发，上传大文件也不整包进内存；正常读完才置 completed[0]=True。"""
        async for chunk in request.stream():
            if chunk:
                yield chunk
        completed[0] = True

    async def _finish_upstream(
        self,
        upstream: aiohttp.ClientResponse,
        writer: asyncio.Task | None,
        body: AsyncIterator[bytes] | None,
        body_completed: list[bool],
    ) -> None:
        """响应阶段收尾：还连接；请求体没发完就掐断上传（不排空剩余 body）。

        上游可能只读了请求头就回包（401/413 等），此时它仍按 Content-Length 等剩余
        字节；请求体没有完整写出（含客户端中途断开）就意味着这条连接上还剩半截
        body，绝不能再回池——否则下一个请求会被对方当成残留 body 吞掉，所以直接
        关掉（`close()` 同时会取消上传写任务）。
        """
        if writer is not None and not writer.done():
            with contextlib.suppress(Exception):
                upstream.close()
            writer.cancel()
            with contextlib.suppress(Exception):
                await asyncio.wait({writer}, timeout=UPLOAD_ABORT_TIMEOUT)
        # aiohttp 上传完成后会清空 upstream._writer=None，结合 body_completed 保留 keep-alive 连接复用
        complete = body is None or _uploaded(writer) or (writer is None and body_completed[0])
        with contextlib.suppress(Exception):
            # 响应体没读完（客户端中途断开）也不能回池：连接上还挂着未消费的 payload。
            if complete and upstream.content.at_eof():
                upstream.release()
            else:
                upstream.close()
        await _aclose_body(body)

    def _client_headers(self, upstream: aiohttp.ClientResponse) -> list[tuple[bytes, bytes]]:
        drop = _drop_headers(upstream.headers)
        status = upstream.status
        raw: list[tuple[bytes, bytes]] = []
        raw_pairs = getattr(upstream, "raw_headers", None)
        if raw_pairs:
            for raw_name, raw_value in raw_pairs:
                low = raw_name.decode("latin-1").lower()
                if low in drop:
                    continue
                if low == "set-cookie":
                    cookie_key = raw_value.split(b"=", 1)[0].strip().lower()
                    if cookie_key == _DESKTOP_SESSION_COOKIE.lower().encode("ascii"):
                        continue
                if low == "content-length" and (status < 200 or status in (204, 304)):
                    continue
                if low in ("date", "server"):
                    continue
                raw.append((low.encode("ascii"), raw_value))
            return raw
        for name, value in upstream.headers.items():
            low = name.lower()
            if low in drop:
                continue
            if low == "set-cookie" and value.split("=", 1)[0].strip().lower() == _DESKTOP_SESSION_COOKIE.lower():
                continue
            if low == "content-length" and (status < 200 or status in (204, 304)):
                continue
            if low in ("date", "server"):
                continue
            raw.append((low.encode("latin-1"), value.encode("utf-8", errors="surrogateescape")))
        return raw

    async def _forward(
        self,
        request: Request,
        *,
        inject_auth: bool = False,
        fallback_recovery: bool = False,
    ) -> Response:
        session = self._session
        if session is None:
            return JSONResponse(
                {"detail": "面板代理尚未就绪（上游会话未建立）"}, status_code=503
            )
        body_completed = [False]
        body: AsyncIterator[bytes] | None = (
            self._body(request, body_completed) if self._has_body(request) else None
        )
        try:
            upstream = await session.request(
                request.method,
                self._upstream_url(request),
                headers=self._upstream_headers(request, inject_auth=inject_auth),
                data=body,
                allow_redirects=False,
                # 不重试：非幂等请求绝不能重复投递。
                raise_for_status=False,
            )
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            await _aclose_body(body)
            # 不记录 URL / 请求头：query 与 Authorization 都可能带 token。
            logger.warning("面板代理上游不可达：%s", type(exc).__name__)
            if fallback_recovery:
                html = _render_recovery_html(
                    reason_code="upstream_unreachable",
                    title="暂时无法连接到 BotHeart 中心",
                    detail=f"拉取中心面板失败（{type(exc).__name__}），请确认网络或隧道后重试。",
                    api_url=self.api_url,
                )
                return HTMLResponse(
                    content=html,
                    status_code=503,
                    headers={
                        "Cache-Control": "no-store",
                        "Content-Security-Policy": "default-src 'self' 'unsafe-inline'; object-src 'none'; frame-ancestors 'none'",
                    },
                )
            return JSONResponse(
                {"detail": f"远程服务不可用（{type(exc).__name__}）"}, status_code=502
            )

        headers = self._client_headers(upstream)
        writer = getattr(upstream, "_writer", None) if body is not None else None
        if writer is not None and not writer.done():
            # 上游没读完请求体就回包（401/413 等）：下游请求体还剩一大截没人读，
            # 这条连接到此为止（Uvicorn 见该头会在响应结束后关闭连接）。
            headers.append((b"connection", b"close"))
        return _ProxyStream(
            upstream.status,
            headers,
            self._stream(upstream),
            upload_writer=writer,
            finish=lambda: self._finish_upstream(upstream, writer, body, body_completed),
        )

    async def _stream(self, upstream: aiohttp.ClientResponse) -> AsyncIterator[bytes]:
        """64 KiB 分块直传上游响应体，不整包缓冲。

        上游中途断流必须抛给下游（连接被中止，浏览器可见传输失败），
        绝不能悄悄结束 body 让客户端以为文件完整下载完毕。
        """
        try:
            async for chunk in upstream.content.iter_chunked(CHUNK_SIZE):
                if chunk:
                    yield chunk
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            # 不记录 URL 与响应头。
            logger.warning("面板代理上游响应流中断：%s", type(exc).__name__)
            raise

    async def _forward_ws(self, ws: WebSocket) -> None:
        """透明转发 /ext-console/* WebSocket 连接，透传 Cookie/Authorization 鉴权。"""
        session = self._session
        if session is None:
            await ws.close(code=1011)
            return
        raw_path = ws.scope.get("raw_path") or b""
        suffix = raw_path.decode("latin-1") if raw_path else ws.url.path
        if not suffix.startswith("/"):
            suffix = "/" + suffix
        query = ws.url.query
        target = yarl.URL(
            f"{self._api_base}{suffix}?{query}" if query else f"{self._api_base}{suffix}",
            encoded=True,
        )
        fwd_headers: dict[str, str] = {}
        cookie_parts: list[str] = []
        for raw_cookie in ws.headers.getlist("cookie"):
            cleaned = _strip_cookie_key(raw_cookie, _DESKTOP_SESSION_COOKIE)
            if cleaned:
                cookie_parts.append(cleaned)
        if cookie_parts:
            fwd_headers["cookie"] = "; ".join(cookie_parts)
        auth_val = ws.headers.get("authorization")
        if auth_val:
            fwd_headers["authorization"] = auth_val
        raw_protos = ws.headers.get("sec-websocket-protocol") or ""
        req_protocols = [p.strip() for p in raw_protos.split(",") if p.strip()]
        try:
            async with session.ws_connect(
                target,
                headers=fwd_headers,
                protocols=tuple(req_protocols) if req_protocols else (),
                max_msg_size=16 * 1024 * 1024,
            ) as upstream:
                await ws.accept(subprotocol=upstream.protocol or None)

                async def _c2u() -> None:
                    try:
                        while True:
                            msg = await ws.receive()
                            if msg.get("type") == "websocket.disconnect":
                                break
                            if msg.get("text") is not None:
                                await upstream.send_str(msg["text"])
                            elif msg.get("bytes") is not None:
                                await upstream.send_bytes(msg["bytes"])
                    except WebSocketDisconnect:
                        pass
                    finally:
                        await upstream.close()

                async def _u2c() -> None:
                    async for msg in upstream:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await ws.send_text(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            await ws.send_bytes(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break

                tasks = [asyncio.create_task(_c2u()), asyncio.create_task(_u2c())]
                try:
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for t in done:
                        with contextlib.suppress(Exception):
                            t.result()
                finally:
                    for t in tasks:
                        if not t.done():
                            t.cancel()
                    for t in tasks:
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await t
        except Exception as exc:
            logger.debug("面板代理 WebSocket 结束：%s", type(exc).__name__)
        finally:
            with contextlib.suppress(Exception):
                await ws.close()

