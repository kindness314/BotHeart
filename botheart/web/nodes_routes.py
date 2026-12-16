"""分支节点管理 API、Reverse WS 接入端点与功能中心声明式节点卡片（Phase 3）。

挂接路径：
- ``GET /api/nodes``：列出全部已注册节点及实时连接/健康状态（主人鉴权）
- ``POST /api/nodes``：注册节点并签发一次性独立节点令牌（主人鉴权）
- ``POST /api/nodes/{node_id}/rotate-token``：轮换节点令牌并立即断开旧会话（主人鉴权）
- ``DELETE /api/nodes/{node_id}``：吊销并删除节点（主人鉴权）
- ``WS /api/nodes/ws``：分支节点 Reverse WS 隧道（仅独立节点 Bearer Token 认证，禁止 Query 传参）
"""
from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, WebSocketDisconnect

from botheart.config import settings
from botheart.core.extensions import (
    CompanionCardSpec,
    ExtensionManifest,
    ExtensionRegistry,
    SurfaceSpec,
    extensions as default_extensions,
)
from botheart.core.nodes import (
    NodeHub,
    _MAX_CONCURRENCY,
    _MAX_CONTROL_BYTES,
    _MAX_RESPONSE_BYTES,
    node_hub as default_node_hub,
)

_NO_STORE = {"Cache-Control": "no-store"}
_HEARTBEAT_INTERVAL_MS = 20_000


def _extract_bearer(headers: Any) -> str:
    raw = str(headers.get("authorization") or "").strip()
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return ""


