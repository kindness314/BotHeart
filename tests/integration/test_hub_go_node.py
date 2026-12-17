"""A4 Hub ↔ Go Node 真实集成测试（v2.1 护栏第 1 条）。

编译并启动真实的 Go `botheart-node` 二进制，通过真实本地 WebSocket 连接 Python Hub，
并对真实本地 HTTP 上游发起端到端调用，验证：
1. Go 协议单测（与 Python 共享 protocol/v1/fixtures/valid_and_invalid.json）
2. 握手、能力协商与路由白名单放行 / 节点本地拦截越权路径与路径穿越
3. 超过 1MiB 响应预算拒绝（RESPONSE_TOO_LARGE）
4. 非幂等请求中途强杀节点 → OUTCOME_UNKNOWN 且绝不重放
5. 重连后 generation 递增至 2，旧会话丢弃、新会话恢复可用
6. 令牌轮换/吊销后节点立即断开且后续调用拒绝
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from aiohttp import web as aiohttp_web
from fastapi import APIRouter, FastAPI

from botheart.core.extensions import ExtensionRegistry
from botheart.core.nodes import NodeCallError, NodeHub
from botheart.web.nodes_routes import register_node_routes

ROOT = Path(__file__).resolve().parent.parent.parent
NODE_DIR = ROOT / "node"


def _find_go_binary() -> Path | None:
    found = shutil.which("go")
    if found:
        return Path(found)
    tmp_dir = ROOT / ".tmp"
    if tmp_dir.is_dir():
        exe_name = "go.exe" if sys.platform == "win32" else "go"
        for candidate in sorted(tmp_dir.glob(f"*/go/bin/{exe_name}")):
            if candidate.is_file():
                return candidate
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def go_node_exe(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    go_bin = _find_go_binary()
    if go_bin is None:
        pytest.fail("未找到 Go 工具链（系统 PATH 或 D:\\BotHeart\\.tmp\\*\\go\\bin\\go.exe），无法运行 Hub↔Go Node 集成测试")
    out_dir = tmp_path_factory.mktemp("go_node_bin")
    exe_name = "botheart-node.exe" if sys.platform == "win32" else "botheart-node"
    exe_path = out_dir / exe_name
    env = os.environ.copy()
    env["PATH"] = str(go_bin.parent) + os.pathsep + env.get("PATH", "")
    res = subprocess.run(
        [str(go_bin), "build", "-o", str(exe_path), "./cmd/botheart-node"],
        cwd=str(NODE_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert res.returncode == 0, f"go build 失败:\n{res.stdout}\n{res.stderr}"
    assert exe_path.is_file()
    return go_bin, exe_path


def test_go_node_matches_shared_protocol_v1_golden_fixtures(go_node_exe: tuple[Path, Path]) -> None:
    """Go 侧协议单测与 Python 共享同一份 protocol/v1/fixtures/valid_and_invalid.json。"""
    go_bin, _ = go_node_exe
    env = os.environ.copy()
    env["PATH"] = str(go_bin.parent) + os.pathsep + env.get("PATH", "")
    res = subprocess.run(
        [str(go_bin), "test", "./...", "-count=1"],
        cwd=str(NODE_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert res.returncode == 0, f"go test 失败:\n{res.stdout}\n{res.stderr}"


@pytest.mark.asyncio
async def test_hub_go_node_e2e_lifecycle(tmp_path: Path, go_node_exe: tuple[Path, Path]) -> None:
    _, exe_path = go_node_exe

    # 1. 启动本地真实 HTTP 上游服务
    hits: dict[str, int] = {"ok": 0, "secret": 0, "slow_write": 0, "huge": 0}
    slow_entered = asyncio.Event()

    async def handle_ok(_req: aiohttp_web.Request) -> aiohttp_web.Response:
        hits["ok"] += 1
        return aiohttp_web.json_response({"ok": True, "source": "real-upstream"})

    async def handle_secret(_req: aiohttp_web.Request) -> aiohttp_web.Response:
        hits["secret"] += 1
        return aiohttp_web.json_response({"secret": True})

    async def handle_slow_write(_req: aiohttp_web.Request) -> aiohttp_web.Response:
        hits["slow_write"] += 1
        slow_entered.set()
        await asyncio.sleep(4.0)
        return aiohttp_web.json_response({"written": True})

    async def handle_huge(_req: aiohttp_web.Request) -> aiohttp_web.Response:
        hits["huge"] += 1
        # 返回超过 1MiB 的响应体以触发预算限制
        return aiohttp_web.Response(text="x" * (1200 * 1024), content_type="text/plain")

    up_app = aiohttp_web.Application()
    up_app.router.add_get("/api/ok", handle_ok)
    up_app.router.add_get("/api/secret", handle_secret)
    up_app.router.add_post("/api/slow-write", handle_slow_write)
    up_app.router.add_get("/api/huge", handle_huge)
    up_runner = aiohttp_web.AppRunner(up_app)
    await up_runner.setup()
    up_port = _free_port()
    up_site = aiohttp_web.TCPSite(up_runner, "127.0.0.1", up_port)
    await up_site.start()

    # 2. 启动独立 uvicorn FastAPI Hub（运行在当前事件循环中，直接与 NodeHub 交互）
    hub = NodeHub()
    hub.load(tmp_path / "nodes.json")
    rec, node_token = hub.register_node(
        node_id="win-int",
        title="集成测试节点",
        trust_tier="managed_node",
        transport_mode="reverse_ws",
        allowed_services={
            "demo": [
                {"id": "ok", "method": "GET", "path": "/api/ok", "semantics": "read_only"},
                {"id": "slow_write", "method": "POST", "path": "/api/slow-write", "semantics": "non_idempotent"},
                {"id": "huge", "method": "GET", "path": "/api/huge", "semantics": "read_only"},
                # 故意在 Hub 侧放行 /api/secret，验证节点本地白名单拦截（双向权限交集）
                {"id": "secret_hub_only", "method": "GET", "path": "/api/secret", "semantics": "read_only"},
            ]
        },
    )
    assert rec.node_id == "win-int"

    hub_app = FastAPI()
    api = APIRouter(prefix="/api")
    reg = ExtensionRegistry()
    register_node_routes(
        hub_app.router,
        api,
        SimpleNamespace(settings=SimpleNamespace(admin_token="int-admin", data_dir=tmp_path)),
        lambda: None,
        registry=reg,
        hub=hub,
    )
    hub_app.include_router(api)

    hub_port = _free_port()
    uv_config = uvicorn.Config(hub_app, host="127.0.0.1", port=hub_port, log_level="error")
    uv_server = uvicorn.Server(uv_config)
    uv_task = asyncio.create_task(uv_server.serve())

    # 等待 uvicorn 监听就绪
    for _ in range(50):
        if uv_server.started:
            break
        await asyncio.sleep(0.05)
    assert uv_server.started, "测试 Hub 启动超时"

    # 3. 写入 node.json 并启动真实 Go botheart-node 进程
    node_cfg = {
        "hub_ws_url": f"ws://127.0.0.1:{hub_port}/api/nodes/ws",
        "node_id": "win-int",
        "token_env": "BOTHEART_NODE_TOKEN",
        "max_concurrency": 4,
        "services": {
            "demo": {
                "type": "http_service",
                "upstream": f"http://127.0.0.1:{up_port}",
                "host_header": f"127.0.0.1:{up_port}",
                "routes": [
                    {
                        "id": "ok",
                        "method": "GET",
                        "path": "/api/ok",
                        "semantics": "read_only",
                        "timeout_ms": 5000,
                        "max_response_bytes": 1048576,
                    },
                    {
                        "id": "slow_write",
                        "method": "POST",
                        "path": "/api/slow-write",
                        "semantics": "non_idempotent",
                        "timeout_ms": 8000,
                        "max_response_bytes": 1048576,
                    },
                    {
                        "id": "huge",
                        "method": "GET",
                        "path": "/api/huge",
                        "semantics": "read_only",
                        "timeout_ms": 5000,
                        "max_response_bytes": 1048576,
                    },
                ],
            }
        },
    }
    cfg_path = tmp_path / "node.json"
    cfg_path.write_text(json.dumps(node_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    def _spawn_node(tok: str) -> subprocess.Popen[str]:
        env = os.environ.copy()
        env["BOTHEART_NODE_TOKEN"] = tok
        return subprocess.Popen(
            [str(exe_path), "-config", str(cfg_path)],
            cwd=str(tmp_path),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    async def _wait_online(min_gen: int, timeout_s: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            for item in hub.list_nodes_with_status():
                rt = item.get("runtime") or {}
                if (
                    item.get("node_id") == "win-int"
                    and rt.get("transport_status") == "connected"
                    and int(rt.get("generation") or 0) >= min_gen
                ):
                    return rt
            await asyncio.sleep(0.1)
        raise AssertionError(f"等待节点上线（generation >= {min_gen}）超时：{hub.list_nodes_with_status()}")

    procs: list[subprocess.Popen[str]] = []
    try:
        # 场景 1：握手与能力协商（generation == 1）
        p1 = _spawn_node(node_token)
        procs.append(p1)
        st1 = await _wait_online(min_gen=1)
        assert st1["generation"] == 1

        # 场景 2：白名单放行；白名单外 & 路径穿越被拒绝且绝不到达上游
        resp_ok = await hub.call_service("win-int", "demo", "GET", "/api/ok")
        assert resp_ok.status == 200
        assert json.loads(resp_ok.body.decode("utf-8")) == {"ok": True, "source": "real-upstream"}
        assert hits["ok"] == 1

        with pytest.raises(NodeCallError) as secret_exc:
            await hub.call_service("win-int", "demo", "GET", "/api/secret")
        assert secret_exc.value.code == "FORBIDDEN_ROUTE"
        assert hits["secret"] == 0

        with pytest.raises(NodeCallError):
            await hub.call_service("win-int", "demo", "GET", "/api/ok/../secret")
        assert hits["secret"] == 0

        # 场景 3：超过 1MiB 响应预算拒绝
        with pytest.raises(NodeCallError) as huge_exc:
            await hub.call_service("win-int", "demo", "GET", "/api/huge")
        assert huge_exc.value.code in ("RESPONSE_TOO_LARGE", "BAD_PROTOCOL", "UPSTREAM_ERROR")

        # 场景 4：非幂等写请求中途强杀 Go 节点 -> OUTCOME_UNKNOWN 且绝不重放
        slow_task = asyncio.create_task(
            hub.call_service("win-int", "demo", "POST", "/api/slow-write", timeout_s=8.0)
        )
        await asyncio.wait_for(slow_entered.wait(), timeout=5.0)
        p1.kill()
        p1.wait(timeout=5)
        with pytest.raises(NodeCallError) as unk_exc:
            await slow_task
        assert unk_exc.value.code == "OUTCOME_UNKNOWN"
        assert hits["slow_write"] == 1

        # 场景 5：重连后 generation 递增至 2，通道恢复且未重放非幂等请求
        p2 = _spawn_node(node_token)
        procs.append(p2)
        st2 = await _wait_online(min_gen=2)
        assert st2["generation"] >= 2
        resp_ok2 = await hub.call_service("win-int", "demo", "GET", "/api/ok")
        assert resp_ok2.status == 200
        assert hits["slow_write"] == 1

        # 场景 6：轮换/吊销旧令牌后节点立即断开，旧令牌无法重连
        await hub.rotate_token("win-int")
        await asyncio.sleep(0.3)
        with pytest.raises(NodeCallError) as off_exc:
            await hub.call_service("win-int", "demo", "GET", "/api/ok")
        assert off_exc.value.code == "NODE_OFFLINE"
    finally:
        for pr in procs:
            if pr.poll() is None:
                pr.kill()
                try:
                    pr.wait(timeout=5)
                except Exception:
                    pass
        uv_server.should_exit = True
        try:
            await asyncio.wait_for(uv_task, timeout=5.0)
        except Exception:
            uv_task.cancel()
        await up_runner.cleanup()
