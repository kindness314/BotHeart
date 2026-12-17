"""通用外部扩展 Web 路由、功能中心 API、轻量同步 SSE 与受鉴权控制台反代槽。

挂接路径：
- ``GET /api/extensions/catalog``：功能中心静态清单（Manifest 层，绝不阻塞于慢节点）
- ``GET /api/extensions/runtime``：独立扩展健康态（Runtime 层，单扩展超时隔离）
- ``GET /api/extensions/panels``：兼容 v1 的已注册自定义面板列表
- ``GET /api/extensions/{ext_id}/card``：Web/Android 共享声明式卡片（带 revision 元信息）
- ``POST /api/extensions/{ext_id}/actions/{action_id}``：执行声明式卡片动作（支持 expected_revision 409 冲突检测）
- ``GET/POST /api/extensions/{ext_id}/settings``：扩展用户配置层（支持 expected_revision）
- ``GET /api/extensions/{ext_id}/asset/{filename}``：扩展静态资源（主人鉴权）
- ``POST /api/extensions/{ext_id}/console-session``：受限控制台会话（主人鉴权）
- ``GET /api/sync/events``：轻量状态变更 SSE 推送（``resource.changed``）
- ``GET /api/ops/doctor``：只读系统体检 JSON 报告（Phase 0 能力挂接 Web）
- ``ANY /api/ext/{ext_id}/{subpath:path}``：扩展自定义 API 分发（写操作自动广播状态变更）
- ``ANY /ext-console/{ext_id}/{subpath:path}`` & ``WS /ext-console/{ext_id}/{subpath:path}``：受鉴权控制台反代
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import html as _html
import json
import mimetypes
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse

from botheart.config import settings
from botheart.core.extensions import ExtensionRegistry, extensions as default_extensions
from botheart.core.sync_bus import RevisionConflictError, SyncBus, sync_bus as default_sync_bus
from botheart.web.body_limits import panel_authorized

_NO_STORE = {"Cache-Control": "no-store"}
_CONSOLE_COOKIE = "bh_ext_console"
_PANEL_TICKET_TTL_S = 300
_PROCESS_PANEL_SECRET = secrets.token_hex(32)
_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_STATIC_DIR = Path(__file__).resolve().parent / "static"

_STATIC_MIME_FALLBACK = {
    ".js": "application/javascript",
    ".mjs": "application/javascript",
    ".css": "text/css",
    ".woff2": "font/woff2",
    ".json": "application/json",
}


def _ext_panel_csp(nonce: str) -> str:
    return (
        f"sandbox allow-scripts; default-src 'none'; script-src 'nonce-{nonce}'; "
        "style-src 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'"
    )


def _panel_signing_secret(deps: Any) -> str:
    return _deps_admin_token(deps) or _PROCESS_PANEL_SECRET


def _panel_ticket_value(secret: str, ext_id: str, exp: int) -> str:
    payload = f"botheart:ext-panel:v1:{ext_id}:{exp}".encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _verify_panel_ticket(offered: str, secret: str, ext_id: str) -> bool:
    if not secret or not offered or "." not in offered:
        return False
    exp_str, sig = offered.split(".", 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    expected = _panel_ticket_value(secret, ext_id, exp).split(".", 1)[1]
    return bool(sig and hmac.compare_digest(sig, expected))


def _render_sandbox_panel_html(ext_id: str, title: str, body_html: str, script_asset: str, ticket: str, nonce: str) -> str:
    q_ticket = quote(ticket, safe="")
    q_ext = quote(ext_id, safe="")
    q_nonce = _html.escape(nonce, quote=True)
    script_tag = (
        f'<script nonce="{q_nonce}" src="/ext-panel/{q_ext}/asset/{quote(script_asset, safe="")}?t={q_ticket}" defer></script>'
        if script_asset
        else ""
    )
    return (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"UTF-8\">"
        f"<title>{_html.escape(title)}</title>"
        "<style>"
        ":root{color-scheme:dark;--bg:#0c0d0f;--bg-card:#181b1f;--bg-input:rgba(12,14,18,.78);--border:#24272b;"
        "--text:#d7dade;--fg-hi:#f1f4f6;--fg-dim:#9da2a8;--muted:#8a9097;"
        "--theme:#18d1ff;--human:#e66a86;--ok:#4ffaa5;--warn:#ffb020;--danger:#ff5b5b;"
        "--surface-2:rgba(255,255,255,.03);--sans:'Microsoft YaHei UI','PingFang SC',system-ui,sans-serif;"
        "--mono:'JetBrains Mono',Consolas,ui-monospace,monospace;}"
        "*{box-sizing:border-box;}html,body{margin:0;padding:0;background:transparent;color:var(--text);"
        "font:400 14px/1.6 var(--sans);}#extRoot{padding:2px;}"
        "h3{margin:0 0 10px;font-size:15px;color:var(--fg-hi);}"
        ".row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;}"
        ".hint{color:var(--muted);font-size:12.5px;}"
        ".badge{display:inline-flex;align-items:center;padding:2px 8px;border:1px solid var(--border);"
        "font:500 11.5px var(--mono);color:var(--fg-dim);}"
        ".btn{display:inline-flex;align-items:center;justify-content:center;min-height:32px;padding:0 12px;"
        "border:1px solid var(--border);background:var(--bg-input);color:var(--text);cursor:pointer;"
        "font:500 12.5px var(--sans);}.btn:hover{border-color:var(--theme);color:var(--fg-hi);}"
        ".btn:disabled{opacity:.5;cursor:not-allowed;}"
        ".btn-primary{background:var(--theme);border-color:var(--theme);color:#0a0b0c;font-weight:700;}"
        ".btn-sm{min-height:28px;padding:0 10px;font-size:12px;}"
        "input:not([type=checkbox]):not([type=radio]),select,textarea{"
        "background:var(--bg-input);color:var(--text);border:1px solid var(--border);"
        "padding:5px 8px;font:400 13px/1.4 var(--sans);outline:none;}"
        "input:focus,select:focus,textarea:focus{border-color:var(--theme);}"
        "input[type=checkbox],input[type=radio]{accent-color:var(--theme);cursor:pointer;}"
        "label{color:var(--text);font-size:13px;}"
        "details{border:1px solid var(--border);padding:8px 10px;background:rgba(12,14,18,.45);}"
        "summary{cursor:pointer;color:var(--fg-hi);font-weight:600;}"
        "pre{margin:8px 0 0;padding:8px 10px;background:#0a0c10;border:1px solid var(--border);"
        "color:var(--fg-dim);font:400 12px/1.5 var(--mono);overflow:auto;white-space:pre-wrap;word-break:break-word;}"
        "</style>"
        f'<script nonce="{q_nonce}" src="/ext-panel/{q_ext}/bridge.js?t={q_ticket}"></script>'
        f"{script_tag}"
        f"</head><body><div id=\"extRoot\">{body_html}</div></body></html>"
    )


def _deps_admin_token(deps: Any) -> str:
    return str(getattr(getattr(deps, "settings", None), "admin_token", "") or "").strip()


def _console_cookie_value(admin_token: str, ext_id: str, exp: int) -> str:
    payload = f"botheart:ext-console:v2:{ext_id}:{exp}".encode("utf-8")
    sig = hmac.new(admin_token.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _console_authorized(scope: dict[str, Any], cookies: dict[str, str], admin_token: str, ext_id: str) -> bool:
    if not admin_token:
        return False
    if panel_authorized(scope, admin_token):
        return True
    offered = cookies.get(_CONSOLE_COOKIE, "")
    if not offered or "." not in offered:
        return False
    exp_str, sig = offered.split(".", 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    expected = _console_cookie_value(admin_token, ext_id, exp).split(".", 1)[1]
    return bool(sig and hmac.compare_digest(sig, expected))


def _ws_same_origin(ws: WebSocket) -> bool:
    origin = (ws.headers.get("origin") or "").strip().lower()
    if not origin:
        return True
    if origin == "null":
        return False
    host = (ws.headers.get("host") or "").strip().lower()
    if not host:
        return False
    parsed = urlsplit(origin)
    if parsed.scheme not in ("http", "https"):
        return False
    return (parsed.netloc or "").lower() == host


def _validate_console_subpath(subpath: str, raw_path: bytes | None = None) -> bool:
    if raw_path is not None:
        try:
            raw_str = raw_path.decode("latin-1")
        except Exception:
            return False
        if "\\" in raw_str or "//" in raw_str or any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw_str):
            return False
        low_raw = raw_str.lower()
        if any(tok in low_raw for tok in ("%2e", "%2f", "%5c", "%25", "%00", "%3f", "%23")):
            return False
    raw = str(subpath or "")
    if not raw:
        return True
    if raw.startswith("/") or "://" in raw or "//" in raw or "?" in raw or "#" in raw or ";" in raw:
        return False
    if "\\" in raw or any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
        return False
    low = raw.lower()
    if any(tok in low for tok in ("%2e", "%2f", "%5c", "%25", "%00", "%3f", "%23")):
        return False
    return not any(seg in (".", "..") for seg in raw.split("/"))


async def _parse_optional_json_dict(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="请求体 JSON 格式无效") from None
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return parsed


def _resolve_web_owner_channel(deps: Any) -> str:
    """将已通过 Web 管理员鉴权的请求映射为主人主私聊通道键（如 qq:private:xxx），供声明式扩展卡片复用。"""
    raw = str(getattr(getattr(deps, "settings", None), "owner_binding", "") or getattr(settings, "owner_binding", "") or "").strip()
    for part in raw.split(","):
        item = part.strip()
        if ":" in item:
            plat, acct = item.split(":", 1)
            plat, acct = plat.strip(), acct.strip()
            if plat and acct:
                return f"{plat}:private:{acct}"
    return "web:owner"


def register_extension_routes(
    router: APIRouter,
    api: APIRouter,
    deps: Any,
    require_owner: Any,
    *,
    registry: ExtensionRegistry | None = None,
    bus: SyncBus | None = None,
) -> None:
    """将通用扩展槽、功能中心与轻量同步路由挂接到 BotHeart Web 主路由。"""
    reg = registry or default_extensions
    sbus = bus or default_sync_bus

    from botheart.web.nodes_routes import register_node_routes

    register_node_routes(router, api, deps, require_owner, registry=reg)

    @api.get("/extensions/catalog", dependencies=[Depends(require_owner)])
    async def list_extension_catalog(response: Response) -> dict[str, Any]:
        """返回纯静态 Manifest 目录（零外部网络请求，秒开功能中心）。"""
        response.headers.update(_NO_STORE)
        items: list[dict[str, Any]] = []
        for m in reg.list_manifests():
            panel = reg.get_panel(m.id)
            card = reg.get_companion_card(m.id)
            console = reg.get_console(m.id)
            script_url = f"/api/extensions/{m.id}/asset/{panel.script_asset}" if (panel and panel.script_asset) else ""
            entry = m.to_dict()
            entry["has_custom_panel"] = panel is not None
            entry["has_declarative_card"] = card is not None
            entry["has_console"] = console is not None
            entry["preferred_surface"] = "custom" if panel is not None else ("declarative" if card is not None else "none")
            entry["custom_panel"] = (
                {"frame": True}
                if panel is not None
                else None
            )
            entry["state_meta"] = sbus.get_meta(f"extension:{m.id}:state")
            items.append(entry)
        return {"schema_version": 2, "extensions": items}

    @api.get("/extensions/runtime", dependencies=[Depends(require_owner)])
    async def list_extension_runtime(response: Response) -> dict[str, Any]:
        """独立异步探测各扩展运行态（单扩展受 2.5s 超时隔离，互不阻塞）。"""
        response.headers.update(_NO_STORE)
        runtimes = await reg.check_all_runtimes(deps, timeout_s=2.5)
        return {"runtimes": [r.to_dict() for r in runtimes]}

    @api.get("/extensions/panels", dependencies=[Depends(require_owner)])
    async def list_extension_panels(response: Response) -> dict[str, Any]:
        response.headers.update(_NO_STORE)
        panels = []
        for p in reg.list_panels():
            script_url = f"/api/extensions/{p.id}/asset/{p.script_asset}" if p.script_asset else ""
            panels.append({
                "id": p.id,
                "title": p.title,
                "subtitle": p.subtitle,
                "html": p.html,
                "script_url": script_url,
                "order": p.order,
            })
        return {"panels": panels}

    @api.get("/extensions/{ext_id}/card", dependencies=[Depends(require_owner)])
    async def get_extension_declarative_card(ext_id: str, response: Response) -> dict[str, Any]:
        """Web 端复用声明式卡片契约（与 Android Companion 共享同一份业务结构）。"""
        response.headers.update(_NO_STORE)
        spec = reg.get_companion_card(ext_id)
        if spec is None:
            raise HTTPException(status_code=404, detail="扩展未提供声明式卡片")
        db = getattr(deps, "db", None)
        owner_device = {"platform": "web", "account": "owner", "id": "web-owner"}
        data = await spec.get_card_fn(db, owner_device, _resolve_web_owner_channel(deps))
        if not isinstance(data, dict):
            raise HTTPException(status_code=502, detail="声明式卡片响应格式无效")
        res_key = f"extension:{spec.id}:state"
        return {
            **data,
            "_meta": sbus.get_meta(res_key),
        }

    @api.post("/extensions/{ext_id}/actions/{action_id}", dependencies=[Depends(require_owner)])
    async def run_extension_declarative_action(
        ext_id: str, action_id: str, request: Request, response: Response
    ) -> dict[str, Any]:
        """执行声明式卡片动作，支持 expected_revision 乐观并发保护并广播状态变更。"""
        response.headers.update(_NO_STORE)
        spec = reg.get_companion_card(ext_id)
        if spec is None:
            raise HTTPException(status_code=404, detail="扩展未提供声明式动作")
        payload = await _parse_optional_json_dict(request)
        exp_raw = payload.pop("expected_revision", None)
        exp_rev: int | None = None
        if exp_raw is not None:
            if isinstance(exp_raw, bool) or not isinstance(exp_raw, int):
                raise HTTPException(status_code=400, detail="expected_revision 必须为整数")
            exp_rev = exp_raw

        res_key = f"extension:{spec.id}:state"
        async with sbus.resource_lock(res_key):
            try:
                sbus.check_expected_revision(res_key, exp_rev)
            except RevisionConflictError as exc:
                raise HTTPException(
                    status_code=409,
                    detail={"message": str(exc), "resource": exc.resource, "current_revision": exc.current},
                ) from None

            db = getattr(deps, "db", None)
            owner_device = {"platform": "web", "account": "owner", "id": "web-owner"}
            result = await spec.run_action_fn(db, owner_device, _resolve_web_owner_channel(deps), action_id, payload)
            if not isinstance(result, dict) or "ok" not in result:
                raise HTTPException(status_code=502, detail="扩展动作响应缺少结果标志")
            ev = sbus.bump(res_key, actor="web")
            return {
                "ok": bool(result["ok"]),
                "message": str(result.get("message") or ""),
                "revision": ev.revision,
            }

    @api.get("/extensions/{ext_id}/settings", dependencies=[Depends(require_owner)])
    async def get_extension_settings(ext_id: str, response: Response) -> dict[str, Any]:
        response.headers.update(_NO_STORE)
        spec = reg.get_settings_spec(ext_id)
        if spec is None:
            raise HTTPException(status_code=404, detail="该扩展未声明独立配置项")
        values = await spec.get_fn(deps)
        res_key = f"extension:{spec.ext_id}:settings"
        return {
            "schema": spec.schema,
            "values": values if isinstance(values, dict) else {},
            "_meta": sbus.get_meta(res_key),
        }

    @api.post("/extensions/{ext_id}/settings", dependencies=[Depends(require_owner)])
    async def save_extension_settings(ext_id: str, request: Request, response: Response) -> dict[str, Any]:
        response.headers.update(_NO_STORE)
        spec = reg.get_settings_spec(ext_id)
        if spec is None:
            raise HTTPException(status_code=404, detail="该扩展未声明独立配置项")
        body = await _parse_optional_json_dict(request)
        exp_raw = body.pop("expected_revision", None)
        exp_rev: int | None = None
        if exp_raw is not None:
            if isinstance(exp_raw, bool) or not isinstance(exp_raw, int):
                raise HTTPException(status_code=400, detail="expected_revision 必须为整数")
            exp_rev = exp_raw
        res_key = f"extension:{spec.ext_id}:settings"
        async with sbus.resource_lock(res_key):
            try:
                sbus.check_expected_revision(res_key, exp_rev)
            except RevisionConflictError as exc:
                raise HTTPException(
                    status_code=409,
                    detail={"message": str(exc), "resource": exc.resource, "current_revision": exc.current},
                ) from None
            values = body.get("values") if isinstance(body.get("values"), dict) else body
            saved = await spec.save_fn(deps, values)
            ev = sbus.bump(res_key, actor="web")
            sbus.bump(f"extension:{spec.ext_id}:state", actor="web")
            return {"ok": True, "values": saved if isinstance(saved, dict) else {}, "revision": ev.revision}

    @api.get("/sync/events", dependencies=[Depends(require_owner)])
    async def stream_sync_events(request: Request) -> StreamingResponse:
        """轻量 SSE 状态变更失效流（仅发送资源名与版本号，由客户端按需拉取最新快照）。"""
        if sbus.subscriber_count() >= sbus._max_subscribers:
            raise HTTPException(status_code=503, detail="实时同步连接数已达上限")

        async def _gen():
            try:
                q = sbus.subscribe()
            except RuntimeError:
                yield "event: error\ndata: {\"detail\":\"实时同步连接数已达上限\"}\n\n"
                return
            try:
                yield "event: ready\ndata: {\"ok\":true}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    admin_tok = _deps_admin_token(deps)
                    if not admin_tok or not panel_authorized(request.scope, admin_tok):
                        break
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=25.0)
                        payload = json.dumps(ev.to_dict(), ensure_ascii=False)
                        yield f"event: {ev.type}\ndata: {payload}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                sbus.unsubscribe(q)

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )

    @api.get("/ops/doctor", dependencies=[Depends(require_owner)])
    async def get_ops_doctor(response: Response, pre_export: bool = False) -> dict[str, Any]:
        """只读系统体检 API（复用 Phase 0 botheart.ops.doctor）。"""
        from botheart.ops.doctor import run_doctor

        response.headers.update(_NO_STORE)
        data_dir = Path(getattr(deps.settings, "data_dir", settings.data_dir))
        report = await asyncio.to_thread(run_doctor, data_dir=data_dir, pre_export=bool(pre_export))
        return report.to_dict()

    @api.post("/extensions/{ext_id}/panel-ticket", dependencies=[Depends(require_owner)])
    async def issue_extension_panel_ticket(ext_id: str, response: Response) -> dict[str, Any]:
        """签发绑定单个扩展的短期沙箱面板票据（仅用于 iframe 加载隔离 HTML/脚本，不含管理员令牌）。"""
        response.headers.update(_NO_STORE)
        panel = reg.get_panel(ext_id)
        if panel is None:
            raise HTTPException(status_code=404, detail="扩展自定义面板不存在")
        exp = int(time.time()) + _PANEL_TICKET_TTL_S
        ticket = _panel_ticket_value(_panel_signing_secret(deps), panel.id, exp)
        return {
            "ok": True,
            "ticket": ticket,
            "exp": exp,
            "url": f"/ext-panel/{quote(panel.id, safe='')}/?t={quote(ticket, safe='')}",
        }

    @router.get("/ext-panel/{ext_id}/", include_in_schema=False)
    async def serve_extension_panel_frame(ext_id: str, t: str = "") -> Response:
        panel = reg.get_panel(ext_id)
        if panel is None:
            raise HTTPException(status_code=404, detail="扩展自定义面板不存在")
        if not _verify_panel_ticket(t, _panel_signing_secret(deps), panel.id):
            raise HTTPException(status_code=401, detail="扩展面板票据无效或已过期")
        nonce = secrets.token_urlsafe(16)
        doc = _render_sandbox_panel_html(panel.id, panel.title, panel.html, panel.script_asset, t, nonce)
        return HTMLResponse(
            content=doc,
            headers={
                **_NO_STORE,
                "Content-Security-Policy": _ext_panel_csp(nonce),
                "X-Frame-Options": "SAMEORIGIN",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )

    @router.get("/ext-panel/{ext_id}/bridge.js", include_in_schema=False)
    async def serve_extension_panel_bridge(ext_id: str, t: str = "") -> Response:
        panel = reg.get_panel(ext_id)
        if panel is None:
            raise HTTPException(status_code=404, detail="扩展自定义面板不存在")
        if not _verify_panel_ticket(t, _panel_signing_secret(deps), panel.id):
            raise HTTPException(status_code=401, detail="扩展面板票据无效或已过期")
        bridge_path = _STATIC_DIR / "core" / "ext-bridge.js"
        if not bridge_path.is_file():
            raise HTTPException(status_code=404, detail="桥接脚本不存在")
        return FileResponse(
            bridge_path,
            media_type="application/javascript",
            headers={**_NO_STORE, "X-Content-Type-Options": "nosniff"},
        )

    @router.get("/ext-panel/{ext_id}/asset/{filename}", include_in_schema=False)
    async def serve_extension_panel_asset(ext_id: str, filename: str, t: str = "") -> Response:
        panel = reg.get_panel(ext_id)
        if panel is None:
            raise HTTPException(status_code=404, detail="扩展自定义面板不存在")
        if not _verify_panel_ticket(t, _panel_signing_secret(deps), panel.id):
            raise HTTPException(status_code=401, detail="扩展面板票据无效或已过期")
        asset_path = reg.resolve_asset(panel.id, filename)
        if asset_path is None:
            raise HTTPException(status_code=404, detail="扩展资源不存在")
        suffix = asset_path.suffix.lower()
        ctype = _STATIC_MIME_FALLBACK.get(suffix) or mimetypes.guess_type(str(asset_path))[0]
        headers = {**_NO_STORE, "X-Content-Type-Options": "nosniff"}
        if suffix in {".html", ".htm", ".xhtml", ".svg", ".svgz", ".xml"}:
            headers["Content-Disposition"] = f'attachment; filename="{asset_path.name}"'
            headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
            ctype = "application/octet-stream"
        return FileResponse(
            asset_path,
            media_type=ctype or "application/octet-stream",
            headers=headers,
        )

    @api.get("/extensions/{ext_id}/asset/{filename}", dependencies=[Depends(require_owner)])
    async def get_extension_asset(ext_id: str, filename: str) -> Response:
        asset_path = reg.resolve_asset(ext_id, filename)
        if asset_path is None:
            raise HTTPException(status_code=404, detail="扩展资源不存在")
        suffix = asset_path.suffix.lower()
        ctype = _STATIC_MIME_FALLBACK.get(suffix) or mimetypes.guess_type(str(asset_path))[0]
        headers = {**_NO_STORE, "X-Content-Type-Options": "nosniff"}
        if suffix in {".html", ".htm", ".xhtml", ".svg", ".svgz", ".xml"}:
            headers["Content-Disposition"] = f'attachment; filename="{asset_path.name}"'
            headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
            ctype = "application/octet-stream"
        return FileResponse(
            asset_path,
            media_type=ctype or "application/octet-stream",
            headers=headers,
        )

    @api.post("/extensions/{ext_id}/console-session", dependencies=[Depends(require_owner)])
    async def open_extension_console_session(ext_id: str, request: Request, response: Response) -> dict[str, Any]:
        response.headers.update(_NO_STORE)
        console = reg.get_console(ext_id)
        if console is None:
            raise HTTPException(status_code=404, detail="扩展控制台不存在")
        data = await console.open_session_fn(request, deps)
        if not isinstance(data, dict):
            raise HTTPException(status_code=502, detail="扩展控制台会话响应无效")
        if data.get("external") and data.get("url"):
            return {"ok": True, "url": str(data["url"]), "external": True}
        admin_tok = _deps_admin_token(deps)
        if admin_tok:
            secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
            exp = int(time.time()) + 1800
            response.set_cookie(
                key=_CONSOLE_COOKIE,
                value=_console_cookie_value(admin_tok, console.id, exp),
                max_age=1800,
                httponly=True,
                samesite="strict",
                secure=secure,
                path=f"/ext-console/{console.id}",
            )
        return {
            "ok": True,
            "url": str(data.get("url") or f"/ext-console/{console.id}/"),
            "external": False,
        }

    @router.api_route("/api/ext/{ext_id}/{subpath:path}", methods=_METHODS)
    async def dispatch_extension_api(ext_id: str, subpath: str, request: Request, response: Response) -> Any:
        spec = reg.resolve_api(ext_id, request.method, subpath)
        if spec is None:
            raise HTTPException(status_code=404, detail="扩展接口不存在")
        if spec.auth != "public":
            admin_tok = _deps_admin_token(deps)
            if not admin_tok or not panel_authorized(request.scope, admin_tok):
                raise HTTPException(status_code=401, detail="需要管理员认证")
        res = await spec.handler(request, deps)
        is_ok = (not isinstance(res, Response)) or (200 <= res.status_code < 300)
        if request.method in _WRITE_METHODS and is_ok:
            with contextlib.suppress(Exception):
                sbus.bump(f"extension:{spec.ext_id}:state", actor="web_ext_api")
        if isinstance(res, Response):
            res.headers.setdefault("Cache-Control", "no-store")
        else:
            response.headers.setdefault("Cache-Control", "no-store")
        return res

    @router.api_route("/ext-console/{ext_id}", methods=["GET"])
    @router.api_route("/ext-console/{ext_id}/{subpath:path}", methods=_METHODS)
    async def proxy_extension_console_http(ext_id: str, request: Request, subpath: str = "") -> Response:
        if not _validate_console_subpath(subpath, raw_path=request.scope.get("raw_path")):
            raise HTTPException(status_code=400, detail="非法控制台路径")
        admin_tok = _deps_admin_token(deps)
        if not _console_authorized(request.scope, request.cookies, admin_tok, ext_id):
            raise HTTPException(status_code=401, detail="需要控制台会话认证")
        console = reg.get_console(ext_id)
        if console is None or console.proxy_http_fn is None:
            raise HTTPException(status_code=404, detail="扩展控制台未注册")
        return await console.proxy_http_fn(request, subpath, deps)

    @router.websocket("/ext-console/{ext_id}/{subpath:path}")
    async def proxy_extension_console_ws(ext_id: str, subpath: str, ws: WebSocket) -> None:
        if not _validate_console_subpath(subpath, raw_path=ws.scope.get("raw_path")):
            await ws.close(code=1008)
            return
        admin_tok = _deps_admin_token(deps)
        if not _ws_same_origin(ws) or not _console_authorized(ws.scope, ws.cookies, admin_tok, ext_id):
            await ws.close(code=1008)
            return
        console = reg.get_console(ext_id)
        if console is None or console.proxy_ws_fn is None:
            await ws.close(code=1008)
            return
        await console.proxy_ws_fn(ws, subpath, deps)
