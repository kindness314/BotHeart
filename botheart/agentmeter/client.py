"""AgentMeter HTTP / Unix Socket 只读客户端与脱敏指标格式化。

对接 AgentMeter 的 ``desktop/monitor-botheart.cjs`` 预留接口：
- 路径：``GET /api/botheart/v1/status``
- 鉴权：``Authorization: Bearer <32~256 ASCII token>``
- 安全头约束：不发送 ``Origin``，且显式设置 ``Host``（默认 ``127.0.0.1:7318``），
  以兼容 SSH 反向隧道或 Unix Socket 转发场景。
"""
from __future__ import annotations

import os
from typing import Any

import aiohttp


class AgentMeterError(RuntimeError):
    """AgentMeter 接口通信、鉴权或状态异常。"""

    def __init__(self, message: str, *, status_code: int = 0, unavailable: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.unavailable = unavailable


def is_http_endpoint(endpoint: str) -> bool:
    ep = (endpoint or "").strip().lower()
    return ep.startswith("http://") or ep.startswith("https://")


class AgentMeterClient:
    """异步只读 AgentMeter 客户端（支持 HTTP 与 Unix Domain Socket）。"""

    def __init__(
        self,
        endpoint: str,
        token: str,
        *,
        host_header: str = "127.0.0.1:7318",
        timeout_s: float = 8.0,
    ) -> None:
        self.endpoint = (endpoint or "").strip()
        self.token = (token or "").strip()
        self.host_header = (host_header or "127.0.0.1:7318").strip()
        self.timeout_s = float(timeout_s)

    def _session_kwargs(self) -> tuple[str, dict[str, Any]]:
        if not self.endpoint:
            raise AgentMeterError("AgentMeter 尚未配置连接地址（BOTHEART_AGENTMETER_ENDPOINT）")
        if not self.token:
            raise AgentMeterError("AgentMeter 尚未配置访问密钥（BOTHEART_AGENTMETER_TOKEN）")
        timeout = aiohttp.ClientTimeout(total=self.timeout_s)
        if is_http_endpoint(self.endpoint):
            return self.endpoint.rstrip("/"), {"timeout": timeout}
        if not os.path.exists(self.endpoint):
            raise AgentMeterError("AgentMeter 隧道未连接（本机未启动或反向隧道未建立）", unavailable=True)
        return "http://localhost", {"connector": aiohttp.UnixConnector(path=self.endpoint), "timeout": timeout}

    async def status(self) -> dict[str, Any]:
        """读取 ``GET /api/botheart/v1/status`` 返回的脱敏计数快照（支持 HTTP / Unix Socket / node:// 双模中枢）。"""
        from botheart.core.nodes import NodeCallError, node_hub, parse_node_uri

        node_ref = parse_node_uri(self.endpoint)
        if node_ref is not None:
            node_id, service_id = node_ref
            try:
                resp = await node_hub.call_service(
                    node_id,
                    service_id,
                    "GET",
                    "/api/botheart/v1/status",
                    headers={"Accept": "application/json"},
                    timeout_s=self.timeout_s,
                )
            except NodeCallError as exc:
                raise AgentMeterError(
                    f"无法通过分支节点 {node_id} 访问 AgentMeter（{exc.code}）：{exc}",
                    unavailable=True,
                ) from exc
            if resp.status == 401:
                raise AgentMeterError("AgentMeter 密钥认证失败（401），请检查节点本地令牌配置", status_code=401)
            if resp.status == 503:
                raise AgentMeterError("AgentMeter 正在初始化扫描或已暂停采集（503）", status_code=503, unavailable=True)
            if resp.status != 200:
                raise AgentMeterError(f"AgentMeter 返回异常状态码 HTTP {resp.status}", status_code=resp.status)
            try:
                data = resp.json()
            except Exception as exc:
                raise AgentMeterError(f"AgentMeter 返回无效 JSON：{exc}") from exc
            if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
                raise AgentMeterError("AgentMeter 返回数据格式无效")
            return data

        base_url, skw = self._session_kwargs()
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Host": self.host_header,
            "Accept": "application/json",
        }
        try:
            async with aiohttp.ClientSession(
                trust_env=False,
                auto_decompress=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                **skw,
            ) as session:
                async with session.get(
                    f"{base_url}/api/botheart/v1/status",
                    headers={**headers, "Accept-Encoding": "identity"},
                    allow_redirects=False,
                ) as resp:
                    if resp.status == 401:
                        raise AgentMeterError("AgentMeter 密钥认证失败（401），请检查两端令牌是否一致", status_code=401)
                    if resp.status == 403:
                        raise AgentMeterError(
                            f"AgentMeter 拒绝 Host 头（403），请确认 BOTHEART_AGENTMETER_HOST={self.host_header} 与监听端口一致",
                            status_code=403,
                        )
                    if resp.status == 503:
                        raise AgentMeterError("AgentMeter 正在初始化扫描或已暂停采集（503）", status_code=503, unavailable=True)
                    if resp.status != 200:
                        raise AgentMeterError(f"AgentMeter 返回异常状态码 HTTP {resp.status}", status_code=resp.status)
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        buf.extend(chunk)
                        if len(buf) > 2 * 1024 * 1024:
                            raise AgentMeterError("AgentMeter 响应体积超出 2 MiB 上限", unavailable=True)
                    try:
                        import json as _json
                        data = _json.loads(buf.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError) as exc:
                        raise AgentMeterError(f"AgentMeter 返回了非 JSON 响应：{exc}", unavailable=True) from exc
                    if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
                        raise AgentMeterError("AgentMeter 返回数据格式无效")
                    return data
        except AgentMeterError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            raise AgentMeterError(f"无法连接 AgentMeter（电脑离线或隧道未开启）：{exc}", unavailable=True) from exc


