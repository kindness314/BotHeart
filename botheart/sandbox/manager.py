"""Docker 代码沙箱管理器：维护容器池，在隔离环境中执行 LLM 生成的代码。

设计要点：
- 全部 docker SDK 调用通过 asyncio.to_thread 包裹，不阻塞事件循环。
- 容器以 --network none 启动，禁用网络，无法访问外网。
- 每次任务通过 docker exec -i 往空闲容器喂一行 JSON 任务并读取一行 JSON 结果。
- 执行超时或容器异常时杀掉该容器并重建，保证池子数量稳定。
- enabled=False（测试环境）时 available 为 False，start/run 均为安全 no-op。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from botheart.config import settings
from botheart.logging import get_logger

log = get_logger(__name__)


@dataclass
class SandboxResult:
    """一次沙箱执行的结果。"""

    ok: bool
    stdout: str = ""
    stderr: str = ""
    error: str | None = None


class SandboxManager:
    """Docker 沙箱管理器。"""

    # 容器内运行的独立脚本路径（与 docker/Dockerfile.sandbox 保持一致）
    RUNNER_CMD = ["python", "/app/runner.py"]
    # 容器名前缀
    CONTAINER_PREFIX = "botheart-sandbox-"

    def __init__(self, enabled: bool, image: str, pool_size: int, timeout: int):
        self.enabled = enabled
        self.image = image
        self.pool_size = max(1, pool_size)
        self.timeout = timeout

        self._docker = None  # docker.DockerClient，start() 成功 ping 后非 None
        self._containers: list = []  # 池中容器（docker Container 对象）
        self._busy: set = set()  # 忙碌中的容器（按对象 id 记录）
        self._lock = asyncio.Lock()  # 保护容器池的互斥锁

    # ---- 状态 ----

    @property
    def available(self) -> bool:
        """沙箱是否可用：启用且 docker 客户端连接成功才为 True。"""
        return self.enabled and self._docker is not None

    # ---- 生命周期 ----

    async def start(self) -> None:
        """初始化 docker 客户端并启动容器池。enabled=False 时安全 no-op。"""
        if not self.enabled:
            log.info("沙箱未启用（sandbox_enabled=False），跳过启动")
            return
        try:
            # 延迟导入：docker 未安装或不可用时不影响主程序启动
            import docker

            client = docker.from_env()
            await asyncio.to_thread(client.ping)
        except Exception as exc:
            log.warning("Docker 不可用，沙箱功能停用：%s", exc)
            self._docker = None
            return
        self._docker = client

        # 检查镜像，缺失则尝试拉取；拉取失败仅警告，不崩溃
        try:
            images = await asyncio.to_thread(client.images.list, self.image)
            if not images:
                log.info("沙箱镜像 %s 不存在，尝试拉取…", self.image)
                try:
                    await asyncio.to_thread(client.images.pull, self.image)
                except Exception as exc:
                    log.warning("拉取沙箱镜像 %s 失败（仅警告）：%s", self.image, exc)
        except Exception as exc:
            log.warning("检查沙箱镜像失败：%s", exc)

        # 启动容器池
        for i in range(self.pool_size):
            name = f"{self.CONTAINER_PREFIX}{i}"
            try:
                container = await self._create_container(name)
                self._containers.append(container)
                log.info("已启动沙箱容器 %s", name)
            except Exception as exc:
                log.warning("启动沙箱容器 %s 失败：%s", name, exc)

    async def stop(self) -> None:
        """删除所有沙箱容器并关闭 docker 客户端。未启动时安全 no-op。"""
        for container in list(self._containers):
            try:
                await asyncio.to_thread(container.remove, force=True)
                log.info("已删除沙箱容器 %s", getattr(container, "name", "?"))
            except Exception as exc:
                log.warning("删除沙箱容器失败：%s", exc)
        self._containers.clear()
        self._busy.clear()
        if self._docker is not None:
            try:
                await asyncio.to_thread(self._docker.close)
            except Exception:
                pass
            self._docker = None

    # ---- 执行 ----

    async def run(self, code: str, timeout: float | None = None) -> SandboxResult:
        """在空闲沙箱容器中执行代码并返回结果。enabled=False 时安全返回失败结果。"""
        if not self.available:
            return SandboxResult(ok=False, error="沙箱不可用（未启用或 Docker 未就绪）")
        if not self._containers:
            return SandboxResult(ok=False, error="沙箱容器池为空，无法执行")
        seconds = timeout if timeout is not None else float(self.timeout)
        container = await self._acquire()
        task_id = uuid.uuid4().hex[:12]
        try:
            return await self._exec(container, task_id, code, seconds)
        finally:
            await self._release(container)

    async def _acquire(self):
        """轮询获取一个空闲容器（asyncio.Lock 保护）。"""
        while True:
            async with self._lock:
                for container in self._containers:
                    if id(container) not in self._busy:
                        self._busy.add(id(container))
                        return container
            await asyncio.sleep(0.05)

    async def _release(self, container) -> None:
        """将容器归还空闲池。"""
        async with self._lock:
            self._busy.discard(id(container))

    async def _exec(self, container, task_id: str, code: str, timeout: float) -> SandboxResult:
        """通过 docker exec 执行任务；超时/容器异常时杀掉重建。

        任务 JSON 经 argv 传给容器内的 runner（Windows 命名管道不支持
        半关闭写端，stdin 协议不可靠）；exec_start 直接返回输出字节。
        """
        payload = {"id": task_id, "code": code, "timeout": int(timeout)}
        payload_json = json.dumps(payload, ensure_ascii=False)

        def _sync_run() -> bytes:
            api = self._docker.api
            exec_id = api.exec_create(
                container.id, [*self.RUNNER_CMD, payload_json]
            )["Id"]
            return api.exec_start(exec_id)

        try:
            output = await asyncio.wait_for(
                asyncio.to_thread(_sync_run),
                # 给 runner 内部执行与收尾留出余量，避免误判超时
                timeout=timeout + 10,
            )
        except asyncio.TimeoutError:
            await self._rebuild(container)
            return SandboxResult(ok=False, error=f"沙箱执行超时（{timeout:.0f}s）")
        except Exception as exc:
            # 容器可能已挂（exec 失败），杀掉重建
            await self._rebuild(container)
            return SandboxResult(ok=False, error=f"沙箱执行失败：{exc}")

        text = (
            output.decode("utf-8", errors="replace")
            if isinstance(output, (bytes, bytearray))
            else str(output)
        )
        line = next((ln for ln in text.splitlines() if ln.strip()), "")
        try:
            data = json.loads(line) if line else {}
        except json.JSONDecodeError:
            return SandboxResult(ok=False, error=f"沙箱输出无法解析：{text[:200]}")
        return SandboxResult(
            ok=bool(data.get("ok")),
            stdout=data.get("stdout") or "",
            stderr=data.get("stderr") or "",
            error=data.get("error"),
        )


    async def _rebuild(self, container) -> None:
        """杀掉异常容器并重建，保持池子数量稳定。"""
        name = getattr(container, "name", self.CONTAINER_PREFIX)
        try:
            await asyncio.to_thread(container.remove, force=True)
            new = await self._create_container(name)
            async with self._lock:
                self._containers = [
                    new if c is container else c for c in self._containers
                ]
                self._busy.discard(id(container))
            log.warning("沙箱容器 %s 已重建", name)
        except Exception as exc:
            async with self._lock:
                self._containers = [c for c in self._containers if c is not container]
                self._busy.discard(id(container))
            log.error("沙箱容器 %s 重建失败，已从池中移除：%s", name, exc)

    # ---- LLM 工具接口 ----

    def as_tool(self) -> dict | None:
        """返回 OpenAI function 工具定义；沙箱不可用时返回 None。"""
        if not self.available:
            return None
        return {
            "type": "function",
            "function": {
                "name": "sandbox_exec",
                "description": "在隔离沙箱中执行 Python 代码",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "code": {
                            "type": "string",
                            "description": "要执行的 Python 代码",
                        },
                    },
                    "required": ["code"],
                },
            },
        }

    async def invoke(self, code: str) -> str:
        """供 LLM 工具调用：执行代码并返回人类可读的结果字符串。

        失败（超时/容器异常等）时按 settings.sandbox_retry_attempts 重试。
        """
        attempts = 1 + getattr(settings, "sandbox_retry_attempts", 0)
        result: SandboxResult | None = None
        for i in range(attempts):
            result = await self.run(code)
            if result.ok:
                break
            if i < attempts - 1:
                log.warning("沙箱执行失败（第 %d/%d 次），重试", i + 1, attempts)
        assert result is not None
        parts = ["执行成功" if result.ok else "执行失败"]
        if result.stdout:
            parts.append(f"stdout:\n{result.stdout.rstrip()}")
        if result.stderr:
            parts.append(f"stderr:\n{result.stderr.rstrip()}")
        if result.error:
            parts.append(f"错误: {result.error}")
        return "\n".join(parts)

    # ---- 内部工具 ----

    async def _create_container(self, name: str):
        """创建沙箱容器（先清理可能残留的同名容器）。"""
        try:
            old = await asyncio.to_thread(self._docker.containers.get, name)
            await asyncio.to_thread(old.remove, force=True)
            log.info("清理残留沙箱容器 %s", name)
        except Exception:
            pass  # 无同名容器，直接创建
        return await asyncio.to_thread(
            self._docker.containers.run,
            self.image,
            command=self.RUNNER_CMD,
            detach=True,
            name=name,
            network_mode="none",  # 禁用网络，沙箱代码无法访问外网
            stdin_open=True,
        )
