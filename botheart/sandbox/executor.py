"""Authenticated, single-task gVisor execution service, independent of BotHeart config."""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import hmac
import ipaddress
from itertools import islice
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Literal
import uuid
import unicodedata

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator, model_validator

from .executor_network import OfflineTaskNetwork, TaskNetwork, command, network_environment

log = logging.getLogger(__name__)
OUTPUT_LIMIT = 64 * 1024
FILE_LIMIT = 4 * 1024 * 1024
TOTAL_FILE_LIMIT = 8 * 1024 * 1024
MEMORY_LIMIT = 1536 * 1024 * 1024
INPUT_LIMIT = 128 * 1024
INPUT_FILE_LIMIT = 1024 * 1024
INPUT_FILE_COUNT = 4
INPUT_FILE_ENCODED_LIMIT = 4 * ((INPUT_FILE_LIMIT + 2) // 3)
REQUEST_BODY_LIMIT = 6 * (INPUT_LIMIT + INPUT_FILE_COUNT * INPUT_FILE_ENCODED_LIMIT) + 4096


@dataclass(frozen=True)
class ExecutorConfig:
    runsc: Path = Path("/opt/gvisor/runsc")
    rootfs: Path = Path("/opt/sandbox-rootfs")
    work: Path = Path("/var/lib/sandbox/work")
    token_file: Path = Path("/run/secrets/sandbox_token")
    cgroup_root: Path = Path("/sys/fs/cgroup/botheart-tasks")
    deny_ipv4: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_environment(cls):
        denied = os.environ.get("SANDBOX_DENY_IPV4", "")
        if not denied.strip():
            raise ValueError("SANDBOX_DENY_IPV4 must contain host IPv4 addresses/networks")
        networks = tuple(str(ipaddress.IPv4Network(item.strip(), strict=False)) for item in denied.split(","))
        return cls(
            runsc=Path(os.environ.get("SANDBOX_RUNSC", "/opt/gvisor/runsc")),
            rootfs=Path(os.environ.get("SANDBOX_ROOTFS", "/opt/sandbox-rootfs")),
            work=Path(os.environ.get("SANDBOX_WORK", "/var/lib/sandbox/work")),
            token_file=Path(os.environ.get("SANDBOX_TOKEN_FILE", "/run/secrets/sandbox_token")),
            cgroup_root=Path(os.environ.get("SANDBOX_CGROUP_ROOT", "/sys/fs/cgroup/botheart-tasks")),
            deny_ipv4=networks,
        )


async def _finish_protected(awaitable, on_result=None):
    """Finish owned work despite repeated cancellation; record before propagating."""
    operation = asyncio.ensure_future(awaitable)
    cancelled = False
    while not operation.done():
        try:
            await asyncio.shield(operation)
        except asyncio.CancelledError:
            cancelled = True
    result = operation.result()
    if on_result is not None:
        on_result(result)
    if cancelled:
        raise asyncio.CancelledError
    return result


def collect_files(directory: Path) -> list[dict]:
    """Read only direct regular files using anchored, non-following Linux fds."""
    result = []
    total = 0
    try:
        root_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return result
    try:
        # scandir is lazy: a malicious directory cannot allocate an unbounded list.
        with os.scandir(root_fd) as entries:
            for entry in islice(entries, 128):
                name = entry.name
                if (not name or name != name.strip() or name in (".", "..")
                        or len(name.encode("utf-8", errors="surrogatepass")) > 240
                        or any(unicodedata.category(char).startswith("C") for char in name)
                        or "/" in name or "\\" in name or ":" in name):
                    continue
                fd = None
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
                    before = os.fstat(fd)
                    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size <= 0 or before.st_size > FILE_LIMIT:
                        continue
                    if before.st_size > TOTAL_FILE_LIMIT - total:
                        continue
                    data = bytearray()
                    while len(data) <= FILE_LIMIT:
                        chunk = os.read(fd, min(65536, FILE_LIMIT + 1 - len(data)))
                        if not chunk:
                            break
                        data.extend(chunk)
                    after = os.fstat(fd)
                    if (len(data) > FILE_LIMIT or len(data) != before.st_size
                            or after.st_size != before.st_size or after.st_mtime_ns != before.st_mtime_ns
                            or after.st_ctime_ns != before.st_ctime_ns or after.st_nlink != 1):
                        continue
                    total += len(data)
                    result.append({"name": name, "b64": base64.b64encode(data).decode("ascii"),
                                   "mime": mimetypes.guess_type(name)[0] or "application/octet-stream"})
                    if len(result) == 5 or total == TOTAL_FILE_LIMIT:
                        break
                except OSError:
                    continue
                finally:
                    if fd is not None:
                        os.close(fd)
    finally:
        os.close(root_fd)
    return result


async def _capture_stream(stream) -> str:
    output = bytearray()
    while chunk := await stream.read(16384):
        if len(output) < OUTPUT_LIMIT:
            output.extend(chunk[:OUTPUT_LIMIT - len(output)])
    # Invalid UTF-8 replacement can triple byte length; bound the JSON value too.
    decoded = output.decode("utf-8", errors="replace")
    return decoded.encode("utf-8")[:OUTPUT_LIMIT].decode("utf-8", errors="ignore")


async def capture_process(process) -> tuple[str, str]:
    readers = [asyncio.create_task(_capture_stream(process.stdout)), asyncio.create_task(_capture_stream(process.stderr))]
    try:
        await process.wait()
        stdout, stderr = await asyncio.gather(*readers)
        return stdout, stderr
    finally:
        for reader in readers:
            if not reader.done():
                reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)


class ExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["python", "shell"]
    text: str = Field(max_length=INPUT_LIMIT)
    timeout: float = Field(default=120, ge=1, le=1800, allow_inf_nan=False)
    network: StrictBool = True
    files: list[str] = Field(default_factory=list)

    @field_validator('files', mode='before')
    @classmethod
    def validate_files(cls, value):
        if not isinstance(value, list) or len(value) > INPUT_FILE_COUNT:
            raise ValueError('files must be a list of at most four base64 strings')
        for item in value:
            if not isinstance(item, str) or len(item) > INPUT_FILE_ENCODED_LIMIT:
                raise ValueError('invalid input file')
            data = base64.b64decode(item, validate=True)
            if len(data) > INPUT_FILE_LIMIT or base64.b64encode(data).decode('ascii') != item:
                raise ValueError('invalid or oversized input file')
        return value

    @model_validator(mode='after')
    def files_require_offline(self):
        if self.files and self.network:
            raise ValueError('input files require network=false')
        return self

    @field_validator("text")
    @classmethod
    def input_bytes(cls, value):
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ValueError("text must be UTF-8") from exc
        if size > INPUT_LIMIT:
            raise ValueError("text exceeds 128 KiB")
        return value


def failed(error: str, stdout="", stderr="") -> dict:
    return {"ok": False, "stdout": stdout, "stderr": stderr, "error": error, "files": []}


