"""AgentMeter 本机 AI Agent 运行监控内置插件（三端统一接入，提醒可选，零敏感硬编码）。

通过 BotHeart 通用扩展注册中心（ExtensionRegistry）一次挂接三端：
- Web 面板：``/api/ext/agentmeter/status``、``/api/ext/agentmeter/alerts`` 与状态面板卡片
- Android Companion：声明式扩展卡片（``agentmeter``），免重打包 APK 自动渲染
- QQ 主人私聊：快捷指令 ``agent状态`` / ``电脑agent`` / ``agent提醒开`` / ``agent提醒关`` 及 LLM 工具
- 后台可选轮询：仅在开启异常提醒时，检测到 ``waiting``（等待确认）或 ``failed`` 新增才主动推送 QQ 提醒
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import time
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

from botheart.agentmeter import (
    AgentMeterClient,
    AgentMeterError,
    format_agentmeter_summary,
    format_tokens,
    summarize_agentmeter_snapshot,
)
from botheart.agentmeter.client import normalize_window
from botheart.config import settings
from botheart.core.extensions import (
    CompanionCardSpec,
    ExtensionManifest,
    ExtensionRegistry,
    PanelSpec,
    SurfaceSpec,
)
from botheart.core.sync_bus import sync_bus
from botheart.logging import get_logger
from botheart.plugins.base import BotPlugin, PluginContext, StopProcessing
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform

log = get_logger(__name__)

plugin = BotPlugin(
    "agentmeter",
    "本机 AI Agent 运行状态只读监控（对接 AgentMeter 预留接口，三端可见，异常提醒可选）",
    version="1.0.0",
)

_KV_ALERTS_ENABLED = "agentmeter:alerts_enabled"
_KV_CARD_WINDOW = "agentmeter:card_window"
_KV_LAST_ALERT_TS = "agentmeter:last_alert_ts"
_KV_LAST_ALERT_SIG = "agentmeter:last_alert_sig"
_ALLOWED_WINDOWS = ("today", "5m", "1h", "24h", "7d", "30d", "all")
_WINDOW_LABELS = {
    "today": "今日",
    "5m": "近 5 分钟",
    "1h": "近 1 小时",
    "24h": "近 24 小时",
    "7d": "近 7 天",
    "30d": "近 30 天",
    "all": "全部历史",
}
_ALERT_COOLDOWN_S = 300.0
_ASSETS_DIR = Path(__file__).resolve().parents[2] / "agentmeter" / "assets"

_poll_task: asyncio.Task | None = None
_poll_lock = asyncio.Lock()
_prev_waiting = 0
_prev_failed = 0

_PANEL_HTML = """
<div class="row" style="justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
  <h3 style="margin:0;">本机 Agent 监控（AgentMeter）</h3>
  <div class="row" style="gap:8px;flex-wrap:wrap;">
    <button id="btnAmToggleAlerts" class="btn btn-sm" type="button">异常提醒：关</button>
    <button id="btnAmRefresh" class="btn btn-sm" type="button">刷新</button>
  </div>
