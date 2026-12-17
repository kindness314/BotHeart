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
import urllib.error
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({code})", headers, fp)


def _no_redirect_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def remote_ready(api_url: str) -> bool:
    import urllib.error

    try:
        opener = _no_redirect_opener()
        with opener.open(api_url.rstrip("/") + "/api/status", timeout=10) as response:
            return response.status == 200
    except urllib.error.HTTPError as exc:
        # 仅接受 401/403（旧中心要求鉴权），严禁接受 404 或重定向放行任意第三方服务（R6-03）
        return exc.code in (401, 403)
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
    """读取本地面板鉴权 token：与 Hub 保持一致，优先环境变量 / .env 的 BOTHEART_ADMIN_TOKEN，其次 data/admin_token.txt。"""
    env_val = os.environ.get("BOTHEART_ADMIN_TOKEN", "").strip()
    if env_val:
        return env_val
    root = app_root()
    env_file = root / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("BOTHEART_ADMIN_TOKEN="):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
                if value:
                    return value
    token_file = root / "data" / "admin_token.txt"
    if token_file.exists():
        value = token_file.read_text(encoding="utf-8").strip()
        if value:
            return value
    return ""


def backend_ready(timeout: float) -> bool:
    """等待后端就绪（/api/status 返回 200/401/403 即视为已启动；禁止跟随重定向）。"""
    import urllib.error

    deadline = time.time() + timeout
    opener = _no_redirect_opener()
    while time.time() < deadline:
        try:
            with opener.open(f"{PANEL_URL}/api/status", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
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


DESKTOP_VERSION = "2.0.0"
DESKTOP_BRIDGE_VERSION = 1
DESKTOP_CAPABILITIES = ("external_url.open", "connection.reconnect")


def verify_remote_hub(api_url: str, *, timeout_s: float = 8.0) -> tuple[bool, str, str, str]:
    """显式启动状态机核验：校验传输可达、中心产品身份与 Bridge 版本兼容（绝不静默降级）。"""
    import urllib.error

    if __package__:
        from desktop.panel_proxy import normalize_api_url
    else:
        from panel_proxy import normalize_api_url

    try:
        base = normalize_api_url(api_url)
    except ValueError as exc:
        return (
            False,
            "invalid_url",
            "中心地址格式非法",
            f"目标地址未通过安全校验：{exc}",
        )
    opener = _no_redirect_opener()
    try:
        with opener.open(base + "/api/panel/meta", timeout=timeout_s) as resp:
            if resp.status == 200:
                data = json.loads(resp.read(8192).decode("utf-8", errors="replace"))
                if not isinstance(data, dict) or data.get("product") != "BotHeart":
                    return (
                        False,
                        "identity_mismatch",
                        "目标中心身份校验未通过",
                        "连接目标未返回合法的 BotHeart 中心标识，已阻断加载。",
                    )
                raw_min = data.get("bridge_min_version")
                if raw_min is None:
                    min_bridge = 1
                elif isinstance(raw_min, bool):
                    return (
                        False,
                        "identity_mismatch",
                        "目标中心元数据格式无效",
                        "中心返回的 bridge_min_version 字段非法，已阻断加载。",
                    )
                else:
                    try:
                        min_bridge = int(raw_min)
                    except (TypeError, ValueError):
                        return (
                            False,
                            "identity_mismatch",
                            "目标中心元数据格式无效",
                            "中心返回的 bridge_min_version 字段非法，已阻断加载。",
                        )
                if min_bridge > DESKTOP_BRIDGE_VERSION:
                    return (
                        False,
                        "bridge_incompatible",
                        "桌面薄壳版本过旧",
                        f"中心要求 Bridge v{min_bridge}，当前桌面为 v{DESKTOP_BRIDGE_VERSION}，请更新 BotHeart.exe。",
                    )
                return True, "ok", "", ""
            return (
                False,
                "server_error",
                f"中心服务返回异常状态（HTTP {resp.status}）",
                "请检查云端 BotHeart 容器运行状态后重试。",
            )
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return (
                False,
                "identity_mismatch",
                "目标中心身份校验未通过（缺少 /api/panel/meta）",
                "目标地址未提供 BotHeart 中心元数据接口，已拒绝发送管理员令牌。",
            )
        if 400 <= exc.code < 500:
            return (
                False,
                "auth_or_client_error",
                f"中心拒绝握手（HTTP {exc.code}）",
                "请检查管理员凭据与服务端路由配置。",
            )
        return (
            False,
            "server_error",
            f"中心服务内部异常（HTTP {exc.code}）",
            "请检查云端 BotHeart 日志后重试。",
        )
    except (OSError, ValueError) as exc:
        return (
            False,
            "offline",
            "暂时无法连接到 BotHeart 中心",
            f"远程中心不可达（{type(exc).__name__}），请确认 SSH 隧道或 Tailscale 网络正常。",
        )


def is_allowed_external_url(url: str) -> bool:
    """仅放行私有 Tailscale 域名（https://*.ts.net）或本机回环地址，防止滥用系统浏览器打开任意协议/链接。"""
    text = (url or "").strip()
    if (
        not text
        or len(text) > 512
        or "\\" in text
        or any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in text)
    ):
        return False
    try:
        parts = urllib.parse.urlsplit(text)
        _ = parts.port
    except ValueError:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    host = (parts.hostname or "").lower()
    if not host or host.startswith(".") or ".." in host:
        return False
    if parts.scheme == "https" and host.endswith(".ts.net") and len(host) > len(".ts.net"):
        return True
    if parts.scheme in ("http", "https") and host in ("127.0.0.1", "localhost"):
        return True
    return False


