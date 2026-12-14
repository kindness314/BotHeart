"""desktop_app.py 的 Docker 自动拉起逻辑测试（纯逻辑，无真实启动副作用）。"""
import importlib.util
from pathlib import Path


def _load_desktop():
    """按文件路径加载 desktop_app.py（脚本目录无 __init__.py）。"""
    path = Path(__file__).resolve().parent.parent / "desktop" / "desktop_app.py"
    spec = importlib.util.spec_from_file_location("desktop_app", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_docker_desktop_path_derived_from_cli(tmp_path, monkeypatch):
    """从 docker CLI 反推 Docker Desktop 路径：<root>/resources/bin/docker.exe → <root>/Docker Desktop.exe。"""
    mod = _load_desktop()
    root = tmp_path / "Docker"
    bin_dir = root / "resources" / "bin"
    bin_dir.mkdir(parents=True)
    fake_cli = bin_dir / "docker.exe"
    fake_cli.write_text("x", encoding="utf-8")
    fake_desktop = root / "Docker Desktop.exe"
    fake_desktop.write_text("x", encoding="utf-8")

    monkeypatch.setattr(mod, "_docker_cli", lambda: str(fake_cli))
    paths = mod._docker_desktop_paths()
    # 反推出的真实存在的路径必须在结果里
    assert str(fake_desktop) in paths


def test_docker_desktop_paths_dedup_existing_only(tmp_path, monkeypatch):
    """只保留存在且去重的路径，不返回重复项。"""
    mod = _load_desktop()
    root = tmp_path / "Docker"
    bin_dir = root / "resources" / "bin"
    bin_dir.mkdir(parents=True)
    fake_cli = bin_dir / "docker.exe"
    fake_cli.write_text("x", encoding="utf-8")
    fake_desktop = root / "Docker Desktop.exe"
    fake_desktop.write_text("x", encoding="utf-8")

    monkeypatch.setattr(mod, "_docker_cli", lambda: str(fake_cli))
    paths = mod._docker_desktop_paths()
    assert paths.count(str(fake_desktop)) == 1
    # 不存在的默认路径不会被硬塞进结果
    for p in paths:
        assert Path(p).exists()


def test_ensure_daemon_no_docker_cli(monkeypatch):
    """未安装 docker CLI 时返回「未检测到 Docker」，且不尝试启动任何进程。"""
    mod = _load_desktop()
    monkeypatch.setattr(mod, "_docker_cli", lambda: None)
    ok, hint = mod._ensure_docker_daemon(0.1)
    assert ok is False
    assert "未检测到 Docker" in hint


def test_daemon_ready_false_without_cli(monkeypatch):
    """无 docker CLI 时 daemon 探测直接返回 False。"""
    mod = _load_desktop()
    monkeypatch.setattr(mod, "_docker_cli", lambda: None)
    assert mod._docker_daemon_ready(0.1) is False


def test_is_allowed_external_url():
    """桌面端系统浏览器白名单：只放行私有 Tailscale HTTPS 与回环地址。"""
    mod = _load_desktop()
    assert mod.is_allowed_external_url("https://console.example.ts.net:8443/") is True
    assert mod.is_allowed_external_url("http://127.0.0.1:18080/ext-console/demo/") is True
    assert mod.is_allowed_external_url("http://console.example.ts.net:8443/") is False
    assert mod.is_allowed_external_url("https://evil.example.com/") is False
    assert mod.is_allowed_external_url("file:///C:/Windows/win.ini") is False
    assert mod.is_allowed_external_url("javascript:alert(1)") is False
