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
import base64
import json
import os
import uuid
from dataclasses import dataclass
from botheart.config import settings
from botheart.logging import get_logger

log = get_logger(__name__)


@dataclass
class SandboxResult:
    """一次沙箱执行的结果。files: [{"name", "b64", "mime"}]，代码产出给用户看的文件。"""

    ok: bool
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    files: list[dict] | None = None


class SandboxManager:
    """Docker 沙箱管理器。"""

    # 容器内运行的独立脚本路径（与 docker/Dockerfile.sandbox 保持一致）
    RUNNER_CMD = ["python", "/app/runner.py"]
    # 容器名前缀
    CONTAINER_PREFIX = "botheart-sandbox-"
    # exec 输出硬上限(16MB):子进程可经 /proc/ppid/fd/1 向结果管道注入数据,
    # 无上限会被用来打爆宿主内存;管道经 head -c 截断,超限任务以失败处理
    MAX_EXEC_OUTPUT = 16 * 1024 * 1024
    # 产出文件复核上限(与 runner.py 一致):结果管道可能被伪造,宿主侧不信 runner 自报
    MAX_FILE_BYTES = 4 * 1024 * 1024
    MAX_TOTAL_BYTES = 8 * 1024 * 1024
    MAX_FILES = 5

    def __init__(self, enabled: bool, image: str, pool_size: int, timeout: int):
        self.enabled = enabled
        self.image = image
        self.pool_size = max(1, pool_size)
        self.timeout = timeout

        self._docker = None  # docker.DockerClient，start() 成功 ping 后非 None
        self._containers: list = []  # 池中容器（docker Container 对象）
        self._busy: set = set()  # 忙碌中的容器（按对象 id 记录）
        self._lock = asyncio.Lock()  # 保护容器池的互斥锁
        self._warmup_task: asyncio.Task | None = None  # 启动失败容器的后台补起任务
        self._calls = 0
        self._errors = 0

    # ---- 状态 ----

    @property
    def available(self) -> bool:
        """沙箱是否可用：启用且 docker 客户端连接成功才为 True。"""
        return self.enabled and self._docker is not None

    def usage_snapshot(self) -> dict[str, int]:
        """执行尝试与失败累计；成功率由调用方按 (calls-errors)/calls 计算。"""
        return {"calls": self._calls, "errors": self._errors}

    def load_usage(self, data: dict[str, int]) -> None:
        self._calls = int((data or {}).get("calls", 0) or 0)
        self._errors = int((data or {}).get("errors", 0) or 0)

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

        # 启动容器池;失败的交给 _warmup 后台退避补起——
        # DinD 下 dockerd ping 通≠能建容器(外层 cgroup 委派异步就绪,
        # 已实测头几分钟建容器失败、之后自愈),不能因启动时失败就放弃
        failed: list[str] = []
        for i in range(self.pool_size):
            name = f"{self.CONTAINER_PREFIX}{i}"
            try:
                container = await self._create_container(name)
                self._containers.append(container)
                log.info("已启动沙箱容器 %s", name)
            except Exception as exc:
                log.warning("启动沙箱容器 %s 失败(后台退避补起): %s", name, exc)
                failed.append(name)
        if failed:
            self._warmup_task = asyncio.create_task(self._warmup(failed))

    async def _warmup(self, names: list[str]) -> None:
        """后台补起启动失败的沙箱容器(退避重试,窗口约 5 分钟)。"""
        pending = list(names)
        for attempt in range(1, 11):
            if not pending or self._docker is None:
                return
            await asyncio.sleep(min(15 * attempt, 45))
            still: list[str] = []
            for name in pending:
                try:
                    container = await self._create_container(name)
                    self._containers.append(container)
                    log.info("沙箱容器 %s 补起成功(第 %d 次重试)", name, attempt)
                except Exception as exc:
                    log.warning("沙箱容器 %s 补起失败(第 %d 次): %s", name, attempt, exc)
                    still.append(name)
            pending = still
        if pending:
            log.warning("沙箱容器补起最终失败: %s", pending)

    async def stop(self) -> None:
        """删除所有沙箱容器并关闭 docker 客户端。未启动时安全 no-op。"""
        if self._warmup_task is not None:
            self._warmup_task.cancel()
            self._warmup_task = None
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
        self._calls += 1
        if not self.available:
            self._errors += 1
            return SandboxResult(ok=False, error="沙箱不可用（未启用或 Docker 未就绪）")
        if not self._containers:
            self._errors += 1
            return SandboxResult(ok=False, error="沙箱容器池为空，无法执行")
        seconds = timeout if timeout is not None else float(self.timeout)
        container = None
        try:
            container = await self._acquire()
            task_id = uuid.uuid4().hex[:12]
            result = await self._exec(container, task_id, code, seconds)
        except Exception:
            self._errors += 1
            raise
        finally:
            if container is not None:
                await self._release(container)
        if not result.ok:
            self._errors += 1
        return result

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
        半关闭写端，stdin 协议不可靠）。输出经 `head -c` 截断:沙箱子进程
        可经 /proc/ppid/fd/1 向结果管道注入数据,无上限会被用来打爆宿主内存。
        """
        payload = {"id": task_id, "code": code, "timeout": int(timeout)}
        payload_json = json.dumps(payload, ensure_ascii=False)
        cmd = [
            "sh", "-c",
            f'python /app/runner.py "$1" 2>&1 | head -c {self.MAX_EXEC_OUTPUT}',
            "sh", payload_json,
        ]

        def _sync_run() -> bytes:
            api = self._docker.api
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
        # 取最后一条 id 匹配的结果行:沙箱代码可在真实结果之前向管道写入伪造行,
        # 但 runner 收尾已 killpg 杀掉整个进程组,真实结果之后无人能再写
        data = None
        for ln in text.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                cand = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(cand, dict) and cand.get("id") == task_id:
                data = cand
        if data is None:
            return SandboxResult(ok=False, error=f"沙箱输出无法解析：{text[:200]}")
        return SandboxResult(
            ok=bool(data.get("ok")),
            stdout=data.get("stdout") or "",
            stderr=data.get("stderr") or "",
            error=data.get("error"),
            files=self._sanitize_files(data.get("files") or []),
        )

    @classmethod
    def _sanitize_files(cls, files: list) -> list[dict]:
        """宿主侧复核产出文件上限(结果管道可能被伪造,不信 runner 自报)。"""
        out: list[dict] = []
        total = 0
        for f in files:
            if len(out) >= cls.MAX_FILES or not isinstance(f, dict):
                break
            name = os.path.basename(str(f.get("name") or ""))
            b64 = str(f.get("b64") or "")
            if not name or not b64:
                continue
            try:
                raw_len = len(base64.b64decode(b64, validate=True))
            except Exception:
                continue
            if raw_len == 0 or raw_len > cls.MAX_FILE_BYTES or total + raw_len > cls.MAX_TOTAL_BYTES:
                continue
            total += raw_len
            out.append({"name": name, "b64": b64, "mime": str(f.get("mime") or "application/octet-stream")})
        return out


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
        files = result.files or []
        if files:
            parts.append(f"产出文件: {', '.join(f['name'] for f in files)}（图片/文件将由 bot 发送给用户）")
        return "\n".join(parts), files

    async def invoke(self, code: str) -> str:
        """供 LLM 工具调用：执行代码并返回结果文本（文件由编排器单独发送）。"""
        text, _ = await self.run_with_files(code)
        return text

    # ---- 内部工具 ----

    async def _create_container(self, name: str):
        """创建沙箱容器（先清理可能残留的同名容器）。"""
        from docker.types import Ulimit  # 延迟导入:docker 不可用时不影响主程序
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
            # ---- 安全边界:沙箱内跑的是 LLM 生成的不可信代码 ----
            user="65534:65534",  # nobody:不持 root,写不了镜像内文件
            cap_drop=["ALL"],  # 无内核能力
            security_opt=["no-new-privileges"],  # 禁提权(setuid 等)
            read_only=True,  # 根文件系统只读
            tmpfs={"/tmp": "rw,nosuid,nodev,mode=1777,size=256m"},  # 唯一可写处(产出目录在 /tmp/sandbox_out)
            environment={
                "HOME": "/tmp",  # matplotlib 字体缓存等落 tmpfs
                # BLAS 线程封顶:容器可见全部宿主核,OpenBLAS 按核数配线程缓冲,
                # 在 RLIMIT_DATA 下会分配失败(实测);沙箱代码不需要 BLAS 并行
                "OPENBLAS_NUM_THREADS": "4",
                "OMP_NUM_THREADS": "4",
            },
            # ---- 资源限额(rlimit 而非 cgroup:DinD 下外层委派不支持内层域控制器,
            # mem/cpu/pids 限额会让 runc 必败,已实测;rlimit 按进程生效,不碰 cgroup) ----
            # 注意:DATA 限堆(共享库/mmap 不计,不会因 numpy 导入误杀);CPU 是秒级硬顶;
            # NPROC 按 uid 计,同池容器共享 65534 的预算——仍能挡住 fork 炸弹的总量
            ulimits=[
                Ulimit(name="nofile", soft=4096, hard=4096),  # fd 上限,防 pipe/socketpair 压宿主内核内存
                Ulimit(name="data", soft=1024**3, hard=1024**3),  # 堆上限 1G,防跑飞分配
                Ulimit(name="cpu", soft=90, hard=90),  # CPU 秒数硬顶(执行超时 30s 先到)
                Ulimit(name="nproc", soft=256, hard=256),  # 防 fork 炸弹
            ],
        )