class _DesktopBridge:
    """暴露给 WebView 页面的最小安全桥接（严禁暴露 Token、文件或 Shell 能力）。"""

    def __init__(self, *, proxy=None, window_ref: list | None = None) -> None:
        self._proxy = proxy
        self._window_ref = window_ref if window_ref is not None else []

    def get_desktop_info(self) -> dict:
        return {
            "bridge_version": DESKTOP_BRIDGE_VERSION,
            "desktop_version": DESKTOP_VERSION,
            "capabilities": list(DESKTOP_CAPABILITIES),
        }

    def open_external_url(self, url: str) -> bool:
        if not is_allowed_external_url(url):
            return False
        return bool(webbrowser.open(url.strip(), new=2))

    def reconnect(self) -> dict:
        if self._proxy is None:
            return {"ok": False, "detail": "非网关模式不支持重连"}
        ok, code, title, detail = verify_remote_hub(self._proxy.api_url)
        if not ok:
            self._proxy.set_recovery_state(code=code, title=title, detail=detail)
            return {"ok": False, "code": code, "detail": detail}
        self._proxy.clear_recovery_state()
        if self._window_ref:
            try:
                self._window_ref[0].load_url(self._proxy.url + "/")
            except Exception:
                pass
        return {"ok": True}


def main() -> int:
    import webview

    api_url = os.environ.get("BOTHEART_API_URL", "").strip()
    direct_url = os.environ.get("BOTHEART_PANEL_URL", "").strip().rstrip("/")
    proxy = None
    try:
        if api_url:
            target_url = api_url
            # 远端模式严禁回退读取本机 admin_token 发往远端服务器（R6-03）
            token = os.environ.pop("BOTHEART_API_TOKEN", "").strip()
            server_first = True
        elif direct_url:
            target_url = direct_url
            token = os.environ.pop("BOTHEART_API_TOKEN", "").strip()
            server_first = True
        else:
            ok, hint = ensure_backend()
            if not ok:
                show_startup_error(hint)
                return 1
            target_url = PANEL_URL
            token = read_token()
            server_first = True

        # 显式启动状态机：校验目标中心身份与兼容性；非法 URL 直接展示具体诊断，其他失败进入内置 Recovery UI
        ok_hub, code, title, detail = verify_remote_hub(target_url)
        if not ok_hub and code == "invalid_url":
            show_startup_error(f"{title}：{detail}")
            return 1
        initial_recovery = None if ok_hub else {"code": code, "title": title, "detail": detail}

        try:
            desired_port = int((os.environ.get("BOTHEART_PANEL_PORT") or "8765").strip())
        except ValueError:
            desired_port = 8765
        try:
            proxy = make_panel_proxy(
                static_dir=static_resource_dir() if static_resource_dir().is_dir() else None,
                api_url=target_url,
                port=desired_port,
                server_first=server_first,
                upstream_token=token,
                require_desktop_session=True,
                initial_recovery=initial_recovery,
            )
            proxy.start()
        except Exception:
            try:
                proxy = make_panel_proxy(
                    static_dir=static_resource_dir() if static_resource_dir().is_dir() else None,
                    api_url=target_url,
                    port=0,
                    server_first=server_first,
                    upstream_token=token,
                    require_desktop_session=True,
                    initial_recovery=initial_recovery,
                )
                proxy.start()
            except Exception as exc:
                show_startup_error(f"本地安全网关启动失败（{type(exc).__name__}），请检查远程地址与本地端口配置。")
                return 1

        window_ref: list = []
        bridge = _DesktopBridge(proxy=proxy, window_ref=window_ref)
        window = webview.create_window(
            "BotHeart — 有心的 AI 家人",
            proxy.boot_url,
            width=1280,
            height=840,
            min_size=(960, 640),
            js_api=bridge,
        )
        window_ref.append(window)
        webview.start()
        return 0
    finally:
        if proxy is not None:
            proxy.stop()


if __name__ == "__main__":
    raise SystemExit(main())