</div>
<div id="amStatusBody" role="status" aria-live="polite" style="margin-top:8px;"><p class="hint">正在读取本机 AgentMeter 状态…</p></div>
<div id="amToolsBody" style="margin-top:8px;display:flex;flex-wrap:wrap;gap:6px;"></div>
""".strip()


def _is_configured() -> bool:
    ep = (settings.agentmeter_endpoint or "").strip()
    if ep.lower().startswith("node://"):
        return True
    return bool(ep and (settings.agentmeter_token or "").strip())


def _get_client(*, timeout_s: float = 8.0) -> AgentMeterClient:
    return AgentMeterClient(
        settings.agentmeter_endpoint,
        settings.agentmeter_token,
        host_header=settings.agentmeter_host or "127.0.0.1:7318",
        timeout_s=timeout_s,
    )


def _owner_channel_obj() -> ChatChannel | None:
    raw = (settings.agentmeter_owner_channel or "").strip()
    if not raw:
        return None
    parts = raw.split(":", 2)
    if len(parts) != 3:
        return None
    try:
        return ChatChannel(platform=Platform(parts[0]), channel_type=ChannelType(parts[1]), channel_id=parts[2])
    except ValueError:
        return None


async def is_alerts_enabled(db: Any) -> bool:
    if db is not None:
        raw = await db.kv_get(_KV_ALERTS_ENABLED)
        if raw in ("1", "true", "on"):
            return True
        if raw in ("0", "false", "off"):
            return False
    return bool(settings.agentmeter_alert_enabled)


async def set_alerts_enabled(db: Any, enabled: bool) -> bool:
    val = bool(enabled)
    if db is not None:
        await db.kv_set(_KV_ALERTS_ENABLED, "1" if val else "0")
    sync_bus.bump("extension:agentmeter:state", actor="agentmeter")
    return val


async def _authorized(ctx: PluginContext, msg: ChatMessage | None = None) -> tuple[bool, str]:
    target = msg or getattr(ctx, "msg", None)
    if target is None:
        return False, "缺少消息上下文，拒绝执行。"
    if (
        getattr(target, "is_self", False)
        or getattr(target, "trigger", "message") != "message"
        or target.channel.channel_type != ChannelType.PRIVATE
        or target.platform != target.channel.platform
        or (target.platform != Platform.CONSOLE and target.sender_id != target.channel.channel_id)
    ):
        return False, "AgentMeter 监控仅支持在主人私聊中查看或配置。"
    owner_key = (settings.agentmeter_owner_channel or "").strip()
    if owner_key and target.channel.key() != owner_key:
        return False, "当前私聊通道未绑定为 AgentMeter 拥有者通道。"
    try:
        owner_ok = await ctx.is_owner(target)
    except Exception:
        owner_ok = False
    if not owner_ok:
        return False, "仅主人可以访问 AgentMeter 监控。"
    return True, ""


async def _fetch_status_payload(db: Any) -> dict[str, Any]:
    alerts = await is_alerts_enabled(db)
    if not _is_configured():
        return {"configured": False, "reachable": False, "alerts_enabled": alerts, "updated_at": int(time.time())}
    try:
        raw = await _get_client(timeout_s=8.0).status()
        view = summarize_agentmeter_snapshot(raw)
        return {
            "configured": True,
            "reachable": True,
            "alerts_enabled": alerts,
            "view": view,
            "updated_at": int(time.time()),
        }
    except AgentMeterError as exc:
        return {
            "configured": True,
            "reachable": False,
            "alerts_enabled": alerts,
            "error": str(exc),
            "unavailable": exc.unavailable,
            "updated_at": int(time.time()),
        }


async def _get_companion_card(db: Any, _device: dict[str, Any], channel_key: str) -> dict[str, Any]:
    expected = (settings.agentmeter_owner_channel or "").strip()
    if expected and channel_key != expected:
        raise HTTPException(403, "只有指定拥有者的配对设备可以查看本机 Agent 监控。")
    data = await _fetch_status_payload(db)
    alerts = bool(data.get("alerts_enabled"))
    if not data.get("configured"):
        raise HTTPException(503, "AgentMeter 尚未配置连接地址或密钥。")

    alert_btn = {
        "id": "toggle_alerts",
        "label": "异常提醒:开" if alerts else "异常提醒:关",
        "style": "primary" if alerts else "outlined",
        "enabled": True,
        "payload": {"enabled": not alerts},
    }

    if not data.get("reachable"):
        return {
            "reachable": False,
            "active_running": False,
            "summary_lines": [],
            "chip_groups": [],
            "action_rows": [[alert_btn]],
            "error": str(data.get("error") or "本机 AgentMeter 离线或隧道未连接。"),
        }

    view = data["view"]
    t = view["today"]
    lv = view["live"]
    periods = view.get("periods") or {}
    saved_win = await db.kv_get(_KV_CARD_WINDOW) if db is not None else "today"
    win = saved_win if saved_win in _ALLOWED_WINDOWS else "today"
    if win in ("7d", "30d", "all") and win not in periods:
        win = "today"

    health_map = {
        "failed": "存在失败会话",
        "waiting": "有会话等待确认",
        "active": "运行中",
        "idle": "空闲",
    }
    speed_txt = f"{lv['output_per_second']} tok/s" if lv.get("output_per_second") is not None else "—"

    # 第一排 3 格始终显示实时会话状态；第二排 3 格按选中时间窗显示用量汇总
    session_metrics = [
        {"label": "活跃会话", "value": str(t["active"]), "tone": "good" if t["active"] > 0 else "neutral"},
        {"label": "等待确认", "value": str(t["waiting"]), "tone": "warn" if t["waiting"] > 0 else "neutral"},
        {"label": "失败会话", "value": str(t["failed"]), "tone": "danger" if t["failed"] > 0 else "neutral"},
    ]

    rows: list[dict[str, str]] = []
    rows_title = "今日各工具明细"
    if win in ("7d", "30d", "all") and isinstance(periods.get(win), dict):
        p = periods[win]
        wlbl = _WINDOW_LABELS[win]
        usage_metrics = [
            {"label": f"{wlbl}用量", "value": str(p.get("total_fmt") or "—"), "tone": "neutral"},
            {"label": f"{wlbl}请求", "value": str(p.get("requests", 0)), "tone": "neutral"},
            {"label": f"{wlbl}报错", "value": str(p.get("errors", 0)), "tone": "danger" if p.get("errors", 0) > 0 else "neutral"},
        ]
        summary_lines = [
            f"会话：{health_map.get(view['health'], '未知')} ｜ {wlbl}共 {p.get('sessions', 0)} 会话 · 输入 {p.get('input_fmt', '—')} / 输出 {p.get('output_fmt', '—')}",
        ]
        rows_title = f"{wlbl}各工具用量"
        for item in (p.get("tools") or [])[:6]:
            err_part = f" · 错 {item['errors']}" if item["errors"] else ""
            rows.append({
                "title": str(item["tool"]),
                "detail": f"{item['total_fmt']} · {item['requests']} 次{err_part}",
                "badge": f"{item['sessions']} 会话",
                "tone": "neutral",
            })
    elif win == "5m":
        usage_metrics = [
            {"label": "近 5 分钟", "value": str(lv.get("tokens_5m_fmt") or "—"), "tone": "neutral"},
            {"label": "5m 输出", "value": str(lv.get("output_5m_fmt") or "—"), "tone": "neutral"},
            {"label": "实时速率", "value": speed_txt, "tone": "neutral"},
        ]
        summary_lines = [f"会话：{health_map.get(view['health'], '未知')} ｜ 实时窗口：近 5 分钟吞吐与输出速率"]
    elif win == "1h":
        usage_metrics = [
            {"label": "近 1 小时", "value": str(lv.get("tokens_1h_fmt") or "—"), "tone": "neutral"},
            {"label": "近 5 分钟", "value": str(lv.get("tokens_5m_fmt") or "—"), "tone": "neutral"},
            {"label": "实时速率", "value": speed_txt, "tone": "neutral"},
        ]
        summary_lines = [f"会话：{health_map.get(view['health'], '未知')} ｜ 近 1 小时累计吞吐 {lv.get('tokens_1h_fmt', '—')}"]
    elif win == "24h":
        usage_metrics = [
            {"label": "近 24 小时", "value": str(lv.get("tokens_24h_fmt") or "—"), "tone": "neutral"},
            {"label": "今日用量", "value": str(t.get("total_fmt") or "—"), "tone": "neutral"},
            {"label": "近 1 小时", "value": str(lv.get("tokens_1h_fmt") or "—"), "tone": "neutral"},
        ]
        summary_lines = [f"会话：{health_map.get(view['health'], '未知')} ｜ 滚动 24 小时累计 {lv.get('tokens_24h_fmt', '—')}"]
    else:
        usage_metrics = [
            {"label": "今日用量", "value": str(t["total_fmt"]), "tone": "neutral"},
            {"label": "近 5 分钟", "value": str(lv["tokens_5m_fmt"]), "tone": "neutral"},
            {"label": "实时速率", "value": speed_txt, "tone": "neutral"},
        ]
        summary_lines = [
            f"当前状态：{health_map.get(view['health'], '未知')}（今日 {t['sessions']} 会话 · {t['requests']} 次请求 · 报错 {t['errors']}）",
        ]
        for item in (view.get("tools") or [])[:6]:
            flags: list[str] = []
            tone = "neutral"
            if item["failed"]:
                flags.append(f"失败 {item['failed']}")
                tone = "danger"
            if item["waiting"]:
                flags.append(f"等待 {item['waiting']}")
                if tone == "neutral":
                    tone = "warn"
            if item["active"]:
                flags.append(f"活跃 {item['active']}")
                if tone == "neutral":
                    tone = "good"
            err_part = f" · 错 {item['errors']}" if item["errors"] else ""
            rows.append({
                "title": str(item["tool"]),
                "detail": f"{format_tokens(item['total'])} · {item['requests']} 次{err_part}",
                "badge": " / ".join(flags) if flags else "空闲",
                "tone": tone,
            })

    # 若选中实时短窗口，也顺便展示今日各工具状态便于对照
    if win in ("5m", "1h", "24h"):
        for item in (view.get("tools") or [])[:6]:
            flags = []
            tone = "neutral"
            if item["failed"]:
                flags.append(f"失败 {item['failed']}")
                tone = "danger"
            if item["waiting"]:
                flags.append(f"等待 {item['waiting']}")
                if tone == "neutral":
                    tone = "warn"
            if item["active"]:
                flags.append(f"活跃 {item['active']}")
                if tone == "neutral":
                    tone = "good"
            rows.append({
                "title": str(item["tool"]),
                "detail": f"今日 {format_tokens(item['total'])} · {item['requests']} 次",
                "badge": " / ".join(flags) if flags else "空闲",
                "tone": tone,
            })

    chip_items = [
        {"value": "today", "label": "今日"},
        {"value": "5m", "label": "5分钟"},
        {"value": "1h", "label": "1小时"},
        {"value": "24h", "label": "24小时"},
    ]
    for pk, pl in (("7d", "7天"), ("30d", "30天"), ("all", "全部")):
        if pk in periods:
            chip_items.append({"value": pk, "label": pl})

    banner_lines: list[str] = []
    if t["failed"] > 0:
        banner_lines.append(f"有 {t['failed']} 个失败会话，建议回电脑排查。")
    if t["waiting"] > 0:
        banner_lines.append(f"有 {t['waiting']} 个会话正在等待你输入或确认。")
    banner_tone = "failed" if view["health"] == "failed" else ("partial" if view["health"] == "waiting" else "success")

    return {
        "reachable": True,
        "active_running": bool(t["active"] > 0 or t["waiting"] > 0),
        "summary_lines": summary_lines,
        "metrics": session_metrics + usage_metrics,
        "rows_title": rows_title,
        "rows": rows,
        "banner": {"tone": banner_tone, "lines": banner_lines} if banner_lines else None,
        "chip_groups": [
            {
                "title": "切换用量统计时间窗口",
                "action": "set_window",
                "param_key": "window",
                "selected": win,
                "enabled": True,
                "items": chip_items,
            }
        ],
        "action_rows": [[alert_btn]],
        "error": "",
    }


async def _run_companion_action(
    db: Any, _device: dict[str, Any], channel_key: str, action_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    expected = (settings.agentmeter_owner_channel or "").strip()
    if expected and channel_key != expected:
        raise HTTPException(403, "只有指定拥有者的配对设备可以修改 AgentMeter 设置。")
    if action_id == "set_window":
        raw_win = str(payload.get("window") or "").strip().lower()
        if raw_win not in _ALLOWED_WINDOWS:
            raise HTTPException(400, f"不支持的时间窗口：{raw_win}")
        if db is not None:
            await db.kv_set(_KV_CARD_WINDOW, raw_win)
        return {"ok": True, "message": f"已切换至「{_WINDOW_LABELS[raw_win]}」用量视图。"}
    if action_id == "toggle_alerts":
        raw_enabled = payload.get("enabled")
        if not isinstance(raw_enabled, bool):
            cur = await is_alerts_enabled(db)
            raw_enabled = not cur
        final_val = await set_alerts_enabled(db, raw_enabled)
        return {
            "ok": True,
            "message": "✅ 已开启 AgentMeter 异常/等待 QQ 自动提醒。" if final_val else "✅ 已关闭 AgentMeter 异常/等待 QQ 自动提醒。",
        }
    raise HTTPException(400, f"不支持的 AgentMeter 动作：{action_id}")


def register_extensions(registry: ExtensionRegistry) -> None:
    """将 AgentMeter 监控挂接到 BotHeart 通用 Web/App 扩展槽（未配置端点时不污染面板与 App 列表）。"""

    async def api_status(_req: Request, deps: Any) -> dict[str, Any]:
        return await _fetch_status_payload(getattr(deps, "db", None))

    async def api_alerts(req: Request, deps: Any) -> dict[str, Any]:
        try:
            body = await req.json()
        except Exception:
            raise HTTPException(400, "请求体 JSON 格式无效") from None
        if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
            raise HTTPException(400, "必须提供布尔字段 enabled")
        final_val = await set_alerts_enabled(getattr(deps, "db", None), body["enabled"])
        return {
            "ok": True,
            "alerts_enabled": final_val,
            "message": "已开启 AgentMeter 异常/等待自动提醒" if final_val else "已关闭 AgentMeter 异常/等待自动提醒",
        }

    registry.register_api("agentmeter", "GET", "status", api_status)
    registry.register_api("agentmeter", "POST", "alerts", api_alerts)
    registry.register_asset_dir("agentmeter", _ASSETS_DIR)

    if _is_configured():
        registry.register_panel(
            PanelSpec(
                id="agentmeter",
                title="本机 Agent 监控（AgentMeter）",
                subtitle="电脑 AI Agent 活跃/等待/失败会话与实时吞吐",
                html=_PANEL_HTML,
                script_asset="panel.js",
                order=60,
            )
        )
        registry.register_companion_card(
            CompanionCardSpec(
                id="agentmeter",
                title="本机 Agent 监控",
                subtitle="查看电脑 AI Agent 运行状态、等待确认与实时吞吐",
                get_card_fn=_get_companion_card,
                run_action_fn=_run_companion_action,
                owner_only=True,
                order=60,
            )
        )
        registry.register_manifest(
            ExtensionManifest(
                id="agentmeter",
                title="本机 Agent 监控",
                subtitle="实时会话状态、7 档时间窗 Token 用量与可选异常提醒",
                category="monitor",
                version=plugin.version,
                order=60,
                owner_only=True,
                surfaces=(
                    SurfaceSpec(kind="custom", clients=("web",), schema_version=1),
                    SurfaceSpec(kind="declarative", clients=("web", "android"), schema_version=1),
                ),
            )
        )

        async def _health_check(_deps: Any) -> dict[str, Any]:
            if not _is_configured():
                return {"status": "disabled", "message": "未配置 AgentMeter 连接地址或令牌"}
            try:
                raw = await _get_client(timeout_s=2.0).status()
                view = summarize_agentmeter_snapshot(raw)
                health = str(view.get("health") or "idle")
                if health == "failed":
                    return {"status": "degraded", "message": "本机存在失败会话"}
                return {"status": "healthy", "message": f"在线（状态：{health}）"}
            except AgentMeterError as exc:
                return {"status": "unavailable", "message": str(exc)}

        registry.register_health_check("agentmeter", _health_check)


def unregister_extensions(registry: ExtensionRegistry) -> None:
    registry.unregister("agentmeter")


async def _bg_channel_allowed(ctx: PluginContext, db: Any, ch: ChatChannel) -> bool:
    """后台主动推送前 fail-closed 复核私聊约束、拥有者归属、通道开关与发送权限。"""
    if db is None or ch.channel_type != ChannelType.PRIVATE:
        return False
    if ch.platform != Platform.CONSOLE:
        binding = await db.query_one(
            "SELECT is_owner FROM bindings WHERE platform=? AND external_id=? LIMIT 1",
            (ch.platform.value, ch.channel_id),
        )
        is_bound_owner = binding is not None and bool(binding.get("is_owner"))
        if not (is_bound_owner or settings.matches_owner(ch.platform.value, ch.channel_id)):
            return False
    ch_flag = await db.kv_get(ch.key())
    if ch_flag is not None and ch_flag != "0":
        return False
    perm = getattr(ctx, "send_permission", None)
    if callable(perm):
        try:
            allowed = perm(ch)
            if inspect.isawaitable(allowed):
                allowed = await allowed
            if not allowed:
                return False
        except Exception:
            return False
    return True


async def poll_once(ctx: PluginContext) -> None:
    """可选异常/等待提醒轮询：仅在开启提醒且检测到新 waiting / failed 增量时推送主人私聊。"""
    global _prev_waiting, _prev_failed
    if not _is_configured():
        return
    db = getattr(ctx, "db", None)
    if db is None or not await is_alerts_enabled(db):
        return
    ch = _owner_channel_obj()
    if ch is None or not await _bg_channel_allowed(ctx, db, ch):
        return
    async with _poll_lock:
        try:
            raw = await _get_client(timeout_s=8.0).status()
        except AgentMeterError:
            return
        view = summarize_agentmeter_snapshot(raw)
        t = view["today"]
        cur_w = int(t.get("waiting") or 0)
        cur_f = int(t.get("failed") or 0)
        reasons: list[str] = []
        if cur_f > _prev_failed:
            reasons.append(f"❌ 新增失败会话（今日累计失败 {cur_f}）")
        if cur_w > _prev_waiting:
            reasons.append(f"⏳ 有 {cur_w} 个会话正在等待你确认/输入")
        if reasons:
            sig = hashlib.sha256(f"{cur_f}|{cur_w}|{t.get('requests')}".encode("utf-8")).hexdigest()[:16]
            now = time.time()
            should_send = True
            last_ts = await db.kv_get(_KV_LAST_ALERT_TS)
            last_sig = await db.kv_get(_KV_LAST_ALERT_SIG)
            if last_ts:
                with contextlib.suppress(ValueError):
                    if now - float(last_ts) < _ALERT_COOLDOWN_S and last_sig == sig:
                        should_send = False
            if should_send and await is_alerts_enabled(db) and await _bg_channel_allowed(ctx, db, ch):
                text = "🔔 本机 AgentMeter 状态提醒：\n- " + "\n- ".join(reasons) + "\n\n" + format_agentmeter_summary(view, alerts_enabled=True)
                await ctx.send_text(ch, text)
                await db.kv_set(_KV_LAST_ALERT_TS, str(now))
                await db.kv_set(_KV_LAST_ALERT_SIG, sig)
        _prev_waiting = cur_w
        _prev_failed = cur_f


async def _poll_loop(ctx: PluginContext) -> None:
    while True:
        await asyncio.sleep(max(30, int(settings.agentmeter_poll_min) * 60))
        try:
            await poll_once(ctx)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("AgentMeter 后台提醒轮询异常")


@plugin.setup
async def _setup(ctx: PluginContext) -> None:
    global _poll_task
    if _poll_task is None or _poll_task.done():
        _poll_task = asyncio.create_task(_poll_loop(ctx))


@plugin.teardown
async def _teardown(_ctx: PluginContext) -> None:
    global _poll_task
    if _poll_task is not None and not _poll_task.done():
        _poll_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await _poll_task
    _poll_task = None


async def _build_status_text(db: Any, window: str = "today") -> str:
    data = await _fetch_status_payload(db)
    if not data.get("configured"):
        return "AgentMeter 尚未配置连接（请在 .env 设置 BOTHEART_AGENTMETER_ENDPOINT 与 BOTHEART_AGENTMETER_TOKEN）。"
    if not data.get("reachable"):
        return f"⚠️ 当前无法连接本机 AgentMeter：{data.get('error') or '电脑离线或隧道未开启'}"
    return format_agentmeter_summary(data["view"], alerts_enabled=bool(data.get("alerts_enabled")), window=window)


# ---------------- 主人私聊快捷规则 ----------------

@plugin.on_message(pattern=r"\A(?:agent|Agent|AGENT|电脑agent|电脑Agent)\s*(?:状态|监控|用量)(?:\s+(\S.{0,32}))?\Z")
async def _rule_status(ctx: PluginContext, msg: ChatMessage) -> None:
    ok, _ = await _authorized(ctx, msg)
    if not ok:
        return
    import re
    m = re.match(r"\A(?:agent|Agent|AGENT|电脑agent|电脑Agent)\s*(?:状态|监控|用量)(?:\s+(\S.{0,32}))?\Z", (msg.raw_text or "").strip())
    win = normalize_window(m.group(1) if m and m.group(1) else "today")
    await ctx.reply(msg, await _build_status_text(getattr(ctx, "db", None), window=win))
    raise StopProcessing


@plugin.on_message(pattern=r"^(?:agent|Agent|AGENT)\s*提醒\s*(开|关|开启|关闭)$")
async def _rule_alerts(ctx: PluginContext, msg: ChatMessage) -> None:
    ok, _ = await _authorized(ctx, msg)
    if not ok:
        return
    text = (msg.raw_text or "").strip()
    enable = text.endswith(("开", "开启"))
    final_val = await set_alerts_enabled(getattr(ctx, "db", None), enable)
    await ctx.reply(
        msg,
        "✅ 已开启 AgentMeter 异常/等待 QQ 自动提醒。" if final_val else "✅ 已关闭 AgentMeter 异常/等待 QQ 自动提醒。",
    )
    raise StopProcessing


# ---------------- LLM 工具 ----------------

@plugin.tool(
    name="agentmeter_status",
    description="查看主人电脑上 AI Agent 的实时运行状态及各时段用量汇总（支持 today / 5m / 1h / 24h / 7d / 30d / all，仅主人私聊可用）。",
    parameters={
        "type": "object",
        "properties": {
            "window": {
                "type": "string",
                "enum": ["today", "5m", "1h", "24h", "7d", "30d", "all"],
                "default": "today",
            }
        },
        "required": [],
    },
)
async def tool_agentmeter_status(ctx: PluginContext, window: str = "today") -> str:
    ok, err = await _authorized(ctx)
    if not ok:
        return f"操作失败：{err}"
    return await _build_status_text(getattr(ctx, "db", None), window=window)


@plugin.tool(
    name="agentmeter_set_alerts",
    description="开启或关闭 AgentMeter 异常/等待确认的 QQ 自动提醒（仅主人私聊可用）。",
    parameters={
        "type": "object",
        "properties": {"enabled": {"type": "boolean", "description": "true 开启，false 关闭"}},
        "required": ["enabled"],
    },
)
async def tool_agentmeter_set_alerts(ctx: PluginContext, enabled: bool) -> str:
    ok, err = await _authorized(ctx)
    if not ok:
        return f"操作失败：{err}"
    final_val = await set_alerts_enabled(getattr(ctx, "db", None), bool(enabled))
    return "✅ 已开启 AgentMeter 异常/等待自动提醒。" if final_val else "✅ 已关闭 AgentMeter 异常/等待自动提醒。"
