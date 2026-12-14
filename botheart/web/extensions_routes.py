"""通用外部扩展 Web 路由与受鉴权控制台反代槽。

挂接路径：
- ``GET /api/extensions/panels``：列出已注册的扩展管理面板元信息（主人鉴权）
- ``GET /api/extensions/{ext_id}/asset/{filename}``：提供扩展静态脚本/样式资源（主人鉴权）
- ``POST /api/extensions/{ext_id}/console-session``：签发受限控制台 Cookie 或外部免登链接（主人鉴权）
- ``ANY /api/ext/{ext_id}/{subpath:path}``：按注册表分发至扩展 API 处理器
- ``ANY /ext-console/{ext_id}/{subpath:path}`` & ``WS /ext-console/{ext_id}/{subpath:path}``：受鉴权控制台反代
"""
from __future__ import annotations

import hashlib
import hmac
import mimetypes
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket
from fastapi.responses import FileResponse

from botheart.config import settings
from botheart.core.extensions import ExtensionRegistry, extensions as default_extensions
from botheart.web.body_limits import panel_authorized

_NO_STORE = {"Cache-Control": "no-store"}
_CONSOLE_COOKIE = "bh_ext_console"
_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


def _console_cookie_value(admin_token: str) -> str:
    return hmac.new(admin_token.encode("utf-8"), b"botheart:ext-console:v1", hashlib.sha256).hexdigest()


def _console_authorized(scope: dict[str, Any], cookies: dict[str, str], admin_token: str) -> bool:
    if panel_authorized(scope, admin_token):
        return True
    if not admin_token:
        return False
    offered = cookies.get(_CONSOLE_COOKIE, "")
    return bool(offered and hmac.compare_digest(offered, _console_cookie_value(admin_token)))


def register_extension_routes(
    router: APIRouter,
    api: APIRouter,
    deps: Any,
    require_owner: Any,
    *,
    registry: ExtensionRegistry | None = None,
) -> None:
    """将通用扩展槽路由挂接到 BotHeart Web 主路由。"""
    reg = registry or default_extensions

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

    @api.get("/extensions/{ext_id}/asset/{filename}", dependencies=[Depends(require_owner)])
    async def get_extension_asset(ext_id: str, filename: str) -> Response:
        asset_path = reg.resolve_asset(ext_id, filename)
        if asset_path is None:
            raise HTTPException(status_code=404, detail="扩展资源不存在")
        ctype, _ = mimetypes.guess_type(str(asset_path))
        return FileResponse(
            asset_path,
            media_type=ctype or "application/octet-stream",
            headers=_NO_STORE,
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
        admin_tok = (getattr(deps.settings, "admin_token", "") or getattr(settings, "admin_token", "") or "").strip()
        if admin_tok:
            secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
            response.set_cookie(
                key=_CONSOLE_COOKIE,
                value=_console_cookie_value(admin_tok),
                max_age=1800,
                httponly=True,
                samesite="lax",
                secure=secure,
                path=f"/ext-console/{console.id}",
            )
        return {
            "ok": True,
            "url": str(data.get("url") or f"/ext-console/{console.id}/"),
            "external": False,
        }

    @router.api_route("/api/ext/{ext_id}/{subpath:path}", methods=_METHODS)
    async def dispatch_extension_api(ext_id: str, subpath: str, request: Request) -> Any:
        spec = reg.resolve_api(ext_id, request.method, subpath)
        if spec is None:
            raise HTTPException(status_code=404, detail="扩展接口不存在")
        if spec.auth == "owner":
            admin_tok = (getattr(deps.settings, "admin_token", "") or getattr(settings, "admin_token", "") or "").strip()
            if not panel_authorized(request.scope, admin_tok):
                raise HTTPException(status_code=401, detail="需要管理员认证")
        res = await spec.handler(request, deps)
        if isinstance(res, Response):
            res.headers.setdefault("Cache-Control", "no-store")
        return res

    @router.api_route("/ext-console/{ext_id}", methods=["GET"])
    @router.api_route("/ext-console/{ext_id}/{subpath:path}", methods=_METHODS)
    async def proxy_extension_console_http(ext_id: str, request: Request, subpath: str = "") -> Response:
        admin_tok = (getattr(deps.settings, "admin_token", "") or getattr(settings, "admin_token", "") or "").strip()
        if not _console_authorized(request.scope, request.cookies, admin_tok):
            raise HTTPException(status_code=401, detail="需要控制台会话认证")
        console = reg.get_console(ext_id)
        if console is None or console.proxy_http_fn is None:
            raise HTTPException(status_code=404, detail="扩展控制台未注册")
        return await console.proxy_http_fn(request, subpath, deps)

    @router.websocket("/ext-console/{ext_id}/{subpath:path}")
    async def proxy_extension_console_ws(ext_id: str, subpath: str, ws: WebSocket) -> None:
        admin_tok = (getattr(deps.settings, "admin_token", "") or getattr(settings, "admin_token", "") or "").strip()
        if not _console_authorized(ws.scope, ws.cookies, admin_tok):
            await ws.close(code=1008)
            return
        console = reg.get_console(ext_id)
        if console is None or console.proxy_ws_fn is None:
            await ws.close(code=1008)
            return
        await console.proxy_ws_fn(ws, subpath, deps)