def register_node_routes(
    router: APIRouter,
    api: APIRouter,
    deps: Any,
    require_owner: Any,
    *,
    hub: NodeHub | None = None,
    registry: ExtensionRegistry | None = None,
) -> None:
    """挂接分支节点管理 API、Reverse WS 隧道与功能中心声明式节点卡片。"""
    nh = hub or default_node_hub
    reg = registry or default_extensions

    data_dir = Path(getattr(getattr(deps, "settings", None), "data_dir", settings.data_dir))
    nh.configure_store(data_dir / "nodes.json")

    @api.get("/nodes", dependencies=[Depends(require_owner)])
    async def list_nodes(response: Response) -> dict[str, Any]:
        response.headers.update(_NO_STORE)
        return {"nodes": nh.list_nodes_with_status()}

    @api.post("/nodes", dependencies=[Depends(require_owner)])
    async def create_node(request: Request, response: Response) -> dict[str, Any]:
        response.headers.update(_NO_STORE)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="请求体 JSON 格式无效") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
        try:
            rec, token = nh.register_node(
                node_id=str(body.get("node_id") or ""),
                title=str(body.get("title") or ""),
                trust_tier=body.get("trust_tier") or "managed_node",
                transport_mode=body.get("transport_mode") or "reverse_ws",
                direct_url=str(body.get("direct_url") or ""),
                unix_socket=str(body.get("unix_socket") or ""),
                direct_host_header=str(body.get("direct_host_header") or ""),
                direct_token_env=str(body.get("direct_token_env") or ""),
                allowed_services=body.get("allowed_services") if isinstance(body.get("allowed_services"), dict) else None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return {
            "ok": True,
            "node": rec.to_public_dict(),
            "token": token,
            "note": "节点令牌仅显示这一次，请写入分支节点的环境变量（不要写入代码库或 URL）。",
        }

    @api.post("/nodes/{node_id}/rotate-token", dependencies=[Depends(require_owner)])
    async def rotate_node_token(node_id: str, response: Response) -> dict[str, Any]:
        response.headers.update(_NO_STORE)
        try:
            token = await nh.rotate_token(node_id)
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        return {"ok": True, "node_id": node_id, "token": token}

    @api.delete("/nodes/{node_id}", dependencies=[Depends(require_owner)])
    async def remove_node(node_id: str, response: Response) -> dict[str, Any]:
        response.headers.update(_NO_STORE)
        try:
            removed = await nh.delete_node(node_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if not removed:
            raise HTTPException(status_code=404, detail="节点不存在")
        return {"ok": True, "node_id": node_id}

    @router.websocket("/api/nodes/ws")
    async def node_reverse_ws(ws: WebSocket) -> None:
        """分支节点 Reverse WS 隧道入口（独立节点令牌认证 + hello/welcome + generation 会话接管）。"""
        # 严禁 URL Query 传令牌
        if "token" in ws.query_params:
            await ws.close(code=1008)
            return
        token = _extract_bearer(ws.headers)
        rec = nh.authenticate_token(token)
        if rec is None:
            await ws.close(code=1008)
            return

        await ws.accept()
        sess = None
        try:
            raw_hello = await asyncio.wait_for(ws.receive_text(), timeout=10.0)
            if len(raw_hello.encode("utf-8")) > _MAX_CONTROL_BYTES:
                await ws.close(code=1009)
                return
            hello = json.loads(raw_hello)
            if not isinstance(hello, dict) or hello.get("v") != 1 or hello.get("type") != "hello":
                await ws.send_text(json.dumps({"v": 1, "type": "error", "code": "BAD_PROTOCOL", "message": "首个消息必须是 v1 hello"}))
                await ws.close(code=1002)
                return
            declared_nid = str(hello.get("node_id") or "").strip().lower()
            if declared_nid and declared_nid != rec.node_id:
                await ws.send_text(json.dumps({"v": 1, "type": "error", "code": "BAD_PROTOCOL", "message": "node_id 与令牌归属不匹配"}))
                await ws.close(code=1008)
                return

            services_raw = hello.get("services") if isinstance(hello.get("services"), list) else []
            try:
                sess = await nh.attach_ws_session(
                    rec,
                    ws,
                    instance_id=str(hello.get("instance_id") or "")[:64],
                    agent_version=str(hello.get("agent_version") or "unknown")[:32],
                    services_raw=services_raw,
                    token=token,
                )
            except PermissionError:
                await ws.close(code=1008)
                return
            await sess.send_json({
                "v": 1,
                "type": "welcome",
                "session_id": sess.session_id,
                "generation": sess.generation,
                "limits": {
                    "max_concurrency": _MAX_CONCURRENCY,
                    "max_control_bytes": _MAX_CONTROL_BYTES,
                    "max_response_bytes": _MAX_RESPONSE_BYTES,
                    "heartbeat_interval_ms": _HEARTBEAT_INTERVAL_MS,
                },
            })

            while True:
                raw_msg = await asyncio.wait_for(ws.receive_text(), timeout=70.0)
                raw_len = len(raw_msg.encode("utf-8"))
                if raw_len > (_MAX_RESPONSE_BYTES * 2):
                    await sess.send_json({"v": 1, "type": "error", "code": "RESPONSE_TOO_LARGE", "message": "消息超出体积上限"})
                    continue
                try:
                    data = json.loads(raw_msg)
                except Exception:
                    continue
                if not isinstance(data, dict) or data.get("v") != 1:
                    continue
                if data.get("type") != "http_response" and raw_len > _MAX_CONTROL_BYTES:
                    await sess.send_json({"v": 1, "type": "error", "code": "BAD_PROTOCOL", "message": "控制帧超过 64 KiB 上限"})
                    continue
                sess.handle_incoming(data)
        except (WebSocketDisconnect, asyncio.TimeoutError):
            pass
        except Exception:
            pass
        finally:
            if sess is not None:
                await nh.detach_ws_session(sess, reason="ws_closed")
            else:
                with contextlib.suppress(Exception):
                    await ws.close()

    # 注册零前端代码的「分支节点」声明式功能卡片（Web 功能中心 & Android 自动共用！）
    async def _get_nodes_card(_db: Any, _device: dict[str, Any], _channel: str) -> dict[str, Any]:
        items = nh.list_nodes_with_status()
        online = sum(1 for n in items if n["runtime"]["node_status"] == "ready")
        ws_cnt = sum(1 for n in items if n["transport_mode"] == "reverse_ws")
        direct_cnt = sum(1 for n in items if n["transport_mode"] in ("direct", "unix_socket"))
        rows = []
        for n in items:
            rt = n["runtime"]
            st = rt["node_status"]
            mode_lbl = {"reverse_ws": "反向WS", "direct": "直连HTTP", "unix_socket": "UnixSocket"}.get(n["transport_mode"], n["transport_mode"])
            svcs = rt.get("declared_services") or []
            detail = f"{mode_lbl} · {n['trust_tier']}" + (f" · 服务: {', '.join(svcs)}" if svcs else " · 暂未声明服务")
            if rt.get("last_heartbeat_age_s") is not None:
                detail += f" · 心跳 {rt['last_heartbeat_age_s']}s 前"
            badge = "在线" if st == "ready" else ("告警" if st == "degraded" else "离线")
            tone = "ok" if st == "ready" else ("warn" if st == "degraded" else "danger")
            rows.append({"title": n["title"] or n["node_id"], "detail": detail, "badge": badge, "tone": tone})

        return {
            "reachable": True,
            "active_running": False,
            "summary_lines": [
                f"已注册 {len(items)} 台分支节点（在线 {online} 台｜反向 WS {ws_cnt} · 直连/Socket {direct_cnt}）。",
                "支持 Go 单二进制 botheart-node 主动反向连接，或 Tailscale/内网直连；换机仅需一份 node.json + 独立令牌。",
            ],
            "metrics": [
                {"label": "已注册节点", "value": str(len(items)), "tone": "neutral"},
                {"label": "在线节点", "value": str(online), "tone": "ok" if online > 0 else "neutral"},
                {"label": "反向 WS", "value": str(ws_cnt), "tone": "neutral"},
                {"label": "直连 / Socket", "value": str(direct_cnt), "tone": "neutral"},
            ],
            "rows_title": "节点与传输状态",
            "rows": rows,
            "action_rows": [
                [{"id": "refresh", "label": "刷新节点状态", "style": "primary", "enabled": True}]
            ],
        }

    async def _run_nodes_action(_db: Any, _device: dict[str, Any], _channel: str, action_id: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if action_id == "refresh":
            return {"ok": True, "message": f"已刷新（当前共 {len(nh.list_nodes_with_status())} 台节点）"}
        return {"ok": False, "message": f"不支持的节点动作：{action_id}"}

    async def _nodes_health(_deps: Any) -> dict[str, Any]:
        items = nh.list_nodes_with_status()
        if not items:
            return {"status": "healthy", "message": "节点中枢就绪（暂未注册外部节点）"}
        online = sum(1 for n in items if n["runtime"]["node_status"] == "ready")
        if online == len(items):
            return {"status": "healthy", "message": f"{online}/{len(items)} 台节点在线"}
        if online > 0:
            return {"status": "degraded", "message": f"{online}/{len(items)} 台节点在线"}
        return {"status": "unavailable", "message": f"0/{len(items)} 台节点在线"}

    reg.register_companion_card(
        CompanionCardSpec(
            id="nodes",
            title="分支节点中枢",
            subtitle="双模连接（直连 / 反向 WS）与跨机节点状态",
            get_card_fn=_get_nodes_card,
            run_action_fn=_run_nodes_action,
            owner_only=True,
            order=30,
        )
    )
    reg.register_manifest(
        ExtensionManifest(
            id="nodes",
            title="分支节点中枢",
            subtitle="统一管理 Windows / Linux 分支节点的直连与反向 WS 通道",
            category="nodes",
            version="1.0.0",
            order=30,
            owner_only=True,
            data_dir="data/nodes.json",
            migration_version=1,
            surfaces=(SurfaceSpec(kind="declarative", clients=("web", "android"), schema_version=1),),
        )
    )
    reg.register_health_check("nodes", _nodes_health)
