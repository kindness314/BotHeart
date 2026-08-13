"""BotHeart Web 管理面板 — FastAPI 应用装配（模块 F）。"""
from __future__ import annotations

from fastapi import FastAPI

from botheart.web.api import WebDeps, create_api_router

__all__ = ["WebDeps", "create_api_router", "create_web_app"]


def create_web_app(deps: WebDeps) -> FastAPI:
    """装配 Web 管理面板 FastAPI 应用。

    用法（由 main 注入依赖）::

        deps = WebDeps(db=db, llm=llm, persona=persona, ...)
        app = create_web_app(deps)
    """
    app = FastAPI(title="BotHeart 管理面板", version="0.1.0")
    app.include_router(create_api_router(deps))
    return app
