"""BotHeart 桌面应用：内嵌管理面板，免登录直接使用。

职责：
1. 探测后端（http://127.0.0.1:8080）；未运行时自动通过 docker compose 一键拉起。
2. 读取面板鉴权 token 注入页面，免去每次网页登录。
3. 以原生窗口打开管理面板（Windows WebView2）。

开发运行：  .venv\\Scripts\\python.exe desktop\\desktop_app.py
打包：      powershell -File desktop\\build.ps1（产物 desktop\\dist\\BotHeart.exe）
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PANEL_URL = (__import__("os").environ.get("BOTHEART_PANEL_URL") or "http://127.0.0.1:8080").rstrip("/")
NAPCAT_URL = "http://localhost:6099/webui"


def app_root() -> Path:
    """项目根目录：打包后为 exe 所在目录，开发时为仓库根。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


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
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{PANEL_URL}/api/status", timeout=2) as resp:
                if resp.status < 500:
                    return True
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return True
        except Exception:
            pass
        time.sleep(1)
    return False

def ensure_backend() -> tuple[bool, str]:
    """探测后端；未运行则通过 docker compose 一键拉起。返回 (是否就绪, 提示文本)。"""
    if backend_ready(5):
        return True, ""
    root = app_root()
    compose_dir = root / "docker"
    if not (compose_dir / "docker-compose.yml").exists():
        return False, "未找到 docker/docker-compose.yml（请从完整项目目录运行）"
    try:
        subprocess.run(["docker", "--version"], capture_output=True, timeout=10, check=True)
    except Exception:
        return False, "未检测到 Docker。请先安装 Docker Desktop 后重试。"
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
    import webview  # 延迟导入：未安装 pywebview 时给出明确提示

    print(f"BotHeart 桌面应用 · 面板地址 {PANEL_URL}")
    ok, hint = ensure_backend()
    if not ok:
        try:
            import tkinter as tk
            from tkinter import messagebox

            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("BotHeart 启动失败", hint)
            root.destroy()
        except Exception:
            print(hint)
        return 1

    token = read_token()
    window = webview.create_window(
        "BotHeart — 有心的 AI 家人",
        PANEL_URL,
        width=1280,
        height=840,
        min_size=(960, 640),
    )
    # 闭包传参：pywebview 的 start(func, args) 只支持一个位置参数，
    # 直接把 (window, token) 传入会被解析为 (func, args, localization)，token 会丢失
    webview.start(lambda: inject_token(window, token))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
