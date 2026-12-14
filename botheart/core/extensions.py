"""通用外部扩展注册中心（ExtensionRegistry v2）。

遵循 v2.1 架构三层分离原则（100% 向下兼容 v1 注册调用）：
1. ``ExtensionManifest``（静态元信息）：身份、标题、分类、版本、渲染表面、自有数据目录与迁移契约；
2. ``ExtensionRuntime``（独立运行态）：按扩展隔离的异步健康检查（带独立超时，单扩展故障绝不拖垮功能中心）；
3. ``ExtensionSettingsSpec``（用户配置层）：可选配置读写与乐观并发 revision 钩子。

挂载能力：
- Web API 路由处理器（``/api/ext/{ext_id}/...``）
- Web 管理面板与功能中心目录（``/api/extensions/catalog``、``/api/extensions/runtime``、``/api/extensions/panels``）
- Web/Android 共享声明式卡片（``/api/extensions/{ext_id}/card`` 与冻结的 ``/companion/v1/extensions/...``）
- 受鉴权外部控制台反向代理（``/ext-console/{ext_id}/...``）
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

_EXT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")

RuntimeStatus = Literal["healthy", "degraded", "unavailable", "disabled", "error", "unknown"]
HealthCheckFn = Callable[[Any], Awaitable[dict[str, Any]]]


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


@dataclass(frozen=True)
class SurfaceSpec:
    kind: Literal["declarative", "custom"]
    clients: tuple[str, ...] = ("web", "android")
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "clients": list(self.clients),
            "schema_version": self.schema_version,
        }


@dataclass(frozen=True)
class ExtensionManifest:
    """扩展静态元信息（仅随安装/升级变化，不含实时网络健康检查）。"""

    id: str
    title: str
    subtitle: str = ""
    category: str = "tools"
    version: str = "1.0.0"
    api_version: int = 2
    order: int = 100
    owner_only: bool = True
    data_dir: str = ""
    migration_version: int = 1
    surfaces: tuple[SurfaceSpec, ...] = ()
    settings_schema: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "subtitle": self.subtitle,
            "category": self.category,
            "version": self.version,
            "api_version": self.api_version,
            "order": self.order,
            "owner_only": self.owner_only,
            "data_dir": self.data_dir,
            "migration_version": self.migration_version,
            "surfaces": [s.to_dict() for s in self.surfaces],
            "has_settings": bool(self.settings_schema),
        }


@dataclass(frozen=True)
class ExtensionRuntime:
    """扩展独立运行态（与 Manifest 分离，避免单扩展慢查询拖垮功能中心列表）。"""

    extension_id: str
    status: RuntimeStatus
    checked_at: int
    message: str = ""
    latency_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ExtensionSettingsSpec:
    """扩展用户配置层（读写独立，与 Manifest/Runtime 分离）。"""

    ext_id: str
    schema: dict[str, Any]
    get_fn: Callable[[Any], Awaitable[dict[str, Any]]]
    save_fn: Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any]]]


class ExtensionRegistry:
    """进程级通用扩展注册表 v2，支持三层模型与热重载注销。"""

    def __init__(self) -> None:
        self._api: dict[tuple[str, str, str], ApiHandlerSpec] = {}
        self._panels: dict[str, PanelSpec] = {}
        self._asset_dirs: dict[str, Path] = {}
        self._consoles: dict[str, ConsoleSpec] = {}
        self._companion_cards: dict[str, CompanionCardSpec] = {}
        self._manifests: dict[str, ExtensionManifest] = {}
        self._health_checks: dict[str, HealthCheckFn] = {}
        self._settings_specs: dict[str, ExtensionSettingsSpec] = {}
        self._runtime_cache: dict[str, ExtensionRuntime] = {}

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

    def get_panel(self, ext_id: str) -> PanelSpec | None:
        return self._panels.get((ext_id or "").strip().lower())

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

    # ---- v2 三层分离注册与查询 ----

    def register_manifest(self, manifest: ExtensionManifest) -> None:
        eid = validate_ext_id(manifest.id)
        self._manifests[eid] = ExtensionManifest(
            id=eid,
            title=manifest.title,
            subtitle=manifest.subtitle,
            category=manifest.category or "tools",
            version=manifest.version or "1.0.0",
            api_version=int(manifest.api_version),
            order=int(manifest.order),
            owner_only=bool(manifest.owner_only),
            data_dir=manifest.data_dir,
            migration_version=int(manifest.migration_version),
            surfaces=tuple(manifest.surfaces),
            settings_schema=manifest.settings_schema,
        )

    def register_health_check(self, ext_id: str, fn: HealthCheckFn) -> None:
        eid = validate_ext_id(ext_id)
        self._health_checks[eid] = fn

    def register_settings(self, spec: ExtensionSettingsSpec) -> None:
        eid = validate_ext_id(spec.ext_id)
        self._settings_specs[eid] = ExtensionSettingsSpec(
            ext_id=eid,
            schema=dict(spec.schema),
            get_fn=spec.get_fn,
            save_fn=spec.save_fn,
        )

    def get_settings_spec(self, ext_id: str) -> ExtensionSettingsSpec | None:
        return self._settings_specs.get((ext_id or "").strip().lower())

    def _effective_manifest(self, eid: str) -> ExtensionManifest | None:
        explicit = self._manifests.get(eid)
        panel = self._panels.get(eid)
        card = self._companion_cards.get(eid)
        settings_spec = self._settings_specs.get(eid)
        if explicit is None and panel is None and card is None:
            return None

        surfaces: list[SurfaceSpec] = list(explicit.surfaces) if explicit else []
        existing_kinds = {s.kind for s in surfaces}
        if panel is not None and "custom" not in existing_kinds:
            surfaces.append(SurfaceSpec(kind="custom", clients=("web",), schema_version=1))
        if card is not None and "declarative" not in existing_kinds:
            surfaces.append(SurfaceSpec(kind="declarative", clients=("web", "android"), schema_version=1))

        if explicit is not None:
            return ExtensionManifest(
                id=eid,
                title=explicit.title,
                subtitle=explicit.subtitle,
                category=explicit.category,
                version=explicit.version,
                api_version=explicit.api_version,
                order=explicit.order,
                owner_only=explicit.owner_only,
                data_dir=explicit.data_dir,
                migration_version=explicit.migration_version,
                surfaces=tuple(surfaces),
                settings_schema=explicit.settings_schema or (settings_spec.schema if settings_spec else None),
            )

        title = (panel.title if panel else "") or (card.title if card else eid)
        subtitle = (panel.subtitle if panel else "") or (card.subtitle if card else "")
        order = panel.order if panel else (card.order if card else 100)
        owner_only = card.owner_only if card else True
        return ExtensionManifest(
            id=eid,
            title=title,
            subtitle=subtitle,
            category="tools",
            version="1.0.0",
            api_version=2,
            order=order,
            owner_only=owner_only,
            surfaces=tuple(surfaces),
            settings_schema=settings_spec.schema if settings_spec else None,
        )

    def list_manifests(self) -> list[ExtensionManifest]:
        ids = set(self._manifests) | set(self._panels) | set(self._companion_cards)
        items = [m for eid in ids if (m := self._effective_manifest(eid)) is not None]
        return sorted(items, key=lambda m: (m.order, m.id))

    def get_manifest(self, ext_id: str) -> ExtensionManifest | None:
        return self._effective_manifest((ext_id or "").strip().lower())

    async def check_runtime(self, ext_id: str, deps: Any, *, timeout_s: float = 3.0) -> ExtensionRuntime:
        """隔离执行单个扩展的健康检查，严格受超时保护，绝不阻塞或抛异常给调用方。"""
        eid = (ext_id or "").strip().lower()
        t0 = time.monotonic()
        fn = self._health_checks.get(eid)
        if fn is None:
            # 未显式注册健康探针时，若注册了面板/卡片则报告 unknown（不触发昂贵全量卡片拉取）
            rt = ExtensionRuntime(
                extension_id=eid,
                status="unknown" if self.get_manifest(eid) else "unavailable",
                checked_at=int(time.time()),
                message="已加载（未注册独立健康探针）" if self.get_manifest(eid) else "扩展未注册",
                latency_ms=0,
            )
            self._runtime_cache[eid] = rt
            return rt

        try:
            res = await asyncio.wait_for(fn(deps), timeout=max(0.2, float(timeout_s)))
            elapsed = int((time.monotonic() - t0) * 1000)
            raw_status = str((res or {}).get("status") or "unknown").strip().lower()
            if raw_status not in {"healthy", "degraded", "unavailable", "disabled", "error", "unknown"}:
                raw_status = "unknown"
            rt = ExtensionRuntime(
                extension_id=eid,
                status=raw_status,  # type: ignore[arg-type]
                checked_at=int(time.time()),
                message=str((res or {}).get("message") or ""),
                latency_ms=elapsed,
            )
        except asyncio.TimeoutError:
            elapsed = int((time.monotonic() - t0) * 1000)
            rt = ExtensionRuntime(
                extension_id=eid,
                status="unavailable",
                checked_at=int(time.time()),
                message=f"健康探测超时（>{timeout_s:.1f}s）",
                latency_ms=elapsed,
            )
        except Exception as exc:
            elapsed = int((time.monotonic() - t0) * 1000)
            rt = ExtensionRuntime(
                extension_id=eid,
                status="error",
                checked_at=int(time.time()),
                message=f"探测异常：{type(exc).__name__}",
                latency_ms=elapsed,
            )
        self._runtime_cache[eid] = rt
        return rt

    async def check_all_runtimes(self, deps: Any, *, timeout_s: float = 3.0) -> list[ExtensionRuntime]:
        manifests = self.list_manifests()
        if not manifests:
            return []
        results = await asyncio.gather(
            *(self.check_runtime(m.id, deps, timeout_s=timeout_s) for m in manifests)
        )
        return list(results)

    def unregister(self, ext_id: str) -> None:
        eid = (ext_id or "").strip().lower()
        for key in [k for k in self._api if k[0] == eid]:
            self._api.pop(key, None)
        self._panels.pop(eid, None)
        self._asset_dirs.pop(eid, None)
        self._consoles.pop(eid, None)
        self._companion_cards.pop(eid, None)
        self._manifests.pop(eid, None)
        self._health_checks.pop(eid, None)
        self._settings_specs.pop(eid, None)
        self._runtime_cache.pop(eid, None)

    def clear(self) -> None:
        self._api.clear()
        self._panels.clear()
        self._asset_dirs.clear()
        self._consoles.clear()
        self._companion_cards.clear()
        self._manifests.clear()
        self._health_checks.clear()
        self._settings_specs.clear()
        self._runtime_cache.clear()


extensions = ExtensionRegistry()
