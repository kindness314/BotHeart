"""NapCat 进程管理器：下载、启动、停止、监控 NapCat Shell 进程。

设计要点：
- 从 GitHub Releases 下载 NapCat.Shell.Windows.Node.zip 并解压
- 管理 Node.js 子进程生命周期（启动/停止/重启/健康检查）
- 配置通过写入 NapCat 的配置文件管理（onebot11.json）
- 支持 native 模式（直接运行）和 docker 模式（仅管理配置，进程由容器托管）
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from botheart.guardrails import get_guardrails

log = logging.getLogger(__name__)

# NapCat Shell Windows Node 包（不含 Node.js 运行时，需系统已装 Node.js）
# 如果要自带 Node.js，用 NapCat.Shell.Windows.OneKey.zip
NAPCAT_RELEASE_BASE = "https://github.com/NapNeko/NapCatQQ/releases/download"
NAPCAT_SHELL_PACKAGE = "NapCat.Shell.Windows.Node.zip"
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_QQ_ACCOUNT_RE = re.compile(r"^\d{5,15}$")
_MAX_NAPCAT_ZIP_BYTES = 200 * 1024 * 1024
_MAX_NAPCAT_EXTRACT_BYTES = 400 * 1024 * 1024
_SECRET_ENV_SUFFIXES = ("_API_KEY", "_KEY", "_SECRET", "_SECRET_KEY", "_TOKEN", "_PASSWORD", "_PWD", "_PASS", "_PASSPHRASE", "_COOKIE", "_CREDENTIAL")


def _sanitized_napcat_env() -> dict[str, str]:
    """裁剪子进程环境变量，阻断 BOTHEART_* 与 API 密钥泄露给 NapCat / QQ NT 进程。"""
    clean: dict[str, str] = {}
    for key, val in os.environ.items():
        up = key.upper()
        if up.startswith(("BOTHEART_", "QDRANT__", "OPENAI_", "ANTHROPIC_", "DEEPSEEK_", "GITHUB_", "GEMINI_", "SILICONFLOW_", "AWS_")):
            continue
        if any(up.endswith(suf) for suf in _SECRET_ENV_SUFFIXES) and not up.startswith("NAPCAT_"):
            continue
        clean[key] = val
    return clean


def _safe_extract_zip(zip_path: Path, target_dir: Path) -> None:
    """安全解压 ZIP：拦截路径穿越、符号链接、绝对路径与超限炸弹。"""
    root = target_dir.resolve()
    total = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise ValueError(f"拒绝解压符号链接成员: {info.filename}")
            rel = info.filename.replace("\\", "/")
            if not rel or rel.startswith("/") or ":" in rel:
                raise ValueError(f"拒绝非法 ZIP 路径: {info.filename}")
            parts = [p for p in rel.split("/") if p]
            if any(p in (".", "..") for p in parts):
                raise ValueError(f"拒绝路径穿越 ZIP 成员: {info.filename}")
            dest = (root / "/".join(parts)).resolve()
            if not dest.is_relative_to(root):
                raise ValueError(f"拒绝越界 ZIP 目标: {info.filename}")
            if info.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(dest, "wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_NAPCAT_EXTRACT_BYTES:
                        raise ValueError("NapCat 解压体积超出安全上限")
                    dst.write(chunk)


@dataclass
class NapCatStatus:
    """NapCat 进程状态。"""

    running: bool = False
    pid: int | None = None
    connected: bool = False  # WebSocket 已连接
    login_info: dict[str, Any] | None = None  # get_login_info 返回
    version: str = ""
    error: str = ""


class NapCatManager:
    """NapCat Shell 进程管理器。"""

    def __init__(
        self,
        install_dir: Path,
        ws_url: str,
        token: str,
        webui_url: str = "http://127.0.0.1:6099",
        webui_token: str = "",
    ) -> None:
        self.install_dir = install_dir
        self.ws_url = ws_url
        self.token = token
        self.webui_url = webui_url
        self.webui_token = webui_token
        self._process: subprocess.Popen | None = None
        self._running = False
        self._started_at: float = 0.0  # 本进程启动时刻（判断二维码是否本轮生成）
        self._status = NapCatStatus()

        # 容器模式：all-in-one 镜像内（QQ NT 在 /opt/QQ/qq，NapCat 内置在 /app）
        self._container_mode = Path("/opt/QQ/qq").exists()
        if self._container_mode:
            self._napcat_dir = Path("/app/napcat")
            self._shell_zip = Path("/app/NapCat.Shell.zip")
            self._config_dir = self._napcat_dir / "config"
            # Linux 下 NapCat 缓存（二维码等）在 NAPCAT_WORKDIR/cache
            self._cache_dir = Path("/app/napcat/cache")
            self._download_dir = Path("/app/downloads")
        else:
            self._download_dir = install_dir / "downloads"
            self._napcat_dir = install_dir / "napcat" / "napcat"  # 解压后多一层 napcat/
            self._config_dir = install_dir / "napcat_config"
            self._cache_dir = install_dir / "cache"  # NapCat 缓存目录（二维码等）

    @property
    def status(self) -> NapCatStatus:
        """当前状态（只读）。"""
        return self._status

    @property
    def mode(self) -> str:
        """运行模式：container（all-in-one 容器内）/ native（Windows 直管进程）。"""
        return "container" if self._container_mode else "native"

    @property
    def is_native_mode(self) -> bool:
        """是否为 native 模式（BotHeart 直接管理进程）。"""
        return True  # 当前实现只支持 native 模式

    async def ensure_installed(self, version: str = "latest") -> bool:
        """确保 NapCat 已安装；未安装则下载解压（容器模式从镜像内置 zip 解压）。"""
        if self._container_mode:
            return self._ensure_installed_container()
        if self._napcat_dir.exists() and (self._napcat_dir / "napcat.mjs").exists() and (self._napcat_dir.parent / "index.js").exists():
            log.info("NapCat 已安装: %s", self._napcat_dir)
            return True

        log.info("NapCat 未安装，开始下载...")
        try:
            await self._download(version)
            return True
        except Exception:
            log.exception("NapCat 下载/安装失败")
            self._status.error = "下载失败"
            return False

    def _ensure_installed_container(self) -> bool:
        """容器模式：从镜像内置的 NapCat.Shell.zip 解压到 /app/napcat（首次）。"""
        napcat_mjs = self._napcat_dir / "napcat.mjs"
        if napcat_mjs.exists():
            log.info("NapCat 已就绪: %s", self._napcat_dir)
            return True
        if not self._shell_zip.exists():
            self._status.error = "镜像缺少 NapCat.Shell.zip"
            log.error("%s", self._status.error)
            return False
        try:
            import tempfile
            self._napcat_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory() as tmp:
                _safe_extract_zip(self._shell_zip, Path(tmp))
                # zip 内可能有一层目录（如 NapCat.Shell/），展平到 /app/napcat
                src = Path(tmp)
                entries = list(src.iterdir())
                if len(entries) == 1 and entries[0].is_dir():
                    src = entries[0]
                for item in src.iterdir():
                    self._merge_move(item, self._napcat_dir / item.name)
            log.info("NapCat 解压完成: %s", self._napcat_dir)
            return True
        except Exception:
            log.exception("NapCat 解压失败")
            self._status.error = "解压失败"
            return False

    @staticmethod
    def _merge_move(src: Path, dst: Path) -> None:
        """把 src 合并到 dst。

        镜像声明了 VOLUME /app/napcat/config——挂载点目录删不掉（EBUSY），
        目录一律递归合并内容，仅文件级覆盖。
        """
        if src.is_dir():
            if dst.is_dir():
                for child in src.iterdir():
                    NapCatManager._merge_move(child, dst / child.name)
                return
            if dst.exists():
                dst.unlink()
            shutil.move(str(src), str(dst))
        else:
            if dst.is_dir():
                shutil.rmtree(dst)
            elif dst.exists():
                dst.unlink()
            shutil.move(str(src), str(dst))

    async def _download(self, version: str = "latest") -> None:
        """下载并解压 NapCat Shell 包。"""
        self._download_dir.mkdir(parents=True, exist_ok=True)
        self._napcat_dir.mkdir(parents=True, exist_ok=True)
        self._config_dir.mkdir(parents=True, exist_ok=True)

        # 获取下载 URL
        import aiohttp

        if version == "latest":
            # 从 GitHub API 获取最新 release tag
            async with get_guardrails().request("https://api.github.com", operation="release", billable=False), aiohttp.ClientSession(
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                timeout=aiohttp.ClientTimeout(total=15),
            ) as session:
                async with session.get(
                    "https://api.github.com/repos/NapNeko/NapCatQQ/releases/latest",
                    allow_redirects=False,
                ) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"获取最新版本失败: HTTP {resp.status}")
                    raw_meta = await resp.content.read(1024 * 1024)
                    data = json.loads(raw_meta.decode("utf-8"))
                    tag = str(data.get("tag_name") or "v4.18.28")
                    version = tag.lstrip("v")

        if not _VERSION_RE.fullmatch(str(version or "")):
            raise ValueError(f"非法 NapCat 版本号: {version!r}")

        url = f"{NAPCAT_RELEASE_BASE}/v{version}/{NAPCAT_SHELL_PACKAGE}"
        zip_path = self._download_dir / NAPCAT_SHELL_PACKAGE

        log.info("下载 NapCat: %s", url)
        # 下载（禁用代理环境与 Cookie，限制最大 200 MiB）
        async with get_guardrails().request("https://github.com", operation="download", billable=False), aiohttp.ClientSession(
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=180),
        ) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"下载失败: HTTP {resp.status}")
                downloaded = 0
                with open(zip_path, "wb") as f:
                    async for chunk in resp.content.iter_chunked(65536):
                        downloaded += len(chunk)
                        if downloaded > _MAX_NAPCAT_ZIP_BYTES:
                            raise RuntimeError("NapCat 安装包超过 200 MiB 安全上限")
                        f.write(chunk)

        # 安全解压（拦截 ZipSlip / 符号链接 / 解压炸弹）
        log.info("解压到 %s", self._napcat_dir)
        _safe_extract_zip(zip_path, self._napcat_dir)

        # 清理下载
        zip_path.unlink(missing_ok=True)
        log.info("NapCat 安装完成")

    def write_config(
        self,
        ws_port: int = 3001,
        ws_token: str = "",
        http_port: int | None = None,
        http_token: str = "",
        webui_port: int | None = None,
        webui_token: str = "",
    ) -> Path:
        """写入 NapCat 配置文件（onebot11.json）。"""
        self._config_dir.mkdir(parents=True, exist_ok=True)
        config = {
            "network": {
                "httpServers": [],
                "httpSseServers": [],
                "httpClients": [],
                "websocketServers": [
                    {
                        "enable": True,
                        "name": "ws",
                        "host": "127.0.0.1",  # 仅本机回环
                        "port": ws_port,
                        "reportSelfMessage": False,
                        "enableForcePushEvent": True,
                        "messagePostFormat": "array",
                        "token": ws_token,
                        "debug": False,
                        "heartInterval": 30000,
                    }
                ],
                "websocketClients": [],
                "plugins": [],
            },
            "musicSignUrl": "",
            "enableLocalFile2Url": False,
            "parseMultMsg": False,
        }

        # HTTP 服务器（可选，调试用）
        if http_port:
            config["network"]["httpServers"].append({
                "enable": True,
                "name": "http",
                "host": "127.0.0.1",
                "port": http_port,
                "secret": http_token,
                "enableHeart": True,
                "enablePost": False,
                "postUrls": [],
            })

        # WebUI（可选）
        if webui_port:
            config["network"]["httpServers"].append({
                "enable": True,
                "name": "webui",
                "host": "127.0.0.1",
                "port": webui_port,
                "secret": webui_token,
                "enableHeart": False,
                "enablePost": False,
                "postUrls": [],
            })

        config_path = self._config_dir / "onebot11.json"
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("写入 NapCat 配置: %s", config_path)
        return config_path

    def _find_node(self) -> str | None:
        """查找 Node.js 可执行文件。"""
        # 优先 PATH 中的 node
        node = shutil.which("node")
        if node:
            return node
        # Windows 常见安装路径
        if platform.system() == "Windows":
            common_paths = [
                Path(os.environ.get("ProgramFiles", "")) / "nodejs" / "node.exe",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "nodejs" / "node.exe",
            ]
            for p in common_paths:
                if p.exists():
                    return str(p)
        return None

    def _start_log_drain(self) -> None:
        """后台线程消费子进程 stdout（不读会塞满 PIPE 缓冲区阻塞 QQ/NapCat 进程）。"""
        import threading

        proc = self._process
        if proc is None or proc.stdout is None:
            return

        def _drain() -> None:
            try:
                for line in proc.stdout:
                    log.info("[napcat] %s", line.rstrip())
            except Exception:
                pass

        threading.Thread(target=_drain, daemon=True).start()

    async def start(self) -> bool:
        """启动 NapCat 进程。"""
        if self._running:
            log.warning("NapCat 已在运行")
            return True
        if self._container_mode:
            return await self._start_container()
        return await self._start_native()

    async def _start_container(self) -> bool:
        """容器模式：启动 QQ NT（NapCat 作为其 loader 注入）。

        需要 Xvfb 虚拟显示（entrypoint 已启动，DISPLAY=:1）。
        快速登录：环境变量 NAPCAT_QQ 提供 QQ 号时带 -q 参数。
        """
        qq_bin = "/opt/QQ/qq"
        if not Path(qq_bin).exists():
            self._status.error = "QQ NT 不存在于镜像中"
            log.error("%s", self._status.error)
            return False

        if not await self.ensure_installed():
            return False

        # 写入配置
        ws_port = int(self.ws_url.split(":")[-1]) if ":" in self.ws_url else 3001
        self.write_config(ws_port=ws_port, ws_token=self.token)

        cmd = ["gosu", "napcat", qq_bin, "--no-sandbox"]
        account = os.environ.get("NAPCAT_QQ", "").strip()
        if account and not _QQ_ACCOUNT_RE.fullmatch(account):
            log.warning("忽略格式非法的 NAPCAT_QQ 环境变量")
            account = ""
        logged_in = bool(account) and self._login_mark(account).exists()
        if logged_in:
            # 有登录历史：快速登录（-q），失败时 NapCat 自动密码回退
            cmd += ["-q", account]

        env = _sanitized_napcat_env()
        env["DISPLAY"] = ":1"
        env["FFMPEG_PATH"] = "/usr/bin/ffmpeg"
        # NapCat 工作目录：config/cache（含二维码 qrcode.png）均在 /app/napcat 下
        env["NAPCAT_WORKDIR"] = "/app/napcat"
        if logged_in:
            # NapCat 内部重建 Worker 不保留 -q，但会继承环境并读取该账号。
            env["NAPCAT_QUICK_ACCOUNT"] = account
        else:
            # 首次扫码不能继承自动登录账号或密码，避免进入密码验证流程。
            env.pop("NAPCAT_QUICK_ACCOUNT", None)
            env.pop("NAPCAT_QUICK_PASSWORD_MD5", None)
            env.pop("NAPCAT_QUICK_PASSWORD", None)

        log.info("启动 QQ NT (NapCat): %s", " ".join(cmd))
        try:
            self._process = subprocess.Popen(
                cmd,
                cwd="/app/napcat",
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self._running = True
            self._status.running = True
            self._status.pid = self._process.pid
            self._started_at = time.time()
            self._status.error = ""
            self._start_log_drain()
            log.info("NapCat 已启动 (PID: %s)", self._process.pid)
            return True
        except Exception as e:
            self._status.error = str(e)
            log.exception("NapCat 启动失败")
            return False

    async def _start_native(self) -> bool:
        """Windows native 模式：node index.js 启动 NapCat Shell。"""
        node = self._find_node()
        if not node:
            self._status.error = "未找到 Node.js，请先安装"
            log.error("未找到 Node.js")
            return False

        # napcat 启动入口是 index.js（设置环境变量后加载 napcat/napcat.mjs）
        napcat_main = self._napcat_dir.parent / "index.js"
        if not napcat_main.exists():
            self._status.error = "NapCat 未安装"
            log.error("NapCat 未安装: %s", napcat_main)
            return False

        # 写入配置
        ws_port = int(self.ws_url.split(":")[-1]) if ":" in self.ws_url else 3001
        config_path = self.write_config(ws_port=ws_port, ws_token=self.token)

        # 启动进程（cwd 设为 napcat 目录，index.js 会加载 napcat/napcat.mjs）
        log.info("启动 NapCat: node %s", napcat_main)
        env = _sanitized_napcat_env()
        env.pop("NAPCAT_QUICK_PASSWORD", None)
        env.pop("NAPCAT_QUICK_PASSWORD_MD5", None)
        env["NAPCAT_CONFIG_PATH"] = str(config_path)
        env["NAPCAT_WORKDIR"] = str(self.install_dir)  # 缓存/日志/配置统一放这里

        # 确保缓存目录存在（二维码会写到 cache/qrcode.png）
        self._cache_dir.mkdir(parents=True, exist_ok=True)

        try:
            self._process = subprocess.Popen(
                [node, str(napcat_main)],
                cwd=str(self._napcat_dir.parent),  # index.js 所在目录
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self._running = True
            self._status.running = True
            self._status.pid = self._process.pid
            self._started_at = time.time()
            self._start_log_drain()
            log.info("NapCat 已启动 (PID: %s)", self._process.pid)
            return True
        except Exception as e:
            self._status.error = str(e)
            log.exception("NapCat 启动失败")
            return False

    async def stop(self) -> None:
        """停止 NapCat 进程（进程已自己退出时也要能清理状态，供重启链路使用）。"""
        if not self._running or self._process is None:
            return
        log.info("停止 NapCat (PID: %s)", self._process.pid)
        try:
            if self._process.poll() is None:
                self._process.terminate()
            await asyncio.get_event_loop().run_in_executor(None, self._process.wait, 5)
        except subprocess.TimeoutExpired:
            self._process.kill()
            await asyncio.get_event_loop().run_in_executor(None, self._process.wait)
        except (ProcessLookupError, OSError):
            log.warning("NapCat 进程已不在，直接清理状态")
        self._running = False
        self._status.running = False
        self._status.pid = None
        self._status.connected = False
        log.info("NapCat 已停止")

    async def restart(self) -> bool:
        """重启 NapCat 进程。"""
        await self.stop()
        return await self.start()

    async def check_health(self) -> bool:
        """检查 NapCat WebSocket 是否健康（通过连接探测）。"""
        import websockets

        try:
            headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
            async with websockets.connect(
                self.ws_url, additional_headers=headers, open_timeout=3, close_timeout=1
            ) as ws:
                self._status.connected = True
                return True
        except Exception:
            self._status.connected = False
            return False

    async def get_login_info(self) -> dict[str, Any] | None:
        """通过 WebSocket 获取登录信息（get_login_info）。"""
        import websockets

        try:
            headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
            async with websockets.connect(
                self.ws_url, additional_headers=headers, open_timeout=5, close_timeout=2
            ) as ws:
                await ws.send(json.dumps({
                    "action": "get_login_info",
                    "params": {},
                    "echo": "probe_login",
                }))
                async with asyncio.timeout(5):
                    while True:
                        raw = await ws.recv()
                        try:
                            data = json.loads(raw)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if data.get("echo") == "probe_login":
                            self._status.login_info = data.get("data")
                            return self._status.login_info
        except Exception:
            self._status.login_info = None
            return None

    async def get_friend_list(self) -> list[dict[str, Any]]:
        """获取好友列表。"""
        import websockets

        try:
            headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
            async with websockets.connect(
                self.ws_url, additional_headers=headers, open_timeout=5, close_timeout=2
            ) as ws:
                await ws.send(json.dumps({
                    "action": "get_friend_list",
                    "params": {},
                    "echo": "probe_friends",
                }))
                async with asyncio.timeout(10):
                    while True:
                        raw = await ws.recv()
                        try:
                            data = json.loads(raw)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if data.get("echo") == "probe_friends":
                            return data.get("data", [])
        except Exception:
            return []

    async def get_group_list(self) -> list[dict[str, Any]]:
        """获取群列表。"""
        import websockets

        try:
            headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
            async with websockets.connect(
                self.ws_url, additional_headers=headers, open_timeout=5, close_timeout=2
            ) as ws:
                await ws.send(json.dumps({
                    "action": "get_group_list",
                    "params": {},
                    "echo": "probe_groups",
                }))
                async with asyncio.timeout(10):
                    while True:
                        raw = await ws.recv()
                        try:
                            data = json.loads(raw)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if data.get("echo") == "probe_groups":
                            return data.get("data", [])
        except Exception:
            return []

    async def _webui_credential(self) -> str | None:
        """登录 NapCat WebUI 获取 Credential（sha256(token+'.napcat') → auth/login）。"""
        import hashlib

        import aiohttp

        # token 优先级：显式配置 > webui.json（NapCat 自动生成并持久化）
        token = self.webui_token
        if not token:
            webui_conf = self._config_dir / "webui.json"
            try:
                token = json.loads(webui_conf.read_text(encoding="utf-8")).get("token", "")
            except Exception:
                return None
        if not token:
            return None
        hash_hex = hashlib.sha256((token + ".napcat").encode()).hexdigest()
        try:
            async with aiohttp.ClientSession(
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
            ) as session:
                async with session.post(
                    f"{self.webui_url}/api/auth/login",
                    json={"hash": hash_hex},
                    timeout=aiohttp.ClientTimeout(total=5),
                    allow_redirects=False,
                ) as resp:
                    raw = await resp.content.read(1024 * 1024)
                    data = json.loads(raw.decode("utf-8"))
                    if not isinstance(data, dict) or data.get("code") != 0:
                        return None
                    return data["data"]["Credential"]
        except Exception:
            return None

    async def _webui_api(self, path: str) -> dict[str, Any] | None:
        """调用 NapCat WebUI API（自动认证）。"""
        import aiohttp

        cred = await self._webui_credential()
        if not cred:
            return None
        try:
            async with aiohttp.ClientSession(
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
            ) as session:
                async with session.post(
                    f"{self.webui_url}/api{path}",
                    headers={"Authorization": f"Bearer {cred}"},
                    json={},
                    timeout=aiohttp.ClientTimeout(total=8),
                    allow_redirects=False,
                ) as resp:
                    raw = await resp.content.read(1024 * 1024)
                    data = json.loads(raw.decode("utf-8"))
                    return data if isinstance(data, dict) and data.get("code") == 0 else None
        except Exception:
            return None

    async def get_qrcode(self) -> dict[str, Any] | None:
        """获取 QQ 登录二维码（读取 NapCat 缓存目录的 qrcode.png）。

        NapCat 在 onQRCodeGetPicture 时会把二维码保存到 cachePath/qrcode.png，
        同时输出二维码 URL 到 stdout。这里直接读文件，不依赖 WebUI。
        """
        qrcode_path = next((p for p in self._qrcode_candidates() if p.exists()), None)
        if qrcode_path is None:
            return None
        import base64
        try:
            png_data = qrcode_path.read_bytes()
            b64 = base64.b64encode(png_data).decode()
            return {
                "png_base64": f"data:image/png;base64,{b64}",
                "path": str(qrcode_path),
                "mtime": qrcode_path.stat().st_mtime,
            }
        except Exception:
            log.debug("读取二维码失败", exc_info=True)
            return None

    async def _ws_call(self, action: str, params: dict[str, Any] | None = None, timeout: float = 5.0) -> dict[str, Any]:
        """通过 OneBot WebSocket 调用一个 action，等待 echo 匹配的响应。"""
        import websockets

        echo = f"probe_{action}"
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        async with websockets.connect(
            self.ws_url, additional_headers=headers, open_timeout=5, close_timeout=2
        ) as ws:
            await ws.send(json.dumps({"action": action, "params": params or {}, "echo": echo}))
            async with asyncio.timeout(timeout):
                while True:
                    raw = await ws.recv()
                    try:
                        data = json.loads(raw)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if data.get("echo") == echo:
                        if data.get("status") == "failed":
                            raise RuntimeError(f"{action} 失败: {data.get('wording') or data.get('message')}")
                        return data.get("data") or {}

    def _qrcode_candidates(self) -> list[Path]:
        """二维码候选路径（Windows native 与 Linux 容器布局不同）。"""
        if self._container_mode:
            return [
                Path("/app/napcat/cache/qrcode.png"),  # NAPCAT_WORKDIR/cache（主路径）
                Path("/app/.config/QQ/NapCat/temp/qrcode.png"),
                Path("/app/.config/QQ/NapCat/cache/qrcode.png"),
            ]
        return [self._cache_dir / "qrcode.png"]

    @staticmethod
    def _login_mark(account: str) -> Path:
        """登录成功标记：随 QQ 数据卷持久化；仅接受纯数字 QQ 号防路径穿越。"""
        if not _QQ_ACCOUNT_RE.fullmatch(account or ""):
            raise ValueError(f"非法 QQ 账号格式: {account!r}")
        return Path("/app/.config/QQ") / f".logged_in_{account}"

    async def check_login_status(self) -> dict[str, Any] | None:
        """检查登录状态（通过 WebSocket 调 OneBot get_login_info）。"""
        try:
            info = await self._ws_call("get_login_info")
            # 登录成功：写标记，下次启动用快速登录
            account = os.environ.get("NAPCAT_QQ", "").strip()
            if self._container_mode and account:
                try:
                    self._login_mark(account).touch()
                except Exception:
                    pass
            return {"isLogin": True, "uin": info.get("user_id"), "nickname": info.get("nickname")}
        except Exception:
            return {"isLogin": False}

    async def refresh_qrcode(self) -> bool:
        """刷新二维码。

        容器模式：调 NapCat WebUI 的 RefreshQRcode API，立即重新生成（秒级）。
        native 模式：删旧文件，等 NapCat 过期自动重建（慢，可能等一个二维码周期）。
        """
        if self._container_mode:
            result = await self._webui_api("/QQLogin/RefreshQRcode")
            return result is not None
        ok = True
        for p in self._qrcode_candidates():
            try:
                if p.exists():
                    p.unlink()
            except Exception:
                ok = False
        return ok

    def _fresh_qrcode(self) -> bool:
        """本轮启动后是否生成过二维码（= QQ 停在扫码页，等人工授权）。"""
        if self._started_at <= 0:
            return False
        for p in self._qrcode_candidates():
            try:
                if p.exists() and p.stat().st_mtime >= self._started_at - 1:
                    return True
            except OSError:
                continue
        return False

    async def get_phase(self) -> str:
        """统一状态机：stopped / error / starting / awaiting_scan / connected / online。

        - stopped：进程未运行
        - error：进程层有错误
        - starting：进程在跑但 WS 未连（QQ 启动/登录流程中）
        - awaiting_scan：进程在跑、WS 未连、本轮已生成二维码（停在扫码页，需人工登录）
        - connected：WS 可连但拿不到登录信息（过渡态）
        - online：已登录（login_info 有 user_id）
        """
        if not self._running:
            return "stopped"
        if self._status.error:
            return "error"
        connected = await self.check_health()
        if not connected:
            return "awaiting_scan" if self._fresh_qrcode() else "starting"
        info = await self.get_login_info()
        if info and info.get("user_id"):
            return "online"
        return "connected"

    async def get_status_text(self) -> str:
        """获取状态文本（与 get_phase 同一状态机，文案唯一来源）。"""
        phase = await self.get_phase()
        if phase == "stopped":
            return "未运行"
        if phase == "error":
            return f"错误: {self._status.error}"
        if phase == "starting":
            return "进程运行中，等待 QQ 连接…"
        if phase == "awaiting_scan":
            return "等待扫码登录（掉线后快速登录失败，请在面板扫码）"
        if phase == "connected":
            return "已连接，等待登录信息…"
        info = self._status.login_info or {}
        user_id = info.get("user_id", "?")
        nickname = info.get("nickname", "")
        return f"已登录 {nickname} ({user_id})"