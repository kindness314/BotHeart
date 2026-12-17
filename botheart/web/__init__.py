"""BotHeart Web 管理面板 — FastAPI 应用装配（模块 F）。"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from botheart.guardrails import GuardrailBlocked

from botheart import __version__ as _BOTHEART_VERSION
from botheart.web.api import WebDeps, create_api_router

__all__ = ["WebDeps", "create_api_router", "create_web_app"]


def create_web_app(deps: WebDeps) -> FastAPI:
    """装配 Web 管理面板 FastAPI 应用。

    用法（由 main 注入依赖）::

        deps = WebDeps(db=db, llm=llm, persona=persona, ...)
        app = create_web_app(deps)
    """
    app = FastAPI(title="BotHeart 管理面板", version=_BOTHEART_VERSION,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(create_api_router(deps))

    @app.exception_handler(GuardrailBlocked)
    async def guardrail_blocked(request, exc: GuardrailBlocked):
        return JSONResponse(status_code=423, content={"detail": str(exc), "code": "guardrail_blocked"})

    return app