class SandboxTask:
    def __init__(self, config: ExecutorConfig, kind: str, text: str, timeout: float,
                 network: bool = True, files: list[str] | None = None):
        if network and files:
            raise ValueError('input files require network=false')
        self.files = files or []
        self.config, self.kind, self.text, self.timeout = config, kind, text, timeout
        self.id = uuid.uuid4().hex
        self.directory = config.work / self.id
        self.store = self.directory / "storage"
        self.merged = self.directory / "rootfs"
        self.state = self.directory / "state"
        self.cgroup = config.cgroup_root / self.id
        self.network = TaskNetwork(self.id, config.deny_ipv4) if network else OfflineTaskNetwork(self.id)
        self.process = None
        self.capture = None
        self.cleanup_errors = []
        self.overlay_mounted = False
        self.tmpfs_mounted = False
        self.runtime_started = False

    def runsc_args(self) -> tuple[str, ...]:
        return (str(self.config.runsc), "--root", str(self.state), "--platform=systrap",
                "--network=sandbox", "--gso=false", "--overlay2=none", "--rootless=false")

    def oci_spec(self) -> dict:
        # No inherited application environment, credentials, mounts or capabilities.
        namespaces = [{"type": name} for name in ("pid", "ipc", "uts", "mount")]
        namespaces.append({"type": "network", "path": self.network.namespace_path})
        cgroup_relative = self.cgroup.relative_to(Path("/sys/fs/cgroup"))
        return {
            "ociVersion": "1.0.2",
            "hostname": "sandbox",
            "root": {"path": str(self.merged), "readonly": False},
            "process": {
                "terminal": False, "user": {"uid": 0, "gid": 0},
                "args": ["/usr/local/bin/python", "-u", "/run/sandbox-input"] if self.kind == "python"
                        else ["/bin/bash", "/run/sandbox-input"],
                "cwd": "/workspace",
                "env": ["PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/root", "LANG=C.UTF-8",
                        "TMPDIR=/tmp", "MPLCONFIGDIR=/tmp/matplotlib", "PYTHONDONTWRITEBYTECODE=1",
                        "SANDBOX_OUT=/workspace/out"],
                "noNewPrivileges": True,
                "capabilities": {name: [] for name in ("bounding", "effective", "inheritable", "permitted", "ambient")},
                "rlimits": [{"type": "RLIMIT_NOFILE", "hard": 1024, "soft": 1024},
                            {"type": "RLIMIT_CORE", "hard": 0, "soft": 0}],
            },
            "mounts": [
                {"destination": "/proc", "type": "proc", "source": "proc", "options": ["nosuid", "noexec", "nodev"]},
                {"destination": "/dev", "type": "tmpfs", "source": "tmpfs", "options": ["nosuid", "strictatime", "mode=755", "size=65536k"]},
                {"destination": "/dev/pts", "type": "devpts", "source": "devpts", "options": ["nosuid", "noexec", "newinstance", "ptmxmode=0666", "mode=0620"]},
                {"destination": "/dev/shm", "type": "tmpfs", "source": "shm", "options": ["nosuid", "nodev", "noexec", "mode=1777", "size=65536k"]},
                {"destination": "/workspace", "type": "bind", "source": str(self.store / "workspace"), "options": ["rbind", "rw", "nosuid", "nodev"]},
                {"destination": "/run/sandbox-input", "type": "bind", "source": str(self.directory / "input"), "options": ["bind", "ro", "nosuid", "nodev", "noexec"]},
                {"destination": "/etc/resolv.conf", "type": "bind", "source": str(self.directory / "resolv.conf"), "options": ["bind", "ro", "nosuid", "nodev", "noexec"]},
            ],
            "linux": {
                "cgroupsPath": "/" + str(cgroup_relative),
                "namespaces": namespaces,
                "resources": {"memory": {"limit": MEMORY_LIMIT, "swap": MEMORY_LIMIT},
                              "cpu": {"quota": 100000, "period": 100000}, "pids": {"limit": 128}},
                "maskedPaths": ["/proc/acpi", "/proc/kcore", "/proc/keys", "/proc/latency_stats", "/proc/timer_list", "/proc/scsi", "/sys/firmware"],
                "readonlyPaths": ["/proc/bus", "/proc/fs", "/proc/irq", "/proc/sys", "/proc/sysrq-trigger"],
            },
        }

    async def mount(self, attribute, *args):
        await _finish_protected(command(*args), lambda _: setattr(self, attribute, True))

    async def prepare(self):
        self.directory.mkdir(mode=0o700, parents=True)
        self.store.mkdir()
        self.merged.mkdir()
        self.state.mkdir(mode=0o700)
        self.cgroup.mkdir()
        for filename, value in (("memory.max", str(MEMORY_LIMIT)), ("memory.swap.max", "0"),
                                ("cpu.max", "100000 100000"), ("pids.max", "128")):
            (self.cgroup / filename).write_text(value)
            if (self.cgroup / filename).read_text().strip() != value:
                raise RuntimeError(f"cgroup limit was not applied: {filename}")
        await self.mount("tmpfs_mounted", "mount", "-t", "tmpfs", "-o", "size=2G,nr_inodes=32768,mode=0700,nosuid,nodev", "sandbox", str(self.store))
        for name in ("upper", "work", "workspace"):
            (self.store / name).mkdir()
        (self.store / "workspace" / "out").mkdir()
        if self.files:
            inputs = self.store / 'workspace' / 'inputs'
            inputs.mkdir(mode=0o700)
            for index, item in enumerate(self.files, 1):
                with (inputs / str(index)).open('xb') as output:
                    output.write(base64.b64decode(item, validate=True))
        options = f"lowerdir={self.config.rootfs},upperdir={self.store / 'upper'},workdir={self.store / 'work'}"
        await self.mount("overlay_mounted", "mount", "-t", "overlay", "overlay", "-o", options, str(self.merged))
        (self.directory / "input").write_text(self.text, encoding="utf-8")
        (self.directory / "resolv.conf").write_text("nameserver 1.1.1.1\nnameserver 8.8.8.8\noptions timeout:2 attempts:2\n")
        (self.directory / "config.json").write_text(json.dumps(self.oci_spec()), encoding="utf-8")
        await self.network.create()

    async def run(self):
        self.runtime_started = True
        # Cancellation during fork must not lose the process handle.
        def record_process(process):
            self.process = process
            self.capture = asyncio.create_task(capture_process(process))
        await _finish_protected(asyncio.create_subprocess_exec(
            *self.runsc_args(), "run", "--bundle", str(self.directory), self.id,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        ), record_process)
        return await asyncio.shield(self.capture)

    async def stop_runtime(self) -> list[str]:
        errors = []
        if self.runtime_started:
            operations = [("delete", "--force", self.id)]
            if self.process is not None and self.process.returncode is None:
                operations.insert(0, ("kill", "--all", self.id, "KILL"))
            for args in operations:
                try:
                    await command(*self.runsc_args(), *args)
                except Exception as exc:
                    if not any(text in str(exc).lower() for text in ("does not exist", "not found", "no such", "already stopped", "not running")):
                        errors.append(str(exc))
        if self.cgroup.exists():
            try:
                (self.cgroup / "cgroup.kill").write_text("1")
            except Exception as exc:
                errors.append(str(exc))
        if self.process is not None and self.process.returncode is None:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self.process.wait(), 10)
            except Exception as exc:
                errors.append(str(exc))
        if self.capture is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self.capture), 10)
            except Exception as exc:
                errors.append(str(exc))
        if self.cgroup.exists():
            try:
                for _ in range(100):
                    populated = dict(line.split() for line in (self.cgroup / "cgroup.events").read_text().splitlines())
                    if populated.get("populated") == "0":
                        break
                    await asyncio.sleep(0.02)
                else:
                    raise RuntimeError("Sandbox cgroup is still populated")
            except Exception as exc:
                errors.append(str(exc))
        if not errors:
            self.runtime_started = False
        return errors

    def remove_cgroup(self):
        if not self.cgroup.exists():
            return
        for child in sorted(self.cgroup.rglob("*"), reverse=True):
            if child.is_dir():
                child.rmdir()
        self.cgroup.rmdir()
    def state_mounts(self):
        if not self.state.exists():
            return []
        mounts = []
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            encoded = line.split()[4]
            point = Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), encoded))
            if point == self.state or self.state in point.parents:
                mounts.append(point)
        return sorted(mounts, key=lambda point: len(point.parts), reverse=True)


    async def cleanup(self) -> list[str]:
        errors = []
        try:
            errors.extend(await self.stop_runtime())
        except Exception as exc:
            errors.append(str(exc))
        try:
            await self.network.destroy()
        except Exception as exc:
            errors.append(str(exc))
        try:
            self.remove_cgroup()
        except Exception as exc:
            errors.append(str(exc))
        # runsc keeps its shared null-netns bind mount below --root even after
        # delete. Unmount every runtime-owned mount before deleting task state.
        try:
            state_mounts = self.state_mounts()
        except Exception as exc:
            errors.append(str(exc))
            state_mounts = []
        for path in state_mounts:
            try:
                await command("umount", str(path))
            except Exception as exc:
                errors.append(str(exc))
        for attribute, path in (("overlay_mounted", self.merged), ("tmpfs_mounted", self.store)):
            if getattr(self, attribute):
                try:
                    await command("umount", str(path))
                    setattr(self, attribute, False)
                except Exception as exc:
                    errors.append(str(exc))
        if not errors and not self.overlay_mounted and not self.tmpfs_mounted:
            try:
                await _finish_protected(asyncio.to_thread(shutil.rmtree, self.directory, ignore_errors=False))
            except FileNotFoundError:
                pass
            except Exception as exc:
                errors.append(str(exc))
        return errors

    async def execute(self) -> dict:
        result = failed("Executor did not complete")
        try:
            async with asyncio.timeout(self.timeout):
                await self.prepare()
                stdout, stderr = await self.run()
                if self.process is None or self.process.returncode is None:
                    raise RuntimeError("Sandbox has not exited")
                stop_errors = await self.stop_runtime()
                if stop_errors:
                    result = failed("Unable to stop sandbox: " + "; ".join(stop_errors), stdout, stderr)
                else:
                    code = self.process.returncode
                    files = await _finish_protected(asyncio.to_thread(collect_files, self.store / "workspace" / "out"))
                    result = {"ok": code == 0, "stdout": stdout, "stderr": stderr,
                              "error": "" if code == 0 else f"Process exited with status {code}",
                              "files": files}
        except TimeoutError:
            result = failed(f"Execution timeout after {self.timeout:g}s")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("Sandbox task %s failed", self.id)
            result = failed(f"Executor error: {exc}")
        finally:
            # Cleanup owns a separate task so HTTP disconnect/stop cannot interrupt it.
            def record_cleanup(errors):
                self.cleanup_errors = errors
                if errors:
                    log.error("Task %s cleanup: %s", self.id, errors)
            errors = await _finish_protected(self.cleanup(), record_cleanup)
            if errors:
                log.error("Task %s cleanup: %s", self.id, errors)
                result["ok"] = False
                result["error"] = "; ".join(filter(None, (result["error"], "Cleanup failed: " + "; ".join(errors))))
        return result


