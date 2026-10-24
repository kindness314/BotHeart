#!/usr/bin/env python
"""BotHeart 管理面板 UI 行为验证器（CDP）。

启动一套独立夹具：临时数据目录上的 uvicorn 服务 + headless Chrome/Edge，
通过 CDP（项目已有 ``websockets``）执行断言并采样 rAF 帧。

用法::

    .venv/Scripts/python.exe scripts/panel_ui_check.py --suite geometry
    .venv/Scripts/python.exe scripts/panel_ui_check.py --suite all --viewport 960x640 --reduce-motion
    .venv/Scripts/python.exe scripts/panel_ui_check.py --suite narrative --zoom 125

约定：

* 数据固定写入 ``.tmp/ui-check/data``（可重复运行、作为证据保留，不删除）。
* 每次运行在 ``.tmp/ui-check/runs/<时间戳>/`` 下留服务日志、浏览器日志和失败截图。
* 退出码：0 全部 PASS / 1 存在 FAIL / 2 夹具本身出错（服务或浏览器起不来、
  CDP 连不上、页面脚本异常导致无法取证）。夹具错误绝不伪装成契约 FAIL。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

try:  # websockets >= 13 的 asyncio 客户端
    from websockets.asyncio.client import connect as ws_connect
except ImportError:  # websockets 12.x 没有 websockets.asyncio，退回 legacy 客户端
    from websockets import connect as ws_connect

# ---------------------------------------------------------------- 常量与路径

ROOT = Path(__file__).resolve().parents[1]
TMP_ROOT = ROOT / ".tmp" / "ui-check"
DATA_DIR = TMP_ROOT / "data"
ADMIN_TOKEN = "ui-check-token"
TOKEN_KEY = "botheart_admin_token"
DEFAULT_VIEWPORT = "1280x840"
DEFAULT_SUITE = "geometry"
ALL_SUITES = ("geometry", "navigation", "accessibility", "narrative")

# 与 index.html / app.js 的页面清单一致：13 屏，key 即 section#page-<key>
PAGE_KEYS = (
    "status",
    "chat",
    "history",
    "tasks",
    "logs",
    "memories",
    "persons",
    "persona",
    "settings",
    "qq",
    "qqadmin",
    "plugins",
    "approvals",
)


class FixtureError(RuntimeError):
    """夹具自身故障：服务/浏览器/CDP 不可用，不能当作被测契约的失败。"""


class UiCheckError(RuntimeError):
    """页面行为断言前置条件不满足（例如无法判定当前页）。"""


# ---------------------------------------------------------------- 输出与断言


@dataclass
class Check:
    suite: str
    name: str
    status: str  # PASS / FAIL / SKIP
    detail: str = ""


@dataclass
class Reporter:
    checks: list[Check] = field(default_factory=list)

    def add(self, suite: str, name: str, ok: bool, detail: str = "") -> None:
        self._emit(Check(suite, name, "PASS" if ok else "FAIL", detail if not ok else ""))

    def skip(self, suite: str, name: str, detail: str = "") -> None:
        self._emit(Check(suite, name, "SKIP", detail))

    def _emit(self, check: Check) -> None:
        self.checks.append(check)
        line = f"[{check.status}] {check.suite} / {check.name}"
        if check.detail:
            line += f" :: {check.detail}"
        print(line, flush=True)

    def suite_checks(self, suite: str) -> list[Check]:
        return [c for c in self.checks if c.suite == suite]

    def summary(self) -> tuple[int, int, int]:
        passed = sum(1 for c in self.checks if c.status == "PASS")
        failed = sum(1 for c in self.checks if c.status == "FAIL")
        skipped = sum(1 for c in self.checks if c.status == "SKIP")
        return passed, failed, skipped


# ---------------------------------------------------------------- 基础工具


def log(message: str) -> None:
    print(f"      {message}", flush=True)


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def find_browser() -> Path:
    """按环境变量 → 常见安装路径顺序查找 Chrome / Edge 可执行文件。"""
    override = os.environ.get("BOTHEART_UI_BROWSER", "").strip()
    if override:
        path = Path(override)
        if path.is_file():
            return path
        raise FixtureError(f"BOTHEART_UI_BROWSER 指向的文件不存在: {path}")

    candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    for path in candidates:
        if str(path) and path.is_file():
            return path

    for name in ("chrome", "google-chrome", "chromium", "msedge", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            return Path(found)
    raise FixtureError("未找到 Chrome/Edge；可用 BOTHEART_UI_BROWSER 指定可执行文件路径")


def http_json(url: str, token: str | None = None, timeout: float = 5.0) -> tuple[int, Any]:
    request = urllib.request.Request(url)
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 仅本机回环
            body = response.read().decode("utf-8", "replace")
            try:
                return response.status, json.loads(body)
            except json.JSONDecodeError:
                return response.status, body
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as exc:
        raise FixtureError(f"HTTP 请求失败 {url}: {exc}") from exc


def parse_viewport(text: str) -> tuple[int, int]:
    try:
        width, height = text.lower().split("x")
        value = (int(width), int(height))
    except ValueError as exc:
        raise SystemExit(f"--viewport 需要 WxH 格式（例如 1280x840），收到: {text!r}") from exc
    if min(value) < 200 or max(value) > 10000:
        raise SystemExit(f"--viewport 数值不合理: {text!r}")
    return value


def tail(path: Path, lines: int = 40) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(content[-lines:])


# ---------------------------------------------------------------- CDP 客户端


class CDP:
    """极简 CDP 客户端：请求/响应按 id 配对，事件按 method 投递到队列。"""

    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict]] = {}
        self._events: dict[str, asyncio.Queue[dict]] = {"Page.loadEventFired": asyncio.Queue()}
        self.page_errors: list[str] = []
        self._reader = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                message = json.loads(raw)
                if "id" in message:
                    future = self._pending.pop(message["id"], None)
                    if future is None or future.done():
                        continue
                    if "error" in message:
                        future.set_exception(
                            FixtureError(f"CDP {message['error'].get('message')}: {message.get('id')}")
                        )
                    else:
                        future.set_result(message.get("result", {}))
                    continue
                method = message.get("method", "")
                params = message.get("params", {}) or {}
                if method == "Runtime.exceptionThrown":
                    details = params.get("exceptionDetails", {}) or {}
                    description = (details.get("exception") or {}).get("description") or details.get("text", "")
                    self.page_errors.append(str(description).splitlines()[0] if description else method)
                queue = self._events.get(method)
                if queue is not None:
                    queue.put_nowait(params)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 连接断开要让所有等待者失败
            error = FixtureError(f"CDP 连接中断: {exc}")
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(error)
            self._pending.clear()

    async def send(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        self._next_id += 1
        message_id = self._next_id
        future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self._pending[message_id] = future
        payload = {"id": message_id, "method": method, "params": params or {}}
        await self._ws.send(json.dumps(payload))
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(message_id, None)
            raise FixtureError(f"CDP 调用超时 {method}（{timeout}s）") from exc

    async def wait_event(self, method: str, timeout: float = 15.0) -> dict:
        queue = self._events.setdefault(method, asyncio.Queue())
        try:
            return await asyncio.wait_for(queue.get(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise FixtureError(f"等待 CDP 事件超时 {method}（{timeout}s）") from exc

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self._ws.close()
        self._reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._reader


# ---------------------------------------------------------------- 页面脚本

# 页面可见性判定：Task 2 起每个 section.panel 被包进 .page-clip，clip 宽度裁切；
# 兼容尚未迁移的旧结构（clip 即 panel 自身）。
_JS_ACTIVE_PAGE = """
(() => {
  const sections = Array.from(document.querySelectorAll('section.panel'));
  const visible = [];
  for (const panel of sections) {
    const parent = panel.parentElement;
    const clip = parent && parent.classList.contains('page-clip') ? parent : panel;
    const rect = clip.getBoundingClientRect();
    const hidden = clip.getAttribute('aria-hidden') === 'true' || clip.hasAttribute('inert');
    if (rect.width > 1 && !hidden) visible.push((panel.id || '').replace(/^page-/, ''));
  }
  const sub = document.querySelector('#subbar .sub.on[data-page]');
  const tab = document.querySelector('#tabbar .tab.active');
  return {
    stage: !!document.getElementById('pageStage'),
    total: sections.length,
    visible,
    subbar: sub ? sub.dataset.page : null,
    tabGroup: tab ? tab.dataset.group : null,
  };
})()
"""

_JS_CLICK_NAV = """
async (key) => {
  const pick = () => document.querySelector(
    '#subbar [data-page="' + key + '"], #tabbar [data-page="' + key + '"], ' +
    '[data-nav-key="' + key + '"], #dots [data-page="' + key + '"], #pageStage [data-page="' + key + '"]'
  );
  let target = pick();
  if (!target) {
    for (const tab of Array.from(document.querySelectorAll('#tabbar .tab'))) {
      tab.click();
      await new Promise((resolve) => setTimeout(resolve, 60));
      target = pick();
      if (target) break;
    }
  }
  if (!target) return { ok: false, reason: 'no-nav-control', key };
  const name = (target.getAttribute('aria-label') || target.textContent || '').trim();
  target.click();
  return { ok: true, key, name };
}
"""

_JS_SAMPLER_START = """
(keys) => {
  window.__uiCheck = window.__uiCheck || {};
  const samples = [];
  const stage = document.getElementById('pageStage') || document.getElementById('track');
  const measure = (key) => {
    const panel = document.getElementById('page-' + key);
    if (!panel) return null;
    const parent = panel.parentElement;
    const clip = parent && parent.classList.contains('page-clip') ? parent : panel;
    const clipRect = clip.getBoundingClientRect();
    const panelRect = panel.getBoundingClientRect();
    return {
      clipW: +clipRect.width.toFixed(2),
      panelW: +panelRect.width.toFixed(2),
      clipLeft: +clipRect.left.toFixed(2),
      visible: clipRect.width > 0.5,
      scrollLeft: +(clip.scrollLeft || 0),
      ariaHidden: clip.getAttribute('aria-hidden'),
      inert: clip.hasAttribute('inert'),
    };
  };
  const loop = (t) => {
    const frame = { t: +t.toFixed(2), pages: {} };
    for (const key of keys) frame.pages[key] = measure(key);
    samples.push(frame);
    if (window.__uiCheck.sampling) requestAnimationFrame(loop);
  };
  window.__uiCheck.samples = samples;
  window.__uiCheck.sampling = true;
  window.__uiCheck.stageW = stage ? +stage.getBoundingClientRect().width.toFixed(2) : null;
  requestAnimationFrame(loop);
  return { keys: keys.length, stageW: window.__uiCheck.stageW };
}
"""

_JS_SAMPLER_STOP = """
() => {
  window.__uiCheck = window.__uiCheck || {};
  window.__uiCheck.sampling = false;
  const samples = window.__uiCheck.samples || [];
  return { frames: samples, stageW: window.__uiCheck.stageW || null };
}
"""

_JS_CLIP_SNAPSHOT = """
(() => Array.from(document.querySelectorAll('section.panel')).map((panel) => {
  const parent = panel.parentElement;
  const clip = parent && parent.classList.contains('page-clip') ? parent : panel;
  const rect = clip.getBoundingClientRect();
  return {
    key: (panel.id || '').replace(/^page-/, ''),
    width: +rect.width.toFixed(2),
    panelWidth: +panel.getBoundingClientRect().width.toFixed(2),
    ariaHidden: clip.getAttribute('aria-hidden'),
    inert: clip.hasAttribute('inert'),
  };
}))()
"""

_JS_REDUCED = "matchMedia('(prefers-reduced-motion: reduce)').matches"

_JS_A11Y_NAV = """
(() => {
  const nodes = Array.from(document.querySelectorAll('#tabbar .tab, #subbar .sub, [data-nav-key]'));
  const items = nodes.map((el) => {
    const rect = el.getBoundingClientRect();
    return {
      name: (el.getAttribute('aria-label') || el.textContent || '').trim(),
      tabIndex: el.tabIndex,
      visible: rect.width > 0 && rect.height > 0,
      tag: el.tagName.toLowerCase(),
    };
  });
  return {
    total: items.length,
    unnamed: items.filter((item) => item.visible && !item.name).length,
    unreachable: items.filter((item) => item.visible && item.tabIndex < 0).length,
    visible: items.filter((item) => item.visible).length,
  };
})()
"""


class PageSession:
    """被测页面的操作入口（断言助手都在这里）。"""

    def __init__(self, cdp: CDP, base_url: str, db_path: Path) -> None:
        self.cdp = cdp
        self.base_url = base_url
        self.db_path = db_path
        self.token = ADMIN_TOKEN

    # ---- 生命周期 ----

    async def configure(self, token: str, viewport: tuple[int, int], zoom: int, reduce_motion: bool) -> None:
        self.token = token
        await self.cdp.send("Page.enable")
        await self.cdp.send("Runtime.enable")
        css_width = max(200, round(viewport[0] * 100 / zoom))
        css_height = max(200, round(viewport[1] * 100 / zoom))
        await self.cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": css_width,
                "height": css_height,
                "deviceScaleFactor": zoom / 100,
                "mobile": False,
                "screenWidth": css_width,
                "screenHeight": css_height,
            },
        )
        await self.cdp.send(
            "Emulation.setEmulatedMedia",
            {
                "features": [
                    {
                        "name": "prefers-reduced-motion",
                        "value": "reduce" if reduce_motion else "no-preference",
                    }
                ]
            },
        )
        source = (
            "(() => { try { localStorage.setItem(%s, %s); } catch (err) {} })();"
            % (json.dumps(TOKEN_KEY), json.dumps(token))
        )
        await self.cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": source})
        log(f"视口 CSS {css_width}x{css_height}（缩放 {zoom}%，DPR {zoom / 100:g}）")

    async def open(self, url: str) -> None:
        navigation = await self.cdp.send("Page.navigate", {"url": url})
        if navigation.get("errorText"):
            raise FixtureError(f"页面导航失败 {url}: {navigation['errorText']}")
        await self.cdp.wait_event("Page.loadEventFired", timeout=30.0)
        await self.wait_for("document.readyState === 'complete'", timeout=15.0)
        await self.wait_for("!!document.querySelector('section.panel')", timeout=10.0)
        # 启动遮罩消失后才有可点击的导航；旧实现给 #boot 加 .gone
        with contextlib.suppress(FixtureError):
            await self.wait_for(
                "(() => { const b = document.getElementById('boot'); return !b || b.classList.contains('gone'); })()",
                timeout=8.0,
            )
        token = await self.evaluate(f"(() => {{ try {{ return localStorage.getItem({json.dumps(TOKEN_KEY)}); }} catch (err) {{ return null; }} }})()")
        if token != self.token:
            raise FixtureError(f"localStorage 令牌未注入（实际 {token!r}），页面后续 API 会 401")

    # ---- 求值 ----

    async def evaluate(self, expression: str, *, await_promise: bool = False, timeout: float = 30.0) -> Any:
        result = await self.cdp.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": True,
            },
            timeout=timeout,
        )
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            description = (details.get("exception") or {}).get("description") or details.get("text", "")
            raise UiCheckError(f"页面脚本异常: {description}")
        return (result.get("result") or {}).get("value")

    async def call(self, function_source: str, *args: Any, timeout: float = 30.0) -> Any:
        """调用页面里的 async 函数并等待 Promise 结果。"""
        payload = ",".join(json.dumps(arg, ensure_ascii=False) for arg in args)
        return await self.evaluate(f"({function_source})({payload})", await_promise=True, timeout=timeout)

    async def wait_for(self, expression: str, timeout: float = 10.0, interval: float = 0.1) -> Any:
        deadline = time.monotonic() + timeout
        while True:
            value = await self.evaluate(expression)
            if value:
                return value
            if time.monotonic() >= deadline:
                raise FixtureError(f"等待页面条件超时（{timeout}s）: {expression[:120]}")
            await asyncio.sleep(interval)

    # ---- 断言助手 ----

    async def active_page(self) -> str:
        info = await self.evaluate(_JS_ACTIVE_PAGE) or {}
        visible = list(info.get("visible") or [])
        if len(visible) == 1:
            return visible[0]
        if not visible:
            raise UiCheckError("没有可见页面（所有 section.panel 宽度为 0）")
        raise UiCheckError(f"无法判定当前页：{len(visible)} 屏同时可见 {visible[:6]}")

    async def click_nav(self, key: str) -> str:
        result = await self.call(_JS_CLICK_NAV, key)
        if not result or not result.get("ok"):
            reason = (result or {}).get("reason", "unknown")
            raise UiCheckError(f"click_nav({key!r}) 失败: {reason}")
        await self.settle()
        return key

    async def go_to(self, key: str, timeout: float = 4.0) -> str:
        await self.click_nav(key)
        deadline = time.monotonic() + timeout
        last_error = ""
        while True:
            try:
                page = await self.active_page()
            except UiCheckError as exc:
                last_error = str(exc)
                page = None
            if page == key:
                return page
            if page is not None:
                last_error = f"终态是 {page!r}"
            if time.monotonic() >= deadline:
                raise UiCheckError(f"go_to({key!r}) 未到达目标页：{last_error}")
            await asyncio.sleep(0.1)

    async def geometry_signature(self) -> str:
        return await self.evaluate(
            """
