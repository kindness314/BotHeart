"""预启动无网 Docker 容器，每只仅执行一次任务，随后销毁。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import uuid

from botheart.config import settings
from botheart.logging import get_logger
from botheart.sandbox.result import SandboxResult, validate_file, validate_outputs

log = get_logger(__name__)


class DockerBackend:
    """Docker 沙箱管理器。"""

    # 容器内运行的独立脚本路径（与 docker/Dockerfile.sandbox 保持一致）
    RUNNER_CMD = ["python", "/app/runner.py"]
    # 容器名前缀
    CONTAINER_PREFIX = "botheart-sandbox-"
    # 在容器内截断整个结果流，避免 Docker SDK 聚合无界响应。
    MAX_EXEC_OUTPUT = 16 * 1024 * 1024
    MAX_OUTPUT_BYTES = 64 * 1024
    ACQUIRE_TIMEOUT = 30.0
    DOCKER_IO_TIMEOUT = 10
    DOCKER_WAIT = 15.0
    MAINTAIN_FIRST_DELAY = 15.0
    MAINTAIN_BACKOFF = 45.0
    CGROUP_OPTIONS = {
        "mem_limit": "1536m",
        "memswap_limit": "1536m",
        "pids_limit": 128,
        "nano_cpus": 1_000_000_000,
    }
    CGROUP_HOST_CONFIG = {
        "Memory": 1536 * 1024 * 1024,
        "MemorySwap": 1536 * 1024 * 1024,
        "PidsLimit": 128,
        "NanoCpus": 1_000_000_000,
    }
    # 产出文件复核上限(与 runner.py 一致):结果管道可能被伪造,宿主侧不信 runner 自报
    MAX_FILE_BYTES = 4 * 1024 * 1024
    MAX_TOTAL_BYTES = 8 * 1024 * 1024
    MAX_FILES = 5

    def __init__(self, enabled: bool, image: str, pool_size: int, timeout: int):
        self.enabled = enabled
        self.image = image
        self.pool_size = max(1, pool_size)
        self.timeout = timeout

        self._docker = None
        self._containers: dict[str, object] = {}
        self._busy: set[str] = set()
        self._workers: set[asyncio.Task] = set()
        self._condition = asyncio.Condition()
        self._stopping = asyncio.Event()
        self._startup_task: asyncio.Task | None = None
        self._shutdown_task: asyncio.Task | None = None
        self.unavailable_reason = ""
        self._calls = 0
        self._errors = 0

    # ---- 状态 ----

    @property
    def available(self) -> bool:
        """至少一个容器席位已就绪，可忙碌或正在正常更换。"""
        return (self.enabled and self._docker is not None and not self._stopping.is_set()
                and bool(self._containers or self._busy))

    def usage_snapshot(self) -> dict[str, int]:
        """执行尝试与失败累计；成功率由调用方按 (calls-errors)/calls 计算。"""
        return {"calls": self._calls, "errors": self._errors}

    def load_usage(self, data: dict[str, int]) -> None:
        self._calls = int((data or {}).get("calls", 0) or 0)
        self._errors = int((data or {}).get("errors", 0) or 0)

    # ---- 生命周期 ----

    async def start(self) -> None:
        """在限定时间内等待首轮启动，后续补齐由后台任务负责。"""
        if not self.enabled:
            return
        shutdown = self._shutdown_task
        if shutdown is not None:
            await asyncio.wait((shutdown,), timeout=self.DOCKER_WAIT)
            if not shutdown.done():
                return
            if shutdown is self._shutdown_task:
                self._shutdown_task = None
                self._stopping = asyncio.Event()
        if self._startup_task is None or (self._startup_task.done() and self._docker is None):
            self.unavailable_reason = "Docker 沙箱正在启动"
            self._startup_task = asyncio.create_task(self._start())
        await asyncio.wait((self._startup_task,), timeout=self.DOCKER_WAIT)

    async def _start(self) -> None:
        def connect():
            import docker

            client = docker.from_env(timeout=self.DOCKER_IO_TIMEOUT)
            try:
                if not client.ping():
                    raise RuntimeError("Docker 未响应 ping")
            except Exception:
                with contextlib.suppress(Exception):
                    client.close()
                raise
            return client

        try:
            client = await asyncio.to_thread(connect)
        except Exception as exc:
            self.unavailable_reason = f"Docker 不可用（{type(exc).__name__}）"
            log.warning("Docker 沙箱启动失败：%s", exc)
            return
        if self._stopping.is_set():
            await self._close_client(client)
            return
        self._docker = client

        def prepare_image():
            from docker.errors import ImageNotFound

            try:
                client.images.get(self.image)
            except ImageNotFound:
                client.images.pull(self.image)

        try:
            await asyncio.to_thread(prepare_image)
        except Exception as exc:
            log.warning("准备 Docker 沙箱镜像 %s 失败：%s", self.image, exc)
        if not self._stopping.is_set():
            await asyncio.gather(*(
                self._schedule_worker(client, f"{self.CONTAINER_PREFIX}{i}")
                for i in range(self.pool_size)
            ))

    def _schedule_worker(self, client, name: str, **options) -> asyncio.Task:
        task = asyncio.create_task(self._provision(client, name, **options))
        self._workers.add(task)
        task.add_done_callback(self._workers.discard)
        return task

    async def _provision(self, client, name: str, *, retirement=None, delay: float = 0) -> None:
        """每个名称只有一个建容器任务，失败后由同一席位继续退避。"""
        if delay:
            try:
                await asyncio.wait_for(self._stopping.wait(), delay)
                return
            except TimeoutError:
                pass
        container = None
        failure = ""
        try:
            if retirement is not None:
                previous, retired = retirement
                removed = False
                try:
                    await asyncio.to_thread(self._remove_container, previous)
                    removed = True
                finally:
                    retired.set_result(removed)
            if not self._stopping.is_set():
                container = await self._create_container(client, name)
        except Exception as exc:
            failure = f"Docker 沙箱容器未就绪（{type(exc).__name__}）"
            if settings.sandbox_docker_cgroup_limits:
                failure += "，请检查 Docker cgroup 限额支持"
            log.warning("准备 Docker 沙箱容器 %s 失败：%s", name, exc)

        async with self._condition:
            self._busy.discard(name)
            stopping = self._stopping.is_set()
            if not stopping:
                if container is not None:
                    self._containers[name] = container
                    self.unavailable_reason = ""
                elif failure and not self.available:
                    self.unavailable_reason = failure
                if failure:
                    backoff = self.MAINTAIN_BACKOFF if delay else self.MAINTAIN_FIRST_DELAY
                    self._schedule_worker(client, name, delay=backoff)
            self._condition.notify_all()
        if stopping and container is not None:
            await self._discard_container(container)

    async def stop(self) -> None:
        """停止分配并等待清理，迟到的 Docker 响应仍由原任务处理。"""
        if self._shutdown_task is None:
            self._stopping.set()
            self._shutdown_task = asyncio.create_task(self._shutdown())
        await asyncio.wait((self._shutdown_task,), timeout=self.DOCKER_WAIT)

    async def _shutdown(self) -> None:
        client, self._docker = self._docker, None
        async with self._condition:
            containers = tuple(self._containers.values())
            self._containers.clear()
            self._busy.clear()
            self._condition.notify_all()
        pending = list(self._workers)
        if self._startup_task is not None:
            pending.append(self._startup_task)
        await asyncio.gather(*(self._discard_container(container) for container in containers),
                             *pending, return_exceptions=True)
        if client is not None:
            # 创建或删除的请求可能已在 daemon 生效，客户端却没收到结果。
            await asyncio.gather(*(self._discard_named_container(client, f"{self.CONTAINER_PREFIX}{i}")
                                   for i in range(self.pool_size)))
            await self._close_client(client)
        self._startup_task = None

    @staticmethod
    async def _close_client(client) -> None:
        try:
            await asyncio.to_thread(client.close)
        except Exception as exc:
            log.warning("关闭 Docker 客户端失败：%s", exc)

    # ---- 执行 ----

    async def run(self, code: str, timeout: float | None = None) -> SandboxResult:
        """在一次性无网容器中执行代码。"""
        self._calls += 1
        success = False
        try:
            client = self._docker
            stopping = self._stopping
            if not self.enabled or stopping.is_set():
                return SandboxResult(False, error="Docker 沙箱未启用或已停止")
            if client is None:
                return SandboxResult(False, error=self.unavailable_reason or "Docker 沙箱未就绪",
                                     infra_error=True)
            if not isinstance(code, str) or len(code.encode("utf-8")) > 128 * 1024:
                return SandboxResult(False, error="Docker 沙箱代码输入非法或超过 128 KiB 上限")
            seconds = timeout if timeout is not None else float(self.timeout)
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
                return SandboxResult(False, error="Docker 沙箱超时参数非法")
            try:
                async with asyncio.timeout(min(seconds, self.ACQUIRE_TIMEOUT)):
                    slot = await self._acquire(stopping)
            except TimeoutError:
                return SandboxResult(False, error=self.unavailable_reason or "等待空闲沙箱容器超时",
                                     infra_error=True)
            if slot is None:
                return SandboxResult(False, error="Docker 沙箱已停止")
            name, container = slot
            retired = None
            try:
                result = await self._exec(client, container, uuid.uuid4().hex, code, seconds)
            finally:
                if not stopping.is_set():
                    self._containers.pop(name)
                    retired = asyncio.get_running_loop().create_future()
                    self._schedule_worker(client, name, retirement=(container, retired))
                    await asyncio.wait((retired,), timeout=self.DOCKER_WAIT)
            if retired is None or not retired.done() or not retired.result():
                return SandboxResult(False, error="未能确认 Docker 沙箱容器已销毁")
            success = result.ok
            return result
        finally:
            if not success:
                self._errors += 1

    async def _acquire(self, stopping: asyncio.Event):
        async with self._condition:
            await self._condition.wait_for(
                lambda: stopping.is_set() or any(name not in self._busy for name in self._containers)
            )
            if stopping.is_set():
                return None
            name, container = next((name, container) for name, container in self._containers.items()
                                   if name not in self._busy)
            self._busy.add(name)
            return name, container

    async def _exec(self, client, container, task_id: str, code: str, timeout: float) -> SandboxResult:
        """通过 docker exec 执行任务，调用方负责回收容器。

        任务 JSON 经 argv 传给容器内的 runner（Windows 命名管道不支持
        半关闭写端，stdin 协议不可靠）。整个输出流经 `head -c` 截断。
        """
        payload = {"id": task_id, "code": code, "timeout": timeout}
        payload_json = json.dumps(payload, ensure_ascii=False)
        if len(payload_json.encode("utf-8")) > 120 * 1024:
            return SandboxResult(False, error="Docker 沙箱任务负载超过单参数长度限制（120 KiB）")
        cmd = [
            "sh", "-c",
            f'python /app/runner.py "$1" 2>&1 | head -c {self.MAX_EXEC_OUTPUT}',
            "sh", payload_json,
        ]

        def _sync_run() -> bytes:
            api = client.api
            # exec 默认以 root 运行（不继承 run 的 user），必须显式指定非 root
            exec_id = api.exec_create(container.id, cmd, user="65534:65534")["Id"]
            return api.exec_start(exec_id)

        try:
            output = await asyncio.wait_for(
                asyncio.to_thread(_sync_run),
                # 给 runner 内部执行与收尾留出余量，避免误判超时
                timeout=timeout + 10,
            )
        except asyncio.TimeoutError:
            return SandboxResult(ok=False, error=f"沙箱执行超时（{timeout:.0f}s）")
        except Exception as exc:
            return SandboxResult(False, error=f"Docker 沙箱执行失败（{type(exc).__name__}）", infra_error=True)

        try:
            if not isinstance(output, bytes) or len(output) >= self.MAX_EXEC_OUTPUT:
                raise ValueError("输出非法或超限")
            end = len(output)
            while end > 0:
                start = output.rfind(b"\n", 0, end) + 1
                line = output[start:end]
                end = start - 1
                if not line:
                    continue
                try:
                    data = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                if isinstance(data, dict) and data.get("id") == task_id:
                    outputs = validate_outputs(data, max_bytes=self.MAX_OUTPUT_BYTES)
                    return SandboxResult(data["ok"], files=self._sanitize_files(data.get("files")), **outputs)
        except ValueError:
            pass
        return SandboxResult(False, error="Docker 沙箱输出无法解析或超限", infra_error=True)

    @classmethod
    def _sanitize_files(cls, files) -> list[dict]:
        """复核产物，略过非法条目，不影响其余输出。"""
        out: list[dict] = []
        if not isinstance(files, list):
            return out
        names = set()
        total = 0
        for file in files:
            if len(out) >= cls.MAX_FILES:
                break
            if not isinstance(file, dict):
                continue
            try:
                valid, size = validate_file(file.get("name"), file.get("b64"), file.get("mime"),
                                            max_bytes=cls.MAX_FILE_BYTES, fallback_mime=True)
            except ValueError:
                continue
            name = valid["name"]
            if not size or total + size > cls.MAX_TOTAL_BYTES or name in names:
                continue
            names.add(name)
            total += size
            out.append(valid)
        return out

    # ---- LLM 工具接口 ----

    def as_tool(self) -> dict | None:
        """返回 OpenAI function 工具定义；沙箱不可用时返回 None。"""
        if not self.available:
            return None
        return {
            "type": "function",
            "function": {
                "name": "sandbox_exec",
                "description": (
                    "在隔离沙箱中执行 Python 代码（无网络）。可用：标准库 + numpy/pandas/matplotlib。"
                    "适合数据处理、复杂计算、画图。要给用户看的图表/文件：保存到环境变量 "
                    "SANDBOX_OUT 指向的目录（png/jpg 图片会直接发到会话）。代码出错时读取"
                    " stderr 修正后重试。"
                ),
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

    async def run_with_files(self, code: str) -> tuple[str, list[dict]]:
        """执行代码，返回 (人类可读结果文本, 产出文件列表)。

        仅在基础设施失败时按 settings.sandbox_retry_attempts 重试。
        """
        attempts = 1 + getattr(settings, "sandbox_retry_attempts", 0)
        result: SandboxResult | None = None
        for i in range(attempts):
            result = await self.run(code)
            if result.ok or not result.infra_error:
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
        files = result.files or []
        if files:
            parts.append(f"产出文件: {', '.join(f['name'] for f in files)}（图片/文件将由 bot 发送给用户）")
        return "\n".join(parts), files

    async def invoke(self, code: str) -> str:
        """供 LLM 工具调用：执行代码并返回结果文本（文件由编排器单独发送）。"""
        text, _ = await self.run_with_files(code)
        return text

    # ---- 内部工具 ----

    @staticmethod
    def _remove_container(container) -> None:
        from docker.errors import NotFound

        with contextlib.suppress(NotFound):
            container.remove(force=True)

    async def _discard_container(self, container) -> None:
        try:
            await asyncio.to_thread(self._remove_container, container)
        except Exception as exc:
            log.warning("删除 Docker 沙箱容器失败：%s", exc)

    def _remove_named_container(self, client, name: str) -> None:
        from docker.errors import NotFound

        with contextlib.suppress(NotFound):
            self._remove_container(client.containers.get(name))

    async def _discard_named_container(self, client, name: str) -> None:
        try:
            await asyncio.to_thread(self._remove_named_container, client, name)
        except Exception as exc:
            log.warning("清理 Docker 沙箱容器 %s 失败：%s", name, exc)

    async def _create_container(self, client, name: str):
        """清理本席位残留并创建容器，创建失败时不降级限额。"""
        from docker.types import Ulimit

        enforce_limits = settings.sandbox_docker_cgroup_limits

        def create():
            self._remove_named_container(client, name)
            container = client.containers.create(
                self.image,
                command=self.RUNNER_CMD,
                name=name,
                network_mode="none",
                stdin_open=True,
                user="65534:65534",
                cap_drop=["ALL"],
                security_opt=["no-new-privileges"],
                read_only=True,
                **(dict(cgroupns="private") if enforce_limits else {}),
                tmpfs={"/tmp": "rw,nosuid,nodev,mode=1777,size=256m"},
                environment={"HOME": "/tmp", "OPENBLAS_NUM_THREADS": "4", "OMP_NUM_THREADS": "4"},
                ulimits=[
                    Ulimit(name="nofile", soft=4096, hard=4096),
                    Ulimit(name="data", soft=1024**3, hard=1024**3),
                    Ulimit(name="as", soft=2 * 1024**3, hard=2 * 1024**3),
                    Ulimit(name="cpu", soft=90, hard=90),
                    Ulimit(name="nproc", soft=256, hard=256),
                ],
                **(self.CGROUP_OPTIONS if enforce_limits else {}),
            )
            try:
                if enforce_limits:
                    limits = container.attrs["HostConfig"]
                    missing = [key for key, limit in self.CGROUP_HOST_CONFIG.items() if limits.get(key) != limit]
                    if missing:
                        raise RuntimeError(f"Docker 未应用 cgroup 限额：{', '.join(missing)}")
                container.start()
            except Exception:
                try:
                    self._remove_container(container)
                except Exception as exc:
                    log.warning("删除未就绪的 Docker 沙箱容器 %s 失败：%s", name, exc)
                raise
            return container

        return await asyncio.to_thread(create)
