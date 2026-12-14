"""BotHeart 桌面应用：内嵌管理面板，免登录直接使用。

职责：
1. 远程代理模式在本地提供静态面板，并转发远程 API；直接 URL 模式打开指定面板。
2. 默认本地模式探测后端，未运行时通过 docker compose 拉起。
3. 读取鉴权 token，以原生窗口打开面板（Windows WebView2）。

开发运行：  .venv\\Scripts\\python.exe desktop\\desktop_app.py
打包：      powershell -File desktop\\build.ps1（产物 desktop\\dist\\BotHeart.exe）
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

PANEL_URL = (__import__("os").environ.get("BOTHEART_PANEL_URL") or "http://127.0.0.1:8080").rstrip("/")
NAPCAT_URL = "http://localhost:6099/webui"


def app_root() -> Path:
    """项目根目录：打包后为 exe 所在目录，开发时为仓库根。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def static_resource_dir() -> Path:
    """冻结资源来自 PyInstaller 解包目录，不依赖 exe 邻近仓库。"""
    root = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else app_root()
    return root / "botheart" / "web" / "static"


def make_panel_proxy(**kwargs):
    if __package__:
        from desktop.panel_proxy import PanelProxy
    else:
        from panel_proxy import PanelProxy
    return PanelProxy(**kwargs)


def remote_ready(api_url: str) -> bool:
    import urllib.error

    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(api_url.rstrip("/") + "/api/status", timeout=10) as response:
            return response.status < 500
    except urllib.error.HTTPError as exc:
        return 400 <= exc.code < 500
    except (OSError, ValueError):
        return False


def show_startup_error(hint: str) -> None:
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        try:
            messagebox.showerror("BotHeart 启动失败", hint)
        finally:
            root.destroy()
    except Exception:
        print(hint)


def read_token() -> str:
    """读取面板鉴权 token：优先 data/admin_token.txt，其次 .env 的 BOTHEART_ADMIN_TOKEN。"""
    root = app_root()
    token_file = root / "data" / "admin_token.txt"
    if token_file.exists():
        value = token_file.read_text(encoding="utf-8").strip()
        if value:
            return value
    env_file = root / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("BOTHEART_ADMIN_TOKEN="):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
                if value:
                    return value
    return ""


def backend_ready(timeout: float) -> bool:
    """等待后端就绪（/api/status 可达即视为已启动；401 等 4xx 也说明服务在运行）。"""
    import urllib.error

    deadline = time.time() + timeout
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.time() < deadline:
        try:
            with opener.open(f"{PANEL_URL}/api/status", timeout=2) as resp:
                if resp.status < 500:
                    return True
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return True
        except Exception:
            pass
        time.sleep(1)
    return False

def _docker_cli() -> str | None:
    """定位 docker 命令路径（找不到返回 None）。"""
    import shutil

    return shutil.which("docker")


def _docker_desktop_paths() -> list[str]:
    """候选 Docker Desktop.exe 路径（按优先级，去重后仅保留存在的）。

    优先注册表 App Paths，其次从 docker CLI 反推（docker.exe 位于
    ``<根目录>\\resources\\bin\\docker.exe``），最后是常见默认路径——
    不写死路径，适配 Docker Desktop 装到非 C 盘的机器。
    """
    cands: list[str] = []
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Docker Desktop.exe",
        ) as key:
            val = winreg.QueryValue(key, None)
            if val:
                cands.append(val)
    except OSError:
        pass
    docker = _docker_cli()
    if docker:
        # <root>/resources/bin/docker.exe → <root>/Docker Desktop.exe
        root = Path(docker).resolve().parent.parent.parent
        cands.append(str(root / "Docker Desktop.exe"))
    import os

    cands += [
        r"C:\Program Files\Docker\Docker\Docker Desktop.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Docker\Docker Desktop.exe"),
    ]
    seen: list[str] = []
    for c in cands:
        if c and c not in seen and Path(c).exists():
            seen.append(c)
    return seen


def _docker_daemon_ready(timeout: float) -> bool:
    """docker info 成功即视为 daemon 就绪。"""
    docker = _docker_cli()
    if not docker:
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            subprocess.run([docker, "info"], capture_output=True, timeout=10, check=True)
            return True
        except Exception:
            pass
        time.sleep(2)
    return False