def format_tokens(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if num >= 1_000_000_000:
        return f"{num / 1_000_000_000:.2f}B"
    if num >= 1_000_000:
        return f"{num / 1_000_000:.2f}M"
    if num >= 1_000:
        return f"{num / 1_000:.1f}K"
    return str(int(num))


def summarize_agentmeter_snapshot(data: dict[str, Any]) -> dict[str, Any]:
    """将 AgentMeter 原始状态快照规整为三端（Web/App/QQ）共用的结构化视图。"""
    services = data.get("services") if isinstance(data.get("services"), dict) else {}
    omp_see = services.get("omp_see") if isinstance(services.get("omp_see"), dict) else {}
    today = omp_see.get("today") if isinstance(omp_see.get("today"), dict) else {}
    live = omp_see.get("live") if isinstance(omp_see.get("live"), dict) else {}
    tools_raw = omp_see.get("tools") if isinstance(omp_see.get("tools"), dict) else {}

    def _int(val: Any) -> int:
        try:
            return int(val or 0)
        except (TypeError, ValueError):
            return 0

    tools_list: list[dict[str, Any]] = []
    for name, row in tools_raw.items():
        if not isinstance(row, dict):
            continue
        req = _int(row.get("requests"))
        sess = _int(row.get("sessions"))
        active = _int(row.get("active"))
        waiting = _int(row.get("waiting"))
        failed = _int(row.get("failed"))
        errs = _int(row.get("errors"))
        if req == 0 and sess == 0 and active == 0 and waiting == 0 and failed == 0 and errs == 0:
            continue
        tools_list.append({
            "tool": str(name),
            "total": row.get("total"),
            "requests": req,
            "errors": errs,
            "sessions": sess,
            "active": active,
            "waiting": waiting,
            "failed": failed,
            "unverified": _int(row.get("unverified")),
        })
    tools_list.sort(key=lambda x: (-x["active"], -x["waiting"], -x["failed"], -x["requests"], x["tool"]))

    active_n = _int(today.get("active"))
    waiting_n = _int(today.get("waiting"))
    failed_n = _int(today.get("failed"))
    errors_n = _int(today.get("errors"))
    sessions_n = _int(today.get("sessions"))
    requests_n = _int(today.get("requests"))
    unverified_n = _int(today.get("unverified"))

    speed_raw = live.get("output_per_second")
    speed = round(float(speed_raw), 1) if isinstance(speed_raw, (int, float)) and not isinstance(speed_raw, bool) else None

    if failed_n > 0:
        health = "failed"
    elif waiting_n > 0:
        health = "waiting"
    elif active_n > 0:
        health = "active"
    else:
        health = "idle"

    periods_raw = omp_see.get("periods") if isinstance(omp_see.get("periods"), dict) else {}
    periods: dict[str, dict[str, Any]] = {}
    for pk in ("7d", "30d", "all"):
        prow = periods_raw.get(pk)
        if not isinstance(prow, dict):
            continue
        ptools: list[dict[str, Any]] = []
        raw_pt = prow.get("tools") if isinstance(prow.get("tools"), dict) else {}
        for tname, trow in raw_pt.items():
            if not isinstance(trow, dict):
                continue
            preq = _int(trow.get("requests"))
            perr = _int(trow.get("errors"))
            psess = _int(trow.get("sessions"))
            if preq == 0 and perr == 0 and psess == 0 and trow.get("total") is None:
                continue
            ptools.append({
                "tool": str(tname),
                "total": trow.get("total"),
                "total_fmt": format_tokens(trow.get("total")),
                "input": trow.get("input"),
                "output": trow.get("output"),
                "requests": preq,
                "errors": perr,
                "sessions": psess,
            })
        def _num(val: Any) -> float:
            if val is None or isinstance(val, bool):
                return 0.0
            try:
                return float(val)
            except (TypeError, ValueError):
                return 0.0

        ptools.sort(key=lambda x: (-_num(x["total"]), -x["requests"], x["tool"]))
        periods[pk] = {
            "total": prow.get("total"),
            "total_fmt": format_tokens(prow.get("total")),
            "input": prow.get("input"),
            "input_fmt": format_tokens(prow.get("input")),
            "output": prow.get("output"),
            "output_fmt": format_tokens(prow.get("output")),
            "requests": _int(prow.get("requests")),
            "errors": _int(prow.get("errors")),
            "sessions": _int(prow.get("sessions")),
            "tools": ptools,
        }

    return {
        "version": _int(data.get("version") or 1),
        "generated_at": data.get("generated_at"),
        "status": str(omp_see.get("status") or "unknown"),
        "health": health,
        "today": {
            "total": today.get("total"),
            "total_fmt": format_tokens(today.get("total")),
            "input": today.get("input"),
            "input_fmt": format_tokens(today.get("input")),
            "output": today.get("output"),
            "output_fmt": format_tokens(today.get("output")),
            "requests": requests_n,
            "errors": errors_n,
            "sessions": sessions_n,
            "active": active_n,
            "waiting": waiting_n,
            "failed": failed_n,
            "unverified": unverified_n,
            "carried": _int(today.get("carried")),
        },
        "live": {
            "tokens_5m": live.get("tokens_5m"),
            "tokens_5m_fmt": format_tokens(live.get("tokens_5m")),
            "output_5m": live.get("output_5m"),
            "output_5m_fmt": format_tokens(live.get("output_5m")),
            "output_per_second": speed,
            "tokens_1h": live.get("tokens_1h"),
            "tokens_1h_fmt": format_tokens(live.get("tokens_1h")),
            "tokens_24h": live.get("tokens_24h"),
            "tokens_24h_fmt": format_tokens(live.get("tokens_24h")),
        },
        "tools": tools_list,
        "periods": periods,
    }


def normalize_window(raw: str) -> str:
    s = (raw or "").strip().lower()
    if s in ("", "today", "今日", "今天", "当日", "日"):
        return "today"
    if s in ("5m", "5分钟", "近5分钟", "5分"):
        return "5m"
    if s in ("1h", "1小时", "近1小时", "小时"):
        return "1h"
    if s in ("24h", "24小时", "近24小时"):
        return "24h"
    if s in ("7d", "7天", "近7天", "周", "本周", "一周"):
        return "7d"
    if s in ("30d", "30天", "近30天", "月", "本月", "一月"):
        return "30d"
    if s in ("all", "全部", "总计", "历史", "累计"):
        return "all"
    return "today"


def format_agentmeter_summary(
    view: dict[str, Any], *, alerts_enabled: bool | None = None, window: str = "today"
) -> str:
    """将结构化视图按指定时间窗格式化为清晰简洁的中文状态摘要（适用于 QQ 与移动端）。"""
    win = normalize_window(window)
    t = view.get("today") or {}
    lv = view.get("live") or {}
    periods = view.get("periods") or {}
    health_map = {
        "failed": "存在失败会话",
        "waiting": "有会话等待确认",
        "active": "运行中",
        "idle": "空闲",
    }
    speed_txt = f"{lv['output_per_second']} tok/s" if lv.get("output_per_second") is not None else "—"
    lines = [
        f"💻 本机 Agent 运行监控（{health_map.get(view.get('health', 'idle'), '未知')}）",
        f"- 当前会话：活跃 {t.get('active', 0)} ｜ 等待确认 {t.get('waiting', 0)} ｜ 失败 {t.get('failed', 0)} ｜ 今日共 {t.get('sessions', 0)}",
    ]

    if win in ("7d", "30d", "all") and isinstance(periods.get(win), dict):
        p = periods[win]
        wlabel = {"7d": "近 7 天", "30d": "近 30 天", "all": "全部历史"}[win]
        lines.append(
            f"- {wlabel}用量：{p.get('total_fmt', '—')} tokens（输入 {p.get('input_fmt', '—')} / 输出 {p.get('output_fmt', '—')}｜{p.get('requests', 0)} 次请求，报错 {p.get('errors', 0)}，{p.get('sessions', 0)} 会话）"
        )
        ptools = p.get("tools") or []
        if ptools:
            lines.append(
                f"- {wlabel}工具分布："
                + " / ".join(f"{x['tool']}({x['total_fmt']},{x['requests']}次)" for x in ptools[:6])
            )
    elif win == "5m":
        lines.append(
            f"- 近 5 分钟用量：{lv.get('tokens_5m_fmt', '—')} tokens（输出 {lv.get('output_5m_fmt', '—')}｜实时速率 {speed_txt}）"
        )
    elif win == "1h":
        lines.append(f"- 近 1 小时用量：{lv.get('tokens_1h_fmt', '—')} tokens（近 5 分钟 {lv.get('tokens_5m_fmt', '—')}｜速率 {speed_txt}）")
    elif win == "24h":
        lines.append(f"- 近 24 小时用量：{lv.get('tokens_24h_fmt', '—')} tokens（今日 {t.get('total_fmt', '—')}｜近 1h {lv.get('tokens_1h_fmt', '—')}）")
    else:
        lines.append(f"- 今日用量：{t.get('total_fmt', '—')} tokens（{t.get('requests', 0)} 次请求，报错 {t.get('errors', 0)}）")
        lines.append(f"- 实时吞吐：近 5 分钟 {lv.get('tokens_5m_fmt', '—')} ｜ 输出速率 {speed_txt} ｜ 近 1h {lv.get('tokens_1h_fmt', '—')} ｜ 近 24h {lv.get('tokens_24h_fmt', '—')}")
        if periods:
            p_bits = []
            for pk, pl in (("7d", "7天"), ("30d", "30天"), ("all", "总计")):
                if isinstance(periods.get(pk), dict):
                    p_bits.append(f"{pl} {periods[pk].get('total_fmt', '—')}")
            if p_bits:
                lines.append("- 历史汇总：" + " ｜ ".join(p_bits))
        tools = view.get("tools") or []
        if tools:
            parts = []
            for item in tools[:6]:
                flags = []
                if item["active"]:
                    flags.append(f"活{item['active']}")
                if item["waiting"]:
                    flags.append(f"等{item['waiting']}")
                if item["failed"]:
                    flags.append(f"败{item['failed']}")
                flag_s = f"[{'/'.join(flags)}]" if flags else ""
                parts.append(f"{item['tool']}({format_tokens(item['total'])},{item['requests']}次{flag_s})")
            lines.append("- 今日工具：" + " / ".join(parts))

    if alerts_enabled is not None:
        lines.append(f"- 异常/等待自动提醒：{'开启' if alerts_enabled else '关闭'}（发送「agent用量 7天/30天/全部/5m/1h/24h」可查各时段）")
    return "\n".join(lines)
