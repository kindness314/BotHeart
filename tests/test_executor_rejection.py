import asyncio
import json
from threading import Event
from types import SimpleNamespace

import pytest

from botheart.config import settings
from botheart.sandbox.docker_backend import DockerBackend
from botheart.sandbox.manager import SandboxManager


@pytest.mark.parametrize('status', [413, 422, 429])
async def test_executor_rejection_preserves_health_and_does_not_retry(status):
    class Response:
        async def __aenter__(self):
            return SimpleNamespace(status=status)

        async def __aexit__(self, *_):
            pass

    class Session:
        closed = False
        calls = 0

        def post(self, *_args, **_kw):
            self.calls += 1
            return Response()

    manager = SandboxManager(True, '', 1, 30)
    manager.backend_name = 'gvisor'
    manager._ready = True
    manager._session = Session()
    result = await manager._run_remote('python', 'print(1)', 1, network=False)
    assert not result.ok and str(status) in result.error
    assert manager.available and manager._session.calls == 1


class Container:
    def __init__(self, daemon, name, limits):
        self.daemon = daemon
        self.name = name
        self.id = str(len(daemon.created))
        self.attrs = {"HostConfig": limits}

    def start(self):
        pass

    def remove(self, *, force):
        assert force
        self.daemon.live.pop(self.name)
        self.daemon.removed.append(self)


class DockerDaemon:
    def __init__(self):
        self.created = []
        self.removed = []
        self.executed = []
        self.create_options = []
        self.live = {}
        self.fail_create = False
        self.drop_limits = False
        self.fail_exec = False
        self.pending = {}
        self.reply = {"ok": True, "stdout": "ok", "stderr": "", "error": None, "files": []}
        self.containers = self
        self.api = self
        self.images = SimpleNamespace(get=lambda _: object())

    def ping(self):
        return True

    def close(self):
        pass

    def get(self, name):
        from docker.errors import NotFound

        if name not in self.live:
            raise NotFound("missing container")
        return self.live[name]

    def create(self, image, *, name, **options):
        self.create_options.append(options)
        if self.fail_create:
            raise RuntimeError("container unavailable")
        limits = {} if self.drop_limits else {
            "Memory": 1536 * 1024 * 1024,
            "MemorySwap": 1536 * 1024 * 1024,
            "PidsLimit": 128,
            "NanoCpus": 1_000_000_000,
        }
        assert name not in self.live
        container = Container(self, name, limits)
        self.live[name] = container
        self.created.append(container)
        return container

    def exec_create(self, container_id, cmd, *, user):
        self.executed.append(self.created[int(container_id)])
        if self.fail_exec:
            self.fail_exec = False
            raise RuntimeError("exec unavailable")
        task_id = json.loads(cmd[-1])["id"]
        self.pending[task_id] = {"id": task_id, **self.reply}
        return {"Id": task_id}

    def exec_start(self, exec_id):
        return json.dumps(self.pending.pop(exec_id), ensure_ascii=False).encode()


@pytest.fixture
def docker_backend(monkeypatch):
    import docker

    daemon = DockerDaemon()
    monkeypatch.setattr(docker, "from_env", lambda *, timeout: daemon)
    monkeypatch.setattr(settings, "sandbox_docker_cgroup_limits", True, raising=False)
    monkeypatch.setattr(settings, "sandbox_retry_attempts", 1)
    backend = DockerBackend(True, "fixture", 1, 2)
    return backend, daemon


async def test_docker_retires_each_container_after_execution(docker_backend):
    backend, daemon = docker_backend
    await backend.start()
    try:
        assert (await backend.run("print('first')")).ok
        assert (await backend.run("print('second')")).ok
        assert len(daemon.created) == 3
        assert daemon.executed == daemon.removed == daemon.created[:2]
    finally:
        await backend.stop()
    assert not daemon.live


@pytest.mark.parametrize("enabled", [True, False])
async def test_docker_cgroup_limits_require_explicit_opt_out(docker_backend, monkeypatch, enabled):
    backend, daemon = docker_backend
    monkeypatch.setattr(settings, "sandbox_docker_cgroup_limits", enabled)
    await backend.start()
    try:
        assert backend.available
        assert daemon.create_options[0]["network_mode"] == "none"
        expected = {"mem_limit": "1536m", "memswap_limit": "1536m", "pids_limit": 128,
                    "nano_cpus": 1_000_000_000}
        assert {key: daemon.create_options[0][key] for key in expected
                if key in daemon.create_options[0]} == (expected if enabled else {})
    finally:
        await backend.stop()