def _ensure_docker_daemon(timeout: float) -> tuple[bool, str]:
    """探测 docker daemon；未运行则启动 Docker Desktop 并等待就绪。

    只装 CLI 而没起 daemon 时（Docker Desktop 未登录/未开机自启），
    ``docker compose`` 会直接连不上；这里补上「自动拉起桌面端」，
    实现真正的一键启动。返回 (是否就绪, 提示文本)。
    """
    if _docker_daemon_ready(8):
        return True, ""
    if not _docker_cli():
        return False, "未检测到 Docker。请先安装 Docker Desktop 后重试。"
    launched = False
    for exe in _docker_desktop_paths():
        try:
            # GUI 程序：启动后立即返回，不阻塞等待
            subprocess.Popen([exe], cwd=str(Path(exe).parent))
            launched = True
            break
        except Exception:
            continue
    if not launched:
        return (
            False,
            "检测到 Docker CLI，但 daemon 未运行且找不到 Docker Desktop。"
            "请手动启动 Docker Desktop 后重试。",
        )
    if _docker_daemon_ready(timeout):
        return True, ""
    return (
        False,
        "已启动 Docker Desktop，但 daemon 在等待时间内未就绪，"
        "请稍后手动点击重试。",
    )


def ensure_backend() -> tuple[bool, str]:
    """探测后端；未运行则自动拉起 Docker Desktop → docker compose 一键启动。返回 (是否就绪, 提示文本)。"""
    if backend_ready(5):
        return True, ""
    root = app_root()
    compose_dir = root / "docker"
    if not (compose_dir / "docker-compose.yml").exists():
        return False, "未找到 docker/docker-compose.yml（请从完整项目目录运行）"
    # 自动拉起 daemon（含 Docker Desktop 冷启动，最多等 180s）
    ok, hint = _ensure_docker_daemon(180.0)
    if not ok:
        return False, hint
    try:
        proc = subprocess.run(
            ["docker", "compose", "up", "-d", "--build"],
            cwd=str(compose_dir),
            capture_output=True,
            text=True,
            timeout=600,
        )
    except Exception as exc:
        return False, f"启动后端失败：{exc}"
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "")[-800:]
        return False, f"启动后端失败（docker compose exit={proc.returncode}）：\n{tail}"
    if not backend_ready(90):
        return False, "容器已启动但面板 90 秒内未就绪，请稍后手动打开浏览器访问面板。"
    return True, ""


def is_allowed_external_url(url: str) -> bool:
    """仅放行私有 Tailscale 域名（https://*.ts.net）或本机回环地址，防止滥用系统浏览器打开任意协议/链接。"""
    text = (url or "").strip()
    if not text or len(text) > 512:
        return False
    parts = urllib.parse.urlsplit(text)
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host.endswith(".ts.net") and len(host) > len(".ts.net"):
        return True
    if parts.scheme in ("http", "https") and host in ("127.0.0.1", "localhost"):
        return True
    return False


class _DesktopBridge:
    """暴露给 WebView 页面的最小安全桥接：受控唤起系统默认浏览器。"""

    def open_external_url(self, url: str) -> bool:
        if not is_allowed_external_url(url):
            return False
        return bool(webbrowser.open(url.strip(), new=2))


def inject_token(window, token: str) -> None:
    """页面加载后注入 token 并刷新，实现免登录。"""
    time.sleep(2.0)
    if not token:
        return
    try:
        window.evaluate_js(
            f"localStorage.setItem('botheart_admin_token', {json.dumps(token)});"
            "location.reload();"
        )
    except Exception:
        pass


def main() -> int:
    import webview

    api_url = os.environ.get("BOTHEART_API_URL", "").strip()
    direct_url = os.environ.get("BOTHEART_PANEL_URL", "").strip().rstrip("/")
    proxy = None
    try:
        if api_url:
            desired_port = int(os.environ.get("BOTHEART_PANEL_PORT", "8765"))
            try:
                proxy = make_panel_proxy(
                    static_dir=static_resource_dir(), api_url=api_url,
                    port=desired_port,
                )
                proxy.start()
            except Exception:
                # 若默认端口被旧实例占用，自动回退到系统分配空闲回环端口，避免无法打开第二窗口
                try:
                    proxy = make_panel_proxy(
                        static_dir=static_resource_dir(), api_url=api_url,
                        port=0,
                    )
                    proxy.start()
                except Exception as exc:
                    show_startup_error(f"本地面板代理启动失败（{type(exc).__name__}），请检查远程地址、静态资源与本地端口配置。")
                    return 1
            if not remote_ready(api_url):
                show_startup_error("远程服务不可用，请检查 SSH 隧道和服务器状态。")
                return 1
            panel_url = proxy.url
            token = os.environ.pop("BOTHEART_API_TOKEN", "").strip() or read_token()
        elif direct_url:
            panel_url = direct_url
            token = read_token()
        else:
            ok, hint = ensure_backend()
            if not ok:
                show_startup_error(hint)
                return 1
            panel_url = PANEL_URL
            token = read_token()

        window = webview.create_window(
            "BotHeart — 有心的 AI 家人", panel_url,
            width=1280, height=840, min_size=(960, 640),
            js_api=_DesktopBridge(),
        )
        webview.start(lambda: inject_token(window, token))
        return 0
    finally:
        if proxy is not None:
            proxy.stop()


if __name__ == "__main__":
    raise SystemExit(main())