class Executor:
    def __init__(self):
        self.config = None
        self.token = ""
        self.available = False
        self.lock = asyncio.Lock()
        self.active: set[asyncio.Task] = set()

    async def start(self):
        try:
            self.config = ExecutorConfig.from_environment()
            self.token = self.config.token_file.read_text(encoding="utf-8").strip()
            if not self.token or len(self.token) > 4096:
                raise RuntimeError("Sandbox token file is empty or too large")
            if os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0:
                raise RuntimeError("Executor requires Linux root in its own privileged container")
            # No task is executed at startup. Fail closed on prerequisites.
            version = await command(str(self.config.runsc), "--version")
            if "runsc version" not in version:
                raise RuntimeError("Cannot verify runsc version")
            for executable in ("bin/bash", "usr/local/bin/python"):
                if not (self.config.rootfs / executable).is_file():
                    raise RuntimeError(f"Rootfs executable missing: {executable}")
            for directory in ("proc", "dev", "tmp", "run", "etc", "workspace"):
                if not (self.config.rootfs / directory).is_dir():
                    raise RuntimeError(f"Rootfs directory missing: {directory}")
            controllers = set((self.config.cgroup_root / "cgroup.controllers").read_text().split())
            enabled = set((self.config.cgroup_root / "cgroup.subtree_control").read_text().split())
            if not {"cpu", "memory", "pids"} <= controllers & enabled:
                raise RuntimeError("cpu/memory/pids cgroup v2 delegation is unavailable")
            if (self.config.cgroup_root / "cgroup.type").read_text().strip() != "domain":
                raise RuntimeError("Executor task cgroup must be a domain")
            if not os.access(self.config.cgroup_root, os.W_OK):
                raise RuntimeError("Executor task cgroup is not writable")
            # Verify tool presence and namespace-local network inspection without mutations.
            for binary in ("ip", "nft", "mount", "umount", "sysctl"):
                if shutil.which(binary) is None:
                    raise RuntimeError(f"Required executable missing: {binary}")
            await network_environment()
            self.config.work.mkdir(mode=0o700, parents=True, exist_ok=True)
            if next(self.config.work.iterdir(), None) is not None:
                raise RuntimeError("Executor work directory contains stale tasks; cleanup is required")
            if any(path.is_dir() for path in self.config.cgroup_root.iterdir()):
                raise RuntimeError("Executor cgroup contains stale tasks; cleanup is required")
            self.available = True
        except Exception:
            self.available = False
            log.exception("Sandbox executor readiness check failed")

    async def stop(self):
        self.available = False
        tasks = list(self.active)
        for task in tasks:
            task.cancel()
        await _finish_protected(asyncio.gather(*tasks, return_exceptions=True))

    async def execute(self, kind, text, timeout, network=True, files=None):
        current = asyncio.current_task()
        if self.lock.locked():
            raise HTTPException(429, "Executor is busy")
        self.active.add(current)
        try:
            async with self.lock:
                if not self.available:
                    return failed("Executor unavailable")
                task = (SandboxTask(self.config, kind, text, timeout) if network
                        else SandboxTask(self.config, kind, text, timeout, network=False, files=files))
                try:
                    result = await task.execute()
                finally:
                    # Cancellation must also fail closed if resources survive cleanup.
                    if task.cleanup_errors:
                        self.available = False
                return result
        finally:
            self.active.discard(current)


