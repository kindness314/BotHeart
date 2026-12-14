"""通用外部扩展注册中心（ExtensionRegistry）。

BotHeart 主仓仅提供与具体业务无关的扩展挂载点，私有或第三方扩展通过
``BOTHEART_EXTRA_PLUGINS_DIR`` 动态加载并向本注册中心登记：
- Web API 路由处理器（统一挂载在 ``/api/ext/{ext_id}/...``）
- Web 管理面板扩展槽与静态脚本资源（``/api/extensions/panels``）
- 受鉴权外部控制台反向代理（``/ext-console/{ext_id}/...``）
- 移动端 Companion 声明式扩展卡片（``/companion/v1/extensions/...``）
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

_EXT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


def validate_ext_id(ext_id: str) -> str:
    clean = (ext_id or "").strip().lower()
    if not _EXT_ID_RE.fullmatch(clean):
        raise ValueError(f"非法扩展 ID：{ext_id!r}（仅允许小写字母、数字、-、_，最长 40 字符）")
    return clean


def normalize_subpath(subpath: str) -> str:
    return (subpath or "").strip().strip("/")


@dataclass(frozen=True)
class ApiHandlerSpec:
    ext_id: str
    method: str
    subpath: str
    handler: Callable[..., Awaitable[Any]]
    auth: str = "owner"  # "owner" | "public"


@dataclass(frozen=True)
class PanelSpec:
    id: str
    title: str
    subtitle: str = ""
    html: str = ""
    script_asset: str = ""
    order: int = 100


@dataclass(frozen=True)
class ConsoleSpec:
    id: str
    title: str
    open_session_fn: Callable[..., Awaitable[dict[str, Any]]]
    proxy_http_fn: Callable[..., Awaitable[Any]] | None = None
    proxy_ws_fn: Callable[..., Awaitable[Any]] | None = None


@dataclass(frozen=True)
class CompanionCardSpec:
    id: str
    title: str
    subtitle: str
    get_card_fn: Callable[..., Awaitable[dict[str, Any]]]
    run_action_fn: Callable[..., Awaitable[dict[str, Any]]]
    owner_only: bool = True
    order: int = 100


class ExtensionRegistry:
    """进程级通用扩展注册表，支持动态注册与热重载注销。"""

    def __init__(self) -> None:
        self._api: dict[tuple[str, str, str], ApiHandlerSpec] = {}
        self._panels: dict[str, PanelSpec] = {}
        self._asset_dirs: dict[str, Path] = {}
        self._consoles: dict[str, ConsoleSpec] = {}
        self._companion_cards: dict[str, CompanionCardSpec] = {}

    def register_api(
        self,
        ext_id: str,
        method: str,
        subpath: str,
        handler: Callable[..., Awaitable[Any]],
        *,
        auth: str = "owner",
    ) -> None:
        eid = validate_ext_id(ext_id)
        m = (method or "GET").strip().upper()
        if m not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise ValueError(f"不支持的 HTTP 方法：{method!r}")
        if auth not in {"owner", "public"}:
            raise ValueError(f"不支持的鉴权模式：{auth!r}")
        sp = normalize_subpath(subpath)
        self._api[(eid, m, sp)] = ApiHandlerSpec(eid, m, sp, handler, auth=auth)

    def resolve_api(self, ext_id: str, method: str, subpath: str) -> ApiHandlerSpec | None:
        eid = (ext_id or "").strip().lower()
        m = (method or "").strip().upper()
        sp = normalize_subpath(subpath)
        return self._api.get((eid, m, sp))

    def register_panel(self, spec: PanelSpec) -> None:
        eid = validate_ext_id(spec.id)
        self._panels[eid] = PanelSpec(
            id=eid,
            title=spec.title,
            subtitle=spec.subtitle,
            html=spec.html,
            script_asset=spec.script_asset,
            order=int(spec.order),
        )

    def list_panels(self) -> list[PanelSpec]:
        return sorted(self._panels.values(), key=lambda p: (p.order, p.id))

    def register_asset_dir(self, ext_id: str, directory: Path | str) -> None:
        eid = validate_ext_id(ext_id)
        self._asset_dirs[eid] = Path(directory).resolve()

    def resolve_asset(self, ext_id: str, filename: str) -> Path | None:
        eid = (ext_id or "").strip().lower()
        base = self._asset_dirs.get(eid)
        if base is None or not _ASSET_NAME_RE.fullmatch(filename or ""):
            return None
        candidate = (base / filename).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def register_console(self, spec: ConsoleSpec) -> None:
        eid = validate_ext_id(spec.id)
        self._consoles[eid] = ConsoleSpec(
            id=eid,
            title=spec.title,
            open_session_fn=spec.open_session_fn,
            proxy_http_fn=spec.proxy_http_fn,
            proxy_ws_fn=spec.proxy_ws_fn,
        )

    def get_console(self, ext_id: str) -> ConsoleSpec | None:
        return self._consoles.get((ext_id or "").strip().lower())

    def register_companion_card(self, spec: CompanionCardSpec) -> None:
        eid = validate_ext_id(spec.id)
        self._companion_cards[eid] = CompanionCardSpec(
            id=eid,
            title=spec.title,
            subtitle=spec.subtitle,
            get_card_fn=spec.get_card_fn,
            run_action_fn=spec.run_action_fn,
            owner_only=bool(spec.owner_only),
            order=int(spec.order),
        )

    def list_companion_cards(self) -> list[CompanionCardSpec]:
        return sorted(self._companion_cards.values(), key=lambda c: (c.order, c.id))

    def get_companion_card(self, ext_id: str) -> CompanionCardSpec | None:
        return self._companion_cards.get((ext_id or "").strip().lower())

    def unregister(self, ext_id: str) -> None:
        eid = (ext_id or "").strip().lower()
        for key in [k for k in self._api if k[0] == eid]:
            self._api.pop(key, None)
        self._panels.pop(eid, None)
        self._asset_dirs.pop(eid, None)
        self._consoles.pop(eid, None)
        self._companion_cards.pop(eid, None)

    def clear(self) -> None:
        self._api.clear()
        self._panels.clear()
        self._asset_dirs.clear()
        self._consoles.clear()
        self._companion_cards.clear()


extensions = ExtensionRegistry()