(() => Array.from(document.querySelectorAll('section.panel')).map((panel) => {
  const parent = panel.parentElement;
  const clip = parent && parent.classList.contains('page-clip') ? parent : panel;
  const rect = clip.getBoundingClientRect();
  return (panel.id || '') + ':' + rect.width.toFixed(1) + ':' + rect.left.toFixed(1);
}).join('|'))()
"""
        )

    async def settle(self, timeout: float = 4.0, interval: float = 0.05) -> str:
        """等几何稳定：连续两次签名一致即认为过渡结束。"""
        deadline = time.monotonic() + timeout
        previous = await self.geometry_signature()
        while time.monotonic() < deadline:
            await asyncio.sleep(interval)
            current = await self.geometry_signature()
            if current == previous:
                return current
            previous = current
        return previous

    async def sample_clip_frames(self, keys: list[str] | None = None, duration_ms: int = 1200) -> list[dict]:
        """rAF 逐帧采样各页 clip/panel 宽度，返回原始帧（含时间戳）。"""
        keys = list(keys or PAGE_KEYS)
        await self.call(_JS_SAMPLER_START, keys)
        try:
            await asyncio.sleep(duration_ms / 1000)
        finally:
            data = await self.call(_JS_SAMPLER_STOP)
        frames = list((data or {}).get("frames") or [])
        if not frames:
            raise FixtureError("rAF 采样为空：页面未渲染或 requestAnimationFrame 未运行")
        return frames

    async def click_and_sample(self, key: str, duration_ms: int = 1600) -> tuple[list[dict], float]:
        """点击导航控件的同时逐帧采样，返回 (帧序列, stage 宽度)。"""
        await self.call(_JS_SAMPLER_START, list(PAGE_KEYS))
        try:
            result = await self.call(_JS_CLICK_NAV, key)
            if not result or not result.get("ok"):
                reason = (result or {}).get("reason", "unknown")
                raise UiCheckError(f"click_nav({key!r}) 失败: {reason}")
            await asyncio.sleep(duration_ms / 1000)
        finally:
            data = await self.call(_JS_SAMPLER_STOP)
        frames = list((data or {}).get("frames") or [])
        stage_w = (data or {}).get("stageW")
        if not frames:
            raise FixtureError("rAF 采样为空：页面未渲染或 requestAnimationFrame 未运行")
        if not stage_w:
            raise UiCheckError("无法测量 #pageStage 宽度（双裁切舞台缺失）")
        await self.settle()
        return frames, float(stage_w)

    async def clip_snapshot(self) -> list[dict]:
        return list(await self.evaluate(_JS_CLIP_SNAPSHOT) or [])

    async def set_reduced_motion(self, enabled: bool) -> bool:
        await self.cdp.send(
            "Emulation.setEmulatedMedia",
            {
                "features": [
                    {
                        "name": "prefers-reduced-motion",
                        "value": "reduce" if enabled else "no-preference",
                    }
                ]
            },
        )
        observed = bool(await self.evaluate(_JS_REDUCED))
        if observed != enabled:
            raise FixtureError(f"减少动态模拟未生效：期望 {enabled}，页面观察到 {observed}")
        return observed

    async def insert_memory(
        self,
        content: str,
        *,
        person_id: str = "global",
        kind: str = "episodic",
        importance: float = 0.5,
        tags: list[str] | None = None,
        status: str = "active",
        source_type: str = "manual",
        created_at: float | None = None,
        verify: bool = True,
        timeout: float = 10.0,
    ) -> dict:
        """按 core/db.py 的 memories 表写入真实行，并从 API 侧确认服务读到它。"""
        if not self.db_path.is_file():
            raise FixtureError(f"数据库不存在，服务可能尚未完成初始化: {self.db_path}")
        row = {
            "id": uuid.uuid4().hex[:16],
            "person_id": person_id,
            "kind": kind,
            "content": content,
            "importance": float(importance),
            "tags_json": json.dumps(tags or ["ui-check"], ensure_ascii=False),
            "created_at": float(created_at if created_at is not None else time.time()),
            "last_access_at": 0.0,
            "access_count": 0,
            "source_channel": "ui-check",
            "source_message_id": "",
            "subject": "",
            "status": status,
            "supersedes_id": "",
            "source_type": source_type,
            "confidence": 1.0,
        }
        placeholders = ", ".join("?" for _ in row)
        columns = ", ".join(row)
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(self.db_path, timeout=10)
            connection.execute(f"INSERT INTO memories ({columns}) VALUES ({placeholders})", tuple(row.values()))
            connection.commit()
        except sqlite3.Error as exc:
            raise FixtureError(f"写入 memories 失败: {exc}") from exc
        finally:
            if connection is not None:
                connection.close()
        if verify:
            await self._verify_memory_via_api(row["id"], person_id, timeout)
        return row

    async def _verify_memory_via_api(self, memory_id: str, person_id: str, timeout: float) -> None:
        url = f"{self.base_url}/api/memories?person_id={person_id}&limit=500&status=all"
        deadline = time.monotonic() + timeout
        while True:
            status, payload = await asyncio.to_thread(http_json, url, self.token, 5.0)
            if status == 200 and isinstance(payload, list) and any(item.get("id") == memory_id for item in payload):
                return
            if time.monotonic() >= deadline:
                raise FixtureError(
                    f"insert_memory 写入的 {memory_id} 在 API 中不可见（HTTP {status}），夹具不可信"
                )
            await asyncio.sleep(0.2)

    async def screenshot(self, path: Path) -> Path:
        result = await self.cdp.send("Page.captureScreenshot", {"format": "png", "fromSurface": True})
        data = (result or {}).get("data")
        if not data:
            raise FixtureError("截图失败：CDP 未返回数据")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(data))
        return path


# ---------------------------------------------------------------- 进程夹具


def build_server_env(port: int) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "BOTHEART_DATA_DIR": str(DATA_DIR),
            "BOTHEART_ADMIN_TOKEN": ADMIN_TOKEN,
            "BOTHEART_EMBED_ENGINE": "api",
            "BOTHEART_WEB_HOST": "127.0.0.1",
            "BOTHEART_WEB_PORT": str(port),
            "BOTHEART_LLM_MOCK": "1",
            "BOTHEART_NAPCAT_WS_URL": "ws://127.0.0.1:1",
            "BOTHEART_SANDBOX_ENABLED": "0",
            "BOTHEART_INITIATOR_ENABLED": "0",
            # 计划要求 QDRANT_URL；设置同时补 BOTHEART_ 前缀，确保配置系统真正生效
            "QDRANT_URL": "http://127.0.0.1:1",
            "BOTHEART_QDRANT_URL": "http://127.0.0.1:1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    env.pop("BOTHEART_DOCKER", None)
    return env


class ServerFixture:
    """独立 uvicorn 服务（独立数据目录 + 指定端口）。"""

    def __init__(self, port: int, log_path: Path) -> None:
        self.port = port
        self.log_path = log_path
        self.base_url = f"http://127.0.0.1:{port}"
        self.proc: subprocess.Popen[bytes] | None = None
        self._log_handle: Any = None

    async def start(self, timeout: float = 90.0) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_handle = self.log_path.open("ab")
        command = [
            sys.executable,
            "-m",
            "uvicorn",
            "botheart.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--log-level",
            "info",
        ]
        log("启动服务: " + " ".join(command[:4]) + f" … (port {self.port})")
        self.proc = subprocess.Popen(  # noqa: S603 - 固定命令，仅本机
            command,
            cwd=str(ROOT),
            env=build_server_env(self.port),
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise FixtureError(
                    f"服务启动即退出（code {self.proc.returncode}）。日志尾部:\n{tail(self.log_path, 30)}"
                )
            try:
                status, _ = await asyncio.to_thread(
                    http_json, f"{self.base_url}/api/status", ADMIN_TOKEN, 2.0
                )
            except FixtureError:
                status = 0
            if status == 200:
                log(f"服务就绪: {self.base_url}（日志 {self.log_path}）")
                return
            await asyncio.sleep(0.4)
        raise FixtureError(f"服务 {timeout}s 内未就绪。日志尾部:\n{tail(self.log_path, 30)}")

    async def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                await asyncio.to_thread(self.proc.wait, 15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                await asyncio.to_thread(self.proc.wait, 5)
        if self._log_handle is not None:
            with contextlib.suppress(Exception):
                self._log_handle.close()
            self._log_handle = None


class BrowserFixture:
    """headless Chrome/Edge + 页面级 CDP 连接。"""

    def __init__(self, run_dir: Path, viewport: tuple[int, int]) -> None:
        self.run_dir = run_dir
        self.viewport = viewport
        self.proc: subprocess.Popen[bytes] | None = None
        self.cdp: CDP | None = None
        self.port = 0
        self.profile = run_dir / "browser-profile"
        self.log_path = run_dir / "browser.log"
        self.binary = Path()

    async def start(self) -> CDP:
        self.binary = find_browser()
        log(f"浏览器: {self.binary}")
        errors: list[str] = []
        for headless_flag in ("--headless=new", "--headless"):
            try:
                return await self._start_with(headless_flag)
            except FixtureError as exc:
                errors.append(f"{headless_flag}: {exc}")
                await self.stop()
        raise FixtureError("浏览器启动失败:\n" + "\n".join(errors))

    async def _start_with(self, headless_flag: str) -> CDP:
        self.port = find_free_port()
        profile = self.run_dir / f"browser-profile-{self.port}"
        self.profile = profile
        profile.mkdir(parents=True, exist_ok=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        args = [
            str(self.binary),
            headless_flag,
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-default-apps",
            "--disable-sync",
            "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--mute-audio",
            f"--user-data-dir={profile}",
            f"--remote-debugging-port={self.port}",
            f"--window-size={self.viewport[0]},{self.viewport[1]}",
            "about:blank",
        ]
        with self.log_path.open("ab") as handle:
            self.proc = subprocess.Popen(  # noqa: S603 - 本机浏览器
                args,
                stdout=handle,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            deadline = time.monotonic() + 25
            targets: list[dict] = []
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise FixtureError(
                        f"浏览器进程退出（code {self.proc.returncode}）。日志尾部:\n{tail(self.log_path, 20)}"
                    )
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{self.port}/json/list", timeout=1.5
                    ) as response:  # noqa: S310 - 仅本机回环
                        targets = json.loads(response.read().decode("utf-8", "replace"))
                    page_targets = [t for t in targets if t.get("type") == "page"]
                    if page_targets:
                        break
                except (urllib.error.URLError, OSError, json.JSONDecodeError):
                    pass
                await asyncio.sleep(0.2)
            else:
                raise FixtureError(f"DevTools 端点 25s 内不可用（端口 {self.port}）")

        page_targets = [t for t in targets if t.get("type") == "page"]
        if not page_targets:
            raise FixtureError("没有可用的页面 target")
        ws_url = page_targets[0].get("webSocketDebuggerUrl")
        if not ws_url:
            raise FixtureError("页面 target 缺少 webSocketDebuggerUrl")
        try:
            ws = await ws_connect(ws_url, max_size=64 * 1024 * 1024, ping_interval=None)
        except Exception as exc:  # noqa: BLE001
            raise FixtureError(f"连接 CDP WebSocket 失败: {exc}") from exc
        self.cdp = CDP(ws)
        log(f"CDP 已连接: {ws_url}")
        return self.cdp

    async def stop(self) -> None:
        if self.cdp is not None:
            await self.cdp.close()
            self.cdp = None
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    await asyncio.to_thread(self.proc.wait, 10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    await asyncio.to_thread(self.proc.wait, 5)
            self.proc = None
        # 浏览器 profile 只是临时状态，不是证据；数据目录与日志保留
        if self.profile.is_dir():
            shutil.rmtree(self.profile, ignore_errors=True)


# ---------------------------------------------------------------- 套件

_JS_STRUCTURE = """
(() => ({
  panels: document.querySelectorAll('section.panel').length,
  clips: document.querySelectorAll('.page-clip').length,
  stage: document.getElementById('pageStage') !== null,
  navType: typeof window.BHNav,
  storyType: typeof window.BHStory,
  canvas: document.getElementById('story') !== null,
}))()
"""

_JS_FOCUS_VISIBLE = """
(() => {
  const el = document.querySelector('#tabbar .tab.active') || document.querySelector('#tabbar .tab');
  if (!el) return { ok: false, detail: '找不到顶栏页签' };
  el.focus();
  if (document.activeElement !== el) return { ok: false, detail: 'focus() 未生效' };
  const rect = el.getBoundingClientRect();
  const inside = rect.top >= 0 && rect.left >= 0 &&
    rect.bottom <= window.innerHeight && rect.right <= window.innerWidth &&
    rect.width > 0 && rect.height > 0;
  return {
    ok: inside,
    detail: 'rect=' + JSON.stringify({ x: Math.round(rect.x), y: Math.round(rect.y),
      w: Math.round(rect.width), h: Math.round(rect.height) }) +
      ' viewport=' + window.innerWidth + 'x' + window.innerHeight,
  };
})()
"""


@dataclass
class CheckEnv:
    page: PageSession
    reporter: Reporter
    run_dir: Path
    args: argparse.Namespace


def measure_transition(frames: list[dict], old_key: str, new_key: str, stage_w: float) -> dict:
    """从 rAF 帧序列量一次转场：时长、双裁切宽度守恒、内层宽度与中间页。"""
    started: float | None = None
    ended: float | None = None
    max_sum_error = 0.0
    inner: dict[str, list[float]] = {old_key: [], new_key: []}
    intermediates: set[str] = set()
    for frame in frames:
        pages = frame.get("pages") or {}
        old = pages.get(old_key) or {}
        new = pages.get(new_key) or {}
        old_w = float(old.get("clipW") or 0.0)
        new_w = float(new.get("clipW") or 0.0)
        if started is None and (new_w > 0.5 or old_w < stage_w - 0.5):
            started = float(frame.get("t") or 0.0)
        if started is None or ended is not None:
            continue
        if old_w > 0.5 or new_w > 0.5:
            max_sum_error = max(max_sum_error, abs(old_w + new_w - stage_w))
            for key in PAGE_KEYS:
                if key in (old_key, new_key):
                    continue
                if float((pages.get(key) or {}).get("clipW") or 0.0) > 0.5:
                    intermediates.add(key)
            for key, entry, width in ((old_key, old, old_w), (new_key, new, new_w)):
                if width > 0.5 and entry.get("panelW") is not None:
                    inner[key].append(float(entry["panelW"]))
        if new_w >= stage_w - 0.5 and old_w <= 0.5:
            ended = float(frame.get("t") or 0.0)
    spread = max((max(values) - min(values) for values in inner.values() if values), default=0.0)
    return {
        "duration": None if started is None or ended is None else ended - started,
        "max_sum_error": max_sum_error,
        "inner_spread": spread,
        "intermediates": sorted(intermediates),
    }


async def suite_geometry(env: CheckEnv) -> None:
    """几何：13 屏双裁切舞台；转场时长、宽度守恒与终态唯一。"""
    page = env.page
    info = await page.evaluate(_JS_STRUCTURE) or {}
    nav_ok = info.get("navType") in ("object", "function")
    stage_ok = bool(info.get("stage"))
    clip_ok = int(info.get("clips", 0)) == 13
    env.reporter.add(
        "geometry",
        "13 个 section.panel 存在",
        int(info.get("panels", 0)) == 13,
        f"实际 {info.get('panels')} 个",
    )
    env.reporter.add(
        "geometry",
        "#pageStage 存在",
        stage_ok,
        "缺少 #pageStage（双裁切舞台，Task 2 契约）",
    )
    env.reporter.add(
        "geometry",
        "window.BHNav 存在",
        nav_ok,
        f"window.BHNav 未实现（当前 typeof = {info.get('navType')!r}，Task 2 契约）",
    )
    env.reporter.add(
        "geometry",
        "13 个 .page-clip 存在",
        clip_ok,
        f"实际 {info.get('clips')} 个（控制器未包装 section.panel）",
    )

    checks = (
        "跨组转场时长 700ms",
        "同组转场时长 240ms",
        "双裁切宽度守恒（误差≤2px）",
        "内层面板宽度稳定（变化≤1px）",
        "任意跳转不播放中间页",
        "终态只有目标页可见",
    )
    if not (nav_ok and stage_ok and clip_ok):
        for name in checks:
            env.reporter.add("geometry", name, False, "依赖 #pageStage + 13 个 .page-clip + window.BHNav")
        return

    try:
        if await page.active_page() != "status":
            await page.go_to("status")

        cross_frames, stage_w = await page.click_and_sample("chat", 1700)
        cross = measure_transition(cross_frames, "status", "chat", stage_w)
        same_frames, same_stage_w = await page.click_and_sample("history", 1200)
        same = measure_transition(same_frames, "chat", "history", same_stage_w)

        if env.args.reduce_motion:
            for name in ("跨组转场时长 700ms", "同组转场时长 240ms"):
                env.reporter.skip("geometry", name, "--reduce-motion 下直接交换，不测量时长")
        else:
            cross_ms = cross["duration"]
            env.reporter.add(
                "geometry",
                "跨组转场时长 700ms",
                cross_ms is not None and 600 <= cross_ms <= 800,
                f"实测 {cross_ms} ms（期望 700±100）",
            )
            same_ms = same["duration"]
            env.reporter.add(
                "geometry",
                "同组转场时长 240ms",
                same_ms is not None and 160 <= same_ms <= 320,
                f"实测 {same_ms} ms（期望 240±80）",
            )

        worst_sum = max(cross["max_sum_error"], same["max_sum_error"])
        env.reporter.add(
            "geometry",
            "双裁切宽度守恒（误差≤2px）",
            worst_sum <= 2.0,
            f"旧页+新页 与舞台宽度最大偏差 {worst_sum:.2f}px",
        )
        worst_inner = max(cross["inner_spread"], same["inner_spread"])
        env.reporter.add(
            "geometry",
            "内层面板宽度稳定（变化≤1px）",
            worst_inner <= 1.0,
            f"内层宽度极差 {worst_inner:.2f}px",
        )

        jump_frames, jump_stage_w = await page.click_and_sample("approvals", 1700)
        jump = measure_transition(jump_frames, "history", "approvals", jump_stage_w)
        env.reporter.add(
            "geometry",
            "任意跳转不播放中间页",
            not jump["intermediates"],
            f"过渡期间出现中间页 {jump['intermediates']}",
        )

        await page.settle()
        snapshot = await page.clip_snapshot()
        visible = [item["key"] for item in snapshot if float(item.get("width") or 0.0) > 1.0]
        target = next((item for item in snapshot if item.get("key") == "approvals"), None)
        hidden_ok = all(
            item.get("ariaHidden") == "true" and bool(item.get("inert"))
            for item in snapshot
            if item.get("key") != "approvals"
        )
        target_width = float(target.get("width") or 0.0) if target else 0.0
        terminal_ok = (
            visible == ["approvals"]
            and abs(target_width - jump_stage_w) <= 2.0
            and hidden_ok
        )
        env.reporter.add(
            "geometry",
            "终态只有目标页可见",
            terminal_ok,
            f"可见页 {visible}，目标宽 {target_width}px / 舞台 {jump_stage_w}px，"
            f"非目标 aria-hidden+inert={hidden_ok}",
        )
    except UiCheckError as exc:
        for name in checks:
            env.reporter.add("geometry", name, False, str(exc))


async def suite_navigation(env: CheckEnv) -> None:
    """导航契约：BHNav 可用时逐屏导航到底并确认终态唯一。"""
    page = env.page
    info = await page.evaluate(_JS_STRUCTURE)
    has_nav = info.get("navType") in ("object", "function")
    env.reporter.add(
        "navigation",
        "window.BHNav 可用",
        has_nav,
        "window.BHNav 未实现（Task 2），导航路径无法验证",
    )
    if not has_nav:
        env.reporter.skip("navigation", "13 屏均可通过导航到达", "依赖 window.BHNav")
        return

    failures: list[str] = []
    for key in PAGE_KEYS:
        try:
            await page.go_to(key)
        except UiCheckError as exc:
            failures.append(f"{key}: {exc}")
    env.reporter.add(
        "navigation",
        "13 屏均可通过导航到达",
        not failures,
        "; ".join(failures[:4]),
    )
    try:
        active = await page.active_page()
        env.reporter.add("navigation", "导航终态只有一页可见", True, "")
        log(f"最终停靠页: {active}")
    except UiCheckError as exc:
        env.reporter.add("navigation", "导航终态只有一页可见", False, str(exc))


async def suite_accessibility(env: CheckEnv) -> None:
    """可访问性基线：减少动态模拟、导航名称与键盘可达、焦点在视口内。"""
    page = env.page
    observed = await page.set_reduced_motion(True)
    env.reporter.add("accessibility", "减少动态模拟可被页面观察", observed, "matchMedia 未反映 Emulation 设置")

    try:
        nav = await page.evaluate(_JS_A11Y_NAV) or {}
        unnamed = int(nav.get("unnamed") or 0)
        unreachable = int(nav.get("unreachable") or 0)
        env.reporter.add(
            "accessibility",
            "导航控件均有可读名称",
            unnamed == 0,
            f"{unnamed} 个可见导航控件没有文本或 aria-label",
        )
        env.reporter.add(
            "accessibility",
            "导航控件可键盘聚焦",
            unreachable == 0,
            f"{unreachable} 个可见导航控件 tabIndex < 0",
        )
        focus = await page.evaluate(_JS_FOCUS_VISIBLE) or {}
        env.reporter.add(
            "accessibility", "键盘焦点位于视口内", bool(focus.get("ok")), str(focus.get("detail", ""))
        )
    finally:
        if not env.args.reduce_motion:
            await page.set_reduced_motion(False)


async def suite_narrative(env: CheckEnv) -> None:
    """叙事契约：画布存在；BHStory 由 Task 4 提供。"""
    page = env.page
    info = await page.evaluate(_JS_STRUCTURE)
    env.reporter.add("narrative", "#story 叙事画布存在", bool(info.get("canvas")), "缺少 #story canvas")
    has_story = info.get("storyType") in ("object", "function")
    env.reporter.add(
        "narrative",
        "window.BHStory 存在",
        has_story,
        f"window.BHStory 未实现（当前 typeof = {info.get('storyType')!r}，Task 4 契约）",
    )
    if not has_story:
        env.reporter.skip("narrative", "BHStory.getState 字段完整", "依赖 window.BHStory")
        return
    state = await page.evaluate("(() => window.BHStory.getState())()")
    required = {"machineReady", "humanPresent", "memoryCount", "sessionCount"}
    missing = sorted(required - set(state or {}))
    env.reporter.add("narrative", "BHStory.getState 字段完整", not missing, f"缺少字段 {missing}")


SUITES: dict[str, Callable[[CheckEnv], Awaitable[None]]] = {
    "geometry": suite_geometry,
    "navigation": suite_navigation,
    "accessibility": suite_accessibility,
    "narrative": suite_narrative,
}


# ---------------------------------------------------------------- 入口


async def run(args: argparse.Namespace) -> int:
    viewport = parse_viewport(args.viewport)
    run_dir = TMP_ROOT / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    run_dir.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    suites = list(ALL_SUITES) if args.suite == "all" else [args.suite]
    print(
        f"BotHeart 面板验证 | 套件={','.join(suites)} 视口={viewport[0]}x{viewport[1]} "
        f"缩放={args.zoom}% 减少动态={args.reduce_motion}",
        flush=True,
    )
    print(f"数据目录: {DATA_DIR}\n运行目录: {run_dir}", flush=True)

    port = find_free_port()
    server = ServerFixture(port, run_dir / "server.log")
    browser = BrowserFixture(run_dir, viewport)
    reporter = Reporter()
    page: PageSession | None = None

    try:
        await server.start()
        cdp = await browser.start()
        page = PageSession(cdp, server.base_url, DATA_DIR / "botheart.db")
        await page.configure(ADMIN_TOKEN, viewport, args.zoom, args.reduce_motion)
        await page.open(server.base_url + "/")
        env = CheckEnv(page=page, reporter=reporter, run_dir=run_dir, args=args)
        for suite in suites:
            print(f"\n--- 套件 {suite} ---", flush=True)
            started = time.monotonic()
            try:
                await SUITES[suite](env)
            except UiCheckError as exc:
                reporter.add(suite, f"{suite} 套件中断", False, str(exc))
            log(f"{suite} 用时 {time.monotonic() - started:.2f}s")

        _, failed, _ = reporter.summary()
        if failed:
            try:
                shot = await page.screenshot(run_dir / "fail.png")
                log(f"失败截图: {shot}")
            except FixtureError as exc:
                log(f"失败截图不可用: {exc}")
        if cdp.page_errors:
            print("\n页面未捕获异常（诊断，不计入断言）:", flush=True)
            for item in cdp.page_errors[:10]:
                print(f"  - {item}", flush=True)
    finally:
        await browser.stop()
        await server.stop()

    passed, failed, skipped = reporter.summary()
    print(
        f"\n结果: {passed} PASS / {failed} FAIL / {skipped} SKIP"
        f" — 证据目录 {run_dir}",
        flush=True,
    )
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="BotHeart 管理面板 UI 行为验证器（headless Chrome + CDP）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--suite",
        choices=[*ALL_SUITES, "all"],
        default=DEFAULT_SUITE,
        help=f"断言套件（默认 {DEFAULT_SUITE}）",
    )
    parser.add_argument("--reduce-motion", action="store_true", help="以 prefers-reduced-motion: reduce 运行")
    parser.add_argument(
        "--viewport",
        default=DEFAULT_VIEWPORT,
        help=f"物理视口 WxH（默认 {DEFAULT_VIEWPORT}）",
    )
    parser.add_argument(
        "--zoom",
        type=int,
        default=100,
        help="浏览器缩放百分比 25-400（默认 100），等效于 CSS 视口缩放 + DPR",
    )
    args = parser.parse_args(argv)
    if not 25 <= args.zoom <= 400:
        parser.error("--zoom 需要 25-400")

    try:
        return asyncio.run(run(args))
    except FixtureError as exc:
        print(f"\n[FIXTURE ERROR] 夹具故障（不是被测契约的失败）: {exc}", file=sys.stderr, flush=True)
        return 2
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr, flush=True)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())