async def _execute_until_disconnect(request: Request, service, payload: ExecuteRequest):
    if payload.network:
        operation = asyncio.create_task(service.execute(payload.kind, payload.text, payload.timeout))
    else:
        options = {'network': False}
        if payload.files:
            options['files'] = payload.files
        operation = asyncio.create_task(service.execute(payload.kind, payload.text, payload.timeout, **options))
    async def disconnected():
        # The body was fully consumed; the remaining ASGI event is disconnect.
        # Await receive directly so watcher cancellation is not swallowed by the
        # cancellation scope used internally by Request.is_disconnected().
        while True:
            message = await request.receive()
            if message["type"] == "http.disconnect":
                return
    watcher = asyncio.create_task(disconnected())
    try:
        done, _ = await asyncio.wait((operation, watcher), return_when=asyncio.FIRST_COMPLETED)
        if operation in done:
            return await operation
        operation.cancel()
        await _finish_protected(asyncio.gather(operation, return_exceptions=True))
        raise HTTPException(499, "Client disconnected")
    finally:
        watcher.cancel()
        if not operation.done():
            operation.cancel()
        await _finish_protected(asyncio.gather(operation, watcher, return_exceptions=True))


def create_app(service: Executor | None = None) -> FastAPI:
    service = service if service is not None else Executor()
    @asynccontextmanager
    async def lifespan(app):
        await service.start()
        try:
            yield
        finally:
            await service.stop()
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.executor = service
    admission = asyncio.Lock()

    async def authenticate(request: Request):
        provided = request.headers.get("authorization", "")
        expected = "Bearer " + service.token
        if not service.token or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(401, "Bearer authentication required", headers={"WWW-Authenticate": "Bearer"})

    @app.get("/health", dependencies=[Depends(authenticate)])
    async def health():
        return {'available': service.available, 'protocol': 2}

    @app.post("/execute", dependencies=[Depends(authenticate)])
    async def execute(request: Request):
        if not service.available:
            raise HTTPException(503, "Executor unavailable")
        # Reserve before reading any body so concurrent uploads cannot allocate
        # request buffers or queue sandbox work without a fixed upper bound.
        if admission.locked():
            raise HTTPException(429, "Executor is busy")
        async with admission:
            body = bytearray()
            try:
                async with asyncio.timeout(5.0):
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > REQUEST_BODY_LIMIT:
                            raise HTTPException(413, "Request body is too large")
                        body.extend(chunk)
            except TimeoutError as exc:
                raise HTTPException(408, "Request upload timed out") from exc
            try:
                payload = ExecuteRequest.model_validate_json(body)
            except ValidationError as exc:
                raise HTTPException(422, "Invalid execution request") from exc
            return await _execute_until_disconnect(request, service, payload)

    return app


app = create_app()