async def test_docker_rejects_worker_if_daemon_drops_limits(docker_backend):
    backend, daemon = docker_backend
    daemon.drop_limits = True
    await backend.start()
    try:
        assert not backend.available
        assert "cgroup" in backend.unavailable_reason
        assert not daemon.live
        assert len(daemon.create_options) == 1
    finally:
        await backend.stop()


async def test_docker_wait_is_bounded_and_worker_recovers(docker_backend, monkeypatch):
    backend, daemon = docker_backend
    monkeypatch.setattr(backend, "MAINTAIN_FIRST_DELAY", 0.025)
    monkeypatch.setattr(backend, "MAINTAIN_BACKOFF", 0.025)
    await backend.start()
    try:
        daemon.fail_create = True
        assert (await backend.run("print('first')")).ok
        unavailable = await asyncio.wait_for(backend.run("print('waiting')", 0.01), 0.5)
        assert not unavailable.ok and unavailable.infra_error
        assert not backend.available and backend.unavailable_reason
        daemon.fail_create = False
        assert (await asyncio.wait_for(backend.run("print('recovered')"), 0.5)).ok
        assert backend.available and not backend.unavailable_reason
        assert daemon.executed == daemon.removed == daemon.created[:2]
    finally:
        await backend.stop()


async def test_docker_shutdown_cleans_worker_started_after_deadline(docker_backend, monkeypatch):
    backend, daemon = docker_backend
    monkeypatch.setattr(backend, "DOCKER_WAIT", 0.02)
    entered = Event()
    release = Event()
    original_create = daemon.create

    def create(*args, **kwargs):
        entered.set()
        assert release.wait(1)
        return original_create(*args, **kwargs)

    monkeypatch.setattr(daemon, "create", create)
    try:
        await asyncio.wait_for(backend.start(), 0.5)
        assert await asyncio.to_thread(entered.wait, 0.5)
        assert not backend.available
        await asyncio.wait_for(backend.stop(), 0.5)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.shield(backend._shutdown_task), 0.5)
    assert daemon.created == daemon.removed and not daemon.live


@pytest.mark.parametrize("failure, expected_attempts", [("code", 1), ("timeout", 1), ("exec", 2), ("protocol", 2)])
async def test_docker_retries_only_infrastructure_failures(docker_backend, failure, expected_attempts):
    backend, daemon = docker_backend
    if failure == "code":
        daemon.reply.update(ok=False, stderr="fixture failure")
    elif failure == "timeout":
        daemon.reply.update(ok=False, error="执行超时（2s）")
    elif failure == "exec":
        daemon.fail_exec = True
    else:
        daemon.reply.update(ok="invalid", stdout=["invalid"])
    await backend.start()
    try:
        text, _ = await backend.run_with_files("print('fixture')")
        assert len(daemon.executed) == expected_attempts
        assert text.startswith("执行成功" if failure == "exec" else "执行失败")
    finally:
        await backend.stop()


async def test_docker_and_gvisor_share_result_validation(docker_backend):
    backend, daemon = docker_backend
    good_file = {"name": "报告.txt", "b64": "YQ==", "mime": "text/plain"}
    generic_file = {"name": "sample.bin", "b64": "Yg==", "mime": "application/octet-stream"}
    daemon.reply.update(stdout="a\u2028b", files=[
        None,
        {**good_file, "name": "invalid\tname"},
        {**good_file, "name": "bad/name"},
        {**good_file, "name": "bad-encoding.txt", "b64": "YR=="},
        good_file,
        {**good_file, "b64": "Yg=="},
        {**generic_file, "mime": "invalid mime"},
    ])
    await backend.start()
    try:
        result = await backend.run("print('fixture')")
        assert result.ok and result.stdout == "a\u2028b"
        assert result.files == [good_file, generic_file]
        assert SandboxManager._parse_result({**daemon.reply, "files": result.files}).files == result.files
        with pytest.raises(ValueError):
            SandboxManager._parse_result({**daemon.reply, "files": [daemon.reply["files"][-1]]})
    finally:
        await backend.stop()
