#!/usr/bin/env python
"""BotHeart 管理面板 UI 行为验证器（CDP）。

启动一套独立夹具：临时数据目录上的 uvicorn 服务 + headless Chrome/Edge，
通过 CDP（项目已有 ``websockets``）执行断言并采样 rAF 帧。

用法::

    .venv/Scripts/python.exe scripts/panel_ui_check.py --suite geometry
    .venv/Scripts/python.exe scripts/panel_ui_check.py --suite all --viewport 960x640 --reduce-motion
    .venv/Scripts/python.exe scripts/panel_ui_check.py --suite narrative --zoom 125
    .venv/Scripts/python.exe scripts/panel_ui_check.py --suite geometry --fresh-data

约定：

* 数据固定写入 ``.tmp/ui-check/data``。``narrative`` 套件与 ``--fresh-data``
  会在启动前只清空该测试数据目录，保证空库基线；其余套件复用已有数据作为证据保留。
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
import math
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from html.parser import HTMLParser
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
ALL_SUITES = ("geometry", "navigation", "accessibility", "narrative", "site")

STATIC_DIR = ROOT / "botheart" / "web" / "static"
INDEX_HTML = STATIC_DIR / "index.html"
APP_JS = STATIC_DIR / "app.js"
NAVIGATION_JS = STATIC_DIR / "navigation.js"
STYLE_CSS = STATIC_DIR / "style.css"
STORY_JS = STATIC_DIR / "story.js"
STORY_ART_JS = STATIC_DIR / "story-art.js"

# Task 5 四屏样本（运行状态 / 测试对话 / 会话 / 记忆库）的文案基线。
FOUR_SCREENS = ("status", "chat", "history", "memories")

# Task 6 全站契约：旧 track/弹簧/幽灵阶段/心电脉冲必须从静态实现中彻底移除。
# 每项是（报告名，正则）；``id="track"`` 与 getElementById 也算残留。
LEGACY_SYMBOLS: tuple[tuple[str, str], ...] = (
    ("#track", r"""#track\b|id\s*=\s*["']track["']|getElementById\(\s*["']track["']"""),
    ("springV", r"\bspringV\b"),
    ("arrive-r", r"\barrive-r\b"),
    ("__pulse", r"\b__pulse\b"),
    ("__storyP", r"\b__storyP\b"),
    ("STOPS", r"\bSTOPS\b"),
    ("MIDS", r"\bMIDS\b"),
)

# 全部屏的 loader 落点：任一锚点显示真实内容（文字/子节点/输入值，且不是占位符）即视为已加载。
SITE_ANCHORS: dict[str, tuple[str, ...]] = {
    "status": ("#statusGrid", "#shState", "#shLine"),
    "sandbox": ("#sandboxRuntime", "#sandboxStatusFeedback"),
    "chat": ("#chatEmpty", "#chatMessages"),
    "history": ("#historyChannels",),
    "tasks": ("#taskStats", "#taskRows", "#taskEmpty"),
    "logs": ("#logContent",),
    "memories": ("#memRows", "#memEmpty"),
    "persons": ("#personList", "#personListState"),
    "reading": ("#readingServiceState", "#readingServiceHint", "#readingCatalogState"),
    "persona": ("#pName", "#pConstitution"),
    "settings": ("#settingsStatus", "#setLlmBaseUrl"),
    "qq": ("#qqBadge", "#napcatProcessStatus", "#qqConnState", "#qqbotBadge", "#qqbotState"),
    "qqadmin": ("#qqReqList", "#qqChatList", "#qqAccountHint"),
    "plugins": ("#pluginList",),
    "guardrails": ("#guardrailState", "#guardrailAudit"),
    "approvals": ("#apprRows", "#apprEmpty"),
}

# 静态解析：``$("#x")`` 选择器、index.html 的 id、TAB_ORDER/TAB_LOADERS 与脚本顺序。
_DOLLAR_SELECTOR_RE = re.compile(r"""\$\(\s*(['"])(#[^'"]+)\1\s*\)""")
_HTML_ID_RE = re.compile(r'\bid="([^"]+)"')
_SECTION_ID_RE = re.compile(r'<section class="panel" id="page-([\w-]+)"')
_TAB_ORDER_RE = re.compile(r"const\s+TAB_ORDER\s*=\s*\[(.*?)\]\s*;", re.S)
_TAB_LOADERS_RE = re.compile(r"const\s+TAB_LOADERS\s*=\s*\{(.*?)\n\}\s*;", re.S)
_JS_STRING_RE = re.compile(r"""["']([\w-]+)["']""")
_GROUND_Y_RE = re.compile(r"var\s+GROUND_Y\s*=\s*([0-9.]+)\s*;")


class _ScriptTagParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[tuple[str, bool]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "script":
            return
        attributes = dict(attrs)
        if src := attributes.get("src"):
            path = urllib.parse.urlsplit(src).path
            self.scripts.append((path.rsplit("/", 1)[-1], "defer" in attributes and "async" not in attributes))


def story_ground_y(default: float = 0.72) -> float:
    """地平线高度取自绘制模块源码：断言与实现只有一个数字，避免各写一份而飘移。"""
    for path in (STORY_ART_JS, STORY_JS):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        found = _GROUND_Y_RE.search(text)
        if found:
            return float(found.group(1))
    return default


async def story_gate(page: "PageSession") -> dict[str, float]:
    """宽/窄判定与断点的唯一入口：断点取自 BHStoryArt.METRICS，宽度取自视口。"""
    return await page.evaluate(
        "(() => { const m = window.BHStoryArt && window.BHStoryArt.METRICS;"
        " const cv = document.getElementById('story');"
        " return { narrow: m ? m.narrow : 0, view: window.innerWidth || 0,"
        " canvas: cv ? cv.clientWidth : 0 }; })()"
    ) or {}


async def story_is_wide(page: "PageSession") -> bool:
    """宽屏 = 视口宽度达到断点（与 story.js 的 frame.viewW 同源，画布比视口宽 48px 不算数）。"""
    gate = await story_gate(page)
    narrow = float(gate.get("narrow") or 0)
    return bool(narrow) and float(gate.get("view") or 0) >= narrow


COPY_NEWS_INITIAL = "基本功能 读取中"
COPY_HISTORY_EMPTY = "还没有会话。第一段对话会从这里开始。"
COPY_MEMORY_EMPTY = "还没有记忆。随着真实对话积累，这里会留下共同的轨迹。"
COPY_READ_FAILED = re.compile(r"^读取失败：\S.*。可稍后重试。$")
COPY_REPLY_FAILED = re.compile(r"^回复未完成：\S.*。输入内容仍可继续修改。$")

# 与 index.html / app.js 的页面清单一致：全部屏，key 即 section#page-<key>
PAGE_KEYS = (
    "status",
    "sandbox",
    "logs",
    "chat",
    "history",
    "tasks",
    "memories",
    "persons",
    "reading",
    "settings",
    "persona",
    "qq",
    "qqadmin",
    "plugins",
    "guardrails",
    "approvals",
)


class FixtureError(RuntimeError):
    """夹具自身故障：服务/浏览器/CDP 不可用，不能当作被测契约的失败。"""


class UiCheckError(RuntimeError):
    """页面行为断言前置条件不满足（例如无法判定当前页）。"""


class _SkipEdge(Exception):
    """窄屏显式 skip：已经登记 skip 记录，不再补 FAIL。"""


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


def reset_test_data() -> None:
    """清空受控测试数据目录，保证空库基线。

    只允许删除 ``.tmp/ui-check/data`` 本身（测试库 + 其 WAL/SHM），
    其它路径一律拒绝——该夹具不得触碰真实数据目录或证据运行目录。
    """
    expected = TMP_ROOT.resolve() / "data"
    target = DATA_DIR.resolve()
    if target != expected or target.parent != TMP_ROOT.resolve():
        raise FixtureError(f"--fresh-data 目标越界，拒绝清理: {target}（期望 {expected}）")
    if target.exists():
        try:
            shutil.rmtree(target)
        except OSError as exc:
            raise FixtureError(f"清理测试数据目录失败 {target}: {exc}") from exc
    target.mkdir(parents=True, exist_ok=True)
    log(f"fresh-data：已清空测试数据目录 {target}")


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


def http_json(
    url: str,
    token: str | None = None,
    timeout: float = 5.0,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 仅本机回环
            raw = response.read().decode("utf-8", "replace")
            try:
                return response.status, json.loads(raw)
            except json.JSONDecodeError:
                return response.status, raw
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
async (key, sampleTransition = false) => {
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
  if (sampleTransition) {
    const sample = window.__uiCheck;
    const onShown = (event) => {
      if (event.detail?.key !== key) return;
      sample.transitionEnded = performance.now();
      sample.stopTransitionProbe();
    };
    sample.stopTransitionProbe = () => document.removeEventListener('bh:pageshown', onShown);
    document.addEventListener('bh:pageshown', onShown);
    sample.transitionEnded = null;
    sample.transitionStarted = performance.now();
  }
  target.click();
  return { ok: true, key, name };
}
"""

_JS_SAMPLER_START = """
(keys) => {
  window.__uiCheck = window.__uiCheck || {};
  const samples = [];
  const stage = document.getElementById('pageStage');
  const measure = (key) => {
    const panel = document.getElementById('page-' + key);
    if (!panel) return null;
    const parent = panel.parentElement;
    const clip = parent && parent.classList.contains('page-clip') ? parent : panel;
    const clipRect = clip.getBoundingClientRect();
    const panelRect = panel.getBoundingClientRect();
    const inner = panel.querySelector('.panel-in');
    const innerStyle = inner ? getComputedStyle(inner) : null;
    let innerX = 0;
    if (innerStyle && innerStyle.transform && innerStyle.transform !== 'none') {
      const match = /matrix\\(([^)]+)\\)/.exec(innerStyle.transform);
      if (match) {
        const values = match[1].split(',').map((v) => Number(v.trim()));
        if (values.length >= 6 && Number.isFinite(values[4])) innerX = values[4];
      }
    }
    return {
      clipW: +clipRect.width.toFixed(2),
      panelW: +panelRect.width.toFixed(2),
      clipLeft: +clipRect.left.toFixed(2),
      visible: clipRect.width > 0.5,
      innerX: +innerX.toFixed(2),
      innerOpacity: innerStyle ? +innerStyle.opacity : null,
      scrollLeft: +(clip.scrollLeft || 0),
      ariaHidden: clip.getAttribute('aria-hidden'),
      inert: clip.hasAttribute('inert'),
    };
  };
  const loop = (t) => {
    try {
      const frame = { t: +t.toFixed(2), pages: {} };
      for (const key of keys) frame.pages[key] = measure(key);
      const veil = document.getElementById('shotVeil');
      frame.shot = {
        active: Boolean(veil && veil.classList.contains('active')),
        u: veil ? Math.min(1, Math.max(0, Number(veil.style.getPropertyValue('--shot-u')) || 0)) : 0,
      };
      samples.push(frame);
      if (window.__uiCheck.sampling) requestAnimationFrame(loop);
    } catch (err) {
      window.__uiCheck.sampling = false;
      window.__uiCheck.error = String((err && err.message) || err);
    }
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
  window.__uiCheck.stopTransitionProbe?.();
  return {
    frames: samples, stageW: window.__uiCheck.stageW || null, error: window.__uiCheck.error || null,
    transitionStarted: window.__uiCheck.transitionStarted ?? null,
    transitionEnded: window.__uiCheck.transitionEnded ?? null,
  };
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

_JS_STORY_STATE = """
(() => {
  const story = window.BHStory;
  if (!story || typeof story.getState !== 'function') return null;
  try { return story.getState(); } catch (err) { return null; }
})()
"""

_JS_STORY_LEGACY = """
(() => ({
  storyP: typeof window.__storyP,
  pulse: typeof window.__pulse,
  themeRGB: typeof window.__themeRGB,
  ghost: (() => { const el = document.getElementById('ghost'); return el ? el.textContent.trim() : null; })(),
  theme: getComputedStyle(document.documentElement).getPropertyValue('--theme').trim(),
}))()
"""

_JS_CANVAS_SIGNATURE = """
(() => {
  const cv = document.getElementById('story');
  if (!cv) return null;
  const ctx = cv.getContext('2d');
  const data = ctx.getImageData(0, 0, cv.width, cv.height).data;
  let hash = 0;
  for (let i = 0; i < data.length; i += 61) hash = (hash + data[i] + data[i + 1] * 3 + data[i + 2] * 7) | 0;
  return hash;
})()
"""

_JS_RING_PROBE_INSTALL = """
(() => {
  window.__ringRadii = [];
  const proto = CanvasRenderingContext2D.prototype;
  if (proto.__botheartRingProbe) return true;
  const original = proto.arc;
  proto.arc = function (x, y, r) {
    const canvas = this.canvas;
    if (canvas && canvas.id === 'story') {
      const h = canvas.clientHeight || 0;
      /* 年轮可以随观察场景移动；契约是半径生成/完成，不是永远固定在 W/2。 */
      if (Math.abs(y - h * 0.57) <= 1.5 && r >= 20 && r <= 400) {
        window.__ringRadii.push({ r: r, t: performance.now() });
      }
    }
    return original.apply(this, arguments);
  };
  proto.__botheartRingProbe = true;
  return true;
})()
"""

_JS_RING_RADII = "(() => window.__ringRadii || [])()"

# 世界落笔探针：按帧统计时间层汇聚线的墨量，帧边界取 draw() 的 clearRect；
# 画面里没有人物，探针只记录抽象构图与时间层，不认任何人物形状。
# 同一探针顺便统计 fillText/strokeText：时间刻痕不得写出虚构年份、日期或计数。
_JS_STORY_PROBE_INSTALL = """
(() => {
  const proto = CanvasRenderingContext2D.prototype;
  window.__bhArcStrokes = window.__bhArcStrokes || [];
  window.__bhProbeFrames = window.__bhProbeFrames || [];
  window.__bhTextDraws = 0;
  if (proto.__botheartStoryProbe) return true;
  /* 汇聚线（drawTimePassage target=1）：一条 beginPath → moveTo → 单个 quadraticCurveTo 的
     横跨大半幅画面的曲线。只记这种形状的落笔墨量，别的图层不会被算进来；
     每帧的相位取“这一帧开始绘制时”的快照（下一帧 clearRect 时结算）。 */
  let passage = [];
  let passageFrame = null;
  const path = { live: false, x0: null, x1: null, quads: 0, others: 0 };
  const beginFrame = () => {
    if (passageFrame !== null) {
      window.__bhProbeFrames.push({ ...passageFrame, passage });
      if (window.__bhProbeFrames.length > 900) window.__bhProbeFrames.splice(0, 300);
    }
    const state = (window.BHStory && window.BHStory.getState && window.BHStory.getState()) || {};
    const time = (state.camera || {}).time || {};
    passageFrame = {
      phase: time.phase == null ? 'missing' : String(time.phase),
      local: Number.isFinite(Number(time.local)) ? Number(time.local) : null,
    };
    passage = [];
    path.live = false;
  };
  const originalClear = proto.clearRect;
  proto.clearRect = function () {
    const canvas = this.canvas;
    if (canvas && canvas.id === 'story') beginFrame();
    return originalClear.apply(this, arguments);
  };
  /* 时间层的落笔指纹：时间环是唯一画“压扁地面弧”的地方（ry≈0.2rx 且起止角固定），
     真实年轮用 arc 画同心圆、机器的投影椭圆 ry/rx 不是 0.2，因此不会误命中。 */
  window.__bhSigPath = false;
  const originalBegin = proto.beginPath;
  proto.beginPath = function () {
    window.__bhSigPath = false;
    path.live = Boolean(this.canvas && this.canvas.id === 'story');
    path.x0 = null;
    path.x1 = null;
    path.quads = 0;
    path.others = 0;
    return originalBegin.apply(this, arguments);
  };
  const originalMoveTo = proto.moveTo;
  proto.moveTo = function (x) {
    if (path.live) {
      if (path.x0 === null) path.x0 = Number(x);
      path.others += 1;
    }
    return originalMoveTo.apply(this, arguments);
  };
  const originalQuad = proto.quadraticCurveTo;
  proto.quadraticCurveTo = function (cx, cy, x) {
    if (path.live) {
      path.quads += 1;
      path.x1 = Number(x);
    }
    return originalQuad.apply(this, arguments);
  };
  const originalLineTo = proto.lineTo;
  proto.lineTo = function () {
    if (path.live) path.others += 1;
    return originalLineTo.apply(this, arguments);
  };
  const originalBezier = proto.bezierCurveTo;
  proto.bezierCurveTo = function () {
    if (path.live) path.others += 1;
    return originalBezier.apply(this, arguments);
  };
  const originalEllipse = proto.ellipse;
  proto.ellipse = function (x, y, rx, ry, rotation, start) {
    if (
      this.canvas && this.canvas.id === 'story'
      && Math.abs(ry - 0.2 * rx) < 0.01
      && Math.abs(Number(start) - Math.PI * 1.04) < 0.01
    ) {
      window.__bhSigPath = true;
      window.__bhSigStyle = String(this.strokeStyle || '');
    }
    return originalEllipse.apply(this, arguments);
  };
  /* 落笔墨量：strokeStyle 在 ellipse 之后才设置，所以在 stroke 时取 alpha——
     这样“收尾是否还有可见墨水”有直接证据，而不是只数形状个数。 */
  const styleDesc = Object.getOwnPropertyDescriptor(proto, 'strokeStyle');
  if (styleDesc && styleDesc.set && !proto.__botheartStyleProbe) {
    Object.defineProperty(proto, 'strokeStyle', {
      configurable: true,
      get() {
        return styleDesc.get.call(this);
      },
      set(value) {
        this.__bhStyle = String(value);
        if (window.__bhSigPath) window.__bhSigAlpha = String(value);
        return styleDesc.set.call(this, value);
      },
    });
    proto.__botheartStyleProbe = true;
  }
  const alphaOfStyle = (raw) => {
    const text = String(raw == null ? '' : raw);
    /* 渐变/图案无法从字符串取 alpha，按不透明处理（时间层只用 rgba 上色）。 */
    if (text.indexOf('rgba(') !== 0) return 1;
    const value = parseFloat(text.slice(text.lastIndexOf(',') + 1));
    return Number.isFinite(value) ? value : 1;
  };
  const originalStroke = proto.stroke;
  proto.stroke = function () {
    if (this.canvas && this.canvas.id === 'story') {
      /* 汇聚线：单条二次曲线、横跨 ≥30% 画布宽、没有别的线段。 */
      if (path.live && path.quads === 1 && path.others === 1 && path.x0 !== null && path.x1 !== null) {
        const m = this.getTransform();
        if (Math.abs((path.x1 - path.x0) * m.a) >= 0.3 * this.canvas.width) {
          passage.push(alphaOfStyle(this.__bhStyle));
        }
      }
      if (window.__bhSigPath) {
        window.__bhArcStrokes.push(alphaOfStyle(window.__bhSigAlpha));
        if (window.__bhArcStrokes.length > 2000) window.__bhArcStrokes.splice(0, 500);
      }
    }
    window.__bhSigPath = false;
    return originalStroke.apply(this, arguments);
  };
  const originalText = proto.fillText;
  proto.fillText = function () {
    if (this.canvas && this.canvas.id === 'story') {
      window.__bhTextDraws = (window.__bhTextDraws || 0) + 1;
    }
    return originalText.apply(this, arguments);
  };
  const originalStrokeText = proto.strokeText;
  proto.strokeText = function () {
    if (this.canvas && this.canvas.id === 'story') {
      window.__bhTextDraws = (window.__bhTextDraws || 0) + 1;
    }
    return originalStrokeText.apply(this, arguments);
  };
  proto.__botheartStoryProbe = true;
  return true;
})()
"""

# 用固定时间戳驱动浏览器的绘制回调。真实导航和转场时长由其他检查覆盖。
_JS_TIME_LAYER_SAMPLE = """
async (payload) => {
  const facts = (payload && payload.facts) || payload || {};
  const negative = String((payload && payload.negative) || '');
  const scene = payload && payload.target === 'session' ? 'session' : 'config';
  const canvas = document.getElementById('story');
  if (!canvas) return { error: '缺少 #story 画布' };
  const ctx = canvas.getContext('2d');
  const proto = CanvasRenderingContext2D.prototype;
  const drain = () => {
    const strokes = window.__bhArcStrokes || [];
    window.__bhArcStrokes = [];
    return strokes;
  };
  const sample = () => {
    const data = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
    const W = canvas.width;
    const H = canvas.height;
    const values = [];
    for (let i = 0; i < data.length; i += 997 * 4) values.push(data[i], data[i + 1], data[i + 2], data[i + 3]);
    /* 地面窄带：时间刻痕/扩张弧/光尘/沉积横纹都落在这一带，比整幅差异更贴近“时间层落笔”。 */
    const band = [];
    const top = Math.max(0, Math.round(H * 0.72) - 4);
    const bottom = Math.min(H - 1, Math.round(H * 0.72) + 16);
    for (let y = top; y <= bottom; y += 2) {
      for (let x = 0; x < W; x += 9) {
        const idx = (y * W + x) * 4;
        band.push(data[idx], data[idx + 1], data[idx + 2], data[idx + 3]);
      }
    }
    const strokes = drain();
    return { pixels: values, band: band, arcs: strokes.length, alphas: strokes };
  };
  const cam = () => (window.BHStory.getState() || {}).camera || {};
  window.BHStory.update(Object.assign({}, facts, { scene: 'status' }));
  const settleBy = performance.now() + 6000;
  while (performance.now() < settleBy) {
    if (!cam().active) break;
    await new Promise((resolve) => setTimeout(resolve, 40));
  }
  await new Promise((resolve) => setTimeout(resolve, 260));
  if (window.__bhProbeFrames) window.__bhProbeFrames.length = 0;
  window.__bhTextDraws = 0;
  window.__bhTimeArcs = 0;
  drain();
  /* 负控（只在测试探针里，不写进任何产品文件）：只吞掉时间层的压扁地面弧，
     证明“落笔/墨量/收尾”三条断言各自真的有鉴别力。 */
  let restore = null;
  if (negative === 'layer') {
    const wrappedEllipse = proto.ellipse;
    proto.ellipse = function (x, y, rx, ry, rotation, start) {
      if (
        this.canvas && this.canvas.id === 'story'
        && Math.abs(ry - 0.2 * rx) < 0.01
        && Math.abs(Number(start) - Math.PI * 1.04) < 0.01
      ) {
        window.__bhSigPath = false;
        return undefined;
      }
      return wrappedEllipse.apply(this, arguments);
    };
    restore = () => {
      proto.ellipse = wrappedEllipse;
    };
  }
  const request = window.requestAnimationFrame;
  const cancel = window.cancelAnimationFrame;
  const nowDescriptor = Object.getOwnPropertyDescriptor(performance, 'now');
  const queued = new Map();
  let frameId = 0;
  let now;
  window.requestAnimationFrame = callback => {
    const id = --frameId;
    queued.set(id, callback);
    return id;
  };
  window.cancelAnimationFrame = id => {
    if (!queued.delete(id)) cancel(id);
  };
  const step = stamp => {
    now = stamp;
    for (const [id, callback] of [...queued]) {
      if (queued.delete(id)) callback(now);
    }
  };
  try {
    // The already scheduled native frame queues its successor here.
    await new Promise(resolve => request(resolve));
    now = performance.now();
    Object.defineProperty(performance, 'now', { configurable: true, value: () => now });
    const before = { cam: cam(), pixels: sample().pixels };
    window.BHStory.update({ scene });
    const rows = [];
    const started = now;
    for (let ms = 25; ms <= 1255; ms += 30) {
      step(started + ms);
      const time = cam().time;
      rows.push({ t: ms, phase: time.phase, p: time.progress, l: time.local, ...sample() });
    }
    step(started + 1440);
    const idleA = { cam: cam(), ...sample() };
    step(started + 1700);
    const idleB = { cam: cam(), ...sample() };
    step(started + 1730); // Finalize the per-frame passage probe for idleB.
    return {
      before, rows, idleA, idleB, negative, target: scene,
      frames: window.__bhProbeFrames.slice(), textDraws: window.__bhTextDraws,
    };
  } finally {
    if (restore) restore();
    if (nowDescriptor) Object.defineProperty(performance, 'now', nowDescriptor);
    else delete performance.now;
    window.requestAnimationFrame = request;
    // Preserve cancellation of frame IDs still held by the page.
    const resumed = new Map();
    const release = id => {
      resumed.delete(id);
      if (!resumed.size) window.cancelAnimationFrame = cancel;
    };
    for (const [id, callback] of queued) {
      resumed.set(id, request(stamp => { release(id); callback(stamp); }));
    }
    window.cancelAnimationFrame = resumed.size ? id => {
      cancel(resumed.get(id) ?? id);
      release(id);
    } : cancel;
  }
}
"""

# 减少动态：跨组必须立刻到终态，且画布不再重绘（时间层不播放动画）。
_JS_REDUCED_TIME_SAMPLE = """
async (facts) => {
  const canvas = document.getElementById('story');
  if (!canvas) return { error: '缺少 #story 画布' };
  const ctx = canvas.getContext('2d');
  const sample = () => {
    const data = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
    const values = [];
    for (let i = 0; i < data.length; i += 997 * 4) values.push(data[i], data[i + 1], data[i + 2], data[i + 3]);
    return values;
  };
  const cam = () => (window.BHStory.getState() || {}).camera || {};
  if (!window.__bhStoryDrawWrapped) {
    window.__bhDrawCount = 0;
    ['clearRect', 'fillRect', 'stroke', 'fill', 'arc', 'ellipse'].forEach((name) => {
      const original = ctx[name];
      if (typeof original !== 'function') return;
      ctx[name] = function () {
        window.__bhDrawCount = (window.__bhDrawCount || 0) + 1;
        return original.apply(ctx, arguments);
      };
    });
    window.__bhStoryDrawWrapped = true;
  }
  /* 偏好切换是异步的：等到画布真正静下来再跨组，否则测到的是上一个还开着的循环。 */
  let quiet = false;
  for (let attempt = 0; attempt < 40 && !quiet; attempt += 1) {
    const before = window.__bhDrawCount;
    await new Promise((resolve) => setTimeout(resolve, 50));
    quiet = (window.__bhDrawCount || 0) === before;
  }
  if (!quiet) return { error: '减少动态切换后画布仍在连续绘制' };
  window.BHStory.update(Object.assign({}, facts, { scene: 'status' }));
  await new Promise((resolve) => setTimeout(resolve, 260));
  const before = { cam: cam(), pixels: sample() };
  window.BHStory.update({ scene: 'config' });
  const immediate = cam();
  const pixelsA = sample();
  window.__bhDrawCount = 0;
  await new Promise((resolve) => setTimeout(resolve, 320));
  const draws = window.__bhDrawCount || 0;
  const after = cam();
  const pixelsB = sample();
  return {
    before: before,
    immediate: immediate,
    after: after,
    draws: draws,
    pixelsA: pixelsA,
    pixelsB: pixelsB,
  };
}
"""


_JS_DELAY_STATUS = """
(() => {
  if (window.__bhDelayStatusFetch) return true;
  window.__bhDelayStatusFetch = true;
  const original = window.fetch;
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    if (url.indexOf('/api/status') >= 0) {
      return new Promise((resolve, reject) => {
        setTimeout(() => { original.call(window, input, init).then(resolve, reject); }, 700);
      });
    }
    return original.call(window, input, init);
  };
  return true;
})()
"""

_JS_DELAY_FACTS = """
(() => {
  if (window.__bhDelayFactsFetch) return true;
  window.__bhDelayFactsFetch = true;
  const original = window.fetch;
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    if (url.indexOf('/api/channels') >= 0 || url.indexOf('/api/persons') >= 0) {
      return new Promise((resolve, reject) => {
        setTimeout(() => { original.call(window, input, init).then(resolve, reject); }, 700);
      });
    }
    return original.call(window, input, init);
  };
  return true;
})()
"""

_JS_STATUS_WITHOUT_MEMORIES = """
(() => {
  if (!window.__bhOriginalFetch) window.__bhOriginalFetch = window.fetch;
  window.fetch = async function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    const response = await window.__bhOriginalFetch.call(this, input, init);
    if (url.indexOf('/api/status') >= 0) {
      const payload = await response.clone().json();
      if (payload && payload.data) delete payload.data.memories;
      return new Response(JSON.stringify(payload), { status: response.status, headers: response.headers });
    }
    return response;
  };
  return true;
})()
"""

_JS_RESTORE_FETCH = """
(() => {
  if (window.__bhOriginalFetch) {
    window.fetch = window.__bhOriginalFetch;
    window.__bhOriginalFetch = null;
  }
  return true;
})()
"""

_JS_REFRESH_STATUS = """
(() => {
  const btn = document.getElementById('btnRefreshStatus');
  if (!btn) return false;
  btn.click();
  return true;
})()
"""

_JS_SEND_CHAT = """
(text) => {
  const input = document.getElementById('chatText');
  const btn = document.getElementById('btnChatSend');
  if (!input || !btn) return { ok: false, reason: '缺少聊天输入控件' };
  input.value = text;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  btn.click();
  return { ok: true };
}
"""

_JS_CHAT_REPLY = """
(() => {
  const bubbles = document.querySelectorAll('#chatMessages .bubble.bot');
  if (!bubbles.length) return '';
  const text = (bubbles[bubbles.length - 1].textContent || '').trim();
  return text && text !== '…' ? text : '';
})()
"""

_JS_CHAT_STATE = """
(() => {
  const input = document.getElementById('chatText');
  const bubbles = Array.from(document.querySelectorAll('#chatMessages .bubble'));
  const bot = bubbles.filter((el) => el.classList.contains('bot'));
  return {
    inputValue: input ? input.value : null,
    inputDisabled: input ? input.disabled : null,
    placeholder: input ? input.placeholder : null,
    bubbles: bubbles.length,
    userTexts: bubbles.filter((el) => el.classList.contains('user')).map((el) => (el.textContent || '').trim()),
    lastBot: bot.length ? (bot[bot.length - 1].textContent || '').trim() : '',
  };
})()
"""

# 四屏读取失败注入：只让指定 URL 片段 reject，模拟网络级读取失败。
_JS_FAIL_READS = """
(patterns) => {
  if (!window.__bhOriginalFetch) window.__bhOriginalFetch = window.fetch;
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    if (patterns.some((p) => url.indexOf(p) >= 0)) {
      return Promise.reject(new TypeError('Failed to fetch'));
    }
    return window.__bhOriginalFetch.call(window, input, init);
  };
  return true;
}
"""

_JS_SANDBOX_BEHAVIOR = """
async () => {
  const original = window.fetch, writes = [];
  const settings = { sandbox_backend: 'docker',
    sandbox_exec_timeout: 120, llm_chat_model: 'untouched-model' };
  let failStatus = false, failSettings = false;
  const response = (body, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  });
  const text = id => document.getElementById(id).textContent;
  const waitForIdle = async () => {
    const deadline = performance.now() + 5000;
    while (document.getElementById('btnSandboxRefresh').disabled) {
      if (performance.now() >= deadline) throw new Error('沙盒按钮行为等待超时');
      await new Promise(resolve => setTimeout(resolve, 20));
    }
  };
  window.fetch = async (input, init = {}) => {
    const url = typeof input === 'string' ? input : input.url;
    const method = (init.method || 'GET').toUpperCase();
    if (method !== 'GET') {
      const body = JSON.parse(init.body); writes.push({ url, method, body });
      if (url === '/api/settings' && method === 'PUT') {
        Object.assign(settings, body); return response(settings);
      }
      return response({ detail: '检查禁止其他写请求' }, 400);
    }
    if (url === '/api/status') return failStatus ? response({ detail: '运行状态检查失败' }, 503)
      : response({ services: { sandbox: { enabled: true, available: true,
        backend: 'ui-sandbox-backend', usage: { calls: 8, errors: 2 } } } });
    if (url === '/api/settings') return failSettings ? response({ detail: '沙盒配置检查失败' }, 503) : response(settings);
    return original.call(window, input, init);
  };
  const unrelated = document.getElementById('setLlmChatModel'), oldModel = unrelated.value;
  try {
    await waitForIdle();
    await loadSandbox();
    const ready = text('sandboxRuntime').includes('ui-sandbox-backend') && text('sandboxRuntime').includes('75%');
    unrelated.value = 'unsaved-other-setting';
    document.getElementById('setSandboxBackend').value = 'gvisor';
    document.getElementById('setSandboxExecTimeout').value = '321';
    document.getElementById('btnSandboxSave').click();
    await waitForIdle();
    const expected = { sandbox_backend: 'gvisor', sandbox_exec_timeout: 321 };
    const saved = writes.length === 1 && writes[0].url === '/api/settings' && writes[0].method === 'PUT'
      && JSON.stringify(Object.keys(writes[0].body).sort()) === JSON.stringify(Object.keys(expected).sort())
      && Object.entries(expected).every(([key, value]) => writes[0].body[key] === value)
      && settings.llm_chat_model === 'untouched-model' && unrelated.value === 'unsaved-other-setting'
      && text('sandboxSettingsFeedback').includes('已保存');
    failStatus = true;
    document.getElementById('btnSandboxRefresh').click(); await waitForIdle();
    const statusFailed = ready && text('sandboxStatusFeedback').includes('读取失败')
      && text('sandboxRuntime').includes('未知') && !text('sandboxRuntime').includes('ui-sandbox-backend')
      && !text('sandboxRuntime').includes('75%') && !document.getElementById('btnSandboxSave').disabled;
    failStatus = false; failSettings = true;
    document.getElementById('btnSandboxRefresh').click(); await waitForIdle();
    const independent = text('sandboxSettingsFeedback').includes('读取失败')
      && text('sandboxStatusFeedback').includes('已更新') && text('sandboxRuntime').includes('ui-sandbox-backend')
      && text('sandboxRuntime').includes('75%') && document.getElementById('btnSandboxSave').disabled;
    return { saved, statusFailed, independent, writes };
  } finally {
    unrelated.value = oldModel;
    window.fetch = original;
    await loadSandbox();
  }
}
"""

# 真实按钮与 DOM 场景，拦截写请求以避免修改被检查的实例。
_JS_GUARDRAIL_BEHAVIOR = """
async () => {
  const original = window.fetch, calls = [];
  let rejectPrice = false, rejectResume = false, missingGuardrails = false, rejectSettings = false, rejectPro = false, rejectCost = false;
  const snapshot = { paused: true, incident: { id: 'ui-incident', cost_cny: '1.01', basis: 'calculated', reason: 'over_threshold', model: 'ui-model', created_at: '2026-10-27T00:00:00Z' },
    threshold_cny: '1.00', currency: 'CNY', cost_enabled: true, block_pro: true, prices: [], incidents: [] };
  const response = (value, status = 200) => new Response(JSON.stringify(value), {
    status, headers: { 'Content-Type': 'application/json' },
  });
  window.fetch = async (input, init = {}) => {
    const url = typeof input === 'string' ? input : input.url;
    if (url === '/api/status') {
      const res = await original.call(window, input, init);
      return response(Object.assign(await res.json(), { guardrails: snapshot }));
    }
    if (url === '/api/guardrails') return missingGuardrails ? response({ detail: 'Not Found' }, 404) : response(snapshot);
    if (url === '/api/guardrails/cost') {
      const body = JSON.parse(init.body); calls.push({ url, body });
      if (rejectCost) return response({ detail: '费用开关保存失败' }, 503);
      snapshot.cost_enabled = body.enabled;
      return response(snapshot);
    }
    if (url === '/api/settings' && init.method === 'PUT') {
      const body = JSON.parse(init.body); calls.push({ url, body });
      if (rejectPro) return response({ detail: '禁令保存失败' }, 503);
      snapshot.block_pro = body.llm_block_pro;
      return response({ ok: true });
    }
    if (url === '/api/settings') return rejectSettings ? response({ detail: '配置读取失败' }, 503) : response({ llm_block_pro: snapshot.block_pro });
    if (url === '/api/guardrails/prices') {
      const body = JSON.parse(init.body); calls.push({ url, body });
      if (rejectPrice) return response({ detail: '供应商价格重复' }, 400);
      snapshot.prices = body.prices;
      return response({ ok: true });
    }
    if (url === '/api/guardrails/resume') {
      const body = JSON.parse(init.body); calls.push({ url, body });
      if (rejectResume) return response({ detail: '事故编号已过时' }, 409);
      snapshot.incidents.push(Object.assign({}, snapshot.incident, { resume_note: body.note, resumed_by: 'web-admin', resumed_at: '2026-10-27T01:00:00Z' }));
      snapshot.paused = false; snapshot.incident = null;
      return response({ ok: true });
    }
    return original.call(window, input, init);
  };
  const el = (id) => document.getElementById(id);
  const click = async (id) => {
    el(id).click();
    for (let i = 0; i < 100 && el(id).disabled; i++) await new Promise((r) => setTimeout(r, 10));
  };
  const feedback = () => el('guardrailFeedback').textContent;
  try {
    await loadGuardrails(); await loadStatus();
    const paused = !el('guardrailBanner').classList.contains('hidden')
      && el('guardrailBanner').textContent === '对外 API 已暂停，请到禁令页处理'
      && el('guardrailIncident').textContent.includes('1.01');
    el('guardrailPrices').closest('details').open = true;
    el('guardrailPrices').value = '{'; await click('btnGuardrailPricesSave');
    const invalid = calls.length === 0 && feedback().includes('无法解析');
    el('guardrailPrices').value = '[]'; rejectPrice = true; await click('btnGuardrailPricesSave');
    const rejected = feedback().includes('供应商价格重复');
    rejectPrice = false; await click('btnGuardrailPricesSave');
    const saved = feedback().includes('价格已保存') && calls.at(-1).body.prices.length === 0;
    await click('guardrailBlockPro');
    const proSaved = JSON.stringify(calls.at(-1).body) === '{"llm_block_pro":false}'
      && !el('guardrailBlockPro').checked && el('guardrailProState').textContent === '已关闭';
    rejectPro = true; await click('guardrailBlockPro'); rejectPro = false;
    const pro = proSaved && !el('guardrailBlockPro').checked
      && el('guardrailProState').textContent === '已关闭' && feedback().includes('禁令保存失败');
    const before = calls.length;
    el('guardrailResumeNote').value = '   '; el('btnGuardrailResume').click();
    const blank = calls.length === before && feedback().includes('填写恢复说明');
    el('guardrailResumeNote').value = '已核查费用'; rejectResume = true; await click('btnGuardrailResume');
    const stale = feedback().includes('事故编号已过时') && !el('guardrailBanner').classList.contains('hidden');
    rejectResume = false; await click('btnGuardrailResume');
    const last = calls.at(-1);
    const resumed = last.url === '/api/guardrails/resume' && last.body.incident_id === 'ui-incident'
      && last.body.note === '已核查费用' && el('guardrailBanner').classList.contains('hidden')
      && el('guardrailAudit').textContent.includes('已核查费用') && el('btnGuardrailResume').disabled
      && feedback().includes('不会重放') && !el('guardrailBlockPro').checked && calls.length === before + 2;
    await click('guardrailCostEnabled');
    const costOff = !el('guardrailCostEnabled').checked && el('guardrailState').textContent === '已关闭'
      && !el('guardrailBlockPro').checked && calls.at(-1).body.enabled === false;
    rejectCost = true; await click('guardrailCostEnabled'); rejectCost = false;
    const costRollback = !el('guardrailCostEnabled').checked && feedback().includes('费用开关保存失败');
    await click('guardrailCostEnabled');
    const cost = costOff && costRollback && el('guardrailCostEnabled').checked
      && el('guardrailState').textContent === '未配置价格';
    missingGuardrails = true; snapshot.block_pro = true;
    await loadGuardrails();
    const missingCostState = el('guardrailState').textContent === '读取失败'
      && el('guardrailReadError').textContent === '服务器尚未启用禁令系统'
      && el('guardrailBanner').textContent === '服务器尚未启用禁令系统'
      && !el('guardrailBanner').classList.contains('hidden')
      && el('guardrailPrices').disabled && el('btnGuardrailPricesSave').disabled
      && el('guardrailProState').textContent === '已启用'
      && el('guardrailBlockPro').checked && !el('guardrailBlockPro').disabled;
    const beforeIndependentPro = calls.length;
    await click('guardrailBlockPro');
    const independentPro = missingCostState && calls.length === beforeIndependentPro + 1
      && calls.at(-1).url === '/api/settings'
      && JSON.stringify(calls.at(-1).body) === '{"llm_block_pro":false}'
      && feedback().includes('pro 禁令已保存') && el('guardrailProState').textContent === '已关闭'
      && el('guardrailState').textContent === '读取失败';
    missingGuardrails = false; rejectSettings = true;
    snapshot.prices = [{ provider: 'https://provider.example/v1', model: 'ui-model', operation: 'chat' }];
    await loadGuardrails();
    const beforeUnknownPro = calls.length;
    el('guardrailBlockPro').click();
    const independentCost = el('guardrailProState').textContent === '读取失败'
      && el('guardrailProError').textContent.includes('配置读取失败')
      && !el('guardrailProError').classList.contains('hidden')
      && el('guardrailBlockPro').indeterminate && el('guardrailBlockPro').disabled
      && calls.length === beforeUnknownPro
      && el('guardrailState').textContent === '运行中'
      && !el('guardrailPrices').disabled && !el('btnGuardrailPricesSave').disabled
      && el('guardrailBanner').classList.contains('hidden');
    return { paused, invalid, rejected, saved, pro, cost, blank, stale, resumed, independentPro, independentCost };
  } finally {
    window.fetch = original; await loadGuardrails(); await loadStatus();
  }
}
"""

# 顶部运行指标夹具：全部服务正常、2 个插件开启、1.5k Token、2 条 ERROR、模型 90%、沙盒 75%/8 次。
_JS_RUNTIME_METRICS_FIXTURE = """
() => {
  if (!window.__bhOriginalFetch) window.__bhOriginalFetch = window.fetch;
  window.fetch = async function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    if (url.indexOf('/api/plugins') >= 0) {
      return new Response(JSON.stringify([
        { name: 'a', enabled: true }, { name: 'b', enabled: true }, { name: 'c', enabled: false },
      ]), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    if (url.indexOf('/api/logs') >= 0) {
      return new Response(JSON.stringify({ lines: 'ERROR 磁盘写入失败\\nWARN 模型响应慢\\nERROR 插件加载失败' }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }
    const response = await window.__bhOriginalFetch.call(this, input, init);
    if (url.indexOf('/api/status') >= 0) {
      const payload = await response.clone().json();
      const services = payload.services || {};
      if (services.llm) {
        services.llm.mock = false;
        services.llm.usage = { m: { prompt: 1000, completion: 500, calls: 9, errors: 1 } };
      }
      if (services.napcat) services.napcat.connected = true;
      if (services.qdrant) services.qdrant.available = true;
      if (services.sandbox) {
        services.sandbox.enabled = true;
        services.sandbox.available = true;
        services.sandbox.usage = { calls: 8, errors: 2 };
      }
      payload.services = services;
      return new Response(JSON.stringify(payload), { status: response.status, headers: response.headers });
    }
    return response;
  };
  return true;
}
"""

# 首屏注入：会话列表要么返回 JSON null，要么直接抛网络错误。
_JS_INIT_CHANNELS_BROKEN = """
(() => {
  const mode = %s;
  const orig = window.fetch;
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    if (url.indexOf('/api/channels') === 0) {
      if (mode === 'null') {
        return Promise.resolve(
          new Response('null', { status: 200, headers: { 'Content-Type': 'application/json' } })
        );
      }
      return Promise.reject(new TypeError('Failed to fetch'));
    }
    return orig.call(this, input, init);
  };
})();
"""

# 服务端返回的初始文档文案（首屏静态基线，不受脚本异步替换竞态影响）。
_JS_INITIAL_DOC_COPY = """
async () => {
  const res = await fetch('/', { cache: 'no-store' });
  const html = await res.text();
  const doc = new DOMParser().parseFromString(html, 'text/html');
  const text = (sel) => {
    const el = doc.querySelector(sel);
    return el ? (el.textContent || '').trim() : null;
  };
  const historyChannels = doc.querySelector('#historyChannels');
  const memRows = doc.querySelector('#memRows');
  return {
    news: text('#metricBasic'),
    memEmpty: text('#memEmpty .se-main'),
    memNext: text('#memEmpty .se-next'),
    chatEmpty: text('#chatEmpty .se-next'),
    historyInitial: historyChannels ? (historyChannels.textContent || '').trim() : null,
    memoryInitial: memRows ? (memRows.textContent || '').trim() : null,
  };
}
"""

# 当前可见屏的文案与容器状态。
_JS_SCREEN_TEXT = """
(() => {
  const visible = Array.from(document.querySelectorAll('section.panel')).filter((panel) => {
    const parent = panel.parentElement;
    const clip = parent && parent.classList.contains('page-clip') ? parent : panel;
    return clip.getBoundingClientRect().width > 1;
  });
  const panel = visible[0];
  if (!panel) return null;
  const key = (panel.id || '').replace(/^page-/, '');
  const nodes = {
    shState: '#shState',
    shLine: '#shLine',
    historyChannels: '#historyChannels',
    historyMessages: '#historyMessages',
    memRows: '#memRows',
    memEmpty: '#memEmpty',
    memEmptyMain: '#memEmpty .se-main',
    memEmptyNext: '#memEmpty .se-next',
  };
  const out = { key: key, texts: {} };
  for (const name in nodes) {
    const el = panel.querySelector(nodes[name]);
    if (!el) continue;
    const rect = el.getBoundingClientRect();
    out.texts[name] = {
      text: (el.textContent || '').trim().replace(/\\s+/g, ' '),
      visible: rect.width > 0 && rect.height > 1,
    };
  }
  return out;
})()
"""

# 世界层探针：地平线是画布上真实画出来的一条线，取像素判断它落在哪一行。
_JS_WORLD_HORIZON = """
(() => {
  const cv = document.querySelector('#story');
  if (!cv || !cv.getContext) return null;
  const g = cv.getContext('2d');
  const dpr = cv.width / Math.max(1, cv.clientWidth);
  const cssH = cv.clientHeight;
  const rowAt = (y) => Math.min(cv.height - 1, Math.max(0, Math.round(y * dpr)));
  const scan = (y) => {
    const data = g.getImageData(0, y, cv.width, 1).data;
    let count = 0, left = -1, right = -1, sum = 0;
    for (let x = 0; x < cv.width; x++) {
      const a = data[x * 4 + 3];
      sum += a;
      if (a > 6) { count++; if (left < 0) left = x; right = x; }
    }
    return { count: count, left: left, right: right, sum: sum };
  };
  const y0 = Math.round(cssH * 0.72);
  let best = { count: 0, left: -1, right: -1, y: rowAt(y0) };
  try {
    /* 天空与地面整幅都有底色，靠“覆盖数”无法定位那条线；改用整行 alpha 总量找最实的一行。 */
    for (const y of [y0 - 1, y0, y0 + 1]) {
      const hit = scan(rowAt(y));
      if (!hit.count) continue;
      if (!best.count || hit.sum > best.sum) {
        best = { count: hit.count, left: hit.left, right: hit.right, sum: hit.sum, y: rowAt(y) };
      }
    }
  } catch (e) {
    return { error: String((e && e.message) || e) };
  }
  let bottom = 0;
  try { bottom = scan(rowAt(cssH * 0.94)).count; } catch (e) { bottom = -1; }
  return {
    w: cv.width, h: cv.height, dpr: +dpr.toFixed(2), cssH: cssH,
    y: best.y, cssY: +(best.y / dpr).toFixed(1),
    count: best.count, ratio: +(best.count / Math.max(1, cv.width)).toFixed(3),
    span: best.right - best.left, bottomCount: bottom,
  };
})()
"""

# 段内事实探针：按视觉带/回应/连接/核心/年轮节点/服务器区域取真实画布像素，
# 证明“画出来的东西”随段位与真实事实变化，而不是只读状态字段。
# 所有锚点与断点都来自 BHStoryArt.METRICS，测试不再自带一套可漂移的数字。
# 画面里没有任何人物：只有机器、数据与三个抽象标记（回应 / 连接 / 核心）。
# hole 用来挖掉服务器剪影：大画布下抽象标记框会与服务器框相交，服务器是常驻背景，
# 不挖掉就会把“空事实”误判成“画了标记”。
_JS_REGION_MEASURE = """(() => {
  const cv = document.querySelector('#story');
  if (!cv || !cv.getContext) return null;
  const m = window.BHStoryArt && window.BHStoryArt.METRICS;
  if (!m) return { error: 'BHStoryArt.METRICS 缺失' };
  const g = cv.getContext('2d');
  const dpr = cv.width / Math.max(1, cv.clientWidth);
  const W = cv.clientWidth, H = cv.clientHeight;
  if (!(W > 1 && H > 1)) return null;
  const box = (x0, y0, x1, y1, hole) => {
    const px = Math.max(0, Math.round(x0 * dpr));
    const py = Math.max(0, Math.round(y0 * dpr));
    const w = Math.min(cv.width - px, Math.max(1, Math.round((x1 - x0) * dpr)));
    const h = Math.min(cv.height - py, Math.max(1, Math.round((y1 - y0) * dpr)));
    let dim = 0, solid = 0, warm = 0, cool = 0, gold = 0, opaque = 0, hot90 = 0, hot110 = 0, hot130 = 0, peak = 0;
    let data;
    try { data = g.getImageData(px, py, w, h).data; } catch (e) { return null; }
    const holeRect = hole
      ? [
        Math.max(0, Math.round(hole.x0 * dpr)), Math.max(0, Math.round(hole.y0 * dpr)),
        Math.min(cv.width, Math.round(hole.x1 * dpr)), Math.min(cv.height, Math.round(hole.y1 * dpr)),
      ]
      : null;
    for (let y = 0; y < h; y++) {
      const cy = py + y;
      for (let x = 0; x < w; x++) {
        const cx = px + x;
        if (holeRect && cx >= holeRect[0] && cx < holeRect[2] && cy >= holeRect[1] && cy < holeRect[3]) continue;
        const i = (y * w + x) * 4;
        const a = data[i + 3];
        if (a >= 80) dim++;
        if (a >= 100) solid++;
        if (a >= 180) opaque++;
        if (a >= 90) hot90++;
        if (a >= 110) hot110++;
        if (a >= 130) hot130++;
        if (a > peak) peak = a;
        if (a >= 120 && data[i] > 170 && data[i + 1] > 120 && data[i + 2] < 190) warm++;
        if (a >= 120 && data[i + 2] > 170 && data[i + 2] > data[i] + 60) cool++;
        /* 金核 rgb(255,215,135) 与暖点 rgb(255,150,96) 靠绿通道分开：
           绿 ≥185 才是金核，所以“04 段有没有金核”不必再被页面暖点污染。 */
        if (a >= 150 && data[i] > 210 && data[i + 1] > 185 && data[i + 2] < 185) gold++;
      }
    }
    return {
      dim: dim, solid: solid, warm: warm, cool: cool, gold: gold, opaque: opaque, pixels: w * h,
      hot90: hot90, hot110: hot110, hot130: hot130, peak: peak,
    };
  };
  /* 细线（日期刻度 alpha≈0.24）到不了任何阈值；按行隔行、列隔三取样返回原始像素做逐点比较。 */
  const strip = (x0, y0, x1, y1) => {
    const px = Math.max(0, Math.round(x0 * dpr));
    const py = Math.max(0, Math.round(y0 * dpr));
    const w = Math.min(cv.width - px, Math.max(1, Math.round((x1 - x0) * dpr)));
    const h = Math.min(cv.height - py, Math.max(1, Math.round((y1 - y0) * dpr)));
    let data;
    try { data = g.getImageData(px, py, w, h).data; } catch (e) { return null; }
    const out = [];
    for (let y = 0; y < h; y += 2) {
      for (let x = 0; x < w; x += 3) {
        const i = (y * w + x) * 4;
        out.push(data[i], data[i + 1], data[i + 2], data[i + 3]);
      }
    }
    return out;
  };
  const feet = H * m.groundY;
  const rect = (r, dflt) => {
    const x0 = Number(r && r.x0), y0 = Number(r && r.y0), x1 = Number(r && r.x1), y1 = Number(r && r.y1);
    if ([x0, y0, x1, y1].every((v) => Number.isFinite(v)) && x1 > x0 && y1 > y0) {
      return { x0: x0, y0: y0, x1: x1, y1: y1 };
    }
    return dflt;
  };
  const cx = Number(m.ringCx || 0.52) * W;
  const cy = Number(m.ringCy || 0.57) * H;
  const srv = m.server || {};
  const sRight = Number(srv.rightInset || 0) || 234;
  const sW = Number(srv.width || 0) || 58;
  const sH = Number(srv.height || 0) || H * 0.3;
  const serverHole = { x0: W - sRight - sW, y0: feet - sH - 2, x1: W - sRight + 2, y1: H };
  const response = rect(m.response, { x0: W - 240, y0: H * 0.28, x1: W - 20, y1: H * 0.5 });
  const link = rect(m.link, { x0: W - 340, y0: H * 0.53, x1: W - 40, y1: H * 0.66 });
  const core = rect(m.core, { x0: W - 200, y0: H * 0.46, x1: W - 100, y1: H * 0.58 });
  return {
    W: W,
    H: H,
    band: box(W - 240, H * 0.12, W - 2, feet - 2),
    /* 02 回应：蓝点为主、暖点弱，一圈轨道弧刚刚成形，只在宽屏出现。 */
    response: box(response.x0, response.y0, response.x1, response.y1, serverHole),
    /* 03 连接：红蓝两点沿椭圆轨道互绕，陪伴事实成立后由一条细线相连（不锚身体）。 */
    link: box(link.x0, link.y0, link.x1, link.y1, serverHole),
    /* 04 核心：视觉带中央的稳定核心。 */
    core: box(core.x0, core.y0, core.x1, core.y1, serverHole),
    ring: box(cx - 170, cy - 180, cx + 170, cy - 6),
    server: box(W - sRight - sW, feet - sH, W - sRight, feet + 2),
    /* 活动数据带：地平线下方、服务器左侧；不含服务器，只可能有数据路径与浮动点。 */
    activity: box(W * 0.04, H * 0.58, W - 330, H * 0.71),
    /* 02 点云：回应中心四周，只留尚未成形的点。 */
    cloud: box(response.x0, response.y0, response.x1, response.y1),
    /* 窄屏缩略轨道所在的顶部留白：抽掉世界层后应当干净，缩略构图只占右侧。 */
    topLeft: box(0, H * 0.12, Math.max(1, W - 320), H * 0.28),
    mini: {
      cx: m.mini.cx, cy: m.mini.cy, ax: m.mini.ax, ay: m.mini.ay, dot: m.mini.dot,
      x0: m.mini.x0, y0: m.mini.y0, x1: m.mini.x1, y1: m.mini.y1,
    },
    linkBox: link,
    responseBox: response,
    coreBox: core,
    ticks: strip(0, feet + 9, W, feet + 24),
  };
})()"""

_JS_UPDATE_REGIONS = (
    """async (patch, scene, settle, pageKey) => {
  /* pageKey 是 全部屏页面光点层的页键：换页只换运动路径，不换槽位。 */
  const next = Object.assign({}, patch, { scene: scene });
  if (pageKey) next.page = pageKey;
  window.BHStory.update(next);
  /* 换景要走 1200ms 世界轴：采样前等摄影机停稳，不在转场中途取像素。 */
  const deadline = performance.now() + 5000;
  while (performance.now() < deadline) {
    const cam = (window.BHStory.getState() || {}).camera || {};
    if (!cam.active) break;
    await new Promise((resolve) => setTimeout(resolve, 40));
  }
  await new Promise((resolve) => setTimeout(resolve, settle));
  return """
    + _JS_REGION_MEASURE
    + """;
}"""
)

# 活动数据探针：只认三种“有事实才该出现”的落笔——
#   中景世界数据路径（beginPath + 上百个 lineTo 的连续折线，drawFar 的山脊只有约 50 段），
#   中景浮动点（r≈1.8、alpha=0.5 的实心圆）与 02 汇聚点云（r≈1.4、alpha=0.3），
#   02 汇聚弧线（单条 bezier、横向跨度 ≤20% 画布；01 出站线跨度 >50%）。
# 每条路径的计数发生在 stroke/fill 时，beginPath 清零，所以一次 update 只结算当帧真实落笔。
_JS_ACTIVITY_PROBE_INSTALL = """
(() => {
  const proto = CanvasRenderingContext2D.prototype;
  window.__bhActivity = {
    midPath: 0, midDots: 0, birthArcs: 0, birthCloud: 0, pageWire: 0, coreRadii: [],
  };
  if (proto.__botheartActivityProbe) return true;
  let live = false, lines = 0, quads = 0, beziers = 0, arcR = -1, x0 = null, x1 = null;
  const begin = (ctx) => {
    live = Boolean(ctx.canvas && ctx.canvas.id === 'story');
    lines = 0; quads = 0; beziers = 0; arcR = -1; x0 = null; x1 = null;
  };
  const alphaOf = (raw) => {
    const text = String(raw == null ? '' : raw);
    if (text.indexOf('rgba(') !== 0) return 1;
    const value = parseFloat(text.slice(text.lastIndexOf(',') + 1));
    return Number.isFinite(value) ? value : 1;
  };
  const originalBegin = proto.beginPath;
  proto.beginPath = function () { begin(this); return originalBegin.apply(this, arguments); };
  const originalMove = proto.moveTo;
  proto.moveTo = function (x) {
    if (live && x0 === null) x0 = Number(x);
    return originalMove.apply(this, arguments);
  };
  const originalLine = proto.lineTo;
  proto.lineTo = function (x) {
    if (live) { lines += 1; x1 = Number(x); }
    return originalLine.apply(this, arguments);
  };
  const originalQuad = proto.quadraticCurveTo;
  proto.quadraticCurveTo = function (cx, cy, x) {
    if (live) { quads += 1; x1 = Number(x); }
    return originalQuad.apply(this, arguments);
  };
  const originalBezier = proto.bezierCurveTo;
  proto.bezierCurveTo = function (c1x, c1y, c2x, c2y, x) {
    if (live) { beziers += 1; x1 = Number(x); }
    return originalBezier.apply(this, arguments);
  };
  const originalArc = proto.arc;
  proto.arc = function (x, y, r) {
    if (live) {
      arcR = Number(r);
      /* 04 的核心整体 translate 到视觉带中央后再画：外环与核心点的圆心都是本地 (0,0)。
         只收这些半径，供“核心不随时间脉动”取证。 */
      if (Number(x) === 0 && Number(y) === 0 && arcR > 0) {
        window.__bhActivity.coreRadii.push(+arcR.toFixed(3));
      }
    }
    return originalArc.apply(this, arguments);
  };
  const originalFill = proto.fill;
  proto.fill = function () {
    if (live && arcR >= 0) {
      const alpha = alphaOf(this.fillStyle);
      if (arcR >= 1.75 && arcR <= 1.85 && alpha >= 0.45) window.__bhActivity.midDots += 1;
      else if (arcR >= 1.35 && arcR <= 1.45 && alpha >= 0.2 && alpha <= 0.4) window.__bhActivity.birthCloud += 1;
    }
    return originalFill.apply(this, arguments);
  };
  const originalStroke = proto.stroke;
  proto.stroke = function () {
    if (live) {
      const scale = this.getTransform().a;
      if (lines === 1 && quads === 0 && beziers === 0 && arcR < 0
          && typeof this.strokeStyle === 'object') {
        /* 页面光点之间那条蓝→暖渐变细线：生产里唯一“渐变描边 + 单条 M→L”的落笔。 */
        window.__bhActivity.pageWire += 1;
      } else if (lines >= 100 && quads === 0) {
        window.__bhActivity.midPath += 1;
      } else if (
        beziers === 1 && lines === 0 && quads === 0
        && x0 !== null && x1 !== null
        && Math.abs(x1 - x0) * scale <= 0.2 * this.canvas.width
      ) {
        window.__bhActivity.birthArcs += 1;
      }
    }
    return originalStroke.apply(this, arguments);
  };
  proto.__botheartActivityProbe = true;
  return true;
})()
"""

# 一次换景同时取回“活动落笔计数 + 分区像素”，两者必须同时为零/同时出现。
_JS_UPDATE_ACTIVITY = (
    """async (patch, scene, settle, pageKey) => {
  window.__bhActivity = {
    midPath: 0, midDots: 0, birthArcs: 0, birthCloud: 0, pageWire: 0, coreRadii: [],
  };
  const next = Object.assign({}, patch, { scene: scene });
  if (pageKey) next.page = pageKey;
  window.BHStory.update(next);
  const deadline = performance.now() + 5000;
  while (performance.now() < deadline) {
    const cam = (window.BHStory.getState() || {}).camera || {};
    if (!cam.active) break;
    await new Promise((resolve) => setTimeout(resolve, 40));
  }
  await new Promise((resolve) => setTimeout(resolve, settle));
  return { counts: {
    midPath: window.__bhActivity.midPath,
    midDots: window.__bhActivity.midDots,
    birthArcs: window.__bhActivity.birthArcs,
    birthCloud: window.__bhActivity.birthCloud,
    pageWire: window.__bhActivity.pageWire
  }, regions: """
    + _JS_REGION_MEASURE
    + """ };
}"""
)

# 全部屏页面光点层：每一屏都有一对红蓝点，按页键各走各的路径。
# 逐页切页后从 METRICS.page 取生产真实的落点，隔一小段再取一次，位移就证明“这一屏真的在动”。
_JS_PAGE_ORBIT_PROBE = """
async (payload) => {
  const p = payload || {};
  const art = window.BHStoryArt;
  const m = art && art.METRICS;
  if (!m || !m.pages || !m.page) return { error: '缺少 METRICS.pages/page' };
  const keys = (m.pages.keys || []).slice();
  /* 先自证画布循环是否真的在跑：减少动态/后台标签页都会让 rAF 停下，
     此时页面光点只能停在固定构型，位移断言会误报。 */
  const live = await new Promise((resolve) => {
    let frames = 0;
    const timer = setTimeout(() => resolve({ frames: frames, live: false }), 800);
    const step = () => {
      frames += 1;
      if (frames >= 3) { clearTimeout(timer); resolve({ frames: frames, live: true }); }
      else requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  });
  const reduced = window.matchMedia
    ? window.matchMedia('(prefers-reduced-motion: reduce)').matches
    : null;
  const scene = p.scene || 'memory';
  const settle = Number(p.settle) || 240;
  const step = Number(p.step) || 320;
  const samples = Number(p.samples) || 2;
  const levelOfNow = () => Number((window.BHStory.getState() || {}).level);
  /* 应用 facts 之前页面残留的层级：只作对照写进报文——一旦哪天 facts 又被漏掉，
     读回的 level 就等于这个残留值，而对不上 Python 侧独立算出的期望层级。 */
  const priorLevel = levelOfNow();
  /* 事实必须先落地：payload 的 facts 决定这一轮采到的到底是哪一层（level 4 还是 level 6），
     逐页只换 page，绝不在这里重新推一套事实，否则“level 6 的 {len(PAGE_KEYS)} 屏”会静默沿用上一轮残留状态。 */
  window.BHStory.update(Object.assign({}, p.facts || {}, { scene: scene }));
  const level = levelOfNow();
  const rows = [];
  for (const key of keys) {
    window.BHStory.update({ page: key });
    await new Promise((r) => setTimeout(r, settle));
    const first = Object.assign({}, m.page);
    let movedBlue = 0, movedWarm = 0;
    for (let i = 0; i < samples; i++) {
      await new Promise((r) => setTimeout(r, step));
      movedBlue = Math.max(movedBlue, Math.hypot(m.page.blueX - first.blueX, m.page.blueY - first.blueY));
      movedWarm = Math.max(movedWarm, Math.hypot(m.page.warmX - first.warmX, m.page.warmY - first.warmY));
    }
    rows.push({
      key: key, kind: first.kind, ax: first.ax, ay: first.ay,
      dot: first.dot, halo: first.halo, width: first.width,
      box: [first.x0, first.y0, first.x1, first.y1],
      blue: [first.blueX, first.blueY], warm: [first.warmX, first.warmY],
      movedBlue: movedBlue, movedWarm: movedWarm, level: levelOfNow(),
    });
  }
  /* 负控：把“机器未就绪、没有人”推一遍，层级必须掉到 0。它证明层级是实时读回来的，
     不是常量；配合下面 Python 侧按 facts 独立算出的期望层级，探针一旦不应用 facts 就会露馅。 */
  window.BHStory.update({
    machineReady: false, humanPresent: false, sessionCount: 0, memoryCount: 0,
    activeDays: 0, preferenceCount: 0, correctionCount: 0,
  });
  const negLevel = levelOfNow();
  window.BHStory.update(Object.assign({}, p.facts || {}, { scene: scene, page: 'status' }));
  return {
    rows: rows, keys: keys, live: live, reduced: reduced,
    level: level, priorLevel: priorLevel, negLevel: negLevel,
    kinds: (m.pages || {}).kinds, periods: (m.pages || {}).periods,
    groups: (m.pages || {}).groups,
    canvas: { W: document.getElementById('story').width, H: document.getElementById('story').height },
  };
}"""

# 页键切换不能直接把光点替换为新路径坐标：首帧须贴近旧位置，中段确实在途中。
_JS_PAGE_TRANSITION_PROBE = """
async (payload) => {
  const p = payload || {};
  const m = window.BHStoryArt && window.BHStoryArt.METRICS;
  if (!m || !m.page) return { error: '缺少 METRICS.page' };
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const read = () => ({
    blueX: m.page.blueX, blueY: m.page.blueY,
    warmX: m.page.warmX, warmY: m.page.warmY,
    ax: m.page.ax, ay: m.page.ay,
  });
  window.BHStory.update(Object.assign({}, p.facts || {}, { scene: p.scene || 'memory', page: 'status' }));
  await sleep(1000);
  const before = read();
  window.BHStory.update({ page: 'chat' });
  await new Promise((resolve) => requestAnimationFrame(resolve));
  const first = read();
  await sleep(260);
  const middle = read();
  await sleep(850);
  const last = read();
  return { before: before, first: first, middle: middle, last: last, state: window.BHStory.getState() };
}
"""

# 04 视觉带中央核心的时间稳定性：场景停稳后每隔 300ms 取一次核心外框的像素哈希，连续五帧必须完全一致；
# 同时从绘制调用侧采集同心弧半径（外环 0.03H、核心点 0.011H），须与 METRICS.core.r 完全一致。
# peaks 自证“确实画出来了”，避免“什么都没画也算稳定”。
_JS_CORE_STABILITY = """
async (payload) => {
  const p = payload || {};
  const facts = p.facts || {};
  window.BHStory.update(Object.assign({}, facts, { scene: p.scene || 'config' }));
  const deadline = performance.now() + 5000;
  while (performance.now() < deadline) {
    const cam = (window.BHStory.getState() || {}).camera || {};
    if (!cam.active) break;
    await new Promise((resolve) => setTimeout(resolve, 40));
  }
  await new Promise((resolve) => setTimeout(resolve, 220));
  const m = window.BHStoryArt && window.BHStoryArt.METRICS;
  const cv = document.getElementById('story');
  if (!m || !cv) return { error: '缺少 BHStoryArt.METRICS 或 #story' };
  const core = m.core || {};
  const g = cv.getContext('2d');
  const dpr = cv.width / Math.max(1, cv.clientWidth);
  const expect = Number(core.r);
  const cx = Number(core.cx);
  const cy = Number(core.cy);
  if (![expect, cx, cy].every((v) => Number.isFinite(v))) return { error: 'METRICS.core 几何缺失' };
  const side = Math.max(18, expect * 2.2);
  const x0 = Math.max(0, Math.round((cx - side) * dpr));
  const y0 = Math.max(0, Math.round((cy - side) * dpr));
  const w = Math.max(1, Math.min(cv.width - x0, Math.round(side * 2 * dpr)));
  /* 全屏大椭圆轨道的包络顶会高于核心盒；仅当页面光点包络位于核心盒下半部以下时裁底，
     否则直接采样核心本体区域。 */
  const pageTop = Number((m.page || {}).y0);
  const cropBottom = Number.isFinite(pageTop) && pageTop > cy - side + 12 && pageTop < cy + side;
  const bottomPx = cropBottom
    ? Math.min(cv.height, Math.round((pageTop - 2) * dpr))
    : Math.min(cv.height, Math.round((cy + side) * dpr));
  const h = Math.max(1, Math.min(cv.height - y0, bottomPx - y0));
  const grab = () => {
    const data = g.getImageData(x0, y0, w, h).data;
    let hash = 0, peak = 0;
    for (let i = 0; i < data.length; i += 4) {
      hash = (hash + data[i] + data[i + 1] * 3 + data[i + 2] * 7 + data[i + 3] * 11) | 0;
      if (data[i + 3] > peak) peak = data[i + 3];
    }
    return { hash: hash, peak: peak };
  };
  /* 04 的核心是稳定的一点暖金，没有入场脉动：场景停稳之后连续五帧像素必须完全一致。 */
  if (window.__bhActivity) window.__bhActivity.coreRadii = [];
  const samples = [];
  const sampleStart = performance.now();
  let stableMs = -1;
  while (performance.now() - sampleStart < 9000 && samples.length < 5) {
    const frame = grab();
    const previous = samples[samples.length - 1];
    if (!previous || previous.hash === frame.hash) samples.push(frame);
    else { samples.length = 0; samples.push(frame); }
    if (samples.length === 5) { stableMs = Math.round(performance.now() - sampleStart); break; }
    await new Promise((resolve) => setTimeout(resolve, 300));
  }
  const radii = ((window.__bhActivity && window.__bhActivity.coreRadii) || [])
    .filter((r) => Math.abs(Number(r) - expect) <= 0.5);
  return {
    samples: samples,
    radii: radii,
    expected: +expect.toFixed(3),
    box: { x: x0, y: y0, w: w, h: h },
    cx: cx, cy: cy, stableMs: stableMs,
  };
}
"""


# 抽象世界审计：一次往返换景取样，返回几何（视口/画布/卡片右缘/指标）、逐区像素统计、
# 以及运行期资源请求清单。断点与锚点全部取 BHStoryArt.METRICS，视口可见范围用画布
# 真实 left 偏移换算，画布比视口宽出来的那 24px 不计入可见区。
# 画面里没有任何人物：本审计只认抽象标记（回应/连接/核心）与机器，并顺带证明
# 运行期没有任何人物路径数据或图片资源被加载。
_JS_WORLD_AUDIT = """
async (payload) => {
  const p = payload || {};
  const facts = p.facts || {};
  const scene = p.scene || 'config';
  const settle = Number(p.settle == null ? 340 : p.settle);
  const canvas = document.getElementById('story');
  if (!canvas) return { error: '缺少 #story 画布' };
  window.BHStory.update(Object.assign({}, facts, { scene: scene }));
  const deadline = performance.now() + 5000;
  while (performance.now() < deadline) {
    const cam = (window.BHStory.getState() || {}).camera || {};
    if (!cam.active) break;
    await new Promise((resolve) => setTimeout(resolve, 40));
  }
  await new Promise((resolve) => setTimeout(resolve, settle));
  const art = window.BHStoryArt || {};
  const m = art.METRICS || {};
  const ctx = canvas.getContext('2d');
  const rect = canvas.getBoundingClientRect();
  const dpr = canvas.width / Math.max(1, canvas.clientWidth);
  const W = canvas.clientWidth;
  const H = canvas.clientHeight;
  let data;
  try { data = ctx.getImageData(0, 0, canvas.width, canvas.height).data; } catch (e) { return { error: '画布像素不可读' }; }
  const feet = H * Number(m.groundY || 0.72);
  const srv = m.server || {};
  const sRight = Number(srv.rightInset || 0) || 234;
  const sW = Number(srv.width || 0) || 58;
  const sH = Number(srv.height || 0) || H * 0.3;
  const serverBox = [W - sRight - sW, feet - sH, W - sRight, feet + 2];
  const rectOf = (r) => {
    const x0 = Number(r && r.x0), y0 = Number(r && r.y0), x1 = Number(r && r.x1), y1 = Number(r && r.y1);
    return [x0, y0, x1, y1].every((v) => Number.isFinite(v)) && x1 > x0 && y1 > y0 ? [x0, y0, x1, y1] : null;
  };
  const boxes = [
    { name: 'band', rect: [W - 240, H * 0.12, W - 2, feet - 2] },
    { name: 'response', rect: rectOf(m.response) || serverBox, hole: serverBox },
    { name: 'link', rect: rectOf(m.link) || serverBox, hole: serverBox },
    { name: 'core', rect: rectOf(m.core) || serverBox, hole: serverBox },
    { name: 'server', rect: serverBox },
  ];
  const out = {};
  for (const item of boxes) {
    const r = item.rect;
    const px = Math.max(0, Math.round(Number(r[0]) * dpr));
    const py = Math.max(0, Math.round(Number(r[1]) * dpr));
    const ex = Math.min(canvas.width, Math.round(Number(r[2]) * dpr));
    const ey = Math.min(canvas.height, Math.round(Number(r[3]) * dpr));
    const w = ex - px;
    const h = ey - py;
    if (!(w > 0 && h > 0)) { out[item.name] = { pixels: 0, dim: 0, solid: 0, opaque: 0, warm: 0, sumA: 0 }; continue; }
    const hole = item.hole
      ? [
        Math.max(0, Math.round(Number(item.hole[0]) * dpr)), Math.max(0, Math.round(Number(item.hole[1]) * dpr)),
        Math.min(canvas.width, Math.round(Number(item.hole[2]) * dpr)), Math.min(canvas.height, Math.round(Number(item.hole[3]) * dpr)),
      ]
      : null;
    let dim = 0, solid = 0, opaque = 0, warm = 0, sumA = 0, count = 0;
    for (let y = py; y < ey; y++) {
      for (let x = px; x < ex; x++) {
        if (hole && x >= hole[0] && x < hole[2] && y >= hole[1] && y < hole[3]) continue;
        const i = (y * canvas.width + x) * 4;
        const a = data[i + 3];
        sumA += a;
        count++;
        if (a >= 80) dim++;
        if (a >= 100) solid++;
        if (a >= 180) opaque++;
        if (a >= 120 && data[i] > 170 && data[i + 1] > 120 && data[i + 2] < 190) warm++;
      }
    }
    out[item.name] = {
      pixels: count, dim: dim, solid: solid, opaque: opaque, warm: warm,
      meanA: +(sumA / Math.max(1, count * 255)).toFixed(4),
    };
  }
  const cardRight = (() => {
    /* 只认真正落在视口里的当前屏卡片：全部页面同时存在，隐藏屏的 rect 会跑到视口外。 */
    const cards = Array.from(document.querySelectorAll('.panel-in'));
    let right = 0;
    for (const el of cards) {
      const b = el.getBoundingClientRect();
      if (b.width <= 1 || b.height <= 1) continue;
      if (b.right <= 1 || b.left >= window.innerWidth) continue;
      if (getComputedStyle(el).visibility === 'hidden') continue;
      right = Math.max(right, b.right);
    }
    return +right.toFixed(1);
  })();
  /* 运行期不允许任何人物资源：图片请求必须为空（二维码等 data: 内联图不算资源），
     人物路径数据不得存在，绘制入口也不得再暴露人物函数。 */
  const requests = performance.getEntriesByType('resource')
    .filter((e) => e.initiatorType === 'img' || e.initiatorType === 'image')
    .map((e) => e.name)
    .filter((name) => /^https?:/i.test(name));
  const keys = Object.keys(m);
  return {
    view: { w: window.innerWidth, h: window.innerHeight },
    origin: window.location.origin,
    canvas: { w: W, h: H, left: +rect.left.toFixed(1), top: +rect.top.toFixed(1), right: +rect.right.toFixed(1) },
    cardRight: cardRight,
    metrics: {
      keys: keys,
      groundY: Number(m.groundY),
      narrow: Number(m.narrow),
      band: m.band || null,
      response: m.response || null,
      link: m.link || null,
      core: m.core || null,
      server: m.server || null,
      ringCx: Number(m.ringCx),
      ringCy: Number(m.ringCy),
      slots: Number(m.slots),
    },
    noFigureArtifacts: (
      typeof window.BHKaltsitPaths === 'undefined'
      && !('drawFigure' in art)
      && !('figureOf' in art)
      && keys.every((k) => !/figure|cat|chest/i.test(k))
    ),
    requests: requests,
    boxes: out,
    scene: (window.BHStory.getState() || {}).scene,
    level: (window.BHStory.getState() || {}).level,
  };
}
"""

_JS_CHAT_BOX_HEIGHT = """
(() => {
  const panel = document.querySelector('#page-qqadmin');
  const box = panel ? panel.querySelector('.chat-box') : null;
  if (!box) return null;
  const msgs = panel.querySelector('.chat-messages');
  const vh = window.innerHeight;
  return {
    vh: vh,
    boxH: +box.getBoundingClientRect().height.toFixed(1),
    boxStyleH: getComputedStyle(box).height,
    boxExpect: +(vh - 280).toFixed(1),
    panelClientH: panel.clientHeight,
    panelScrollH: panel.scrollHeight,
    msgH: msgs ? +msgs.getBoundingClientRect().height.toFixed(1) : null,
    msgInline: msgs ? msgs.getAttribute('style') : null,
  };
})()
"""

# 四屏构图探针：横向溢出、主操作位置、关闭动画后的可读性。
_JS_SCREEN_LAYOUT = """
(() => {
  const PRIMARY = {
    status: '#btnRefreshStatus',
    chat: '#btnChatSend',
    history: '#btnHistoryRefresh',
    memories: '#btnMemoryQuery',
  };
  const visible = Array.from(document.querySelectorAll('section.panel')).filter((panel) => {
    const parent = panel.parentElement;
    const clip = parent && parent.classList.contains('page-clip') ? parent : panel;
    return clip.getBoundingClientRect().width > 1;
  });
  const panel = visible[0];
  if (!panel) return null;
  const key = (panel.id || '').replace(/^page-/, '');
  const rect = panel.getBoundingClientRect();
  const inner = panel.querySelector('.panel-in');
  const contentRight = rect.left + panel.clientWidth;
  /* 直接子元素不会因为自身 overflow 被裁，需要单独找越界者 */
  const clippedBy = (el) => {
    let p = el.parentElement;
    while (p && p !== panel) {
      const st = getComputedStyle(p);
      if (/(auto|scroll|hidden|clip)/.test(st.overflowX)) return true;
      p = p.parentElement;
    }
    return false;
  };
  let worst = null;
  for (const el of panel.querySelectorAll('*')) {
    const b = el.getBoundingClientRect();
    if (b.width < 1 || b.height < 1) continue;
    if (clippedBy(el)) continue;
    const over = b.right - contentRight;
    if (over > 1 && (!worst || over > worst.over)) {
      worst = {
        over: +over.toFixed(1),
        tag: el.tagName.toLowerCase(),
        cls: el.className && typeof el.className === 'string' ? el.className : '',
        text: (el.textContent || '').trim().slice(0, 40),
      };
    }
  }
  const btn = panel.querySelector(PRIMARY[key] || '');
  const br = btn ? btn.getBoundingClientRect() : null;
  const readable = [];
  const addReadable = (name, sel) => {
    const el = panel.querySelector(sel);
    if (!el) return;
    const st = getComputedStyle(el);
    const b = el.getBoundingClientRect();
    readable.push({
      name: name,
      opacity: +Number(st.opacity).toFixed(3),
      visible: b.width > 0 && b.height > 1 && st.visibility !== 'hidden' && st.display !== 'none',
      text: (el.textContent || el.getAttribute('placeholder') || '').trim().slice(0, 60),
    });
  };
  addReadable('state', '#shState');
  addReadable('stateLine', '#shLine');
  addReadable('historyChannels', '#historyChannels');
  addReadable('chatInput', '#chatText');
  addReadable('memEmpty', '#memEmpty');
  addReadable('memRows', '#memRows');

  /* 空态层级：主文案 + 下一步都必须真的画出来（看得见、非零高度） */
  const seBox = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return {
      text: (el.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 80),
      visible: r.width > 1 && r.height > 1 && st.display !== 'none' && st.visibility !== 'hidden',
      top: +r.top.toFixed(1),
      bottom: +r.bottom.toFixed(1),
      h: +r.height.toFixed(1),
    };
  };
  const emptyEl = panel.querySelector('.screen-empty:not(.hidden)');
  const empty = emptyEl
    ? {
        sel: '#' + (emptyEl.id || '') + (emptyEl.id ? '' : '.' + String(emptyEl.className).trim().split(/\\s+/).join('.')),
        main: seBox(emptyEl.querySelector('.se-main')),
        next: seBox(emptyEl.querySelector('.se-next')),
        box: seBox(emptyEl),
      }
    : null;

  /* 状态页 banner 右侧：曾经是一整面实心主题色，必须退回线框/渐变 */
  const side = panel.querySelector('#banner .side');
  let bannerSide = null;
  if (side) {
    const st = getComputedStyle(side);
    const m = /rgba?\\(([^)]+)\\)/.exec(st.backgroundColor || '');
    const parts = m ? m[1].split(',').map((x) => Number(x.trim())) : [];
    bannerSide = {
      bg: st.backgroundColor,
      alpha: parts.length === 4 ? +parts[3].toFixed(3) : parts.length === 3 ? 1 : 0,
      bgImage: (st.backgroundImage || '').slice(0, 60),
      hasGradient: (st.backgroundImage || '').indexOf('gradient') >= 0,
      mark: ((side.querySelector('b') || {}).textContent || '').trim(),
      w: +side.getBoundingClientRect().width.toFixed(1),
    };
  }
  return {
    key: key,
    viewport: { w: window.innerWidth, h: window.innerHeight },
    panel: {
      clientW: panel.clientWidth,
      scrollW: panel.scrollWidth,
      clientH: panel.clientHeight,
      scrollH: panel.scrollHeight,
      scrollTop: panel.scrollTop,
      top: +rect.top.toFixed(1),
      bottom: +rect.bottom.toFixed(1),
    },
    doc: { clientW: document.documentElement.clientWidth, scrollW: document.documentElement.scrollWidth },
    inner: inner ? { w: +inner.getBoundingClientRect().width.toFixed(1) } : null,
    overflow: worst,
    primary: btn
      ? {
          sel: PRIMARY[key],
          text: (btn.textContent || '').trim(),
          w: +br.width.toFixed(1),
          h: +br.height.toFixed(1),
          top: +br.top.toFixed(1),
          bottom: +br.bottom.toFixed(1),
          left: +br.left.toFixed(1),
          right: +br.right.toFixed(1),
          disabled: !!btn.disabled,
        }
      : null,
    readable: readable,
    empty: empty,
    bannerSide: bannerSide,
  };
})()
"""

_JS_A11Y_NAV = """
(() => {
  const nodes = Array.from(document.querySelectorAll('#tabbar .tab, #subbar .sub, #subbar .drawer-tab, [data-nav-key]'));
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
        self._css_viewport = (css_width, css_height)
        self._device_scale = zoom / 100
        log(f"视口 CSS {css_width}x{css_height}（缩放 {zoom}%，DPR {zoom / 100:g}）")

    async def set_viewport(self, width: int, height: int) -> None:
        """临时切换 CSS 视口（用于在宽屏运行中验证窄屏契约），用 restore_viewport 还原。"""
        scale = getattr(self, "_device_scale", 1)
        await self.cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": width,
                "height": height,
                "deviceScaleFactor": scale,
                "mobile": False,
                "screenWidth": width,
                "screenHeight": height,
            },
        )
        await self.wait_for(
            f"window.innerWidth === {width} && window.innerHeight === {height}",
            timeout=5.0,
        )

    async def restore_viewport(self) -> None:
        css_width, css_height = getattr(self, "_css_viewport", (0, 0))
        if css_width and css_height:
            await self.set_viewport(css_width, css_height)

    async def add_init_script(self, source: str) -> str:
        """在每个新文档加载前注入脚本（用于控制首屏请求顺序/画布探针）。"""
        result = await self.cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": source})
        return str(result.get("identifier") or "")

    async def remove_init_script(self, identifier: str) -> None:
        if not identifier:
            return
        await self.cdp.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": identifier})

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
        # C1：旧 localStorage 令牌会在启动时自动换取 HttpOnly 会话 Cookie 并清除明文
        remnant = await self.evaluate(f"(() => {{ try {{ return localStorage.getItem({json.dumps(TOKEN_KEY)}); }} catch (err) {{ return null; }} }})()")
        if remnant is not None:
            raise FixtureError(f"localStorage 仍残留明文令牌（{remnant!r}），C1 会话迁移未生效")
        auth_ok = await self.evaluate(
            "(async () => { const r = await fetch('/api/status', { credentials: 'same-origin' }); return r.status; })()",
            await_promise=True,
        )
        if auth_ok != 200:
            raise FixtureError(f"HttpOnly 会话 Cookie 未就绪（/api/status 返回 {auth_ok!r}）")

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

    async def click_and_sample(self, key: str, duration_ms: int = 1600) -> tuple[list[dict], float, float | None]:
        """点击导航控件并逐帧采样，返回帧、舞台宽度和从点击到页面落定的实测时长。"""
        await self.call(_JS_SAMPLER_START, list(PAGE_KEYS))
        try:
            result = await self.call(_JS_CLICK_NAV, key, True)
            if not result or not result.get("ok"):
                reason = (result or {}).get("reason", "unknown")
                raise UiCheckError(f"click_nav({key!r}) 失败: {reason}")
            await asyncio.sleep(duration_ms / 1000)
        finally:
            data = await self.call(_JS_SAMPLER_STOP)
        frames = list((data or {}).get("frames") or [])
        stage_w = (data or {}).get("stageW")
        if not frames:
            raise FixtureError(f"rAF 采样为空：页面未渲染、requestAnimationFrame 未运行或采样异常：{(data or {}).get('error')}")
        if not stage_w:
            raise UiCheckError("无法测量 #pageStage 宽度（双裁切舞台缺失）")
        await self.settle()
        started, ended = data.get("transitionStarted"), data.get("transitionEnded")
        elapsed = None if started is None or ended is None else float(ended) - float(started)
        return frames, float(stage_w), elapsed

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

    # ---- 原始输入（CDP，走真实事件管线） ----

    async def wheel(self, x: float, y: float, delta_y: float = 0.0, delta_x: float = 0.0) -> None:
        await self.cdp.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseWheel",
                "x": x,
                "y": y,
                "deltaX": delta_x,
                "deltaY": delta_y,
                "pointerType": "mouse",
            },
        )

    async def drag(self, x0: float, y0: float, x1: float, y1: float, steps: int = 12) -> None:
        """真实鼠标拖拽：mousePressed → 多步 mouseMoved → mouseReleased。"""
        await self.cdp.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x0, "y": y0, "button": "left", "buttons": 1, "clickCount": 1},
        )
        for index in range(1, steps + 1):
            ratio = index / steps
            await self.cdp.send(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseMoved",
                    "x": x0 + (x1 - x0) * ratio,
                    "y": y0 + (y1 - y0) * ratio,
                    "button": "left",
                    "buttons": 1,
                },
            )
            await asyncio.sleep(0.012)
        await self.cdp.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x1, "y": y1, "button": "left", "buttons": 0, "clickCount": 1},
        )

    async def drag_path(self, points: list[tuple[float, float]], step_ms: float = 12.0) -> None:
        """按给定折线拖拽（用于「先向外再反向甩回」这类手势）。"""
        x0, y0 = points[0]
        await self.cdp.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x0, "y": y0, "button": "left", "buttons": 1, "clickCount": 1},
        )
        for x, y in points[1:]:
            await self.cdp.send(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": x, "y": y, "button": "left", "buttons": 1},
            )
            await asyncio.sleep(step_ms / 1000.0)
        xe, ye = points[-1]
        await self.cdp.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": xe, "y": ye, "button": "left", "buttons": 0, "clickCount": 1},
        )

    async def double_click_at(self, x: float, y: float) -> None:
        """真实双击（clickCount 1 → 2），用于验证正文选词。"""
        for count in (1, 2):
            await self.cdp.send(
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": count},
            )
            await self.cdp.send(
                "Input.dispatchMouseEvent",
                {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0, "clickCount": count},
            )

    async def press_key(self, key: str, code: str, vk: int, text: str = "") -> None:
        base = {
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
        }
        down = dict(base, type="keyDown")
        if text:
            down["text"] = text
            down["unmodifiedText"] = text
        await self.cdp.send("Input.dispatchKeyEvent", down)
        await self.cdp.send("Input.dispatchKeyEvent", dict(base, type="keyUp"))

    async def click_at(self, x: float, y: float) -> None:
        await self.cdp.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1},
        )
        await self.cdp.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0, "clickCount": 1},
        )

    async def active_scroll(self) -> dict:
        info = await self.evaluate(_JS_ACTIVE_SCROLL) or {}
        if info.get("error"):
            raise UiCheckError(f"无法判定当前滚动页: {info['error']}")
        return info

    async def set_scroll(self, key: str, value: str) -> int:
        """把指定页滚到 top / bottom / middle，返回实际 scrollTop。"""
        scroll = await self.call(
            """
(key, position) => {
  const panel = document.getElementById('page-' + key);
  if (!panel) return -1;
  const max = Math.max(0, panel.scrollHeight - panel.clientHeight);
  panel.scrollTop = position === 'bottom' ? max : position === 'middle' ? Math.round(max / 2) : 0;
  return Math.round(panel.scrollTop);
}
""",
            key,
            value,
        )
        await asyncio.sleep(0.15)
        return int(scroll)

    async def longest_page(self, minimum: int = 200) -> str | None:
        rows = list(await self.evaluate(_JS_PAGE_SCROLLS) or [])
        rows.sort(key=lambda row: int(row.get("overflow") or 0), reverse=True)
        if not rows or int(rows[0].get("overflow") or 0) < minimum:
            return None
        return str(rows[0]["key"])

    async def stage_rect(self) -> dict:
        rect = await self.evaluate(
            "(() => { const r = document.getElementById('pageStage').getBoundingClientRect();"
            " return { x: r.left, y: r.top, w: r.width, h: r.height }; })()"
        )
        return dict(rect or {})

    async def focus_state(self) -> dict:
        return dict(await self.evaluate(_JS_FOCUS_STATE) or {})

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

    async def story_state(self) -> dict:
        """读取 window.BHStory.getState() 的只读快照（不存在时返回空字典）。"""
        return dict(await self.evaluate(_JS_STORY_STATE) or {})

    async def canvas_signature(self) -> int | None:
        """采样 #story 画布像素摘要，用于判定画布是否仍在逐帧更新。"""
        value = await self.evaluate(_JS_CANVAS_SIGNATURE)
        return None if value is None else int(value)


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
  order: Array.from(document.querySelectorAll('#dots [data-page]')).map((el) => el.dataset.page),
}))()
"""

# 从实际渲染的页头、导航和控件命中区验收统一位置，不读取源码镜像。
_JS_HEADER_LAYOUT = """
(() => {
  const panel = Array.from(document.querySelectorAll('section.panel')).find((el) => {
    const clip = el.closest('.page-clip');
    return clip && clip.getAttribute('aria-hidden') !== 'true' && !clip.hasAttribute('inert')
      && clip.getBoundingClientRect().width > 1;
  });
  const head = panel && panel.querySelector('.page-head');
  const title = head && head.querySelector('h2');
  if (!head || !title) return null;
  const inner = panel.querySelector('.panel-in').getBoundingClientRect();
  const h = head.getBoundingClientRect(), t = title.getBoundingClientRect();
  const action = head.lastElementChild.getBoundingClientRect();
  const missed = Array.from(head.querySelectorAll('button, select')).filter((el) => {
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) return false;
    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    return !hit || !(hit === el || el.contains(hit));
  }).map((el) => el.id || el.textContent.trim());
  return { key: panel.id.replace('page-', ''), number: head.querySelector('.no').textContent.trim(),
    group: document.querySelector('#tabbar .tab.active')?.dataset.group,
    subpages: Array.from(document.querySelectorAll('#subbar [data-page]')).map((el) => el.dataset.page),
    x: t.left, y: t.top, headX: h.left, headW: h.width, innerX: inner.left, innerW: inner.width,
    actionRight: action.right, headRight: h.right, missed };
})()
"""

# 全站单屏探针：loader 落点是否已显示真实内容、是否仍有占位符、横向溢出与可聚焦控件。
_JS_SITE_SCREEN = """
(payload) => {
  const key = payload.key;
  const anchors = payload.anchors || [];
  const PLACEHOLDER = /^(正在读取|加载中|检测中|读取中)[….．\\s]*$/;
  const panel = document.getElementById('page-' + key);
  if (!panel) return { panelFound: false, key: key };
  const parent = panel.parentElement;
  const clip = parent && parent.classList.contains('page-clip') ? parent : panel;
  const clipRect = clip.getBoundingClientRect();
  const panelRect = panel.getBoundingClientRect();
  const seen = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && st.display !== 'none' && st.visibility !== 'hidden'
      && Number(st.opacity || 1) > 0.05;
  };
  const describe = (el) => {
    const r = el.getBoundingClientRect();
    const text = (el.textContent || '').trim().replace(/\\s+/g, ' ');
    const value = typeof el.value === 'string' ? el.value.trim() : '';
    return {
      visible: seen(el),
      text: text.slice(0, 60),
      textPlaceholder: PLACEHOLDER.test(text),
      value: value.slice(0, 40),
      valuePlaceholder: PLACEHOLDER.test(value),
      childCount: el.children ? el.children.length : 0,
      rect: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
    };
  };
  const anchorStates = anchors.map((sel) => {
    const el = panel.querySelector(sel);
    if (!el) return { sel: sel, missing: true, visible: false };
    const state = describe(el);
    state.sel = sel;
    return state;
  });
  const loaded = anchorStates.some((a) => a && !a.missing && a.visible && (
    (a.textPlaceholder === false && a.text.length > 0) ||
    (a.valuePlaceholder === false && a.value.length > 0) ||
    a.childCount > 0
  ));
  /* 可见的“加载中…/检测中…”残留：叶子节点文字或输入框值 */
  const leftovers = [];
  for (const el of panel.querySelectorAll('*')) {
    if (!seen(el)) continue;
    const text = (el.textContent || '').trim();
    const value = typeof el.value === 'string' ? el.value.trim() : '';
    if (!el.children.length && text && text.length <= 12 && PLACEHOLDER.test(text)) {
      leftovers.push('text:' + text);
    } else if (value && PLACEHOLDER.test(value)) {
      leftovers.push('value:' + value);
    }
  }
  /* 横向溢出：与四屏探针同法，被自身可滚动祖先裁掉的元素不算越界 */
  const clippedBy = (el) => {
    let p = el.parentElement;
    while (p && p !== panel) {
      const st = getComputedStyle(p);
      if (/(auto|scroll|hidden|clip)/.test(st.overflowX)) return true;
      p = p.parentElement;
    }
    return false;
  };
  const contentRight = panelRect.left + panel.clientWidth;
  let worst = null;
  for (const el of panel.querySelectorAll('*')) {
    const b = el.getBoundingClientRect();
    if (b.width < 1 || b.height < 1) continue;
    if (clippedBy(el)) continue;
    const over = b.right - contentRight;
    if (over > 1 && (!worst || over > worst.over)) {
      worst = {
        over: +over.toFixed(1),
        tag: el.tagName.toLowerCase(),
        cls: el.className && typeof el.className === 'string' ? el.className : '',
        text: (el.textContent || '').trim().slice(0, 40),
      };
    }
  }
  let visibleText = 0;
  let controls = 0;
  for (const el of panel.querySelectorAll('*')) {
    if (!seen(el)) continue;
    if (!el.children.length) visibleText += (el.textContent || '').trim().length;
    if (/^(button|input|select|textarea|a)$/.test(el.tagName.toLowerCase())) controls += 1;
  }
  return {
    panelFound: true,
    key: key,
    clipW: +clipRect.width.toFixed(1),
    hidden: clip.getAttribute('aria-hidden') === 'true' || clip.hasAttribute('inert'),
    panelClientW: panel.clientWidth,
    panelScrollW: panel.scrollWidth,
    panelScrollLeft: panel.scrollLeft,
    doc: { clientW: document.documentElement.clientWidth, scrollW: document.documentElement.scrollWidth },
    overflow: worst,
    anchors: anchorStates,
    loaded: loaded,
    leftovers: leftovers.slice(0, 4),
    visibleText: visibleText,
    controls: controls,
  };
}
"""

# 当前屏第一个可用焦点目标：focus()（让浏览器自行滚动到位）后必须仍在面板视口内，且不得产生横向滚动。
_JS_SITE_FOCUS = """
(() => {
  const visible = [];
  for (const panel of document.querySelectorAll('section.panel')) {
    const parent = panel.parentElement;
    const clip = parent && parent.classList.contains('page-clip') ? parent : panel;
    const r = clip.getBoundingClientRect();
    if (r.width > 1 && clip.getAttribute('aria-hidden') !== 'true' && !clip.hasAttribute('inert')) {
      visible.push(panel);
    }
  }
  if (visible.length !== 1) return { ok: false, reason: 'visible-count:' + visible.length };
  const panel = visible[0];
  const key = (panel.id || '').replace(/^page-/, '');
  const candidates = Array.from(panel.querySelectorAll(
    'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex="0"]'
  )).filter((el) => {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && st.display !== 'none' && st.visibility !== 'hidden'
      && Number(st.opacity || 1) > 0.05;
  });
  const target = candidates[0];
  if (!target) return { ok: false, reason: 'no-focusable', key: key };
  target.focus();
  const focused = document.activeElement === target;
  const rect = target.getBoundingClientRect();
  const box = panel.getBoundingClientRect();
  const inside = rect.width > 0 && rect.height > 0
    && rect.top >= box.top - 0.5 && rect.left >= box.left - 0.5
    && rect.bottom <= box.bottom + 0.5 && rect.right <= box.right + 0.5
    && rect.top >= -0.5 && rect.left >= -0.5
    && rect.bottom <= window.innerHeight + 0.5 && rect.right <= window.innerWidth + 0.5;
  const st = getComputedStyle(target);
  const outline = st.outlineStyle && st.outlineStyle !== 'none' && parseFloat(st.outlineWidth) > 0
    ? st.outlineStyle + ' ' + st.outlineWidth
    : '';
  return {
    ok: focused && inside,
    key: key,
    focused: focused,
    inside: inside,
    tag: target.tagName.toLowerCase(),
    label: ((target.getAttribute('aria-label') || target.textContent || target.value || '') + '')
      .trim().replace(/\\s+/g, ' ').slice(0, 24),
    scrollLeft: panel.scrollLeft,
    scrollTop: Math.round(panel.scrollTop),
    rect: { x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height) },
    panel: {
      top: Math.round(box.top), bottom: Math.round(box.bottom),
      left: Math.round(box.left), right: Math.round(box.right),
    },
    outline: outline,
    focusVisible: (() => {
      try { return target.matches(':focus-visible'); } catch (err) { return null; }
    })(),
  };
})()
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


_JS_PAGE_SCROLLS = """
(() => Array.from(document.querySelectorAll('section.panel')).map((panel) => ({
  key: (panel.id || '').replace(/^page-/, ''),
  scrollTop: Math.round(panel.scrollTop),
  scrollHeight: panel.scrollHeight,
  clientHeight: panel.clientHeight,
  overflow: panel.scrollHeight - panel.clientHeight,
})))()
"""

_JS_ACTIVE_SCROLL = """
(() => {
  const visible = [];
  for (const panel of document.querySelectorAll('section.panel')) {
    const parent = panel.parentElement;
    const clip = parent && parent.classList.contains('page-clip') ? parent : panel;
    const rect = clip.getBoundingClientRect();
    if (rect.width > 1 && clip.getAttribute('aria-hidden') !== 'true' && !clip.hasAttribute('inert')) {
      visible.push(panel);
    }
  }
  if (visible.length !== 1) return { error: 'visible-count:' + visible.length };
  const panel = visible[0];
  return {
    key: (panel.id || '').replace(/^page-/, ''),
    scrollTop: Math.round(panel.scrollTop),
    scrollHeight: panel.scrollHeight,
    clientHeight: panel.clientHeight,
    maxScroll: Math.max(0, panel.scrollHeight - panel.clientHeight),
    stageInert: document.getElementById('pageStage').hasAttribute('inert'),
  };
})()
"""

_JS_FOCUS_STATE = """
(() => {
  const el = document.activeElement;
  const text = el ? ((el.getAttribute && (el.getAttribute('aria-label') || el.textContent)) || '').trim().slice(0, 24) : '';
  const stage = document.getElementById('pageStage');
  const inStage = Boolean(el && el !== document.body && stage && stage.contains(el));
  const rect = el && el.getBoundingClientRect ? el.getBoundingClientRect() : null;
  const panel = el && el.closest ? el.closest('section.panel') : null;
  const box = panel
    ? panel.getBoundingClientRect()
    : { top: 0, left: 0, right: window.innerWidth, bottom: window.innerHeight };
  const visible = Boolean(rect && box && rect.width > 0 && rect.height > 0 &&
    rect.top >= box.top - 0.5 && rect.left >= box.left - 0.5 &&
    rect.bottom <= box.bottom + 0.5 && rect.right <= box.right + 0.5);
  let panelKey = null;
  if (panel) panelKey = (panel.id || '').replace(/^page-/, '');
  return {
    tag: el ? el.tagName.toLowerCase() : null,
    text: text,
    body: !el || el === document.body,
    inStage: inStage,
    visible: visible,
    panelKey: panelKey,
    panel: box ? { top: Math.round(box.top), bottom: Math.round(box.bottom), left: Math.round(box.left), right: Math.round(box.right) } : null,
    rect: rect ? { x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height) } : null,
    scrollTop: panel ? Math.round(panel.scrollTop) : null,
  };
})()
"""

_JS_DRAWER_STATE = """
(() => {
  const bar = document.getElementById('subbar');
  const tab = bar && bar.querySelector('.drawer-tab');
  if (!tab) return { ok: false, detail: '抽屉把手缺失' };
  const rack = tab.querySelector('.rack') || tab;
  const rackRect = rack.getBoundingClientRect();
  const rect = tab.getBoundingClientRect();
  const probeY = rect.top + rect.height / 2;
  let hitLeft = null;
  let hitRight = null;
  let hitWidth = 0;
  for (let dx = 0; dx <= 60; dx += 1) {
    const node = document.elementFromPoint(rect.left + dx, probeY);
    const inside = node && (node === tab || tab.contains(node));
    if (inside) {
      if (hitLeft === null) hitLeft = dx;
      hitRight = dx;
      hitWidth += 1;
    }
  }
  const insideTop = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
  let hitHeight = 0;
  for (let dy = -40; dy <= 40; dy += 1) {
    const node = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2 + dy);
    if (node && (node === tab || tab.contains(node))) hitHeight += 1;
  }
  return {
    ok: true,
    rackLeft: +rackRect.left.toFixed(1),
    tabLeft: +rect.left.toFixed(1),
    tabWidth: +rect.width.toFixed(1),
    hitLeft: hitLeft,
    visualWidth: +rackRect.width.toFixed(1),
    visualHeight: +rackRect.height.toFixed(1),
    hitWidth: hitWidth,
    hitHeight: hitHeight,
    centerIsTab: Boolean(insideTop && (insideTop === tab || tab.contains(insideTop))),
    open: bar.classList.contains('open'),
    expanded: tab.getAttribute('aria-expanded'),
    tabIndex: tab.tabIndex,
    tag: tab.tagName.toLowerCase(),
    focusable: tab.tabIndex >= 0,
    probeRight: hitRight,
  };
})()
"""

_JS_SELECTION = "(() => (window.getSelection() ? window.getSelection().toString() : ''))()"

_JS_DOTS = """
(() => Array.from(document.querySelectorAll('#dots [data-page]')).map((dot) => ({
  page: dot.dataset.page,
  tabIndex: dot.tabIndex,
  role: dot.getAttribute('role'),
  on: dot.classList.contains('on'),
})))()
"""


@dataclass
class CheckEnv:
    page: PageSession
    reporter: Reporter
    run_dir: Path
    args: argparse.Namespace


def measure_transition(frames: list[dict], old_key: str, new_key: str, stage_w: float) -> dict:
    """从 rAF 帧序列量双裁切宽度守恒、内层宽度与中间页。"""
    started: float | None = None
    ended: float | None = None
    shot_frames = 0
    max_shot_u = 0.0
    parallax_frames = 0
    clean_end = True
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
        shot = frame.get("shot") if isinstance(frame.get("shot"), dict) else {"active": bool(frame.get("shot")), "u": 0}
        if shot.get("active"):
            shot_frames += 1
            max_shot_u = max(max_shot_u, float(shot.get("u") or 0))
            old_x = float((pages.get(old_key) or {}).get("innerX") or 0)
            new_x = float((pages.get(new_key) or {}).get("innerX") or 0)
            if abs(old_x) >= 2 or abs(new_x) >= 2:
                parallax_frames += 1
        else:
            clean_end = clean_end and not (
                abs(float((pages.get(old_key) or {}).get("innerX") or 0)) > 0.5
                or abs(float((pages.get(new_key) or {}).get("innerX") or 0)) > 0.5
            )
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
        "max_sum_error": max_sum_error,
        "inner_spread": spread,
        "intermediates": sorted(intermediates),
        "shot_frames": shot_frames,
        "max_shot_u": max_shot_u,
        "parallax_frames": parallax_frames,
        "clean_end": clean_end,
    }


async def suite_geometry(env: CheckEnv) -> None:
    """几何：全部屏双裁切舞台；转场时长、宽度守恒与终态唯一。"""
    page = env.page
    info = await page.evaluate(_JS_STRUCTURE) or {}
    nav_ok = info.get("navType") in ("object", "function")
    stage_ok = bool(info.get("stage"))
    clip_ok = int(info.get("clips", 0)) == len(PAGE_KEYS)
    env.reporter.add(
        "geometry",
        f"{len(PAGE_KEYS)} 个 section.panel 存在",
        int(info.get("panels", 0)) == len(PAGE_KEYS),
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
        f"{len(PAGE_KEYS)} 个 .page-clip 存在",
        clip_ok,
        f"实际 {info.get('clips')} 个（控制器未包装 section.panel）",
    )

    checks = (
        "跨组转场时长 1200ms",
        "跨组电影镜头层",
        "同组不播放电影镜头层",
        "双裁切宽度守恒（误差≤2px）",
        "内层面板宽度稳定（变化≤1px）",
        "任意跳转不播放中间页",
        "终态只有目标页可见",
    )
    if not (nav_ok and stage_ok and clip_ok):
        for name in checks:
            env.reporter.add("geometry", name, False, f"依赖 #pageStage + {len(PAGE_KEYS)} 个 .page-clip + window.BHNav")
        return

    try:
        if await page.active_page() != "status":
            await page.go_to("status")

        same_frames, same_stage_w, same_ms = await page.click_and_sample("logs", 1200)
        same = measure_transition(same_frames, "status", "logs", same_stage_w)
        cross_frames, stage_w, cross_ms = await page.click_and_sample("chat", 1700)
        cross = measure_transition(cross_frames, "logs", "chat", stage_w)

        if env.args.reduce_motion:
            for name in ("跨组转场时长 1200ms", "同组转场时长 240ms", "跨组电影镜头层", "同组不播放电影镜头层"):
                env.reporter.skip("geometry", name, "--reduce-motion 下直接交换，不测量时长和镜头层")
            env.reporter.add(
                "geometry",
                "减少动态不播放电影镜头层",
                cross["shot_frames"] == 0 and same["shot_frames"] == 0 and cross["parallax_frames"] == 0,
                f"跨组镜头帧={cross['shot_frames']} 前景错位帧={cross['parallax_frames']}；同组镜头帧={same['shot_frames']}",
            )
        else:
            env.reporter.add(
                "geometry",
                "跨组转场时长 1200ms",
                cross_ms is not None and 1080 <= cross_ms <= 1320,
                f"实测 {cross_ms} ms（期望 1200±120）",
            )
            env.reporter.add(
                "geometry",
                "同组转场时长 240ms",
                same_ms is not None and 216 <= same_ms <= 264,
                f"实测 {same_ms} ms（期望 240±24）",
            )
            env.reporter.add(
                "geometry",
                "跨组电影镜头层",
                cross["shot_frames"] >= 8
                and cross["max_shot_u"] >= 0.95
                and cross["parallax_frames"] >= 5
                and cross["clean_end"],
                f"镜头帧={cross['shot_frames']} 峰值进度={cross['max_shot_u']:.2f} "
                f"前景错位帧={cross['parallax_frames']} 结束清理={cross['clean_end']}",
            )
            env.reporter.add(
                "geometry",
                "同组不播放电影镜头层",
                same["shot_frames"] == 0 and same["parallax_frames"] == 0 and same["clean_end"],
                f"同组镜头帧={same['shot_frames']} 前景错位帧={same['parallax_frames']} 结束清理={same['clean_end']}",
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

        jump_frames, jump_stage_w, _ = await page.click_and_sample("approvals", 1700)
        jump = measure_transition(jump_frames, "chat", "approvals", jump_stage_w)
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


_JS_DRAG_POINT = """
(key) => {
  const panel = document.getElementById('page-' + key);
  const stage = document.getElementById('pageStage');
  if (!panel || !stage) return null;
  const sr = stage.getBoundingClientRect();
  const isBlocked = (el) => Boolean(el && el.closest &&
    el.closest('button,input,textarea,select,a,[contenteditable],[role="button"]'));
  const mid = sr.left + sr.width / 2;
  for (let fy = 0.15; fy <= 0.75; fy += 0.05) {
    for (let fx = 0.5; fx <= 0.85; fx += 0.1) {
      const x = sr.left + sr.width * fx;
      const y = sr.top + sr.height * fy;
      const el = document.elementFromPoint(x, y);
      if (!el || !panel.contains(el) || isBlocked(el)) continue;
      return { x: Math.round(x), y: Math.round(y), tag: el.tagName.toLowerCase(),
        from: Math.round(sr.left), to: Math.round(sr.left + sr.width),
        vw: window.innerWidth };
    }
  }
  return null;
}
"""

_JS_RAPID_NEXT = """
async (times) => {
  const btn = document.getElementById('next');
  if (!btn) return { ok: false, reason: 'no-next' };
  for (let i = 0; i < times; i++) {
    btn.click();
    await new Promise((resolve) => setTimeout(resolve, 40));
  }
  return { ok: true };
}
"""

_JS_TEXT_POINT = """
(key) => {
  const panel = document.getElementById('page-' + key);
  if (!panel) return null;
  const box = panel.getBoundingClientRect();
  const nodes = Array.from(panel.querySelectorAll('p, li, .hint, .svc-desc'));
  for (const el of nodes) {
    if (el.closest('.channel-item, button, a, [role="button"], [contenteditable]')) continue;
    const text = (el.textContent || '').trim();
    if (text.length < 6) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 80 || rect.height < 12) continue;
    if (rect.top < box.top + 8 || rect.bottom > box.bottom - 8) continue;
    if (rect.left < box.left + 8 || rect.right > box.right - 8) continue;
    // 元素盒子的中点可能只是居中文本两侧的留白，按真实文字墨迹取双击点。
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      for (let offset = 0; offset < node.length; offset++) {
        if (!/[^\\s]/.test(node.data[offset])) continue;
        const range = document.createRange();
        range.setStart(node, offset); range.setEnd(node, offset + 1);
        const glyph = range.getBoundingClientRect();
        if (!glyph.width || !glyph.height || glyph.top < box.top + 8 || glyph.bottom > box.bottom - 8) continue;
        const x = glyph.left + glyph.width / 2, y = glyph.top + glyph.height / 2;
        const hit = document.elementFromPoint(x, y);
        if (!hit || !el.contains(hit)) continue;
        if (hit.closest('button, a, input, textarea, select, [contenteditable], [role="button"]')) continue;
        return { x, y, text: text.slice(0, 16) };
      }
    }
  }
  return null;
}
"""

_JS_LOCK_BEGIN = """
async () => {
  const tab = document.querySelector('#tabbar .tab[data-group="1"]');
  if (!tab) return { ok: false, reason: 'no-group-tab' };
  tab.click();
  await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  return { ok: true };
}
"""

_JS_INPUT_POINT = """
(key) => {
  const panel = document.getElementById('page-' + key);
  if (!panel) return null;
  const pick = () => {
    const box = panel.getBoundingClientRect();
    const inputs = Array.from(panel.querySelectorAll('input[type="text"], input[type="password"], textarea'));
    for (const el of inputs) {
      const r = el.getBoundingClientRect();
      if (r.width < 80 || r.height < 14) continue;
      if (r.top < box.top + 4 || r.bottom > box.bottom - 4) continue;
      if (r.left < box.left + 4 || r.right > box.right - 4) continue;
      const x = Math.round(r.left + r.width / 2);
      const y = Math.round(r.top + r.height / 2);
      const hit = document.elementFromPoint(x, y);
      if (!hit || (hit !== el && !el.contains(hit))) continue;
      return { x: x, y: y, id: el.id || null };
    }
    return null;
  };
  const found = pick();
  if (found) return found;
  const first = panel.querySelector('input[type="text"], input[type="password"], textarea');
  if (!first) return null;
  first.scrollIntoView({ block: 'center' });
  return pick();
}
"""

_JS_LOCK_ARM = """
(id) => {
  const stage = document.getElementById('pageStage');
  const lock = { pointer: [], clicks: [], keys: [] };
  window.__bhLock = lock;
  const record = (kind) => (event) => {
    const inside = Boolean(event.target && event.target.closest && event.target.closest('#pageStage'));
    lock[kind].push(inside);
  };
  document.addEventListener('pointerdown', record('pointer'), true);
  document.addEventListener('click', record('clicks'), true);
  document.addEventListener('keydown', record('keys'), true);
  const target = id ? document.getElementById(id) : stage.querySelector('input, textarea');
  lock.targetId = target && target.id ? target.id : null;
  lock.valueBefore = target && 'value' in target ? target.value : null;
  if (target) target.focus({ preventScroll: true });
  lock.focusWorked = target ? document.activeElement === target : null;
  lock.focusTag = target ? target.tagName.toLowerCase() : null;
  return {
    hasInput: Boolean(target),
    targetId: lock.targetId,
    focusWorked: lock.focusWorked,
    valueBefore: lock.valueBefore,
    activeTag: document.activeElement ? document.activeElement.tagName.toLowerCase() : null,
  };
}
"""

_JS_LOCK_RESULT = """
() => {
  const stage = document.getElementById('pageStage');
  const lock = window.__bhLock || {};
  const target = lock.targetId ? document.getElementById(lock.targetId) : null;
  return {
    pointer: lock.pointer || [],
    clicks: lock.clicks || [],
    keys: lock.keys || [],
    targetId: lock.targetId || null,
    focusWorked: lock.focusWorked,
    focusTag: lock.focusTag,
    activeTag: document.activeElement ? document.activeElement.tagName.toLowerCase() : null,
    activeInStage: Boolean(document.activeElement && stage.contains(document.activeElement)),
    valuesChanged: Boolean(target && 'value' in target && lock.valueBefore !== null
      && target.value !== lock.valueBefore),
    valueBefore: lock.valueBefore,
    valueNow: target && 'value' in target ? target.value : null,
    inert: stage.hasAttribute('inert'),
  };
}
"""

_JS_NAV_OUTSIDE = """
(() => {
  const stage = document.getElementById('pageStage');
  const tabbar = document.getElementById('tabbar');
  const dots = document.getElementById('dots');
  return !stage.contains(tabbar) && !stage.contains(dots)
    && !tabbar.hasAttribute('inert') && !dots.hasAttribute('inert');
})()
"""

_JS_CLICK_DOT = """
async (key) => {
  const dot = document.querySelector('#dots [data-page="' + key + '"]');
  if (!dot) return { ok: false, reason: 'no-dot' };
  dot.click();
  return { ok: true };
}
"""

def _pick_drag_page() -> tuple[str, str] | None:
    for index in range(len(PAGE_KEYS) - 1):
        if PAGE_KEYS[index] in ("history", "memories", "tasks"):
            return PAGE_KEYS[index], PAGE_KEYS[index + 1]
    return None


async def suite_navigation(env: CheckEnv) -> None:
    """导航契约：BHNav 可用时逐屏导航到底，并验证滚动边界、拖拽、意图合并。"""
    page = env.page
    reporter = env.reporter
    info = await page.evaluate(_JS_STRUCTURE)
    has_nav = info.get("navType") in ("object", "function")
    reporter.add(
        "navigation",
        "window.BHNav 可用",
        has_nav,
        "window.BHNav 未实现（Task 2），导航路径无法验证",
    )
    if not has_nav:
        for name in (
            f"{len(PAGE_KEYS)} 屏均可通过导航到达",
            "长页中段滚轮不切页",
            "到达底部后滚轮切下一页",
            "空对话页一次滚轮切下一页",
            "空会话页一次滚轮切下一页",
            "日志页外层无无效滚动",
            "长日志内部先滚动再切页",
            "长日志内部先滚动阅读",
            "短日志一次滚轮切下一页",
            "向上翻回长页回到页面顶端",
            "回退长页后焦点在首屏",
            "连续导航最终目标正确",
            "转场中内容区锁定且导航可合并意图",
            "正文可选中且不误切页",
            "拖拽最多切一页且不选文字",
            "慢速小幅拖拽回弹",
            "反向甩回不切页",
        ):
            reporter.skip("navigation", name, "依赖 window.BHNav")
        return

    failures: list[str] = []
    layouts: list[dict] = []
    for key in PAGE_KEYS:
        try:
            await page.go_to(key)
            await page.wait_for("!bhNav.isTransitioning()")
            await page.wait_for(
                "(() => { const h = document.querySelector('#page-" + key + " .page-head');"
                " return !!h && getComputedStyle(h).transform === 'none'"
                " && !h.getAnimations().some(a => a.playState === 'running' || a.playState === 'pending'); })()"
            )
            layout = await page.evaluate(_JS_HEADER_LAYOUT)
            if layout:
                layouts.append(layout)
        except UiCheckError as exc:
            failures.append(f"{key}: {exc}")
    reporter.add(
        "navigation",
        f"{len(PAGE_KEYS)} 屏均可通过导航到达",
        not failures,
        "; ".join(failures[:4]),
    )
    expected_groups = (
        ("status", "sandbox", "logs"), ("chat", "history", "tasks"), ("memories", "persons", "reading"),
        ("settings", "persona", "qq", "qqadmin", "plugins", "guardrails", "approvals"),
    )
    wrong_navigation = []
    for row in layouts:
        group = next(g for g, keys in enumerate(expected_groups) if row["key"] in keys)
        if (row["number"] != f"{PAGE_KEYS.index(row['key']) + 1:02d}"
                or str(row.get("group")) != str(group)
                or row.get("subpages") != list(expected_groups[group])):
            wrong_navigation.append(row)
    reporter.add("navigation", f"{len(PAGE_KEYS)} 屏页序、编号与用途分组一致",
                 len(layouts) == len(PAGE_KEYS) and info.get("order") == list(PAGE_KEYS) and not wrong_navigation,
                 f"采样页={[row['key'] for row in layouts]}；分页顺序={info.get('order')}；错误页={wrong_navigation}")
    spread = max((max(row[axis] for row in layouts) - min(row[axis] for row in layouts)
                  for axis in ("x", "y")), default=0.0) if layouts else 0.0
    geometry_errors = [row for row in layouts if abs(row["headX"] - row["innerX"]) > 1
                       or abs(row["headW"] - row["innerW"]) > 1
                       or abs(row["actionRight"] - row["headRight"]) > 5 or row["missed"]]
    reporter.add("geometry", f"{len(PAGE_KEYS)} 屏标题同位、操作靠右且可命中",
                 len(layouts) == len(PAGE_KEYS) and spread <= 1 and not geometry_errors,
                 f"采样页={[row['key'] for row in layouts]}；标题坐标极差={spread:.2f}px；几何/命中错误={geometry_errors}")
    try:
        active = await page.active_page()
        reporter.add("navigation", "导航终态只有一页可见", True, "")
        log(f"最终停靠页: {active}")
    except UiCheckError as exc:
        reporter.add("navigation", "导航终态只有一页可见", False, str(exc))

    # ---- 滚轮：只有长页到达边界才切页 ----
    try:
        await page.go_to("status")
        long_key = await page.longest_page(300)
        if long_key is None:
            for name in ("长页中段滚轮不切页", "到达底部后滚轮切下一页"):
                reporter.skip("navigation", name, "没有纵向可滚动的长页（内容不足以验证边界）")
        else:
            index = PAGE_KEYS.index(long_key)
            await page.go_to(long_key)
            stage = await page.stage_rect()
            cx = stage["x"] + stage["w"] / 2
            cy = stage["y"] + stage["h"] / 2
            await page.set_scroll(long_key, "middle")
            middle = await page.active_scroll()
            await page.wheel(cx, cy, 160)
            await asyncio.sleep(0.3)
            after_mid = await page.active_scroll()
            reporter.add(
                "navigation",
                "长页中段滚轮不切页",
                after_mid.get("key") == long_key
                and int(after_mid.get("scrollTop") or 0) > int(middle.get("scrollTop") or 0),
                f"中段滚轮后停在 {after_mid.get('key')!r}，scrollTop "
                f"{middle.get('scrollTop')} → {after_mid.get('scrollTop')}（期望仍在 {long_key} 且继续下滚）",
            )

            target_ok = index + 1 < len(PAGE_KEYS)
            await page.set_scroll(long_key, "bottom")
            await asyncio.sleep(0.9)  # 越过滚轮切换锁
            await page.wheel(cx, cy, 160)
            await asyncio.sleep(0.9)
            try:
                after_bottom = await page.active_scroll()
                landed = after_bottom.get("key")
            except UiCheckError:
                landed = None
            await page.settle()
            expected = PAGE_KEYS[index + 1] if target_ok else long_key
            reporter.add(
                "navigation",
                "到达底部后滚轮切下一页",
                landed == expected,
                f"底部滚轮后停在 {landed!r}（期望 {expected!r}）",
            )
    except UiCheckError as exc:
        for name in ("长页中段滚轮不切页", "到达底部后滚轮切下一页"):
            reporter.add("navigation", name, False, str(exc))

    # ---- 空对话/会话：内容已完整可见时，不应被隐形高度多消费一次滚轮 ----
    for key, expected in (("chat", "history"), ("history", "tasks")):
        check_name = f"空{'对话' if key == 'chat' else '会话'}页一次滚轮切下一页"
        try:
            await page.go_to(key)
            await asyncio.sleep(0.9)  # 越过上一项滚轮锁
            probe = await page.evaluate(
                """((key) => {
                  const p = document.getElementById('page-' + key);
                  const empty = p.querySelector('.screen-empty');
                  const r = empty && empty.getBoundingClientRect();
                  const st = empty && getComputedStyle(empty);
                  return {
                    empty: Boolean(empty && r.width > 1 && r.height > 1 && st.display !== 'none'),
                    scrollHeight: p.scrollHeight,
                    clientHeight: p.clientHeight,
                    scrollTop: p.scrollTop,
                  };
                })("""
                + repr(key)
                + ")"
            )
            reporter.add(
                "navigation",
                f"空页无无效纵向滚动（{key}）",
                bool(probe.get("empty"))
                and int(probe.get("scrollHeight") or 0) <= int(probe.get("clientHeight") or 0) + 1,
                f"empty={probe.get('empty')} scrollHeight/clientHeight="
                f"{probe.get('scrollHeight')}/{probe.get('clientHeight')} scrollTop={probe.get('scrollTop')}",
            )
            stage = await page.stage_rect()
            await page.wheel(stage["x"] + stage["w"] / 2, stage["y"] + stage["h"] / 2, 160)
            await asyncio.sleep(0.9)
            landed = await page.active_page()
            reporter.add(
                "navigation",
                check_name,
                landed == expected,
                f"一次向下滚轮后停在 {landed!r}（期望 {expected!r}）",
            )
        except UiCheckError as exc:
            reporter.add("navigation", f"空页无无效纵向滚动（{key}）", False, str(exc))
            reporter.add("navigation", check_name, False, str(exc))

    # ---- 日志：外层不得有空白滚动；内部长日志读到底后才允许切页 ----
    try:
        await page.go_to("logs")
        await page.evaluate("(() => { const a = document.getElementById('logAuto'); if (a && a.checked) a.click(); })()")
        probe = await page.evaluate(
            """(() => {
              const p = document.getElementById('page-logs');
              const log = document.getElementById('logContent');
              const r = log.getBoundingClientRect();
              return { outerH: p.scrollHeight, outerClient: p.clientHeight, logH: log.scrollHeight,
                logClient: log.clientHeight, x: r.left + r.width / 2, y: r.top + r.height / 2 };
            })()"""
        ) or {}
        reporter.add(
            "navigation",
            "日志页外层无无效滚动",
            int(probe.get("outerH") or 0) <= int(probe.get("outerClient") or 0) + 1,
            f"外层 scrollHeight/clientHeight={probe.get('outerH')}/{probe.get('outerClient')}",
        )
        await asyncio.sleep(0.9)
        await page.wheel(float(probe["x"]), float(probe["y"]), 180)
        await asyncio.sleep(0.3)
        internal = await page.evaluate(
            "(() => ({ top: document.getElementById('logContent').scrollTop, key: document.querySelector('.panel[aria-hidden=\"false\"]')?.id }))()"
        ) or {}
        reporter.add(
            "navigation",
            "长日志内部先滚动阅读",
            int(internal.get("top") or 0) > 0,
            f"长日志第一次滚轮后内部 scrollTop={internal.get('top')}（应大于 0，页面仍读日志）",
        )
        await page.evaluate("(() => { const l = document.getElementById('logContent'); l.scrollTop = l.scrollHeight; })()")
        await asyncio.sleep(0.9)
        await page.wheel(float(probe["x"]), float(probe["y"]), 180)
        await asyncio.sleep(0.9)
        landed = await page.active_page()
        reporter.add(
            "navigation",
            "长日志内部先滚动再切页",
            int(internal.get("top") or 0) > 0 and landed == "chat",
            f"内部首滚 scrollTop={internal.get('top')}；内部到底后落在 {landed!r}（期望 chat）",
        )

        await page.go_to("logs")
        await page.evaluate("(() => { const p = document.getElementById('page-logs'); const l = document.getElementById('logContent'); p.scrollTop = 0; l.textContent = '短日志'; l.scrollTop = 0; })()")
        await asyncio.sleep(0.9)
        await page.wheel(float(probe["x"]), float(probe["y"]), 180)
        await asyncio.sleep(0.9)
        short_landed = await page.active_page()
        reporter.add(
            "navigation",
            "短日志一次滚轮切下一页",
            short_landed == "chat",
            f"短日志一次向下滚轮后落在 {short_landed!r}（期望 chat）",
        )
    except UiCheckError as exc:
        reporter.add("navigation", "日志页外层无无效滚动", False, str(exc))
        reporter.add("navigation", "长日志内部先滚动再切页", False, str(exc))
        reporter.add("navigation", "长日志内部先滚动阅读", False, str(exc))
        reporter.add("navigation", "短日志一次滚轮切下一页", False, str(exc))

    # ---- 向上翻回长页：应回到标题顶端，而不是恢复上次的阅读中段 ----
    try:
        await page.go_to("status")
        long_key = await page.longest_page(120)
        index = PAGE_KEYS.index(long_key) if long_key else -1
        if long_key is None or index + 1 >= len(PAGE_KEYS):
            reporter.skip("navigation", "向上翻回长页回到页面顶端", "没有带后继页的可滚动长页")
        else:
            later_key = PAGE_KEYS[index + 1]
            await page.go_to(long_key)
            await page.set_scroll(long_key, "middle")
            before = await page.active_scroll()
            saved = int(before.get("scrollTop") or 0)
            await page.go_to(later_key)
            stage = await page.stage_rect()
            await asyncio.sleep(0.9)
            await page.wheel(stage["x"] + stage["w"] / 2, stage["y"] + stage["h"] / 2, -160)
            await asyncio.sleep(0.9)
            after = await page.active_scroll()
            restored = int(after.get("scrollTop") or 0)
            reporter.add(
                "navigation",
                "向上翻回长页回到页面顶端",
                saved > 0 and after.get("key") == long_key and restored <= 1,
                f"{long_key} 离开前 scrollTop={saved}，从 {later_key} 向上翻回后 key={after.get('key')!r} "
                f"scrollTop={restored}（期望 0）",
            )
    except UiCheckError as exc:
        reporter.add("navigation", "向上翻回长页回到页面顶端", False, str(exc))

    # ---- 回顶后焦点也应落在首屏，不得跟随旧滚动位置到页面中段 ----
    try:
        await page.go_to("status")
        long_key = await page.longest_page(300)
        index = PAGE_KEYS.index(long_key) if long_key else -1
        if long_key is None or index + 1 >= len(PAGE_KEYS):
            reporter.skip("navigation", "回退长页后焦点在首屏", "没有带后继页的可滚动长页")
        else:
            later_key = PAGE_KEYS[index + 1]
            await page.go_to(long_key)
            await page.set_scroll(long_key, "middle")
            before = await page.active_scroll()
            saved = int(before.get("scrollTop") or 0)
            await page.go_to(later_key)
            await page.go_to(long_key)
            await page.settle()
            state = await page.focus_state()
            restored = int(state.get("scrollTop") or 0)
            reporter.add(
                "navigation",
                "回退长页后焦点在首屏",
                saved > 0
                and bool(state.get("inStage"))
                and bool(state.get("visible"))
                and state.get("panelKey") == long_key
                and restored <= 1,
                f"{long_key} scrollTop={saved} → {restored}（期望 0），焦点={state.get('tag')} "
                f"在首屏={state.get('visible')} 所属页={state.get('panelKey')} rect={state.get('rect')}",
            )
    except UiCheckError as exc:
        reporter.add("navigation", "回退长页后焦点在首屏", False, str(exc))

    # ---- 连续导航：按页键算出步数，快速 next 必须累计到目标 ----
    try:
        await page.go_to("status")
        await page.settle()
        steps = PAGE_KEYS.index("chat") - PAGE_KEYS.index("status")
        result = await page.call(_JS_RAPID_NEXT, steps)
        if not result or not result.get("ok"):
            raise UiCheckError(f"连续 next 触发失败: {(result or {}).get('reason')}")
        await page.settle()
        await asyncio.sleep(1.1)
        landed_raw = await page.active_page()
        expected = "chat"
        reporter.add(
            "navigation",
            "连续导航最终目标正确",
            landed_raw == expected,
            f"{steps} 次快速 next 后停在 {landed_raw!r}（期望 {expected!r}，意图需按顺序累计）",
        )
    except UiCheckError as exc:
        reporter.add("navigation", "连续导航最终目标正确", False, str(exc))

    # ---- 转场中内容区真正不可交互（真实点击/键入/程序化聚焦都打不进去），导航仍可合并意图 ----
    try:
        await page.go_to("settings")
        await page.settle()
        reduced = bool(await page.evaluate(_JS_REDUCED))
        point = await page.call(_JS_INPUT_POINT, "settings")
        if not point:
            raise UiCheckError("settings 页找不到可见输入框，无法验证内容区真实交互")
        px, py = float(point["x"]), float(point["y"])
        if reduced:
            # 减少动态没有转场窗口：内容区必须立刻可用（聚焦/点击真的生效）
            armed = await page.call(_JS_LOCK_ARM, point.get("id")) or {}
            await page.click_at(px, py)
            result = await page.call(_JS_LOCK_RESULT) or {}
            clicks_in = list(result.get("clicks") or [])
            pointer_in = list(result.get("pointer") or [])
            nav_outside = bool(await page.evaluate(_JS_NAV_OUTSIDE))
            merge = await page.call(_JS_CLICK_DOT, "approvals") or {}
            await page.settle()
            await asyncio.sleep(0.9)
            landed = await page.active_page()
            reporter.add(
                "navigation",
                "转场中内容区锁定且导航可合并意图",
                bool(result.get("focusWorked")) and bool(any(clicks_in)) and bool(result.get("activeInStage"))
                and nav_outside and landed == "approvals",
                f"减少动态=True 无转场窗口，内容区应可用：点击进舞台={clicks_in} 指针进舞台={pointer_in} "
                f"程序化聚焦生效={result.get('focusWorked')}（目标 {armed.get('targetId')}）"
                f"当前焦点在舞台内={result.get('activeInStage')} inert={result.get('inert')}，"
                f"点 dots 后停在 {landed!r}（期望 approvals）",
            )
        else:
            begin = await page.call(_JS_LOCK_BEGIN) or {}
            if not begin.get("ok"):
                raise UiCheckError(f"无法启动跨组转场: {begin.get('reason')}")
            await page.call(_JS_LOCK_ARM, point.get("id"))
            await page.click_at(px, py)
            await page.press_key("z", "KeyZ", 90, "z")
            result = await page.call(_JS_LOCK_RESULT) or {}
            nav_outside = bool(await page.evaluate(_JS_NAV_OUTSIDE))
            merge = await page.call(_JS_CLICK_DOT, "approvals") or {}
            if not merge.get("ok"):
                raise UiCheckError(f"无法点击 dots 合并意图: {merge.get('reason')}")
            await page.settle()
            await asyncio.sleep(0.9)
            landed = await page.active_page()
            clicks_in = list(result.get("clicks") or [])
            keys_in = list(result.get("keys") or [])
            reporter.add(
                "navigation",
                "转场中内容区锁定且导航可合并意图",
                bool(result.get("inert"))
                and not any(clicks_in)
                and not any(keys_in)
                and not bool(result.get("focusWorked"))
                and not bool(result.get("valuesChanged"))
                and not bool(result.get("activeInStage"))
                and nav_outside
                and landed == "approvals",
                f"减少动态=False inert={result.get('inert')} 点击点={point.get('id') or point} "
                f"点击进舞台={clicks_in} 指针进舞台={result.get('pointer')} 键盘进舞台={keys_in} "
                f"程序化聚焦生效={result.get('focusWorked')}（目标 {result.get('focusTag')}）"
                f"当前焦点在舞台内={result.get('activeInStage')}（{result.get('activeTag')}）"
                f"输入值变化={result.get('valuesChanged')} 导航在舞台外且可用={nav_outside}，"
                f"点 dots 后停在 {landed!r}（期望 approvals）",
            )
    except UiCheckError as exc:
        reporter.add("navigation", "转场中内容区锁定且导航可合并意图", False, str(exc))

    # ---- 普通正文可选中：拖拽监听不得全局禁选 ----
    try:
        await page.go_to("settings")
        await page.settle()
        text_page = "history"
        await page.go_to(text_page)
        await page.settle()
        await page.wait_for(
            "(() => { const p = document.getElementById('page-" + text_page + "');"
            " return !!p && Array.from(p.querySelectorAll('.rv')).every(el =>"
            " getComputedStyle(el).transform === 'none' && !el.getAnimations().some(a =>"
            " a.playState === 'running' || a.playState === 'pending')); })()"
        )
        target = await page.call(_JS_TEXT_POINT, text_page)
        if not target:
            reporter.skip("navigation", "正文可选中且不误切页", "该页没有可双击选词的正文块")
        else:
            await page.double_click_at(float(target["x"]), float(target["y"]))
            await asyncio.sleep(0.25)
            selection = await page.evaluate(_JS_SELECTION)
            landed = await page.active_page()
            reporter.add(
                "navigation",
                "正文可选中且不误切页",
                bool((selection or "").strip()) and landed == text_page,
                f"双击「{target.get('text')}」后选中={selection!r}（期望非空），"
                f"落在 {landed!r}（期望 {text_page!r}）",
            )
    except UiCheckError as exc:
        reporter.add("navigation", "正文可选中且不误切页", False, str(exc))

    # ---- 拖拽：一次手势最多一页，且不选中文字 ----
    pair = _pick_drag_page()
    try:
        if pair is None:
            reporter.skip("navigation", "拖拽最多切一页且不选文字", "缺少可拖拽的同组页对")
            reporter.skip("navigation", "慢速小幅拖拽回弹", "缺少可拖拽的同组页对")
            reporter.skip("navigation", "反向甩回不切页", "缺少可拖拽的同组页对")
        else:
            start_key, next_key = pair
            await page.go_to(start_key)
            await page.settle()
            point = await page.call(_JS_DRAG_POINT, start_key)
            if not point:
                raise UiCheckError("找不到可拖拽的内容区落点（全被交互控件覆盖）")
            await page.call(_JS_SAMPLER_START, list(PAGE_KEYS))
            try:
                await page.drag(point["x"] + 180, point["y"], point["x"] - 240, point["y"], steps=12)
                await asyncio.sleep(0.8)
            finally:
                sampled = await page.call(_JS_SAMPLER_STOP)
            await page.settle()
            frames = list((sampled or {}).get("frames") or [])
            selection = await page.evaluate(_JS_SELECTION)
            landed = await page.active_page()
            both_visible = any(
                float(((frame.get("pages") or {}).get(start_key) or {}).get("clipW") or 0) > 0.5
                and float(((frame.get("pages") or {}).get(next_key) or {}).get("clipW") or 0) > 0.5
                for frame in frames
            )
            reporter.add(
                "navigation",
                "拖拽最多切一页且不选文字",
                landed == next_key and both_visible and not (selection or "").strip(),
                f"从 {start_key} 左拖 420px（3 页距离）落到 {landed!r}（期望只 +1 → {next_key!r}）；"
                f"拖拽中双页同时可见={both_visible}；选中文字={selection!r}",
            )

            # 未过阈值：慢速小幅拖拽必须回弹。
            # 快速甩动是另一条合法提交路径（速度 > DRAG_VELOCITY），由「拖拽最多切一页」覆盖；
            # 这里用 45ms/步的慢速手势（≈0.19 px/ms），只验证位移不足时回弹，避免速度判定造成偶发。
            await page.go_to(start_key)
            await page.settle()
            slow_path = [(point["x"] + 40 - 7 * step, point["y"]) for step in range(11)]
            await page.drag_path(slow_path, step_ms=45.0)
            await asyncio.sleep(0.6)
            await page.settle()
            bounced = await page.active_page()
            scroll_after = await page.active_scroll()
            reporter.add(
                "navigation",
                "慢速小幅拖拽回弹",
                bounced == start_key and abs(int(scroll_after.get("scrollTop") or 0)) <= 2,
                f"慢速左拖 70px（未到 140px 距离阈值）后停在 {bounced!r}（期望 {start_key!r}），"
                f"scrollTop={scroll_after.get('scrollTop')}",
            )

            # 反向甩回：向外拖（激活但未过阈值）后反向快速甩回，速度方向是撤销，必须回弹
            await page.go_to(start_key)
            await page.settle()
            x0, y0 = float(point["x"]), float(point["y"])
            await page.drag_path(
                [
                    (x0, y0),
                    (x0 - 18, y0),
                    (x0 - 36, y0),
                    (x0 - 54, y0),
                    (x0 - 70, y0),
                    (x0 - 45, y0),
                    (x0 - 12, y0),
                    (x0 + 16, y0),
                    (x0 + 32, y0),
                ],
                step_ms=10.0,
            )
            await asyncio.sleep(0.6)
            await page.settle()
            reversed_to = await page.active_page()
            reporter.add(
                "navigation",
                "反向甩回不切页",
                reversed_to == start_key,
                f"向外拖 70px 后反向甩回 +32px，停在 {reversed_to!r}（期望回弹 {start_key!r}）",
            )
    except UiCheckError as exc:
        reporter.add("navigation", "拖拽最多切一页且不选文字", False, str(exc))
        reporter.add("navigation", "慢速小幅拖拽回弹", False, str(exc))
        reporter.add("navigation", "反向甩回不切页", False, str(exc))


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
    except UiCheckError as exc:
        env.reporter.add("accessibility", "导航可访问性基线", False, str(exc))

    # ---- 减少动态：转场不得出现中间宽度 ----
    try:
        await page.go_to("status")
        await page.settle()
        frames, stage_w, _ = await page.click_and_sample("logs", 500)
        partial = 0
        for frame in frames:
            for entry in (frame.get("pages") or {}).values():
                width = float((entry or {}).get("clipW") or 0.0)
                if 0.5 < width < stage_w - 0.5:
                    partial += 1
                    break
        env.reporter.add(
            "accessibility",
            "减少动态下转场无动画",
            partial == 0,
            f"{partial} 帧出现中间宽度（期望直接交换到目标页宽 {stage_w:.0f}px）",
        )
    except UiCheckError as exc:
        env.reporter.add("accessibility", "减少动态下转场无动画", False, str(exc))

    # ---- 抽屉：命中区、开合路径与 Escape ----

    # ---- 子栏目可发现性：宽屏直接看到名称，窄屏才默认折叠 ----
    try:
        await page.open(page.base_url)  # 默认态来自新文档，不能继承前序导航测试的开合状态。
        await page.go_to("chat")
        await page.settle()
        visible_pages = await page.evaluate(
            """(() => {
              const bar = document.getElementById('subbar');
              const buttons = Array.from(bar.querySelectorAll('[data-page]'));
              return {
                open: bar.classList.contains('open'),
                labels: buttons.map((b) => (b.textContent || '').trim()),
                allVisible: buttons.length > 0 && buttons.every((b) => {
                  const r = b.getBoundingClientRect();
                  const st = getComputedStyle(b);
                  return r.left >= 0 && r.right <= innerWidth && r.width > 1 && r.height > 1
                    && st.visibility !== 'hidden' && Number(st.opacity || 1) > 0.05;
                }),
              };
            })()"""
        ) or {}
        wide = int(str(env.args.viewport).lower().split("x")[0]) >= 1100
        labels_ok = visible_pages.get("labels") == ["测试对话", "会话", "任务"]
        env.reporter.add(
            "accessibility",
            "宽屏子栏目默认可见，窄屏默认折叠",
            labels_ok and (
                bool(visible_pages.get("open")) and bool(visible_pages.get("allVisible"))
                if wide else not visible_pages.get("open")
            ),
            f"viewport={env.args.viewport} open={visible_pages.get('open')} "
            f"allVisible={visible_pages.get('allVisible')} labels={visible_pages.get('labels')}",
        )
    except UiCheckError as exc:
        env.reporter.add("accessibility", "宽屏子栏目默认可见，窄屏默认折叠", False, str(exc))

    # ---- 展开侧栏不能覆盖宽内容页：设置页在 1266px 下原来会被遮住 69px ----
    try:
        wide = int(str(env.args.viewport).lower().split("x")[0]) >= 1100
        if not wide:
            env.reporter.skip("accessibility", "宽屏展开侧栏不遮挡正文", "窄屏采用覆盖式折叠抽屉")
        else:
            await page.go_to("settings")
            await page.settle()
            clearance = await page.evaluate(
                """(() => {
                  const bar = document.getElementById('subbar').getBoundingClientRect();
                  const content = document.querySelector('#page-settings .panel-in').getBoundingClientRect();
                  return { sidebarRight: bar.right, contentLeft: content.left, gap: content.left - bar.right };
                })()"""
            ) or {}
            env.reporter.add(
                "accessibility",
                "宽屏展开侧栏不遮挡正文",
                float(clearance.get("gap") or 0) >= 8,
                f"侧栏右缘={clearance.get('sidebarRight')} 正文左缘={clearance.get('contentLeft')} "
                f"间距={clearance.get('gap')}（需 ≥8px）",
            )
    except UiCheckError as exc:
        env.reporter.add("accessibility", "宽屏展开侧栏不遮挡正文", False, str(exc))

    # ---- 开合顺滑：正文不能跳宽，侧栏不能越过终态回弹 ----
    try:
        await page.set_reduced_motion(False)
        motion = await page.call(
            """async () => {
              const bar = document.getElementById('subbar');
              const tab = bar.querySelector('.drawer-tab');
              const content = document.querySelector('#page-status .panel-in');
              const rect = () => { const r = content.getBoundingClientRect(); return { left: r.left, width: r.width }; };
              if (!bar.classList.contains('open')) { tab.click(); await new Promise(r => setTimeout(r, 500)); }
              const before = rect();
              tab.click();
              await new Promise(r => setTimeout(r, 500));
              const closed = rect();
              tab.click();
              const positions = [];
              const start = performance.now();
              while (performance.now() - start < 500) {
                await new Promise(requestAnimationFrame);
                positions.push(bar.getBoundingClientRect().left);
              }
              const final = rect();
              return { before, closed, final, positions, duration: getComputedStyle(bar).transitionDuration };
            }"""
        ) or {}
        def same_rect(a, b):
            return abs(float(a.get("left") or 0) - float(b.get("left") or 0)) <= 0.5 and abs(float(a.get("width") or 0) - float(b.get("width") or 0)) <= 0.5
        stable = same_rect(motion.get("before") or {}, motion.get("closed") or {}) and same_rect(
            motion.get("before") or {}, motion.get("final") or {}
        )
        env.reporter.add(
            "accessibility",
            "侧栏开合不引起正文重排",
            stable,
            f"before={motion.get('before')} closed={motion.get('closed')} final={motion.get('final')}",
        )
        positions = [float(x) for x in motion.get("positions") or []]
        duration_ms = max((float(x.rstrip("s")) for x in str(motion.get("duration") or "0").split(",")), default=0.0) * 1000
        env.reporter.add(
            "accessibility",
            "侧栏动画短且不越界回弹",
            bool(positions) and max(positions) <= 0.5 and duration_ms <= 250,
            f"最大 left={max(positions) if positions else None}（终态 0，不应 >0.5），transition={motion.get('duration')}",
        )
    except UiCheckError as exc:
        env.reporter.add("accessibility", "侧栏开合不引起正文重排", False, str(exc))
        env.reporter.add("accessibility", "侧栏动画短且不越界回弹", False, str(exc))
    finally:
        await page.set_reduced_motion(True)
    try:
        await page.go_to("status")
        # 宽屏默认展开后，先收起来再独立验证开合路径；不把初始状态当测试假设。
        await page.press_key("Escape", "Escape", 27)
        await asyncio.sleep(0.25)
        await page.settle()
        drawer = await page.evaluate(_JS_DRAWER_STATE) or {}
        if not drawer.get("ok"):
            raise UiCheckError(str(drawer.get("detail") or "抽屉把手不可探测"))
        env.reporter.add(
            "accessibility",
            "抽屉齿条命中区（指针≥24px / 触摸≥44px）",
            float(drawer.get("visualWidth") or 0) <= 20
            and int(drawer.get("hitWidth") or 0) >= 44
            and int(drawer.get("hitHeight") or 0) >= 44
            and bool(drawer.get("centerIsTab")),
            f"视觉 {drawer.get('visualWidth')}x{drawer.get('visualHeight')}，"
            f"命中 {drawer.get('hitWidth')}x{drawer.get('hitHeight')}（需 ≥44 才能覆盖 ≥24 指针与 44 触摸），"
            f"tabLeft={drawer.get('tabLeft')} tabWidth={drawer.get('tabWidth')} "
            f"rackLeft={drawer.get('rackLeft')} hitLeft={drawer.get('hitLeft')} probeRight={drawer.get('probeRight')}",
        )

        await page.evaluate(
            "(() => { const t = document.querySelector('.drawer-tab'); if (t) t.focus();"
            " return document.activeElement === t; })()"
        )
        await page.press_key("Enter", "Enter", 13, "\r")
        await asyncio.sleep(0.25)
        opened = await page.evaluate(_JS_DRAWER_STATE) or {}
        await page.press_key(" ", "Space", 32, " ")
        await asyncio.sleep(0.25)
        closed = await page.evaluate(_JS_DRAWER_STATE) or {}
        env.reporter.add(
            "accessibility",
            "抽屉 Enter/Space 可开合",
            bool(opened.get("open")) and opened.get("expanded") == "true" and not closed.get("open"),
            f"Enter 后 open={opened.get('open')} aria-expanded={opened.get('expanded')!r}，"
            f"Space 后 open={closed.get('open')}",
        )

        probe = await page.evaluate(_JS_DRAWER_STATE) or {}
        rect = await page.evaluate(
            "(() => { const r = document.querySelector('.drawer-tab').getBoundingClientRect();"
            " return { left: r.left, top: r.top, w: r.width, h: r.height }; })()"
        ) or {}
        x = float(rect["left"]) + float(rect["w"]) / 2
        y = float(rect["top"]) + float(rect["h"]) / 2

        await page.cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 600, "y": 300})
        await asyncio.sleep(0.1)
        await page.cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        await asyncio.sleep(0.25)
        hovered = await page.evaluate(_JS_DRAWER_STATE) or {}
        env.reporter.add(
            "accessibility",
            "侧栏悬停自动打开",
            bool(hovered.get("open")),
            f"鼠标移入后 open={hovered.get('open')}（应打开）",
        )

        await page.cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        await asyncio.sleep(0.25)
        hover_opened = await page.evaluate(_JS_DRAWER_STATE) or {}
        open_rect = await page.evaluate(
            "(() => { const r = document.querySelector('.drawer-tab').getBoundingClientRect();"
            " return { left: r.left, top: r.top, w: r.width, h: r.height }; })()"
        ) or {}
        await page.click_at(float(open_rect["left"]) + float(open_rect["w"]) / 2, float(open_rect["top"]) + float(open_rect["h"]) / 2)
        await asyncio.sleep(0.25)
        clicked_open = await page.evaluate(_JS_DRAWER_STATE) or {}
        env.reporter.add(
            "accessibility",
            "侧栏悬停打开后点击关闭",
            bool(hover_opened.get("open")) and not clicked_open.get("open"),
            f"hover open={hover_opened.get('open')}，点击后 open={clicked_open.get('open')}",
        )

        await page.evaluate("(() => { const t = document.querySelector('.drawer-tab'); t.focus(); return true; })()")
        await page.press_key("Enter", "Enter", 13, "\r")
        await page.press_key("Escape", "Escape", 27)
        await asyncio.sleep(0.25)
        after_escape = await page.evaluate(_JS_DRAWER_STATE) or {}
        focus_after = await page.focus_state()
        env.reporter.add(
            "accessibility",
            "抽屉 Escape 关闭并归还焦点",
            not after_escape.get("open")
            and focus_after.get("tag") == str(drawer.get("tag") or "button")
            and focus_after.get("visible") is True,
            f"Escape 后 open={after_escape.get('open')}，焦点={focus_after.get('tag')} visible={focus_after.get('visible')}",
        )
    except UiCheckError as exc:
        for name in ("抽屉齿条命中区（指针≥24px / 触摸≥44px）", "抽屉 Enter/Space 可开合",
                     "侧栏悬停自动打开", "侧栏悬停打开后点击关闭", "抽屉 Escape 关闭并归还焦点"):
            env.reporter.add("accessibility", name, False, str(exc))

    # ---- dots：Enter / Space 切页 ----
    try:
        await page.go_to("status")
        await page.settle()
        dots = list(await page.evaluate(_JS_DOTS) or [])
        if not dots:
            raise UiCheckError("分页 dots 缺失")
        await page.evaluate(
            "(() => { const d = document.querySelector('#dots [data-page=\"persona\"]');"
            " if (d) d.focus(); return document.activeElement === d; })()"
        )
        await page.press_key("Enter", "Enter", 13, "\r")
        await page.settle()
        await asyncio.sleep(0.9)
        first = await page.evaluate(
            "(() => ({ active: (document.activeElement && document.activeElement.dataset) ? "
            "document.activeElement.dataset.page || null : null, "
            "on: Array.from(document.querySelectorAll('#dots [data-page]')).filter((d) => d.classList.contains('on')).map((d) => d.dataset.page) }))()"
        ) or {}
        page_now = await page.active_page()
        await page.evaluate(
            "(() => { const d = document.querySelector('#dots [data-page=\"plugins\"]');"
            " if (d) d.focus(); return document.activeElement === d; })()"
        )
        await page.press_key(" ", "Space", 32, " ")
        await page.settle()
        await asyncio.sleep(0.9)
        page_space = await page.active_page()
        env.reporter.add(
            "accessibility",
            "dots 支持 Enter/Space 切页",
            page_now == "persona" and page_space == "plugins" and first.get("on") == ["persona"],
            f"Enter → {page_now!r}（期望 persona，on={first.get('on')}），Space → {page_space!r}（期望 plugins）",
        )
    except UiCheckError as exc:
        env.reporter.add("accessibility", "dots 支持 Enter/Space 切页", False, str(exc))

    # ---- 键盘导航后焦点落在新页视口内 ----
    try:
        await page.go_to("memories")
        await page.settle()
        seeded = await page.evaluate(
            "(() => { const panel = document.getElementById('page-memories');"
            " const el = panel && panel.querySelector('button, input, [tabindex=\"0\"]');"
            " if (!el) return false; el.focus(); return document.activeElement === el; })()"
        )
        if not seeded:
            log("memories 页没有可聚焦控件，改用页面容器")
        await page.press_key("ArrowRight", "ArrowRight", 39)
        await page.settle()
        await asyncio.sleep(0.5)
        state = await page.focus_state()
        landed = await page.active_page()
        env.reporter.add(
            "accessibility",
            "键盘切页后焦点在新页视口内",
            landed == "persons" and bool(state.get("inStage")) and bool(state.get("visible"))
            and state.get("panelKey") == "persons",
            f"落点 {landed!r}（期望 persons），焦点={state.get('tag')} 在舞台内={state.get('inStage')} "
            f"在面板视口内={state.get('visible')} 所属页={state.get('panelKey')} "
            f"rect={state.get('rect')} 面板={state.get('panel')}",
        )
    except UiCheckError as exc:
        env.reporter.add("accessibility", "键盘切页后焦点在新页视口内", False, str(exc))

    if not env.args.reduce_motion:
        await page.set_reduced_motion(False)


async def api_facts(
    env: CheckEnv,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> Any:
    """直接读写夹具服务的真实 API 事实，用于和页面叙事状态对照。"""
    url = f"{env.page.base_url}{path}"
    status, payload = await asyncio.to_thread(
        http_json, url, ADMIN_TOKEN, 5.0, method=method, body=body
    )
    if status != 200:
        raise FixtureError(f"{path} 读取失败（HTTP {status}）: {payload}")
    return payload


def ring_growth_verdict(samples: list[dict[str, Any]]) -> tuple[bool, str]:
    """用年轮圆弧半径随时间的变化，判定“生成动画”是否真的播放。

    空库从 0 跳到 2 条记忆时，两环应在 900ms 内由小长大：
    前 250ms 的最大半径必须明显小于终值，950ms 后必须到达终值（第 2 环 30+36=66px）。
    若实现只是首帧硬弹出，早期采样就会直接等于终值。
    """
    if not samples:
        return False, "未观测到以年轮中心为圆心的圆弧（生成动画路径未执行）"
    start = min(float(item["t"]) for item in samples)
    early = [float(item["r"]) for item in samples if float(item["t"]) - start <= 250.0]
    late = [float(item["r"]) for item in samples if float(item["t"]) - start >= 950.0]
    if not early or not late:
        return False, f"采样不足：early={len(early)} late={len(late)} total={len(samples)}"
    max_early = max(early)
    max_late = max(late)
    ok = max_early < 50.0 and 63.0 <= max_late <= 69.0
    return ok, (
        f"最大半径 早期(≤250ms) {max_early:.1f}px / 晚期(≥950ms) {max_late:.1f}px"
        f"（期望早期<50，晚期≈66；样本 {len(samples)}）"
    )


def first_frame_ring_verdict(samples: list[dict[str, Any]]) -> tuple[bool, str]:
    """暖库首屏：历史记忆必须以完成态出现，绝不能从 0 重新生长。"""
    if not samples:
        return False, "未观测到年轮圆弧（首屏未绘制历史记忆）"
    start = min(float(item["t"]) for item in samples)
    early = [float(item["r"]) for item in samples if float(item["t"]) - start <= 250.0]
    if not early:
        return False, f"首帧采样为空（总 {len(samples)}）"
    max_early = max(early)
    ok = 63.0 <= max_early <= 69.0
    return ok, (
        f"首帧(前 250ms)最大半径 {max_early:.1f}px"
        f"（暖库历史记忆应直接为完成态 ≈66，若 <50 说明又被当成新增生长）"
    )


def pixel_diff(left: list[Any] | None, right: list[Any] | None) -> float | None:
    """两帧抽样像素的差异率：通道差 >10 的比例。"""
    if not left or not right or len(left) != len(right):
        return None
    return sum(1 for a, b in zip(left, right) if abs(int(a) - int(b)) > 10) / len(left)


def time_layer_verdict(sampled: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """跨组 1200ms：三段时间层真的落笔、终态清理、收尾无残墨。"""
    rows = [row for row in (sampled.get("rows") or []) if isinstance(row, dict)]
    order = ("accelerate", "elapse", "settle", "idle")
    phases = [str(row.get("phase")) for row in rows]
    first = {name: (phases.index(name) if name in phases else -1) for name in order}
    counts = {name: phases.count(name) for name in order}
    order_ok = all(first[name] >= 0 for name in order) and all(
        first[left] < first[right] for left, right in zip(order, order[1:])
    )

    # 世界位移差异（旁证：只能说明镜头在动，不能说明时间层落笔）
    phase_diff: dict[str, float] = {}
    for name in ("accelerate", "elapse", "settle"):
        diffs: list[float] = []
        previous: list[Any] | None = None
        for row in rows:
            if str(row.get("phase")) != name:
                previous = None
                continue
            if previous is not None:
                diff = pixel_diff(previous, row.get("pixels") or [])
                if diff is not None:
                    diffs.append(diff)
            previous = row.get("pixels") or []
        phase_diff[name] = max(diffs) if diffs else 0.0

    # 时间层落笔指纹：drawTimeRings 画出的压扁地面弧（ry≈0.2rx）在 stroke 时的 alpha
    arcs: dict[str, int] = {}
    ink: dict[str, float] = {}
    for name in ("accelerate", "elapse", "settle", "idle"):
        alphas = [
            float(a)
            for row in rows
            if str(row.get("phase")) == name
            for a in (row.get("alphas") or [])
        ]
        arcs[name] = sum(int(row.get("arcs") or 0) for row in rows if str(row.get("phase")) == name)
        ink[name] = max(alphas) if alphas else 0.0
    idle_arcs = int((sampled.get("idleA") or {}).get("arcs") or 0) + int(
        (sampled.get("idleB") or {}).get("arcs") or 0
    )
    layer_ok = (
        all(arcs[name] >= 3 for name in ("accelerate", "elapse", "settle"))
        and arcs["idle"] == 0
        and idle_arcs == 0
    )
    ink_ok = (
        all(ink[name] >= 0.02 for name in ("accelerate", "elapse", "settle"))
        and max(ink.values()) <= 0.45
    )
    # 缺少末段样本或整个沉积阶段没有落笔都不能通过。
    settle_rows = [row for row in rows if row.get("phase") == "settle"]
    settle_series = [max(row.get("alphas") or [0.0]) for row in settle_rows]
    tail_samples = [alpha for row, alpha in zip(settle_rows, settle_series) if (row.get("l") or 0) >= 0.85]
    tail_ink = max(tail_samples) if tail_samples else None
    settle_ink = ink["settle"]
    tail_ratio = (tail_ink / settle_ink) if (tail_ink is not None and settle_ink > 0) else None
    fade_monotonic = all(b <= a + 0.006 for a, b in zip(settle_series, settle_series[1:]))
    # 收尾既要肉眼不可见（≤0.02），也要相对本段峰值已经衰减过半（≤0.5），且整段没有回涨
    tail_ok = (
        tail_ink is not None
        and tail_ink <= 0.02
        and tail_ratio is not None
        and tail_ratio <= 0.5
        and fade_monotonic
    )

    progress = [float(row.get("p") or 0) for row in rows if str(row.get("phase")) != "missing"]
    monotonic = all(b >= a - 0.001 for a, b in zip(progress, progress[1:])) if progress else False
    reached_one = bool(progress) and abs(progress[-1] - 1.0) <= 0.001

    idle_a = (sampled.get("idleA") or {}).get("cam") or {}
    idle_b = (sampled.get("idleB") or {}).get("cam") or {}
    idle_time = idle_a.get("time") or {}
    idle_settled = (
        idle_time.get("phase") == "idle"
        and abs(float(idle_time.get("progress", -1)) - 1.0) <= 0.001
        and idle_a.get("active") is False
        and abs(float(idle_a.get("x") or 0) - 3) <= 0.02
        and (idle_b.get("time") or {}).get("phase") == "idle"
    )
    idle_diff = pixel_diff(
        (sampled.get("idleA") or {}).get("pixels"), (sampled.get("idleB") or {}).get("pixels")
    )
    idle_clean = idle_diff is not None and idle_diff <= 0.02
    # 终态必须是新段画面，而不是跨组前的旧画面
    before = sampled.get("before") or {}
    before_cam = before.get("cam") or {}
    before_x = float(before_cam.get("x") or 0)
    before_diff = pixel_diff(before.get("pixels"), (sampled.get("idleA") or {}).get("pixels"))
    drawn_new_ok = (
        abs(before_x) <= 0.02 and before_diff is not None and before_diff >= 0.05
    )

    text_draws = int(sampled.get("textDraws") or 0)

    ok = (
        order_ok
        and all(phase_diff[name] >= 0.03 for name in phase_diff)
        and layer_ok
        and ink_ok
        and tail_ok
        and monotonic
        and reached_one
        and idle_settled
        and idle_clean
        and drawn_new_ok
        and text_draws == 0
    )
    detail = {
        "order": order_ok,
        "counts": counts,
        "first": first,
        "phase_diff": {name: round(value, 4) for name, value in phase_diff.items()},
        "arcs": arcs,
        "ink": {name: round(value, 3) for name, value in ink.items()},
        "layer": layer_ok,
        "ink_ok": ink_ok,
        "tail_ok": tail_ok,
        "tail_ink": None if tail_ink is None else round(tail_ink, 4),
        "tail_ratio": None if tail_ratio is None else round(tail_ratio, 3),
        "fade_monotonic": fade_monotonic,
        "settle_series": [round(v, 4) for v in settle_series],
        "monotonic": monotonic,
        "reached_one": reached_one,
        "idle_settled": idle_settled,
        "idle_diff": None if idle_diff is None else round(idle_diff, 4),
        "before_x": before_x,
        "before_diff": None if before_diff is None else round(before_diff, 4),
        "text_draws": text_draws,
    }
    text = (
        f"阶段顺序={order_ok} 采样帧数={counts} 首现下标={first}"
        f"；时间层落笔 {arcs}（前三段每段须≥3，idle 须为 0）最大墨量 {detail['ink']}"
        f"；收尾墨量={detail['tail_ink']}（须≤0.02）占本段峰值={detail['tail_ratio']}（须≤0.5）"
        f" 逐帧衰减={'是' if detail.get('fade_monotonic') else '否'}"
        f"；固定步长整幅差异 {detail['phase_diff']}（须≥0.03）"
        f"；进度单调={monotonic} 终值=1 判定={reached_one}"
        f"；终态 {idle_time} x={idle_a.get('x')} active={idle_a.get('active')}"
        f"；静止差异={detail['idle_diff']}（须≤0.02）"
        f"；跨组前 x={before_x} 与终帧差异={detail['before_diff']}（须≥0.05）"
        f"；时间层文字绘制={text_draws}（须为 0）"
    )
    return ok, text, detail


def time_passage_verdict(sampled: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """status→session（world.to=1）：汇聚线只在跨组里出现，收尾必须跟包络一起归零。

    探针只认 `drawTimePassage` 的那四条曲线（单条二次曲线、横跨 ≥30% 画布宽），
    记的是 stroke 时的 alpha 与所在帧的相位；因此这条断言不会被别的淡墨（年轮/光尘/横纹）代替，
    也不会像整幅像素差异那样被世界位移淹没。
    """
    frames = [frame for frame in (sampled.get("frames") or []) if isinstance(frame, dict)]

    def lines_of(frame: dict[str, Any]) -> list[float]:
        return [float(a) for a in (frame.get("passage") or []) if isinstance(a, (int, float))]

    def phase_of(frame: dict[str, Any]) -> str:
        return str(frame.get("phase"))

    elapse = [frame for frame in frames if phase_of(frame) == "elapse"]
    elapse_ink = [max(lines_of(frame)) for frame in elapse if lines_of(frame)]
    peak = max(elapse_ink) if elapse_ink else 0.0
    tail_frames = [
        frame
        for frame in frames
        if phase_of(frame) == "settle"
        and isinstance(frame.get("local"), (int, float))
        and float(frame["local"]) >= 0.85
    ]
    tail_ink = [max(lines_of(frame)) for frame in tail_frames if lines_of(frame)]
    tail_worst = max(tail_ink) if tail_ink else 0.0
    idle_lines = sum(len(lines_of(frame)) for frame in frames if phase_of(frame) == "idle")

    frames_ok = len(frames) >= 20 and len(elapse_ink) >= 3
    # 正向锚点：流逝期满时四条线都在，且墨量与画面上其他图层同量级（否则探针根本没看到它们）
    anchor_ok = peak >= 0.1 and all(len(lines_of(frame)) >= 4 for frame in elapse if lines_of(frame))
    # 收尾：沉积段 l≥0.85 的帧里，汇聚线墨量必须已经退到峰值的四分之一以下、且肉眼不可见
    tail_ok = bool(tail_frames) and tail_worst <= 0.05 and tail_worst <= 0.25 * peak
    idle_a = (sampled.get("idleA") or {}).get("cam") or {}
    idle_time = idle_a.get("time") or {}
    before_x = float(((sampled.get("before") or {}).get("cam") or {}).get("x") or 0)
    terminal_ok = (
        sampled.get("target") == "session"
        and idle_time.get("phase") == "idle"
        and idle_a.get("active") is False
        and abs(float(idle_a.get("x") or 0) - 1) <= 0.02
        and abs(before_x) <= 0.02
        and idle_lines == 0
    )
    ok = frames_ok and anchor_ok and tail_ok and terminal_ok
    detail = {
        "target": sampled.get("target"),
        "frames": len(frames),
        "elapse_frames": len(elapse_ink),
        "peak": round(peak, 4),
        "anchor": anchor_ok,
        "tail_frames": len(tail_frames),
        "tail_ink": round(tail_worst, 4),
        "tail": tail_ok,
        "idle_lines": idle_lines,
        "terminal": terminal_ok,
    }
    text = (
        f"目标段={detail['target']} 帧数={detail['frames']}（须≥20）"
        f"；流逝期满汇聚线={detail['elapse_frames']} 帧、峰值墨量={detail['peak']}（须≥0.1 且每帧 4 条）"
        f"；沉积收尾帧={detail['tail_frames']} 汇聚线最浓={detail['tail_ink']}"
        f"（须≤0.05 且 ≤{round(0.25 * peak, 4)}，即随包络归零）"
        f"；idle 汇聚线={detail['idle_lines']}（须为 0）"
        f"；终态 x={idle_a.get('x')} active={idle_a.get('active')} {idle_time}（须为 session / idle）"
        f"；跨组前 x={before_x}"
    )
    return ok, text, detail


def time_layer_layer_negative_verdict(neg: dict[str, Any]) -> tuple[bool, str]:
    """layer 负控：只吞时间层落笔。

    时间层的三条断言（落笔/墨量/收尾）必须各自判 False，而阶段顺序仍成立——
    这个负控证明的是“断言真的在看时间层”，而不是被别的图层顺手带过。
    """
    ok, _, detail = time_layer_verdict(neg)
    arcs = detail.get("arcs") or {}
    arcs_zero = all(int(arcs.get(name) or 0) == 0 for name in ("accelerate", "elapse", "settle", "idle"))
    layer_off = detail.get("layer") is False
    ink_off = detail.get("ink_ok") is False
    tail_off = detail.get("tail_ok") is False
    powered = (
        (not ok)
        and arcs_zero
        and layer_off
        and ink_off
        and tail_off
        and bool(detail.get("order"))
        and neg.get("negative") == "layer"
    )
    return powered, (
        f"负控判定={ok}（须为 False）；落笔={arcs}（须全 0，共 {arcs_zero}）"
        f"；时间层三断言 layer={detail.get('layer')} 墨量={detail.get('ink_ok')} 收尾={detail.get('tail_ok')}"
        f"（须全为 False）"
        f"；阶段顺序={detail.get('order')}（须为 True）"
    )
async def sample_screen_contract(env: CheckEnv) -> None:
    """四屏样本契约：初始/空/错误文案、失败后输入保留、关闭动画后的下一步、构图。

    必须在空库阶段调用（真实记忆插入前），否则空态无从验证。
    """
    page = env.page
    reporter = env.reporter
    vw, vh = (int(v) for v in str(env.args.viewport).lower().split("x"))
    viewport_label = f"{vw}x{vh}"

    async def empty_verdict(name: str, main_contains: str, next_contains: str) -> None:
        """空态必须两级可读：主文案 + 下一步，且整块落在首屏里。"""
        check = f"空态主文案与下一步可见（{name}，{viewport_label}）"
        try:
            layout = await page.evaluate(_JS_SCREEN_LAYOUT) or {}
            panel = layout.get("panel") or {}
            block = layout.get("empty") or {}
            main = block.get("main") or {}
            nxt = block.get("next") or {}
            box = block.get("box") or {}
            ok = (
                main.get("visible") is True
                and nxt.get("visible") is True
                and main_contains in (main.get("text") or "")
                and next_contains in (nxt.get("text") or "")
                and float(box.get("h") or 0) > 40
                and float(box.get("top") or -1) >= float(panel.get("top") or 0) - 1
                and float(box.get("bottom") or 1e9) <= float(panel.get("bottom") or 0) + 1
            )
            reporter.add(
                "narrative",
                check,
                ok,
                f"块={block.get('sel')} 主文案={main.get('text')!r} 下一步={nxt.get('text')!r}"
                f" 盒 {box.get('top')}~{box.get('bottom')} h={box.get('h')}"
                f" 屏={panel.get('top')}~{panel.get('bottom')}",
            )
            log(f"空态 {name}：主文案={main.get('text')!r} 下一步={nxt.get('text')!r} 盒={box.get('top')}~{box.get('bottom')}")
        except (FixtureError, UiCheckError) as exc:
            reporter.add("narrative", check, False, str(exc))

    # ---- 1) 服务端初始文档文案：首屏未渲染完成前也读得出在做什么 ----
    try:
        doc_copy = await page.call(_JS_INITIAL_DOC_COPY, timeout=20.0) or {}
        reporter.add(
            "narrative",
            "顶部基本功能初始为读取中",
            doc_copy.get("news") == COPY_NEWS_INITIAL,
            f"#metricBasic 初始={doc_copy.get('news')!r}（期望 {COPY_NEWS_INITIAL!r}）",
        )
        reporter.add(
            "narrative",
            "空记忆文案（初始文档）",
            doc_copy.get("memEmpty") == COPY_MEMORY_EMPTY,
            f"#memEmpty .se-main 初始={doc_copy.get('memEmpty')!r}（期望 {COPY_MEMORY_EMPTY!r}）",
        )
        reporter.add(
            "narrative",
            "空记忆下一步（初始文档）",
            bool((doc_copy.get("memNext") or "").strip()),
            f"#memEmpty .se-next 初始={doc_copy.get('memNext')!r}",
        )
        reporter.add(
            "narrative",
            "空对话引导（初始文档）",
            "记录会保存在本机" in (doc_copy.get("chatEmpty") or ""),
            f"#chatEmpty .se-next 初始={doc_copy.get('chatEmpty')!r}（期望提到“记录会保存在本机”）",
        )
        initial_hint = doc_copy.get("historyInitial") or ""
        reporter.add(
            "narrative",
            "会话屏初始读取提示",
            initial_hint.startswith("正在读取"),
            f"#historyChannels 初始={initial_hint!r}（期望以 '正在读取' 开头）",
        )
    except (FixtureError, UiCheckError) as exc:
        for name in (
            "顶部基本功能初始为读取中",
            "空记忆文案（初始文档）",
            "空记忆下一步（初始文档）",
            "空对话引导（初始文档）",
            "会话屏初始读取提示",
        ):
            reporter.add("narrative", name, False, str(exc))

    # ---- 2) 空态：真实空库下由 loader 渲染 ----
    try:
        await page.go_to("history")
        await page.wait_for(
            "(() => { const el = document.querySelector('#historyChannels');"
            f" return !!el && el.textContent.trim() === {json.dumps(COPY_HISTORY_EMPTY)}; }})()",
            timeout=15.0,
        )
        screen = await page.evaluate(_JS_SCREEN_TEXT) or {}
        entry = (screen.get("texts") or {}).get("historyChannels") or {}
        reporter.add(
            "narrative",
            "空会话文案（真实空库）",
            entry.get("text") == COPY_HISTORY_EMPTY and entry.get("visible") is True,
            f"#historyChannels={entry.get('text')!r} visible={entry.get('visible')}",
        )
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", "空会话文案（真实空库）", False, str(exc))
    await empty_verdict("history", "选择左侧通道查看聊天记录", "这里就会出现记录")

    try:
        await page.go_to("memories")
        await page.wait_for(
            "(() => { const el = document.querySelector('#memEmpty .se-main');"
            f" if (!el) return false; const r = el.getBoundingClientRect();"
            f" return r.height > 1 && el.textContent.trim() === {json.dumps(COPY_MEMORY_EMPTY)}; }})()",
            timeout=15.0,
        )
        screen = await page.evaluate(_JS_SCREEN_TEXT) or {}
        texts = screen.get("texts") or {}
        entry = texts.get("memEmptyMain") or {}
        next_entry = texts.get("memEmptyNext") or {}
        reporter.add(
            "narrative",
            "空记忆文案（真实空库）",
            entry.get("text") == COPY_MEMORY_EMPTY and entry.get("visible") is True,
            f"#memEmpty .se-main={entry.get('text')!r} visible={entry.get('visible')}",
        )
        reporter.add(
            "narrative",
            "空记忆下一步（真实空库）",
            bool((next_entry.get("text") or "").strip()) and next_entry.get("visible") is True,
            f"#memEmpty .se-next={next_entry.get('text')!r} visible={next_entry.get('visible')}",
        )
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", "空记忆文案（真实空库）", False, str(exc))
    await empty_verdict("memories", "还没有记忆", "只有真实发生的对话会被记住")

    # ---- 2c) 测试对话空态：空白区要有引导，不再是纯网格 ----
    try:
        await page.go_to("chat")
        await page.wait_for(
            "(() => { const el = document.querySelector('#chatEmpty .se-next');"
            " if (!el) return false; return el.getBoundingClientRect().height > 1; })()",
            timeout=15.0,
        )
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", f"空态主文案与下一步可见（chat，{viewport_label}）", False, str(exc))
    await empty_verdict("chat", "这里还没有对话", "记录会保存在本机")

    # ---- 3) 读取失败：文案只陈述失败与可重试，不猜测数据安全 ----
    await page.go_to("status")
    try:
        await page.call(_JS_FAIL_READS, ["/api/status"])
        await page.evaluate(_JS_REFRESH_STATUS)
        await page.wait_for(
            "(() => { const el = document.querySelector('#shLine');"
            " return !!el && el.textContent.trim().indexOf('读取失败') === 0; })()",
            timeout=15.0,
        )
        # 顶部只报基本功能正常/错误，详细失败原因留在运行状态页。
        await page.wait_for(
            "(() => { const el = document.querySelector('#metricBasic');"
            " return !!el && el.textContent.trim() === '基本功能 错误'; })()",
            timeout=15.0,
        )
        line = str(await page.evaluate("(document.querySelector('#shLine')||{}).textContent||''")).strip()
        state_text = str(await page.evaluate("(document.querySelector('#shState')||{}).textContent||''")).strip()
        health_text = str(await page.evaluate("(document.querySelector('#metricBasic')||{}).textContent||''")).strip()
        reporter.add(
            "narrative",
            "读取失败文案（运行状态）",
            bool(COPY_READ_FAILED.match(line))
            and health_text == "基本功能 错误"
            and "读取失败" in state_text,
            f"#shState={state_text!r} #shLine={line!r} #metricBasic={health_text!r}",
        )
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", "读取失败文案（运行状态）", False, str(exc))
    finally:
        await page.evaluate(_JS_RESTORE_FETCH)
    try:
        await page.evaluate(_JS_REFRESH_STATUS)
        await page.wait_for(
            "(() => { const el = document.querySelector('#shLine');"
            " return !!el && el.textContent.trim().indexOf('读取失败') !== 0; })()",
            timeout=15.0,
        )
        # 页头连接徽标也必须跟着恢复，不能把一次失败永久挂在页头
        await page.wait_for(
            "(() => { const el = document.querySelector('#connStatus');"
            " return !!el && el.textContent.trim().indexOf('连接失败') !== 0; })()",
            timeout=15.0,
        )
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", "读取失败后状态页可恢复", False, str(exc))

    # ---- 3b) 顶部七项指标全部来自真实接口统计，不显示余额或六层文字 ----
    name = "顶部显示七项真实运行指标"
    try:
        await page.call(_JS_RUNTIME_METRICS_FIXTURE)
        await page.evaluate(_JS_REFRESH_STATUS)
        await page.wait_for(
            "(() => { const el = document.querySelector('#metricBasic');"
            " return !!el && el.textContent.trim() === '基本功能 正常'; })()",
            timeout=15.0,
        )
        good = await page.evaluate("""(() => {
          const text = (id) => (document.getElementById(id) || {}).textContent || '';
          return {
            basic: text('metricBasic'), plugins: text('metricPlugins'), tokens: text('metricTokens'),
            errors: text('metricErrors'), modelRate: text('metricModelRate'),
            sandboxRate: text('metricSandboxRate'), sandboxCalls: text('metricSandboxCalls'),
            children: document.querySelector('.news').children.length,
            storyNodes: document.querySelectorAll('#storyNote, #storyStage, #storyPath, #storyReason').length,
          };
        })()""") or {}
        await page.call(_JS_FAIL_READS, ["/api/status"])
        await page.evaluate(_JS_REFRESH_STATUS)
        await page.wait_for(
            "(() => { const el = document.querySelector('#metricBasic');"
            " return !!el && el.textContent.trim() === '基本功能 错误'; })()",
            timeout=15.0,
        )
        bad = str(await page.evaluate("(document.querySelector('#metricBasic')||{}).textContent||''")).strip()
        expected = {
            "basic": "基本功能 正常", "plugins": "插件 2 开启", "tokens": "Token 1.5k",
            "errors": "最近报错 2", "modelRate": "模型成功率 90%",
            "sandboxRate": "沙盒成功率 75%", "sandboxCalls": "沙盒调用 8",
        }
        ok = (
            all(good.get(key) == value for key, value in expected.items())
            and good.get("children") == 7
            and good.get("storyNodes") == 0
            and bad == "基本功能 错误"
        )
        reporter.add("narrative", name, ok, f"指标={good} 读取失败后={bad!r}")
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", name, False, str(exc))
    finally:
        await page.evaluate(_JS_RESTORE_FETCH)

    await page.go_to("history")
    try:
        await page.call(_JS_FAIL_READS, ["/api/channels"])
        await page.evaluate("(() => { const b = document.querySelector('#btnHistoryRefresh'); if (b) b.click(); })()")
        await page.wait_for(
            "(() => { const el = document.querySelector('#historyChannels');"
            " return !!el && el.textContent.trim().indexOf('读取失败') === 0; })()",
            timeout=15.0,
        )
        text = str(
            await page.evaluate("(document.querySelector('#historyChannels')||{}).textContent||''")
        ).strip()
        reporter.add(
            "narrative",
            "读取失败文案（会话）",
            bool(COPY_READ_FAILED.match(text)),
            f"#historyChannels={text!r}",
        )
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", "读取失败文案（会话）", False, str(exc))
    finally:
        await page.evaluate(_JS_RESTORE_FETCH)
    try:
        await page.evaluate("(() => { const b = document.querySelector('#btnHistoryRefresh'); if (b) b.click(); })()")
        await page.wait_for(
            "(() => { const el = document.querySelector('#historyChannels');"
            f" return !!el && el.textContent.trim() === {json.dumps(COPY_HISTORY_EMPTY)}; }})()",
            timeout=15.0,
        )
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", "读取失败后会话屏可恢复", False, str(exc))

    await page.go_to("memories")
    try:
        await page.call(_JS_FAIL_READS, ["/api/memories"])
        await page.evaluate("(() => { const b = document.querySelector('#btnMemoryQuery'); if (b) b.click(); })()")
        await page.wait_for(
            "(() => { const el = document.querySelector('#memRows');"
            " return !!el && el.textContent.trim().indexOf('读取失败') === 0; })()",
            timeout=15.0,
        )
        text = str(await page.evaluate("(document.querySelector('#memRows')||{}).textContent||''")).strip()
        empty_hidden = bool(
            await page.evaluate(
                "(() => { const el = document.querySelector('#memEmpty');"
                " return !el || el.getBoundingClientRect().height < 2; })()"
            )
        )
        reporter.add(
            "narrative",
            "读取失败文案（记忆库）",
            bool(COPY_READ_FAILED.match(text)) and empty_hidden,
            f"#memRows={text!r} 空态已隐藏={empty_hidden}",
        )
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", "读取失败文案（记忆库）", False, str(exc))
    finally:
        await page.evaluate(_JS_RESTORE_FETCH)
    try:
        await page.evaluate("(() => { const b = document.querySelector('#btnMemoryQuery'); if (b) b.click(); })()")
        await page.wait_for(
            "(() => { const el = document.querySelector('#memEmpty .se-main');"
            f" if (!el) return false; const r = el.getBoundingClientRect();"
            f" return r.height > 1 && el.textContent.trim() === {json.dumps(COPY_MEMORY_EMPTY)}; }})()",
            timeout=15.0,
        )
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", "读取失败后记忆库可恢复", False, str(exc))

    # ---- 4) 对话失败：保留输入与历史气泡，下一步写在气泡里 ----
    await page.go_to("chat")
    before = await page.evaluate(_JS_CHAT_STATE) or {}
    fail_text = "四屏验证：失败也要留住输入"
    try:
        await page.call(_JS_FAIL_READS, ["/api/chat/test"])
        sent = await page.call(_JS_SEND_CHAT, fail_text) or {}
        if not sent.get("ok"):
            raise UiCheckError(f"发送控件不可用: {sent.get('reason')}")
        await page.wait_for(
            "(() => { const b = document.querySelectorAll('#chatMessages .bubble.bot');"
            " return !!b.length && /^回复未完成/.test((b[b.length-1].textContent||'').trim()); })()",
            timeout=20.0,
        )
        after = await page.evaluate(_JS_CHAT_STATE) or {}
        last_bot = str(after.get("lastBot") or "").strip()
        reporter.add(
            "narrative",
            "对话失败文案与输入保留",
            bool(COPY_REPLY_FAILED.match(last_bot))
            and after.get("inputValue") == fail_text
            and after.get("inputDisabled") is False
            and fail_text in (after.get("userTexts") or [])
            and int(after.get("bubbles") or 0) == int(before.get("bubbles") or 0) + 2,
            f"气泡={last_bot!r} 输入={after.get('inputValue')!r}"
            f" disabled={after.get('inputDisabled')} 气泡数 {before.get('bubbles')}→{after.get('bubbles')}",
        )
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", "对话失败文案与输入保留", False, str(exc))
    finally:
        await page.evaluate(_JS_RESTORE_FETCH)
    await page.evaluate("(() => { const el = document.querySelector('#chatText'); if (el) { el.value = ''; } })()")

    # ---- 5) 关闭动画后仍能读出下一步 ----
    motion_before = bool(await page.evaluate(_JS_REDUCED))
    try:
        await page.set_reduced_motion(True)
        for key in FOUR_SCREENS:
            await page.go_to(key)
            layout = await page.evaluate(_JS_SCREEN_LAYOUT) or {}
            primary = layout.get("primary") or {}
            readable = layout.get("readable") or []
            shown = [item for item in readable if item.get("visible") and item.get("text")]
            dim = [item for item in shown if float(item.get("opacity") or 0) < 0.99]
            reporter.add(
                "narrative",
                f"关闭动画后仍能读出下一步（{key}）",
                bool(primary.get("text"))
                and float(primary.get("w") or 0) > 0
                and float(primary.get("h") or 0) > 0
                and not primary.get("disabled")
                and bool(shown)
                and not dim,
                f"主操作={primary.get('text')!r} 尺寸={primary.get('w')}x{primary.get('h')}"
                f" 可读文案={[i.get('name') for i in shown]} 透明={[(i.get('name'), i.get('opacity')) for i in dim]}",
            )
            log(
                f"关闭动画 {key}：主操作 {primary.get('text')!r} 可读文案 {[i.get('name') for i in shown]}"
                f" 透明={[(i.get('name'), i.get('opacity')) for i in dim]}"
            )
    except (FixtureError, UiCheckError) as exc:
        for key in FOUR_SCREENS:
            reporter.add("narrative", f"关闭动画后仍能读出下一步（{key}）", False, str(exc))
    finally:
        await page.set_reduced_motion(motion_before)

    # ---- 6) 构图：当前视口无横向溢出，主操作留在首屏 ----
    try:
        await page.evaluate("(() => { window.scrollTo(0, 0); })()")
    except UiCheckError:
        pass
    for key in FOUR_SCREENS:
        try:
            await page.go_to(key)
            layout = await page.evaluate(_JS_SCREEN_LAYOUT) or {}
            panel = layout.get("panel") or {}
            doc = layout.get("doc") or {}
            primary = layout.get("primary") or {}
            overflow = layout.get("overflow")
            no_overflow = (
                int(panel.get("scrollW") or 0) <= int(panel.get("clientW") or 0) + 1
                and overflow is None
                and int(doc.get("scrollW") or 0) <= int(doc.get("clientW") or 0) + 1
            )
            in_view = (
                float(primary.get("w") or 0) > 0
                and float(primary.get("top") or -1) >= float(panel.get("top") or 0) - 1
                and float(primary.get("bottom") or 1e9) <= float(panel.get("bottom") or 0) + 1
            )
            reporter.add(
                "narrative",
                f"四屏构图无溢出且主操作在首屏（{key}，{viewport_label}）",
                no_overflow and in_view,
                f"panel {panel.get('clientW')}x{panel.get('clientH')} scrollW={panel.get('scrollW')}"
                f" doc={doc.get('clientW')}/{doc.get('scrollW')} 越界={overflow}"
                f" 主操作 {primary.get('text')!r} top/bottom={primary.get('top')}/{primary.get('bottom')}"
                f" 屏={panel.get('top')}~{panel.get('bottom')}",
            )
            log(
                f"四屏构图 {key}：panel {panel.get('clientW')}x{panel.get('clientH')}"
                f" scrollW={panel.get('scrollW')} 主操作 {primary.get('text')!r}"
                f" {primary.get('top')}~{primary.get('bottom')} / 屏 {panel.get('top')}~{panel.get('bottom')}"
                f" 越界={overflow}"
            )
        except (FixtureError, UiCheckError) as exc:
            reporter.add("narrative", f"四屏构图无溢出且主操作在首屏（{key}，{viewport_label}）", False, str(exc))

        # 状态页 banner 右侧：不能是实心主题色块
        if key == "status":
            side = layout.get("bannerSide") or {}
            side_ok = (
                float(side.get("w") or 0) > 20
                and float(side.get("alpha") or 0) <= 0.12
                and bool(side.get("hasGradient"))
                and bool(side.get("mark"))
            )
            reporter.add(
                "narrative",
                f"状态页 banner 侧栏低存在感（{key}，{viewport_label}）",
                side_ok,
                f"底色={side.get('bg')!r} alpha={side.get('alpha')} 渐变={side.get('hasGradient')}"
                f" 竖排标记={side.get('mark')!r} 宽={side.get('w')}",
            )
            log(f"banner 侧栏：底色={side.get('bg')!r} alpha={side.get('alpha')} 标记={side.get('mark')!r}")

    # ---- 6b) 对话区高度：只对样本两屏收口，共享 .chat-box（QQ 管理页）保持 calc(100vh - 280px) ----
    try:
        qq = await page.go_to("qqadmin") or ""
        await page.evaluate("(() => { window.scrollTo(0, 0); })()")
        qq_box = await page.evaluate(_JS_CHAT_BOX_HEIGHT) or {}
        box_h = float(qq_box.get("boxH") or 0)
        box_expect = float(qq_box.get("boxExpect") or 0)
        qq_ok = (
            qq == "qqadmin"
            and box_expect > 0
            and abs(box_h - box_expect) <= 1.0
            and "44vh" in (qq_box.get("msgInline") or "")
        )
        reporter.add(
            "narrative",
            f"QQ 管理页对话区高度不受样本页收口影响（{viewport_label}）",
            qq_ok,
            f"终态={qq!r} .chat-box {box_h}（期望 100vh-280={box_expect}，样式 {qq_box.get('boxStyleH')!r}）"
            f" 消息区内联样式={qq_box.get('msgInline')!r}",
        )
        log(f"QQ 对话区：.chat-box {box_h}/{box_expect}（{qq_box.get('boxStyleH')}） 内联={qq_box.get('msgInline')!r}")

        # 阅读区必须有上界，且外层面板不能残留“内容已看完还要再滚”的高度。
        for key in ("chat", "history"):
            await page.go_to(key)
            sample = await page.evaluate(_JS_CHAT_BOX_HEIGHT.replace("#page-qqadmin", f"#page-{key}")) or {}
            sample_h = float(sample.get("boxH") or 0)
            no_outer_scroll = int(sample.get("panelScrollH") or 0) <= int(sample.get("panelClientH") or 0) + 1
            reporter.add(
                "narrative",
                f"样本页对话区收上界（{key}，{viewport_label}）",
                sample_h > 0 and sample_h <= 600.0 and no_outer_scroll,
                f".chat-box {sample_h}px（上界 600px）；panel scroll/client="
                f"{sample.get('panelScrollH')}/{sample.get('panelClientH')}",
            )
            log(f"样本对话区 {key}：.chat-box {sample_h}px，panel={sample.get('panelScrollH')}/{sample.get('panelClientH')}")
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", f"QQ 管理页对话区高度不受样本页收口影响（{viewport_label}）", False, str(exc))
        for key in ("chat", "history"):
            reporter.add("narrative", f"样本页对话区收上界（{key}，{viewport_label}）", False, str(exc))

    # ---- 7) 画布：地平线画在 0.72H（只证明"线画在哪"，可视遮挡由截图验收） ----
    try:
        await page.go_to("status")
        await page.wait_for(
            "(() => { const cv = document.querySelector('#story'); return !!cv && cv.width > 1; })()",
            timeout=10.0,
        )
        world = await page.evaluate(_JS_WORLD_HORIZON) or {}
        ratio = float(world.get("ratio") or 0)
        css_h = float(world.get("cssH") or 0)
        css_y = float(world.get("cssY") or -1)
        expect_y = round(css_h * story_ground_y(), 2)
        delta = abs(css_y - expect_y) if expect_y else -1.0
        # 覆盖满宽 = 画布上确实有一条横线；位置与 0.72H 的偏差必须在 1px 内。
        world_ok = not world.get("error") and ratio >= 0.9 and delta >= 0 and delta <= 1.0
        reporter.add(
            "narrative",
            f"画布地平线位于 0.72H（{viewport_label}）",
            world_ok,
            f"误差={world.get('error')} 行 {css_y}/{css_h}（期望 {expect_y}，偏差 {delta}px）"
            f" 覆盖={ratio} 跨距={world.get('span')} dpr={world.get('dpr')}"
            f" 0.94H行像素={world.get('bottomCount')}",
        )
        log(f"画布地平线：行 {css_y}/{css_h} 期望 {expect_y} 偏差 {delta}px 覆盖={ratio} 跨距={world.get('span')}")
    except (FixtureError, UiCheckError) as exc:
        reporter.add("narrative", f"画布地平线位于 0.72H（{viewport_label}）", False, str(exc))
    await page.go_to("status")
    await page.evaluate("(() => { const p = document.querySelector('.panel'); if (p) p.scrollTop = 0; })()")


async def sample_history_read_failure(env: CheckEnv) -> None:
    """会话已有通道时，消息读取失败也走屏内统一语言。"""
    page = env.page
    try:
        await page.go_to("history")
        await page.wait_for(
            "(() => { const el = document.querySelector('#historyChannels .channel-item'); return !!el; })()",
            timeout=15.0,
        )
        await page.call(_JS_FAIL_READS, ["/api/messages"])
        await page.evaluate("(() => { const el = document.querySelector('#historyChannels .channel-item'); if (el) el.click(); })()")
        await page.wait_for(
            "(() => { const el = document.querySelector('#historyMessages');"
            " return !!el && el.textContent.trim().indexOf('读取失败') === 0; })()",
            timeout=15.0,
        )
        text = str(
            await page.evaluate("(document.querySelector('#historyMessages')||{}).textContent||''")
        ).strip()
        env.reporter.add(
            "narrative",
            "读取失败文案（会话消息）",
            bool(COPY_READ_FAILED.match(text)),
            f"#historyMessages={text!r}",
        )
    except (FixtureError, UiCheckError) as exc:
        env.reporter.add("narrative", "读取失败文案（会话消息）", False, str(exc))
    finally:
        await page.evaluate(_JS_RESTORE_FETCH)


async def sample_channel_failure_isolation(env: CheckEnv, person_name: str) -> None:
    """会话列表异常（null / 抛错）不得吞掉人物事实，也不得把成功回复写成失败。

    必须在人物已创建之后调用：首屏的会话与人物是两条独立事实。
    """
    page = env.page
    for mode in ("null", "throw"):
        ident = await page.add_init_script(_JS_INIT_CHANNELS_BROKEN % json.dumps(mode))
        name = f"会话列表异常不阻断人物事实（{mode}）"
        try:
            await page.open(page.base_url)
            await page.wait_for(
                "(() => { const s = window.BHStory.getState() || {};"
                " return s.machineReady === true && s.humanPresent === true; })()",
                timeout=20.0,
            )
            await page.go_to("persons")
            await page.wait_for(
                f"(() => {{ const el = document.querySelector('#personList');"
                f" return !!el && el.textContent.indexOf({json.dumps(person_name)}) >= 0; }})()",
                timeout=20.0,
            )
            listed = str(
                await page.evaluate("(document.querySelector('#personList')||{}).textContent||''")
            ).strip()
            state = await page.story_state()
            env.reporter.add(
                "narrative",
                name,
                person_name in listed and state.get("humanPresent") is True,
                f"#personList 含人物={person_name in listed} state={state}",
            )
            log(f"会话异常 {mode}：人物列表命中={'是' if person_name in listed else '否'} state={state}")
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add("narrative", name, False, str(exc))
        finally:
            await page.remove_init_script(ident)

    # ---- 会话列表返回 null 时，刷新会话不得把成功回复改写成失败 ----
    # 用 null（而不是 reject）：旧实现会在 r.length 处抛错，落进 sendChat 的 catch。
    name = "会话列表返回 null 不覆盖成功回复"
    ident = await page.add_init_script(_JS_INIT_CHANNELS_BROKEN % json.dumps("null"))
    try:
        await page.open(page.base_url)
        await page.go_to("chat")
        state0 = await page.evaluate(_JS_CHAT_STATE) or {}
        sent = await page.call(_JS_SEND_CHAT, "会话列表异常时对话照常完成") or {}
        if not sent.get("ok"):
            raise UiCheckError(f"发送控件不可用: {sent.get('reason')}")
        await page.wait_for(
            "(() => { const b = document.querySelectorAll('#chatMessages .bubble.bot');"
            " if (!b.length) return false; const t = (b[b.length - 1].textContent || '').trim();"
            " return t.length > 0 && t !== '…'; })()",
            timeout=25.0,
        )
        await page.wait_for("(() => { const i = document.getElementById('chatText'); return !!i && !i.disabled; })()", timeout=15.0)
        state = await page.evaluate(_JS_CHAT_STATE) or {}
        last_bot = str(state.get("lastBot") or "")
        fail_class = await page.evaluate(
            "(() => { const b = document.querySelectorAll('#chatMessages .bubble.bot');"
            " return !!b.length && b[b.length - 1].classList.contains('fail'); })()"
        )
        ok = (
            state.get("bubbles") == (state0.get("bubbles") or 0) + 2
            and "回复未完成" not in last_bot
            and last_bot != ""
            and fail_class is False
            and str(state.get("inputValue") or "") == ""
        )
        env.reporter.add(
            "narrative",
            name,
            ok,
            f"气泡 {state0.get('bubbles')}→{state.get('bubbles')} 末尾bot={last_bot[:40]!r}"
            f" fail类={fail_class} 输入={state.get('inputValue')!r}",
        )
        log(f"会话返回 null 时 sendChat：末尾bot={last_bot[:40]!r} fail类={fail_class} 输入={state.get('inputValue')!r}")
    except (FixtureError, UiCheckError) as exc:
        env.reporter.add("narrative", name, False, str(exc))
    finally:
        await page.remove_init_script(ident)
        await page.evaluate(_JS_RESTORE_FETCH)
        await page.evaluate("(() => { const i = document.getElementById('chatText'); if (i) i.value = ''; })()")


# ---------------------------------------------------------------- 边缘动作探针（Task 4）
# 边缘动作只在宽屏视觉带的右上留白绘制：右缘 240px 视觉带内、世界最高构图之上，
# 与 0.65H 的连续数据流带完全分离，所以这里的像素比较不会被流动数据污染。
def _metrics_flat(values: list[Any]) -> list[float]:
    """展开嵌套的只读指标组（如 METRICS.edge），所有数字仍逐项参与断言。"""
    out: list[float] = []
    for value in values:
        if isinstance(value, dict):
            out.extend(_metrics_flat(list(value.values())))
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            out.append(float(value))
    return out


_JS_EDGE_LIB = r"""
  const facts = (payload && payload.facts) || {};
  const canvas = document.getElementById('story');
  if (!canvas) return { error: '缺少 #story 画布' };
  const art = window.BHStoryArt;
  if (!art || typeof art.drawPageEdge !== 'function'
      || !art.METRICS || !art.METRICS.edge) {
    return { error: 'BHStoryArt.drawPageEdge / METRICS.edge 缺失（Task 4 契约）' };
  }
  const M = art.METRICS.edge;
  const ctx = canvas.getContext('2d');
  const dpr = canvas.width / Math.max(1, canvas.clientWidth);
  const cw = canvas.clientWidth;
  const ch = canvas.clientHeight;
  const gx = Math.round(cw - M.rightInset - M.width);
  const gy = Math.round(Math.max(M.topMin, ch * M.top));
  const gw = Math.round(M.width);
  const gh = Math.round(M.height);
  const dbx = Math.round(gx * dpr), dby = Math.round(gy * dpr);
  const dbw = Math.round(gw * dpr), dbh = Math.round(gh * dpr);
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const cam = () => (window.BHStory.getState() || {}).camera || {};
  const region = (c, x, y, w, h, step) => {
    const data = c.getImageData(Math.round(x * dpr), Math.round(y * dpr),
      Math.max(1, Math.round(w * dpr)), Math.max(1, Math.round(h * dpr))).data;
    const sw = Math.max(1, Math.round(w * dpr));
    const sh = Math.max(1, Math.round(h * dpr));
    const out = [];
    for (let yy = 0; yy < sh; yy += step) {
      for (let xx = 0; xx < sw; xx += step) {
        const i = (yy * sw + xx) * 4;
        out.push(data[i], data[i + 1], data[i + 2], data[i + 3]);
      }
    }
    return out;
  };
  const edgeValues = () => region(ctx, gx, gy, gw, gh, 1);
  /* 页面光点层（0.60H 的一对红蓝点）在 level 6 也照旧按本屏路径持续运动，
     它是构图里合法会动的一层，不是主体；所以“主体是否漂移”把它整块排除。 */
  const pageOrbitBox = () => {
    const p = (art.METRICS && art.METRICS.page) || {};
    if (!p.key) return null;
    const box = [p.x0, p.y0, p.x1, p.y1].map(Number);
    return box.every((v) => Number.isFinite(v)) ? { x0: box[0], y0: box[1], x1: box[2], y1: box[3] } : null;
  };
  /* I1：整帧减去边缘盒与页面光点盒——少女、我、年轮、服务器都在里面，主体一动就会变。 */
  const restValues = () => {
    const step = 4;
    const full = ctx.getImageData(0, 0, canvas.width, canvas.height);
    const sw = canvas.width;
    const out = [];
    const orbit = pageOrbitBox();
    for (let y = 0; y < ch; y += step) {
      const inBand = y >= gy - 2 && y <= gy + gh + 2;
      const inOrbit = !!orbit && y >= orbit.y0 - 2 && y <= orbit.y1 + 2;
      for (let x = 0; x < cw; x += step) {
        if (inBand && x >= gx - 2 && x <= gx + gw + 2) continue;
        if (inOrbit && x >= orbit.x0 - 2 && x <= orbit.x1 + 2) continue;
        const i = (Math.round(y * dpr) * sw + Math.round(x * dpr)) * 4;
        out.push(full.data[i], full.data[i + 1], full.data[i + 2], full.data[i + 3]);
      }
    }
    return out;
  };
  const restDiff = (a, b) => {
    if (!a || !b || a.length !== b.length) return 1;
    let moved = 0;
    for (let i = 0; i < a.length; i += 4) {
      if (Math.abs(a[i] - b[i]) > 10 || Math.abs(a[i + 1] - b[i + 1]) > 10
          || Math.abs(a[i + 2] - b[i + 2]) > 10 || Math.abs(a[i + 3] - b[i + 3]) > 10) moved++;
    }
    return moved / Math.max(1, a.length / 4);
  };
  /* 等整帧静止（同组揭示/镜头收尾结束）：连续两帧零变化才算落定。 */
  const settleStill = async (rounds) => {
    let prev = restValues();
    for (let i = 0; i < (rounds || 40); i++) {
      await wait(60);
      const now = restValues();
      if (restDiff(prev, now) === 0) return now;
      prev = now;
    }
    return restValues();
  };
  const centerValues = () => region(ctx, cw * 0.12, ch * 0.30, cw * 0.43, ch * 0.26, 3);
  const flowValues = () => region(ctx, cw * 0.15, ch * 0.60, cw * 0.70, ch * 0.10, 6);
  const bytes = (arr) => {
    let out = '';
    for (let i = 0; i < arr.length; i += 4096) {
      out += String.fromCharCode.apply(null, arr.subarray(i, Math.min(arr.length, i + 4096)));
    }
    return out;
  };
  /* 把边缘带换算成“墨迹网格”：天空是竖向渐变，用左右各 8 列的列中位数估背景，
     竖线、横线、斜线都会留下偏差；颜色只影响是否越界，不参与形状比较。 */
  /* maxAlpha：只认半透明笔迹（边缘动作用 ≤0.24 的墨），不透明的人物/卡片墨迹
     即使落进同一块取样区也不算边缘笔画。 */
  const columnMask = (data, width, height, maxAlpha) => {
    const w = width || dbw, h = height || dbh;
    const capA = maxAlpha == null ? 255 : maxAlpha;
    const med = [];
    for (let x = 0; x < w; x++) {
      const chans = [[], [], [], []];
      for (let y = 0; y < h; y++) {
        const i = (y * w + x) * 4;
        for (let c = 0; c < 4; c++) chans[c].push(data[i + c]);
      }
      const row = [];
      for (let c = 0; c < 4; c++) {
        chans[c].sort((a, b) => a - b);
        row.push(chans[c][chans[c].length >> 1]);
      }
      med.push(row);
    }
    const bg = [];
    for (let x = 0; x < w; x++) {
      const near = [];
      for (let d = -8; d <= 8; d++) {
        const xx = x + d;
        if (xx >= 0 && xx < w) near.push(med[xx]);
      }
      const row = [];
      for (let c = 0; c < 4; c++) {
        const values = near.map((r) => r[c]).sort((a, b) => a - b);
        row.push(values[values.length >> 1]);
      }
      bg.push(row);
    }
    const bits = new Uint8Array(Math.ceil((w * h) / 8));
    let ink = 0;
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const i = (y * w + x) * 4;
        let dev = 0;
        for (let c = 0; c < 4; c++) dev = Math.max(dev, Math.abs(data[i + c] - bg[x][c]));
        if (dev >= 14 && data[i + 3] < capA) {
          const p = y * w + x;
          bits[p >> 3] |= 1 << (p & 7);
          ink++;
        }
      }
    }
    return { mask: bytes(bits), ink: ink, bits: w * h };
  };
  const liveMask = () => columnMask(ctx.getImageData(dbx, dby, dbw, dbh).data, dbw, dbh, 120);
  const offMask = (octx) => {
    const data = octx.getImageData(dbx, dby, dbw, dbh).data;
    const bits = new Uint8Array(Math.ceil((dbw * dbh) / 8));
    let ink = 0;
    let maxA = 0;
    for (let p = 0; p < dbw * dbh; p++) {
      const a = data[p * 4 + 3];
      if (a > maxA) maxA = a;
      if (a >= 3) {
        bits[p >> 3] |= 1 << (p & 7);
        ink++;
      }
    }
    return { mask: bytes(bits), ink: ink, maxA: maxA, bits: dbw * dbh };
  };
"""

_JS_EDGE_SAME_GROUP = (
    """
async (payload) => {
"""
    + _JS_EDGE_LIB
    + """
  const pages = (payload && payload.pages) || ['chat', 'history'];
  window.BHStory.update(Object.assign({}, facts, { scene: 'session', page: pages[0] }));
  const deadline = performance.now() + 5000;
  while (performance.now() < deadline && cam().active) await wait(40);
  await wait(1000);
  const restA = await settleStill(40);
  const first = { cam: cam(), edge: edgeValues(), rest: restA };
  window.BHStory.update({ page: pages[1] });
  await wait(200);
  const restB = await settleStill(40);
  const second = { cam: cam(), edge: edgeValues(), rest: restB };
  return {
    pages: pages,
    first: first,
    second: second,
    box: { x: gx, y: gy, w: gw, h: gh, dpr: dpr },
    restSamples: first.rest.length / 4,
    narrow: cw < (art.METRICS.narrow || 1100),
  };
}
"""
)

_JS_EDGE_SIGNATURES = (
    """
(payload) => {
"""
    + _JS_EDGE_LIB
    + """
  const off = document.createElement('canvas');
  off.width = canvas.width;
  off.height = canvas.height;
  const octx = off.getContext('2d');
  octx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const frame = {
    W: cw, H: ch, now: 1000, dt: 16,
    viewW: window.innerWidth, state: {}, view: {}, world: { x: 0 },
  };
  const draw = (page, progress, active) => {
    octx.clearRect(0, 0, cw, ch);
    art.drawPageEdge(octx, frame, { page: page, start: 0, duration: 800, active: active, progress: progress });
    return offMask(octx);
  };
  const rows = {};
  for (const page of (payload && payload.pages) || []) {
    rows[page] = {
      start: draw(page, 0, true),
      mid: draw(page, 0.5, true),
      mid2: draw(page, 0.35, true),
      term: draw(page, 1, true),
      term2: draw(page, 1, false),
    };
  }
  return { pages: (payload && payload.pages) || [], rows: rows, box: { x: gx, y: gy, w: gw, h: gh } };
}
"""
)

_JS_EDGE_ONESHOT = (
    """
async (payload) => {
"""
    + _JS_EDGE_LIB
    + """
  window.BHStory.update(Object.assign({}, facts, { scene: 'session', page: 'chat' }));
  const deadline = performance.now() + 5000;
  while (performance.now() < deadline && cam().active) await wait(40);
  await wait(980);
  const home = { cam: cam(), edge: edgeValues() };
  window.BHStory.update({ page: 'history' });
  const t0 = performance.now();
  const rows = [];
  for (const at of [120, 420, 1100, 1550]) {
    const remain = at - (performance.now() - t0);
    if (remain > 0) await wait(remain);
    rows.push({ at: at, t: +(performance.now() - t0).toFixed(1), edge: edgeValues(), flow: flowValues() });
  }
  return { home: home, rows: rows, cam: cam(), box: { x: gx, y: gy, w: gw, h: gh } };
}
"""
)

_JS_EDGE_NARROW = (
    """
(payload) => {
"""
    + _JS_EDGE_LIB
    + """
  /* 窄屏契约的真实断言：同一个生产 drawPageEdge、同一组坐标，只改 frame.viewW。
     窄视图必须一笔不落；再把 viewW 抬到断点以上作为负控，证明这套采样确实看得见落墨。 */
  const off = document.createElement('canvas');
  off.width = canvas.width;
  off.height = canvas.height;
  const octx = off.getContext('2d');
  octx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const draw = (viewW, page, viewH) => {
    const H = viewH || ch;
    octx.clearRect(0, 0, cw, ch);
    art.drawPageEdge(octx, {
      W: cw, H: H, now: 1000, dt: 16, viewW: viewW,
      state: {}, view: {}, world: { x: 0 },
    }, { page: page, start: 0, duration: 800, active: false, progress: 1 });
    return offMask(octx);
  };
  const narrowGate = art.METRICS.narrow || 1100;
  const page = (payload && payload.page) || 'chat';
  const viewW = window.innerWidth || cw;
  /* 矮视口（960x640）本身放不下视觉带，所以负控用画布高 900 的同一组 x：
     有这个空间还画不出来，只能是窄屏闸门在起作用。 */
  const tall = Math.max(ch, 900);
  const atView = draw(viewW, page, ch);
  const narrowTall = draw(viewW, page, tall);
  const wideTall = draw(narrowGate + 240, page, tall);
  return {
    page: page,
    viewW: viewW,
    narrowGate: narrowGate,
    canvasH: ch,
    tallH: tall,
    narrowInk: atView.ink,
    narrowMaxA: atView.maxA,
    narrowTallInk: narrowTall.ink,
    wideInk: wideTall.ink,
    wideMaxA: wideTall.maxA,
    box: { x: gx, y: gy, w: gw, h: gh },
  };
}
"""
)

_JS_EDGE_PROD_SAMPLE = (
    """
async (payload) => {
"""
    + _JS_EDGE_LIB
    + """
  /* 真实生产链路：页键由 app.js 导航写入 state.page，story.js 自己推进 edge，
     BHStoryArt.drawPageEdge 落墨。这里只读页面上的画布，不直接调 glyph。 */
  window.BHStory.update(Object.assign({}, facts, payload.patch || {}));
  await settleStill(30);
  const live = liveMask();
  const state = window.BHStory.getState() || {};
  /* 视觉带 x∈[W-252,W-32]、y∈[132,240]：新闻条下方到视觉带中段，只用来看
     「窄屏是否真的没有边缘墨迹」。 */
  const bx = Math.round(cw - 252), bw = 220, by = 132, bh = 108;
  const bwD = Math.round(bw * dpr);
  const bhD = Math.round(bh * dpr);
  const band = ctx.getImageData(Math.round(bx * dpr), Math.round(by * dpr), bwD, bhD).data;
  const bandMask = columnMask(band, bwD, bhD, 120);
  /* 回应构图顶：直接取 METRICS.response.y0，边缘带必须给它留出 8px 净距。
     画面里没有人物，不再扫任何“人物头顶”。 */
  const responseTop = Math.round(Number((art.METRICS.response || {}).y0) || 0);
  let edgeTop = -1;
  let edgeBottom = -1;
  const bits = live.mask;
  for (let i = 0; i < bits.length; i++) {
    const v = bits.charCodeAt(i);
    if (!v) continue;
    for (let b = 0; b < 8; b++) {
      if (!(v & (1 << b))) continue;
      const p = i * 8 + b;
      const row = Math.floor(p / dbw);
      if (edgeTop < 0) edgeTop = row;
      edgeBottom = row;
    }
  }
  return {
    page: state.page || '',
    live: live,
    bandInk: bandMask.ink,
    band: (payload && payload.withBand) ? region(ctx, bx, by, bw, bh, 2) : null,
    responseTop: responseTop,
    edgeTop: edgeTop < 0 ? -1 : gy + edgeTop,
    edgeBottom: edgeBottom < 0 ? -1 : gy + edgeBottom,
    box: { x: gx, y: gy, w: gw, h: gh },
    viewW: window.innerWidth || cw,
    canvasW: cw,
    narrowGate: (art.METRICS.narrow || 1100),
    rest: (payload && payload.withRest) ? restValues() : null,
  };
}
"""
)

_JS_REDUCED_EDGE = (
    """
async (payload) => {
"""
    + _JS_EDGE_LIB
    + """
  if (!window.__bhEdgeDrawWrapped) {
    window.__bhEdgeDraws = 0;
    ['clearRect', 'fillRect', 'stroke', 'fill', 'arc', 'ellipse'].forEach((name) => {
      const original = ctx[name];
      if (typeof original !== 'function') return;
      ctx[name] = function () {
        window.__bhEdgeDraws = (window.__bhEdgeDraws || 0) + 1;
        return original.apply(ctx, arguments);
      };
    });
    window.__bhEdgeDrawWrapped = true;
  }
  let quiet = false;
  for (let attempt = 0; attempt < 40 && !quiet; attempt += 1) {
    const before = window.__bhEdgeDraws;
    await wait(50);
    quiet = (window.__bhEdgeDraws || 0) === before;
  }
  if (!quiet) return { error: '减少动态切换后画布仍在连续绘制' };
  /* 先在减少动态下把页面停在 chat：终态是同步落笔的，不需要过渡帧。 */
  window.BHStory.update(Object.assign({}, facts, { scene: 'session', page: 'chat' }));
  await wait(60);
  const home = { cam: cam(), edge: edgeValues(), mask: liveMask() };
  window.__bhEdgeDraws = 0;
  window.BHStory.update({ page: 'history' });
  const immediate = { cam: cam(), edge: edgeValues(), mask: liveMask() };
  await wait(320);
  const draws = window.__bhEdgeDraws || 0;
  const after = { cam: cam(), edge: edgeValues(), mask: liveMask() };
  /* 换页自身的揭示帧会重绘几次；再看一个静置窗口，确认没有连续 rAF 在跑。 */
  window.__bhEdgeDraws = 0;
  await wait(300);
  const idle = window.__bhEdgeDraws || 0;
  return {
    home: home, immediate: immediate, after: after, draws: draws, idle: idle,
    box: { x: gx, y: gy, w: gw, h: gh },
  };
}
"""
)

def _mask_set(blob: str) -> set[int]:
    raw = (blob or "").encode("latin-1")
    out: set[int] = set()
    for byte_index, value in enumerate(raw):
        if not value:
            continue
        for bit in range(8):
            if value >> bit & 1:
                out.add(byte_index * 8 + bit)
    return out


def edge_signature_verdict(sampled: dict[str, Any], pages: list[str]) -> tuple[bool, str, dict[str, Any]]:
    """全部页边缘终态必须形状互不相同：只比墨迹网格，颜色换色不算差异。"""
    rows = sampled.get("rows") or {}
    problems: list[str] = []
    masks: dict[str, set[int]] = {}
    inks: dict[str, int] = {}
    for page in pages:
        row = rows.get(page)
        if not row:
            problems.append(f"{page}=缺失")
            continue
        start = row.get("start") or {}
        term = row.get("term") or {}
        term2 = row.get("term2") or {}
        mask = _mask_set(term.get("mask") or "")
        again = _mask_set(term2.get("mask") or "")
        masks[page] = mask
        inks[page] = len(mask)
        if len(mask) < 40:
            problems.append(f"{page} 终态墨迹={len(mask)}（须≥40）")
        max_alpha = int(term.get("maxA") or 0)
        if max_alpha > 63 or max_alpha < 18:
            problems.append(f"{page} 最大 alpha={max_alpha}/255（须 18–63，即 ≤0.24）")
        if mask != again:
            problems.append(f"{page} 终态重复绘制不一致")
        start_ink = len(_mask_set(start.get("mask") or ""))
        if start_ink > max(3, len(mask) // 25):
            problems.append(f"{page} 起始帧墨迹={start_ink}（须约等于 0，动作从留白长出）")
        # I4：alpha 上限必须对动画中间帧同样成立（光点/笔头与线重叠时也不许叠墨）。
        for label, key in (("progress=0.5", "mid"), ("progress=0.35", "mid2")):
            mid_alpha = int((row.get(key) or {}).get("maxA") or 0)
            if mid_alpha > 66:
                problems.append(f"{page} {label} 最大 alpha={mid_alpha}/255（须≤66，允许抗锯齿舍入）")
    pairs: list[tuple[str, str, float]] = []
    for i, left in enumerate(pages):
        for right in pages[i + 1:]:
            a, b = masks.get(left), masks.get(right)
            if not a or not b:
                continue
            union = a | b
            diff = len(a ^ b) / max(1, len(union))
            pairs.append((left, right, round(diff, 3)))
            if diff < 0.30:
                problems.append(f"{left}/{right} 形状差异={diff:.3f}（须≥0.30）")
    ok = not problems and len(pairs) == len(pages) * (len(pages) - 1) / 2
    weakest = min(pairs, key=lambda row: row[2]) if pairs else ("", "", 0.0)
    return ok, (
        f"{len(PAGE_KEYS)} 页终态墨迹={inks}；最接近的一对 {weakest[0]}/{weakest[1]} 形状差异={weakest[2]}（须≥0.30）"
        f"；问题={problems if problems else '无'}"
    ), {"masks": masks, "inks": inks}



# ---------------------------------------------------------------- 抽象世界探针
# 契约：宽屏右侧视觉带里只有机器、数据与三个抽象标记——02 的回应、03 的连接、04 的核心。
# 画面里没有任何人物；判定全部基于画布真实像素与真实视口几何，不看源码里有没有某个形状名称。
def _box_of(raw: Any) -> tuple[float, float, float, float] | None:
    """把 {x0,y0,x1,y1} 读成四元组；缺字段或退化框返回 None。"""
    if not isinstance(raw, dict):
        return None
    try:
        box = (float(raw["x0"]), float(raw["y0"]), float(raw["x1"]), float(raw["y1"]))
    except (KeyError, TypeError, ValueError):
        return None
    return box if box[2] > box[0] and box[3] > box[1] else None


def _world_frame(audit: dict[str, Any]) -> dict[str, float]:
    """审计结果 → 画布坐标系：尺寸、视口偏移、地平线。"""
    canvas = audit.get("canvas") or {}
    metrics = audit.get("metrics") or {}
    W = float(canvas.get("w") or 0)
    H = float(canvas.get("h") or 0)
    return {
        "W": W,
        "H": H,
        "feet": H * (float(metrics.get("groundY") or 0) or 0.72),
        "left": float(canvas.get("left") or 0),
        "top": float(canvas.get("top") or 0),
    }


def _world_layout(audit: dict[str, Any]) -> dict[str, Any]:
    """画布坐标系里的抽象标记与机器几何：优先 METRICS 回写的活框，缺失时退回服务器框。"""
    frame = _world_frame(audit)
    metrics = audit.get("metrics") or {}
    srv = metrics.get("server") or {}
    right = float(srv.get("rightInset") or 234)
    width = float(srv.get("width") or 58)
    height = float(srv.get("height") or frame["H"] * 0.3)
    server = (
        frame["W"] - right - width, frame["feet"] - height,
        frame["W"] - right, frame["feet"] + 2,
    )
    return {
        "frame": frame,
        "band": (frame["W"] - 240, frame["H"] * 0.12, frame["W"] - 2, frame["feet"] - 2),
        "response": _box_of(metrics.get("response")) or server,
        "link": _box_of(metrics.get("link")) or server,
        "core": _box_of(metrics.get("core")) or server,
        "server": server,
    }


def _sample_problems(samples: dict[str, dict[str, Any]], required: tuple[str, ...]) -> list[str]:
    """采样清单本身要成立：一个都不能缺，一个都不能报错（否则判据读到的是空气）。"""
    problems = [f"{label} 采样缺失（须真的采到）" for label in required if label not in samples]
    for label, audit in samples.items():
        if not audit:
            problems.append(f"{label} 采样为空")
        elif audit.get("error"):
            problems.append(f"{label} 采样失败={audit.get('error')}")
    return problems


def server_band_verdict(samples: dict[str, dict[str, Any]]) -> tuple[bool, str, dict[str, Any]]:
    """机器活在右侧视觉带：01 完整、02 缩小，整块落在卡片右缘之外且不伸进画布溢出条。"""
    problems: list[str] = []
    rows: dict[str, Any] = {}
    for label, audit in samples.items():
        if not audit or audit.get("error"):
            problems.append(f"{label} 采样失败")
            continue
        layout = _world_layout(audit)
        frame = layout["frame"]
        stats = (audit.get("boxes") or {}).get("server") or {}
        solid = int(stats.get("solid") or 0)
        opaque = int(stats.get("opaque") or 0)
        x0, _y0, x1, _y1 = layout["server"]
        card_right = float(audit.get("cardRight") or 0)
        rows[label] = {
            "solid": solid, "opaque": opaque,
            "canvas": (round(x0, 1), round(x1, 1)),
            "viewport_left": round(frame["left"] + x0, 1),
            "card_right": card_right,
        }
        if solid < 300:
            problems.append(f"{label} 机身墨迹={solid}（须≥300，机身真的画出来了）")
        if frame["left"] + x0 < card_right + 4:
            problems.append(
                f"{label} 机身左缘视口 x={frame['left'] + x0:.1f} 未越过卡片右缘={card_right}"
                "（须在卡片之外，否则被字卡遮挡）"
            )
        if x1 > frame["W"] - 24:
            problems.append(f"{label} 机身右缘 canvas x={x1:.1f}（须≤{frame['W'] - 24:.0f}，不得伸进画布溢出条）")
        if x0 < frame["W"] - 300:
            problems.append(f"{label} 机身左缘 canvas x={x0:.1f}（须≥{frame['W'] - 300:.0f}，留在右侧视觉带）")
    if "status" in rows and "session" in rows:
        full, small = rows["status"], rows["session"]
        if not int(full.get("solid") or 0) > int(small.get("solid") or 0) * 1.2:
            problems.append(
                f"01 机身墨迹={full.get('solid')} 未明显大于 02 的 {small.get('solid')}"
                "（02 须缩小，把视觉带让给抽象标记）"
            )
    ok = not problems
    return ok, (
        f"机身={ {k: (v['solid'], v['opaque'], v['viewport_left'], v['card_right']) for k, v in rows.items()} }"
        f"（solid/opaque/视口左缘/卡片右缘）；问题={problems or '无'}"
    ), {"rows": rows, "problems": problems}


async def suite_narrative(env: CheckEnv) -> None:
    """叙事契约：画布由真实 API/数据库状态驱动，页面索引不再驱动叙事。"""
    page = env.page
    info = await page.evaluate(_JS_STRUCTURE)
    env.reporter.add("narrative", "#story 叙事画布存在", bool(info.get("canvas")), "缺少 #story canvas")
    has_story = info.get("storyType") in ("object", "function")
    # 断点只有 METRICS.narrow 一个来源；套件内所有宽窄判定都用它。
    gate_narrow = float((await story_gate(page)).get("narrow") or 0)
    env.reporter.add(
        "narrative",
        "window.BHStory 存在",
        has_story,
        f"window.BHStory 未实现（当前 typeof = {info.get('storyType')!r}，Task 4 契约）",
    )
    if not has_story:
        for name in (
            "BHStory.getState 字段完整",
            "六层状态由真实事实递增",
            "旧私设预留框已移除",
            "切页同步叙事 page",
            f"{len(PAGE_KEYS)} 屏宽屏视觉带",
            "窄屏不为世界叙事压缩正文",
            "四段世界长卷构图可区分",
            "段内真实事实可见性",
            "绘制指标由 BHStoryArt.METRICS 单一来源提供",
            "宽窄按视口而非画布判定（1052–1100 边界）",
            "窄屏保留缩略轨道",
            "切页光点连续渐进交接",
            "背景世界轴跨组持续位移",
            "背景多层视差速度不同",
            "时间沉淀镜头分阶段且终态清理",
            "时间汇聚线随包络归零（status→session）",
            "时间层落笔断言具备鉴别力（layer 负控）",
            "减少动态跳过时间沉淀",
            "同组边缘动作不改主体与摄影机",
            f"{len(PAGE_KEYS)} 小栏目边缘终态可区分",
            "边缘动作一次结束且稳定",
            "减少动态直接显示边缘终态",
            f"{len(PAGE_KEYS)} 页真实切页边缘落墨可区分",
            "边缘带与回应构图净距≥8px",
            "窄屏省略边缘动作",
            "fresh-data 空库基线（真实 API）",
            "空库叙事状态为零且机器就绪",
            "页面索引叙事符号已移除",
            "ghost 固定产品隐喻",
            "插入真实记忆后 memoryCount=2",
            "0→N 记忆增长播放 900ms 年轮生成",
            "统计缺失时保留已知记忆数",
            "首屏从库恢复人物与记忆事实",
            "切页不清零且主色稳定",
            "sendChat 后真实 channels 增长",
            "首屏从库恢复真实会话数",
            "首屏历史年轮完成态（事实先返回）",
            "首屏历史年轮完成态（状态先返回）",
            "两种首屏顺序结果一致",
            "动态偏好开启时画布持续绘制",
            "运行时切换减少动态立即停止画布",
            "运行时恢复动态后画布重新绘制",
            "顶部基本功能初始为读取中",
            "空记忆文案（初始文档）",
            "空记忆下一步（初始文档）",
            "空对话引导（初始文档）",
            "会话屏初始读取提示",
            "空会话文案（真实空库）",
            "空记忆文案（真实空库）",
            "空记忆下一步（真实空库）",
            *[f"空态主文案与下一步可见（{key}，{env.args.viewport}）" for key in ("chat", "history", "memories")],
            f"状态页 banner 侧栏低存在感（status，{env.args.viewport}）",
            f"画布地平线位于 0.72H（{env.args.viewport}）",
            f"QQ 管理页对话区高度不受样本页收口影响（{env.args.viewport}）",
            *[f"样本页对话区收上界（{key}，{env.args.viewport}）" for key in ("chat", "history")],
            "读取失败文案（运行状态）",
            "顶部显示七项真实运行指标",
            "读取失败文案（会话）",
            "读取失败文案（记忆库）",
            "读取失败文案（会话消息）",
            "对话失败文案与输入保留",
            "会话列表异常不阻断人物事实（null）",
            "会话列表异常不阻断人物事实（throw）",
            "会话列表返回 null 不覆盖成功回复",
            *[f"关闭动画后仍能读出下一步（{key}）" for key in FOUR_SCREENS],
            *[f"四屏构图无溢出且主操作在首屏（{key}，{env.args.viewport}）" for key in FOUR_SCREENS],
        ):
            env.reporter.skip("narrative", name, "依赖 window.BHStory")
        return

    state = await page.story_state()
    required = {"machineReady", "humanPresent", "memoryCount", "sessionCount"}
    missing = sorted(required - set(state or {}))
    env.reporter.add("narrative", "BHStory.getState 字段完整", not missing, f"缺少字段 {missing}")
    if missing:
        return

    # ---- 空库基线：必须在 fresh-data 下运行，且页面与 API 事实一致 ----
    try:
        status = dict(await api_facts(env, "/api/status") or {})
        channels = await api_facts(env, "/api/channels")
        api_memories = int((status.get("data") or {}).get("memories", -1))
        channel_count = len(channels) if isinstance(channels, list) else -1
        env.reporter.add(
            "narrative",
            "fresh-data 空库基线（真实 API）",
            api_memories == 0 and channel_count == 0,
            f"/api/status 记忆 {api_memories} 条；/api/channels 会话 {channel_count} 个（narrative 应清空测试库）",
        )
    except FixtureError as exc:
        env.reporter.add("narrative", "fresh-data 空库基线（真实 API）", False, str(exc))

    try:
        await page.wait_for(
            "(() => { const s = window.BHStory.getState(); return s.machineReady === true; })()",
            timeout=15.0,
        )
        state = await page.story_state()
        env.reporter.add(
            "narrative",
            "空库叙事状态为零且机器就绪",
            state.get("machineReady") is True
            and state.get("memoryCount") == 0
            and state.get("sessionCount") == 0
            and state.get("humanPresent") is False,
            f"state={state}",
        )
    except FixtureError as exc:
        env.reporter.add("narrative", "空库叙事状态为零且机器就绪", False, str(exc))

    legacy = await page.evaluate(_JS_STORY_LEGACY) or {}
    env.reporter.add(
        "narrative",
        "页面索引叙事符号已移除",
        legacy.get("storyP") == "undefined"
        and legacy.get("pulse") == "undefined"
        and legacy.get("themeRGB") == "undefined",
        f"__storyP={legacy.get('storyP')} __pulse={legacy.get('pulse')} __themeRGB={legacy.get('themeRGB')}",
    )
    env.reporter.add(
        "narrative",
        "ghost 固定产品隐喻",
        legacy.get("ghost") == "心",
        f"ghost={legacy.get('ghost')!r}（期望固定文案 '心'）",
    )

    # ---- 四屏样本（Task 5）：空态/错误态/输入保留/关闭动画可读性/构图 ----
    await sample_screen_contract(env)

    # ---- 真实记忆增长：sqlite 写入两条 → 页面刷新状态 → 计数跟随且播放生成 ----
    motion_before_growth = bool(await page.evaluate(_JS_REDUCED))
    count_reported = ring_reported = False
    try:
        await page.set_reduced_motion(False)
        for content in ("叙事验证记忆一", "叙事验证记忆二"):
            await page.insert_memory(content, person_id="global")
        installed = await page.evaluate(_JS_RING_PROBE_INSTALL)
        if not installed:
            raise UiCheckError("年轮圆弧探针安装失败")
        # 年轮长在 03 陪伴段：先把摄影机移到记忆段，否则生成动画在画布外，探针看不到。
        await page.call(
            "async () => { window.BHStory.update({ scene: 'memory' });"
            " await new Promise((r) => setTimeout(r, 60)); return true; }"
        )
        await page.wait_for("(() => window.BHStory.getState().camera.x === 2)()", timeout=5.0)
        clicked = await page.evaluate(_JS_REFRESH_STATUS)
        if not clicked:
            raise UiCheckError("状态页缺少 #btnRefreshStatus，无法触发真实刷新")
        await page.wait_for("(() => window.BHStory.getState().memoryCount === 2)()", timeout=10.0)
        state = await page.story_state()
        env.reporter.add(
            "narrative",
            "插入真实记忆后 memoryCount=2",
            state.get("memoryCount") == 2,
            f"state={state}",
        )
        count_reported = True

        await asyncio.sleep(1.15)
        samples = [
            item
            for item in (await page.evaluate(_JS_RING_RADII) or [])
            if isinstance(item, dict) and float(item.get("r") or 0) > 8
        ]
        rings_ok, rings_detail = ring_growth_verdict(samples)
        log(f"年轮生成采样：{rings_detail}")
        env.reporter.add(
            "narrative",
            "0→N 记忆增长播放 900ms 年轮生成",
            rings_ok,
            rings_detail,
        )
        ring_reported = True
    except (FixtureError, UiCheckError) as exc:
        if not count_reported:
            env.reporter.add("narrative", "插入真实记忆后 memoryCount=2", False, str(exc))
        if not ring_reported:
            env.reporter.add("narrative", "0→N 记忆增长播放 900ms 年轮生成", False, str(exc))
    finally:
        await page.set_reduced_motion(motion_before_growth)

    # ---- 统计缺失：/api/status 不返回 memories 时不得把已知记忆数清 0 ----
    try:
        await page.evaluate(_JS_STATUS_WITHOUT_MEMORIES)
        clicked = await page.evaluate(_JS_REFRESH_STATUS)
        if not clicked:
            raise UiCheckError("状态页缺少 #btnRefreshStatus")
        await asyncio.sleep(1.0)
        state = await page.story_state()
        env.reporter.add(
            "narrative",
            "统计缺失时保留已知记忆数",
            state.get("memoryCount") == 2,
            f"去掉 data.memories 后 state={state}（期望仍为 2）",
        )
    except (FixtureError, UiCheckError) as exc:
        env.reporter.add("narrative", "统计缺失时保留已知记忆数", False, str(exc))
    finally:
        await page.evaluate(_JS_RESTORE_FETCH)

    # ---- 首屏事实：库内已有人物时，重新加载页面后人物/记忆立刻来自真实 API ----
    try:
        created = await api_facts(env, "/api/persons", method="POST", body={"name": "叙事验证人物"})
        if not created or not created.get("id"):
            raise UiCheckError(f"创建人物失败: {created}")
        await page.open(page.base_url)
        await page.wait_for(
            "(() => { const s = window.BHStory.getState();"
            " return s.machineReady === true && s.humanPresent === true"
            " && s.sessionCount === 0 && s.memoryCount === 2; })()",
            timeout=20.0,
        )
        state = await page.story_state()
        env.reporter.add(
            "narrative",
            "首屏从库恢复人物与记忆事实",
            state.get("humanPresent") is True
            and state.get("sessionCount") == 0
            and state.get("memoryCount") == 2,
            f"state={state}",
        )
    except (FixtureError, UiCheckError) as exc:
        env.reporter.add("narrative", "首屏从库恢复人物与记忆事实", False, str(exc))

    # ---- 切页不清零：遍历多屏后事实与主色不变 ----
    theme_before = legacy.get("theme")
    try:
        for key in ("chat", "history", "memories", "persons", "plugins", "status"):
            await page.go_to(key)
            await page.settle()
        state = await page.story_state()
        after = await page.evaluate(_JS_STORY_LEGACY) or {}
        env.reporter.add(
            "narrative",
            "切页不清零且主色稳定",
            state.get("memoryCount") == 2
            and state.get("sessionCount") == 0
            and bool(after.get("theme"))
            and after.get("theme") == theme_before
            and after.get("ghost") == "心",
            f"state={state} theme {theme_before!r} → {after.get('theme')!r} ghost={after.get('ghost')!r}",
        )
    except (FixtureError, UiCheckError) as exc:
        env.reporter.add("narrative", "切页不清零且主色稳定", False, str(exc))

    # ---- 页面契约 + 世界视觉带：一次遍历 全部屏，同时取页键与面板右缘 ----
    band_probe = """(key) => {
      const el = document.querySelector('#page-' + key + ' .panel-in');
      if (!el) return { missing: true };
      const rect = el.getBoundingClientRect();
      const st = getComputedStyle(el);
      const doc = document.documentElement;
      return {
        page: window.BHStory.getState().page,
        right: Math.round(rect.right * 10) / 10,
        width: Math.round(rect.width * 10) / 10,
        marginRight: st.marginRight,
        innerWidth: window.innerWidth,
        overflowX: doc.scrollWidth - doc.clientWidth,
        bodyOverflowX: document.body.scrollWidth - window.innerWidth,
      };
    }"""
    try:
        inner_w = int(await page.evaluate("window.innerWidth") or 0)
        human = bool((await page.story_state()).get("humanPresent"))
        band_rows: list[tuple[str, dict[str, Any]]] = []
        for key in PAGE_KEYS:
            await page.go_to(key)
            await page.settle()
            band_rows.append((key, await page.call(band_probe, key) or {}))
        page_errors = [(key, row.get("page")) for key, row in band_rows if row.get("page") != key]
        env.reporter.add(
            "narrative",
            "切页同步叙事 page",
            not page_errors,
            f"{len(PAGE_KEYS)} 屏 getState().page 与页键不一致={page_errors}"
            f" 全部=[{[(key, row.get('page')) for key, row in band_rows]}]",
        )
        if not gate_narrow or inner_w < gate_narrow:
            env.reporter.skip(
                "narrative",
                f"{len(PAGE_KEYS)} 屏宽屏视觉带",
                f"当前 innerWidth={inner_w} < 断点 {gate_narrow:.0f}，视觉带按契约为宽屏专属",
            )
        else:
            band_errors = [
                (key, row)
                for key, row in band_rows
                if row.get("missing")
                or float(row.get("right") or 0) > inner_w - 220 + 0.5
                or int(row.get("overflowX") or 0) > 1
                or int(row.get("bodyOverflowX") or 0) > 1
            ]
            env.reporter.add(
                "narrative",
                f"{len(PAGE_KEYS)} 屏宽屏视觉带",
                not band_errors,
                f"innerWidth={inner_w} 库内人物事实={human} 越界={band_errors}"
                f" 右缘/宽度={[(key, row.get('right'), row.get('width'), row.get('marginRight')) for key, row in band_rows]}",
            )
        if not gate_narrow or inner_w >= gate_narrow:
            env.reporter.skip(
                "narrative",
                "窄屏不为世界叙事压缩正文",
                f"当前 innerWidth={inner_w} ≥ 断点 {gate_narrow:.0f}，窄屏规则不适用",
            )
        else:
            narrow_errors = []
            for key, row in band_rows:
                margin = str(row.get("marginRight") or "0px").replace("px", "").strip() or "0"
                try:
                    margin_px = float(margin)
                except ValueError:
                    margin_px = 0.0
                if row.get("missing") or margin_px >= 200 or int(row.get("overflowX") or 0) > 1:
                    narrow_errors.append((key, row.get("marginRight"), row.get("overflowX")))
            env.reporter.add(
                "narrative",
                "窄屏不为世界叙事压缩正文",
                not narrow_errors,
                f"innerWidth={inner_w} 仍套用视觉带的屏={narrow_errors}"
                f" 右边距={[(key, row.get('marginRight')) for key, row in band_rows]}",
            )
    except (FixtureError, UiCheckError) as exc:
        env.reporter.add("narrative", "切页同步叙事 page", False, str(exc))
        env.reporter.add("narrative", f"{len(PAGE_KEYS)} 屏宽屏视觉带", False, str(exc))
        env.reporter.add("narrative", "窄屏不为世界叙事压缩正文", False, str(exc))

    # ---- 真实会话：走面板 sendChat → 后端落库 → 重新读取 /api/channels ----
    try:
        await page.go_to("chat")
        sent = await page.call(_JS_SEND_CHAT, "叙事验证：这是一次真实测试对话")
        if not (sent or {}).get("ok"):
            raise UiCheckError(f"发送控件不可用: {(sent or {}).get('reason')}")
        reply = str(await page.wait_for(_JS_CHAT_REPLY, timeout=25.0))
        await page.wait_for("(() => window.BHStory.getState().sessionCount > 0)()", timeout=25.0)
        channels = await api_facts(env, "/api/channels")
        channel_count = len(channels) if isinstance(channels, list) else -1
        state = await page.story_state()
        env.reporter.add(
            "narrative",
            "sendChat 后真实 channels 增长",
            state.get("sessionCount", 0) > 0
            and state.get("sessionCount") == channel_count
            and state.get("humanPresent") is True
            and state.get("memoryCount") == 2,
            f"state={state} /api/channels={channel_count} 回复={reply[:40]!r}",
        )
    except (FixtureError, UiCheckError) as exc:
        env.reporter.add("narrative", "sendChat 后真实 channels 增长", False, str(exc))

    # ---- 会话屏：消息读取失败走同一屏内文案 ----
    await sample_history_read_failure(env)

    # ---- 首屏事实：库内已有会话时，重新加载页面即刻对齐 /api/channels ----
    try:
        channels = await api_facts(env, "/api/channels")
        expected = len(channels) if isinstance(channels, list) else -1
        if expected <= 0:
            raise UiCheckError(f"/api/channels 未返回真实会话: {channels!r}")
        await page.open(page.base_url)
        await page.wait_for(
            "(() => { const s = window.BHStory.getState();"
            " return s.machineReady === true && s.humanPresent === true && s.memoryCount === 2; })()",
            timeout=20.0,
        )
        await page.wait_for(
            f"(() => window.BHStory.getState().sessionCount === {expected})()",
            timeout=20.0,
        )
        state = await page.story_state()
        env.reporter.add(
            "narrative",
            "首屏从库恢复真实会话数",
            state.get("sessionCount") == expected
            and state.get("humanPresent") is True
            and state.get("memoryCount") == 2,
            f"state={state} /api/channels={expected}",
        )
    except (FixtureError, UiCheckError) as exc:
        env.reporter.add("narrative", "首屏从库恢复真实会话数", False, str(exc))

    # ---- 暖库首屏顺序：facts 先到 / status 先到，历史年轮都必须直接是完成态 ----
    order_snapshots: dict[str, dict[str, Any]] = {}
    for label, delay_source in (
        ("事实先返回", _JS_DELAY_STATUS),
        ("状态先返回", _JS_DELAY_FACTS),
    ):
        probe_id = ""
        delay_id = ""
        try:
            probe_id = await page.add_init_script(_JS_RING_PROBE_INSTALL)
            delay_id = await page.add_init_script(delay_source)
            await page.open(page.base_url)
            channels = await api_facts(env, "/api/channels")
            expected = len(channels) if isinstance(channels, list) else -1
            await page.wait_for(
                "(() => { const s = window.BHStory.getState(); return s.machineReady === true"
                f" && s.memoryCount === 2 && s.humanPresent === true"
                f" && s.sessionCount === {expected}; }})()",
                timeout=25.0,
            )
            state = await page.story_state()
            # 暖库首屏的历史年轮长在 03 段：进入记忆段后必须立刻是完成态，不得重放生长。
            await page.call(
                "async () => { window.BHStory.update({ scene: 'memory' });"
                " await new Promise((r) => setTimeout(r, 60)); return true; }"
            )
            await page.wait_for("(() => window.BHStory.getState().camera.x === 2)()", timeout=5.0)
            await asyncio.sleep(1.15)
            samples = [
                item
                for item in (await page.evaluate(_JS_RING_RADII) or [])
                if isinstance(item, dict) and float(item.get("r") or 0) > 8
            ]
            ok, detail = first_frame_ring_verdict(samples)
            log(f"首屏顺序（{label}）：{detail}")
            order_snapshots[label] = dict(state)
            env.reporter.add(
                "narrative",
                f"首屏历史年轮完成态（{label}）",
                ok and state.get("memoryCount") == 2 and state.get("sessionCount") == expected,
                f"state={state}；{detail}",
            )
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add("narrative", f"首屏历史年轮完成态（{label}）", False, str(exc))
        finally:
            await page.remove_init_script(delay_id)
            await page.remove_init_script(probe_id)

    facts_first = order_snapshots.get("事实先返回") or {}
    status_first = order_snapshots.get("状态先返回") or {}
    fields = ("machineReady", "humanPresent", "memoryCount", "sessionCount")
    env.reporter.add(
        "narrative",
        "两种首屏顺序结果一致",
        bool(facts_first)
        and bool(status_first)
        and all(facts_first.get(name) == status_first.get(name) for name in fields),
        f"事实先={facts_first} 状态先={status_first}",
    )

    # ---- 运行时 reduced-motion 与前台空闲停帧（B2）：过渡期正常绘制，减少动态立刻冻结，空闲零 rAF ----
    initial_reduced = bool(await page.evaluate(_JS_REDUCED))
    try:
        await page.set_reduced_motion(False)
        await page.evaluate("window.BHStory && window.BHStory.update({ page: 'logs', scene: 'logs' })")
        await asyncio.sleep(0.08)
        moving_a = await page.canvas_signature()
        await asyncio.sleep(0.25)
        moving_b = await page.canvas_signature()
        env.reporter.add(
            "narrative",
            "动态偏好开启时过渡期画布持续绘制",
            moving_a is not None and moving_a != moving_b,
            f"签名 {moving_a} → {moving_b}（期望不同）",
        )

        # 等待过渡与 600ms 收尾结束后，确认空闲自动停帧
        await asyncio.sleep(1.5)
        idle_a = await page.canvas_signature()
        await asyncio.sleep(0.5)
        idle_b = await page.canvas_signature()
        env.reporter.add(
            "narrative",
            "前台空闲时画布自动停帧（零空转）",
            idle_a is not None and idle_a == idle_b,
            f"签名 {idle_a} → {idle_b}（期望相同）",
        )

        await page.set_reduced_motion(True)
        await page.evaluate("window.BHStory && window.BHStory.update({ page: 'status', scene: 'status' })")
        await asyncio.sleep(0.15)
        frozen_a = await page.canvas_signature()
        await asyncio.sleep(0.4)
        frozen_b = await page.canvas_signature()
        env.reporter.add(
            "narrative",
            "运行时切换减少动态立即停止画布",
            frozen_a is not None and frozen_a == frozen_b,
            f"签名 {frozen_a} → {frozen_b}（期望相同）",
        )

        await page.set_reduced_motion(False)
        await page.evaluate("window.BHStory && window.BHStory.update({ page: 'chat', scene: 'chat' })")
        await asyncio.sleep(0.08)
        resumed_a = await page.canvas_signature()
        await asyncio.sleep(0.25)
        resumed_b = await page.canvas_signature()
        env.reporter.add(
            "narrative",
            "运行时恢复动态后画布重新绘制",
            resumed_a is not None and resumed_a != resumed_b,
            f"签名 {resumed_a} → {resumed_b}（期望不同）",
        )
    except FixtureError as exc:
        env.reporter.add("narrative", "运行时动态偏好切换", False, str(exc))
    finally:
        await page.set_reduced_motion(initial_reduced)

    # ---- 会话列表异常：人物事实与对话回复都不受牵连（放最后，避免影响前面的计数断言）----
    await sample_channel_failure_isolation(env, "叙事验证人物")

    # ---- 六层世界：文字导览已撤下，真实事实仍必须驱动层级与背景构图 ----
    stage_rows: list[dict[str, Any]] = []
    try:
        await page.set_reduced_motion(True)
        stage_patches = [
            {"machineReady": True, "humanPresent": False, "memoryCount": 0, "sessionCount": 0, "activeDays": 0, "preferenceCount": 0, "correctionCount": 0},
            {"humanPresent": True, "sessionCount": 1, "activeDays": 1},
            {"memoryCount": 3},
            {"activeDays": 3},
            {"preferenceCount": 2},
            {"correctionCount": 1},
        ]
        for patch in stage_patches:
            row = await page.call(
                """async (patch) => {
                  window.BHStory.update(patch);
                  await new Promise((resolve) => setTimeout(resolve, 60));
                  return { level: window.BHStory.getState().level };
                }""",
                patch,
            ) or {}
            stage_rows.append(row)
        levels_ok = [row.get("level") for row in stage_rows] == [1, 2, 3, 4, 5, 6]
        env.reporter.add(
            "narrative",
            "六层状态由真实事实递增",
            levels_ok,
            f"层级={ [row.get('level') for row in stage_rows] }",
        )
        slot_copy = await page.call(
            """() => {
              const slot = document.getElementById('characterSlot');
              const nodes = document.querySelectorAll('.character-slot, [data-character-slot]');
              const text = (document.body.textContent || '').replace(/\\s+/g, ' ');
              const images = performance.getEntriesByType('resource')
                .filter((entry) => entry.initiatorType === 'img')
                .map((entry) => entry.name);
              return {
                slot: !!slot,
                nodes: nodes.length,
                copy: text.includes('CHARACTER SLOT') || text.includes('私设预留'),
                images,
              };
            }"""
        ) or {}
        env.reporter.add(
            "narrative",
            "旧私设预留框已移除",
            not slot_copy.get("slot")
            and int(slot_copy.get("nodes") or 0) == 0
            and not slot_copy.get("copy")
            and not slot_copy.get("images"),
            f"#characterSlot={slot_copy.get('slot')} 预留框节点={slot_copy.get('nodes')}"
            f" 文案残留={slot_copy.get('copy')} 图片资源={slot_copy.get('images')}"
            "（画面只有抽象世界与红蓝光点，不加载任何图片）",
        )
        rich_facts = {
            "machineReady": True,
            "humanPresent": True,
            "sessionCount": 3,
            "memoryCount": 4,
            "activeDays": 5,
            "preferenceCount": 2,
            "correctionCount": 1,
        }
        def facts(**over: Any) -> dict[str, Any]:
            base = {
                "machineReady": True,
                "humanPresent": False,
                "sessionCount": 0,
                "memoryCount": 0,
                "activeDays": 0,
                "preferenceCount": 0,
                "correctionCount": 0,
            }
            base.update(over)
            return base

        async def segment(
            patched: dict[str, Any], scene: str, settle: int = 260, page_key: str | None = None,
        ) -> dict[str, Any]:
            """换景取样；page_key 指定 全部屏页面光点层当前用哪一屏的运动路径。"""
            return await page.call(_JS_UPDATE_REGIONS, patched, scene, settle, page_key) or {}

        async def region(
            patched: dict[str, Any], scene: str, name: str, settle: int = 260, page_key: str | None = None,
        ) -> dict[str, Any]:
            row = await segment(patched, scene, settle, page_key)
            return (row.get(name) or {}) if row else {}


        def story_level(patched: dict[str, Any]) -> int:
            """镜像 `story.js` 的 `levelOf`：只用来核对浏览器读回的层级。

            {len(PAGE_KEYS)} 屏运动取证必须落在指定层级上（level 6 那条尤其），所以期望值由 Python 按同一份
            facts 独立算出，再和探针读回的 level 比——探针若没应用 facts，两边立刻对不上。
            """
            if not patched.get("machineReady"):
                return 0
            human = bool(patched.get("humanPresent")) or int(patched.get("sessionCount") or 0) > 0
            companion = human and int(patched.get("activeDays") or 0) >= 2
            love = int(patched.get("preferenceCount") or 0) + int(patched.get("correctionCount") or 0) > 0
            heart = (
                companion and love
                and int(patched.get("memoryCount") or 0) > 0
                and int(patched.get("preferenceCount") or 0) > 0
                and int(patched.get("correctionCount") or 0) > 0
            )
            if heart:
                return 6
            if companion and love:
                return 5
            if companion:
                return 4
            if int(patched.get("memoryCount") or 0) > 0:
                return 3
            if human:
                return 2
            return 1

        async def page_orbit_audit(
            patched: dict[str, Any], *, need_ink: int = 50,
            name: str = f"{len(PAGE_KEYS)} 屏页面光点层逐页绘制且路径互不相同",
        ) -> bool:
            """全部屏页面光点层：每一屏背景都有一对红蓝点，按页键各走各的路径。

            逐页切页取生产真实的 METRICS.page：全部页键及其运动类型、每页都在画布
            包络内；位移只对“一直在走”的几类取证（停靠/锁定式的路径有静置段，严格逐页位移由
            tests/test_world_art.py 的相位采样覆盖）。像素再反证三个大栏目各一屏确实落了蓝暖两色墨。
            """
            # 逐页位移只在正常动态下成立：临时开启动态取位移，采完还原本块的减少动态口径。
            reduced_before = bool(await page.evaluate(_JS_REDUCED))
            await page.set_reduced_motion(False)
            try:
                orbit_pages = await page.call(
                    _JS_PAGE_ORBIT_PROBE,
                    {"facts": patched, "scene": "memory", "settle": 220, "samples": 2, "step": 320},
                ) or {}
            finally:
                await page.set_reduced_motion(reduced_before)
            orbit_rows = orbit_pages.get("rows") or []
            orbit_keys = orbit_pages.get("keys") or []
            orbit_kinds = orbit_pages.get("kinds") or {}
            orbit_periods = orbit_pages.get("periods") or {}
            orbit_groups = orbit_pages.get("groups") or {}
            orbit_W = int((orbit_pages.get("canvas") or {}).get("W") or 0)
            orbit_H = int((orbit_pages.get("canvas") or {}).get("H") or 0)
            orbit_moving = {"pulse", "pingpong", "flow", "sync", "orbit"}
            orbit_shape_ok = (
                len(orbit_keys) == len(PAGE_KEYS)
                and len(set(orbit_kinds.values())) == len(PAGE_KEYS) - 1
                and all(float(orbit_periods.get(key) or 0) > 0 for key in orbit_keys)
                and sorted(orbit_groups.keys()) == ["config", "exchange", "relation", "telemetry"]
                and sum(len(v) for v in orbit_groups.values()) == len(PAGE_KEYS)
            )
            orbit_rows_ok = (
                len(orbit_rows) == len(PAGE_KEYS)
                and [row.get("key") for row in orbit_rows] == orbit_keys
                and all(row.get("kind") == orbit_kinds.get(row.get("key")) for row in orbit_rows)
                and all(
                    0 < float(row.get("dot") or 0) <= 15
                    and 1.0 <= float(row.get("width") or 0) <= 2.0
                    and float(row.get("box")[0]) >= 0
                    and float(row.get("box")[1]) >= 0
                    and float(row.get("box")[2]) <= orbit_W
                    and float(row.get("box")[3]) <= orbit_H
                    for row in orbit_rows
                )
            )
            expect_level = story_level(patched)
            orbit_levels = [row.get("level") for row in orbit_rows]
            orbit_level_ok = (
                orbit_pages.get("level") == expect_level
                and len(orbit_levels) == len(PAGE_KEYS)
                and all(value == expect_level for value in orbit_levels)
                # 负控：层级是实时读回来的（机器未就绪 → 0），不是常量。
                and orbit_pages.get("negLevel") == 0
            )
            orbit_moved_ok = all(
                max(float(row.get("movedBlue") or 0), float(row.get("movedWarm") or 0))
                >= max(1.5, 0.05 * float(row.get("ax") or 0))
                for row in orbit_rows
                if row.get("kind") in orbit_moving
            )
            orbit_ink: dict[str, tuple[int, int]] = {}
            for key in ("status", "memories", "approvals"):
                ink = await region(patched, "memory", "link", 300, key)
                orbit_ink[key] = (int(ink.get("cool") or 0), int(ink.get("warm") or 0))
            orbit_ink_ok = all(cool >= need_ink and warm >= need_ink for cool, warm in orbit_ink.values())
            orbit_shift_txt = str([
                (row.get("key"), round(float(row.get("movedBlue") or 0), 2),
                 round(float(row.get("movedWarm") or 0), 2))
                for row in orbit_rows
            ])
            orbit_kinds_txt = ",".join(f"{row.get('key')}={row.get('kind')}" for row in orbit_rows)
            ok = (
                bool(orbit_pages)
                and not orbit_pages.get("error")
                and (orbit_pages.get("live") or {}).get("live") is True
                and orbit_pages.get("reduced") is False
                and orbit_shape_ok
                and orbit_rows_ok
                and orbit_level_ok
                and orbit_moved_ok
                and orbit_ink_ok
            )
            env.reporter.add(
                "narrative",
                name,
                ok,
                f"页键={orbit_keys}；运动类型={orbit_kinds_txt}；周期={orbit_periods}"
                f"；层级={orbit_pages.get('level')}（facts 独立算得 {expect_level}，逐页 "
                f"{sorted(set(orbit_levels))} 须全等；应用前残留={orbit_pages.get('priorLevel')}；"
                f"负控“机器未就绪”={orbit_pages.get('negLevel')} 须 0）"
                f"；分组={ {k: len(v) for k, v in orbit_groups.items()} }"
                f"；位移（蓝/暖，px）={orbit_shift_txt}"
                f"（一直在走的 {sorted(orbit_moving)} 须各自 ≥ max(1.5, 0.05×半轴)）"
                f"；页框落墨 蓝/暖={orbit_ink}（须各 ≥{need_ink}，{orbit_W}×{orbit_H}）"
                f"；画布循环={orbit_pages.get('live')} 减少动态={orbit_pages.get('reduced')}",
            )
            log(f"{len(PAGE_KEYS)} 屏页面光点（{name}）：{orbit_kinds_txt}")
            log(
                f"{len(PAGE_KEYS)} 屏页面光点层级（{name}）：facts→level={orbit_pages.get('level')}"
                f"（Python 独立算得 {expect_level}）逐页={sorted(set(orbit_levels))}"
                f" 应用前残留={orbit_pages.get('priorLevel')}"
                f" 负控机器未就绪={orbit_pages.get('negLevel')}（须 0）"
            )
            return ok

        # 宽屏判定只有 story_is_wide 一个入口（断点来自 BHStoryArt.METRICS）；
        # 窄屏的契约是“不画抽象标记（回应/连接/核心）”，由后面的窄屏断言单独验证。
        metrics_probe = await page.evaluate(
            "(() => { const m = window.BHStoryArt && window.BHStoryArt.METRICS;"
            " return m ? { frozen: Object.isFrozen(m), keys: Object.keys(m),"
            " values: Object.values(m) } : null; })()"
        )
        metrics_required = (
            "groundY", "band", "response", "link", "core", "server", "ringCx", "ringCy", "slots", "narrow",
            "page", "pages",
        )
        metrics_keys = (metrics_probe or {}).get("keys") or []
        env.reporter.add(
            "narrative",
            "绘制指标由 BHStoryArt.METRICS 单一来源提供",
            bool(metrics_probe)
            and bool(metrics_probe.get("frozen"))
            and all(key in metrics_keys for key in metrics_required)
            and bool(_metrics_flat((metrics_probe or {}).get("values") or []))
            and all(value > 0 for value in _metrics_flat((metrics_probe or {}).get("values") or [])),
            f"METRICS={metrics_probe}（探针锚点与断点只从这里取，不接受第二套数字）",
        )
        if not await story_is_wide(page):
            for name in ("四段世界长卷构图可区分", "段内真实事实可见性"):
                env.reporter.skip(
                    "narrative",
                    name,
                    f"视口 {inner_w}px 未达断点 {gate_narrow:.0f}px，"
                    "回应/连接/核心与年轮按契约为宽屏专属",
                )
        else:
            # 抽象标记/年轮/刻度的像素断言都在静止帧上取；本块自己设减少动态，不依赖前序断言的遗留状态。
            await page.set_reduced_motion(True)
            # 四段世界长卷：同一充实事实下，四段是同一世界的四处站位，稳定后两两可区分。
            scene_rows: list[dict[str, Any]] = []
            for scene in ("status", "session", "memory", "config"):
                row = await page.call(
                    """async (scene, facts) => {
                      window.BHStory.update(Object.assign({}, facts, { scene: scene }));
                      await new Promise((resolve) => setTimeout(resolve, 1000));
                      const canvas = document.getElementById('story');
                      const w = canvas.width, h = canvas.height;
                      const data = canvas.getContext('2d').getImageData(0, 0, w, h).data;
                      /* 只比较“世界区”：天空与页边刻意连续，不能拿整幅画布的相同部分冲淡段位差异。 */
                      const samples = [];
                      for (let i = 0; i < data.length; i += 101 * 4) {
                        const idx = i / 4, x = idx % w, y = Math.floor(idx / w);
                        if (x < w * 0.12 || y < h * 0.12) continue;
                        samples.push(data[i], data[i + 1], data[i + 2], data[i + 3]);
                      }
                      return { scene: window.BHStory.getState().scene, level: window.BHStory.getState().level, samples };
                    }""",
                    scene,
                    rich_facts,
                ) or {}
                scene_rows.append(row)
            scene_differences: list[float] = []
            for i, left in enumerate(scene_rows):
                for right in scene_rows[i + 1:]:
                    a, b = left.get("samples") or [], right.get("samples") or []
                    changed = sum(1 for x, y in zip(a, b) if abs(int(x) - int(y)) > 10) if len(a) == len(b) and a else 0
                    scene_differences.append(changed / len(a) if a else 0.0)
            env.reporter.add(
                "narrative",
                "四段世界长卷构图可区分",
                [row.get("scene") for row in scene_rows] == ["status", "session", "memory", "config"]
                and all(row.get("level") == 6 for row in scene_rows)
                and len(scene_differences) == 6
                and all(value >= 0.08 for value in scene_differences),
                f"同一充实事实（level=6）四段六对画面差异率={scene_differences}（每对需 ≥8%）",
            )

            # 段内真实事实可见性：回应、连接、年轮、核心只在契约允许的段×事实出现；画面里没有人物。
            stat_row = await segment(rich_facts, "status")
            stat_01 = stat_row or {}
            companion_off = facts(humanPresent=True, sessionCount=2, memoryCount=4, activeDays=1)
            companion_on = facts(humanPresent=True, sessionCount=2, memoryCount=4, activeDays=3)
            heart_off = facts(humanPresent=True, sessionCount=3, memoryCount=4, activeDays=5, preferenceCount=2)
            # 标记是 alpha≥130 的弧/节点/核心；世界层数据路径最多 alpha≈56，
            # 所以一律用 hot130（alpha≥130）判“标记是否真的存在”，dim 会被背景冲淡。
            def hot130(row: dict[str, Any]) -> int:
                return int(row.get("hot130") or 0)

            response_on = hot130(await region(companion_off, "session", "response"))
            response_off = hot130(await region(facts(), "session", "response"))
            response_status = hot130(stat_01.get("response") or {})
            # 红蓝点现在每一屏都画（页面光点层），所以“连接线”改由落笔指纹判：陪伴事实成立时
            # 才有一条蓝→暖渐变细线（唯一“渐变描边 + 单条 M→L”的落笔），这是几何不变量，像素桶替不了。
            await page.evaluate(_JS_ACTIVITY_PROBE_INSTALL)

            async def page_wire(patched: dict[str, Any], scene: str, page_key: str) -> int:
                row = await page.call(_JS_UPDATE_ACTIVITY, patched, scene, 260, page_key) or {}
                return int((row.get("counts") or {}).get("pageWire") or 0)

            wire_on = await page_wire(companion_on, "memory", "memories")
            wire_off = await page_wire(companion_off, "memory", "memories")
            wire_heart = await page_wire(rich_facts, "config", "approvals")
            link_on = hot130(await region(companion_on, "memory", "link", 260, "memories"))
            link_off = hot130(await region(companion_off, "memory", "link", 260, "memories"))
            ring0 = await region(facts(humanPresent=True, sessionCount=1), "memory", "ring", 1100)
            ring1 = await region(facts(humanPresent=True, sessionCount=1, memoryCount=1), "memory", "ring", 1100)
            ring4 = await region(facts(humanPresent=True, sessionCount=1, memoryCount=4), "memory", "ring", 1100)
            core_off = await region(heart_off, "config", "core")
            core_memory = await region(rich_facts, "memory", "core")
            core_on = await region(rich_facts, "config", "core")
            # 陪伴刻度：03 段的日期刻度同样只在陪伴事实（activeDays≥2）后出现。
            tick_base = await segment(facts(humanPresent=True, sessionCount=2, memoryCount=4, activeDays=0), "memory", 320)
            tick_one = await segment(facts(humanPresent=True, sessionCount=2, memoryCount=4, activeDays=1), "memory", 320)
            tick_three = await segment(facts(humanPresent=True, sessionCount=2, memoryCount=4, activeDays=3), "memory", 320)

            def strip_diff(left: Any, right: Any) -> float:
                """两条刻度带逐点比较：返回有差异的采样点比例（-1 表示取样失败）。"""
                a, b = left or [], right or []
                if not a or not b or len(a) != len(b):
                    return -1.0
                changed = 0
                for i in range(0, len(a), 4):
                    if max(abs(a[i] - b[i]), abs(a[i + 1] - b[i + 1]),
                           abs(a[i + 2] - b[i + 2]), abs(a[i + 3] - b[i + 3])) > 6:
                        changed += 1
                return changed / max(1, len(a) // 4)

            tick_one_diff = strip_diff(tick_base.get("ticks"), tick_one.get("ticks"))
            tick_three_diff = strip_diff(tick_base.get("ticks"), tick_three.get("ticks"))
            log(
                f"03 刻度带与 0 天基线差异：1 天={tick_one_diff:.4f}（须 0）"
                f" 3 天={tick_three_diff:.4f}（须 >0）"
            )
            visibility_parts = {
                "01 机器段没有任何抽象标记": response_status <= 5,
                "02 回应只在有真实会话时出现": response_on >= 50 and response_off <= 5,
                # level 6 同样要有这条线：陪伴事实仍然成立，金核不吞掉红蓝点与连线。
                "03 连接线只在陪伴事实后出现": wire_on >= 1 and wire_off == 0 and wire_heart >= 1,
                # 红蓝点现在在 level 6 也照旧画，核心框里的“暖像素”不再等于“有金核”；
                # 所以用绿通道单独分出来的金核像素判定 04 的核心。
                "04 核心只在 04 且心层齐备": (
                    (core_on.get("gold") or 0) >= 60
                    and (core_off.get("gold") or 0) <= 5
                    and (core_memory.get("gold") or 0) <= 5
                ),
                "03 年轮随有效记忆增长": (
                    ring0.get("dim") or 0
                ) <= 5 and (ring1.get("dim") or 0) >= 50 and (ring4.get("dim") or 0) >= (ring1.get("dim") or 0) * 1.8,
                "03 日期刻度只在陪伴事实后出现": (
                    tick_one_diff == 0 and tick_three_diff >= 0.002
                ),
            }
            env.reporter.add(
                "narrative",
                "段内真实事实可见性",
                all(visibility_parts.values()),
                f"判定={visibility_parts}；回应 hot130 有人={response_on} 无人={response_off} 01 段={response_status}"
                f"；年轮 dim 0/1/4 条={ring0.get('dim')}/{ring1.get('dim')}/{ring4.get('dim')}"
                f"；连接线 无陪伴={wire_off} 有陪伴={wire_on}（level6={wire_heart}，须 ≥1，金核不替代）"
                f"；红蓝点像素 无陪伴={link_off} 有陪伴={link_on}"
                f"；核心金核像素 无心意={core_off.get('gold')} 03段={core_memory.get('gold')} 04段={core_on.get('gold')}"
                f"（须 04≥60、其余 ≤5；同框暖像素 {core_off.get('warm')}/{core_memory.get('warm')}/{core_on.get('warm')} 只作旁证）"
                f"；03 刻度带差异 1天={tick_one_diff:.4f} 3天={tick_three_diff:.4f}（1 天须为 0，3 天须 >0）",
            )

            # 全部屏页面光点层：宽屏下落在视觉带 0.60H，逐页运动各不相同。
            await page_orbit_audit(companion_on)
            # level 6：金核只是 04 中央额外叠的一枚稳定标记，全部屏红蓝点一个都不能少。
            await page_orbit_audit(
                facts(humanPresent=True, sessionCount=3, memoryCount=6, activeDays=9,
                      preferenceCount=2, correctionCount=1),
                name=f"level 6 仍保留 {len(PAGE_KEYS)} 屏红蓝光点与各自运动",
            )

            # 页键变化本身也必须连续：1200ms 摄影机转场不能掩盖光点的瞬时换坐标。
            reduced_before_page_move = bool(await page.evaluate(_JS_REDUCED))
            await page.set_reduced_motion(False)
            try:
                page_move = await page.call(
                    _JS_PAGE_TRANSITION_PROBE,
                    {"facts": companion_on, "scene": "memory"},
                ) or {}
            finally:
                await page.set_reduced_motion(reduced_before_page_move)

            def point_gap(left: dict[str, Any], right: dict[str, Any]) -> float:
                return max(
                    math.hypot(float(left.get(axis) or 0) - float(right.get(axis) or 0))
                    for axis in ("blueX", "blueY", "warmX", "warmY")
                )

            move_before = page_move.get("before") or {}
            move_first = page_move.get("first") or {}
            move_middle = page_move.get("middle") or {}
            move_last = page_move.get("last") or {}
            move_ax = float(move_first.get("ax") or 0)
            first_jump = point_gap(move_before, move_first)
            middle_travel = point_gap(move_first, move_middle)
            middle_left = point_gap(move_middle, move_last)
            env.reporter.add(
                "narrative",
                "切页光点连续渐进交接",
                bool(page_move) and not page_move.get("error")
                and first_jump <= max(4.0, move_ax * 0.25)
                # 新旧路径在切换相位可能恰好很近，不能要求中段必须走固定像素数；
                # 精确插值由固定相位单元测试负责，这里只验证真实切页首帧连续、途中非静止。
                and middle_travel > 0.1
                and middle_left > 0.1,
                f"首帧离旧位置={first_jump:.2f}px（须≤{max(4.0, move_ax * 0.25):.2f}）"
                f" 中段已走={middle_travel:.2f}px 尚未到={middle_left:.2f}px"
                f" 错误={page_move.get('error')}",
            )

            # ---- 抽象世界：运行期无人物资源与路径，三个抽象标记落在右侧视觉带 ----
            # 像素只用来证明“画出来了”，几何只从 BHStoryArt.METRICS 取，不另设数字。
            async def world_audit(patched: dict[str, Any], scene: str, settle: int = 300) -> dict[str, Any]:
                return await page.call(
                    _JS_WORLD_AUDIT,
                    {"facts": patched, "scene": scene, "settle": settle},
                    timeout=45.0,
                ) or {}

            await page.set_reduced_motion(True)
            audit_01 = await world_audit(facts(machineReady=True), "status")
            audit_02 = await world_audit(rich_facts, "session")
            audit_03 = await world_audit(rich_facts, "memory")
            audit_04 = await world_audit(rich_facts, "config")
            log(
                "抽象世界几何："
                f"{ {k: round(v, 1) for k, v in _world_frame(audit_04).items()} }"
                f" 卡片右缘={audit_04.get('cardRight')} 指标键={((audit_04.get('metrics') or {}).get('keys'))}"
            )

            def marker_stats(audit: dict[str, Any], name: str) -> dict[str, Any]:
                return ((audit.get("boxes") or {}).get(name) or {})

            no_figure = (
                audit_01.get("noFigureArtifacts") is True
                and audit_02.get("noFigureArtifacts") is True
                and audit_03.get("noFigureArtifacts") is True
                and audit_04.get("noFigureArtifacts") is True
                and not (audit_04.get("requests") or [])
            )
            env.reporter.add(
                "narrative",
                "运行时无人物资源与路径",
                no_figure,
                f"人物路径数据/绘制入口缺失={audit_04.get('noFigureArtifacts')}"
                f"；运行期图片请求={audit_04.get('requests')}（须为空）"
                f"；METRICS 键={((audit_04.get('metrics') or {}).get('keys'))}（不得含 figure/cat/chest）",
            )

            marker_parts = {
                "02 回应构图（蓝主暖点 + 轨道弧）": int(marker_stats(audit_02, "response").get("dim") or 0) >= 200,
                "03 连接构图（红蓝轨道 + 连接线）": int(marker_stats(audit_03, "link").get("dim") or 0) >= 300,
                "04 核心构图（视觉带中央暖金）": int(marker_stats(audit_04, "core").get("warm") or 0) >= 150,
                "01 机器段没有标记": (
                    int(marker_stats(audit_01, "response").get("hot130") or 0) <= 20
                    and int(marker_stats(audit_01, "link").get("hot130") or 0) <= 20
                    and int(marker_stats(audit_01, "core").get("hot130") or 0) <= 20
                ),
                "02/03/04 三处构图互不相同": (
                    int(marker_stats(audit_02, "response").get("dim") or 0)
                    != int(marker_stats(audit_03, "link").get("dim") or 0)
                ),
            }
            env.reporter.add(
                "narrative",
                "02/03/04 非人形抽象构图可区分",
                all(marker_parts.values()),
                f"判定={marker_parts}；回应(dim)={marker_stats(audit_02, 'response').get('dim')}"
                f" 连接(dim)={marker_stats(audit_03, 'link').get('dim')}"
                f" 核心(warm)={marker_stats(audit_04, 'core').get('warm')}"
                f" 01 段响应/连接/核心(hot130)={marker_stats(audit_01, 'response').get('hot130')}"
                f"/{marker_stats(audit_01, 'link').get('hot130')}/{marker_stats(audit_01, 'core').get('hot130')}",
            )

            ok_server, text_server, _ = server_band_verdict({"status": audit_01, "session": audit_02})
            env.reporter.add("narrative", "机器退入右侧视觉带且不被卡片遮挡", ok_server, text_server)

            # ---- P2：机器未就绪时只剩暗色硬件轮廓，任何“活动数据”都不落笔 ----
            # 真实像素（活动带/02 点云/服务器）+ 落笔指纹（数据路径/浮动点/汇聚弧/点云）双向取证：
            # 未就绪四项计数必须全 0，就绪时必须全部出现；服务器像素在两种情况下都仍在。
            await page.evaluate(_JS_ACTIVITY_PROBE_INSTALL)
            await page.set_reduced_motion(True)
            machine_off = facts(machineReady=False)
            machine_on = facts(machineReady=True)
            off_status = await page.call(_JS_UPDATE_ACTIVITY, machine_off, "status", 260) or {}
            on_status = await page.call(_JS_UPDATE_ACTIVITY, machine_on, "status", 260) or {}
            off_session = await page.call(_JS_UPDATE_ACTIVITY, machine_off, "session", 260) or {}
            on_session = await page.call(_JS_UPDATE_ACTIVITY, machine_on, "session", 260) or {}

            def activity_counts(row: Any) -> dict[str, Any]:
                return row.get("counts") or {}

            def activity_region(row: Any, name: str) -> dict[str, Any]:
                return ((row.get("regions") or {}).get(name) or {})

            off_band = activity_region(off_status, "activity")
            on_band = activity_region(on_status, "activity")
            off_cloud = activity_region(off_session, "cloud")
            on_cloud = activity_region(on_session, "cloud")
            off_server = activity_region(off_status, "server")
            on_server = activity_region(on_status, "server")
            ready_parts = {
                "未就绪无数据路径": (activity_counts(off_status).get("midPath") or 0) == 0
                and (activity_counts(off_session).get("midPath") or 0) == 0,
                "未就绪无浮动点": (activity_counts(off_status).get("midDots") or 0) == 0
                and (activity_counts(off_session).get("midDots") or 0) == 0,
                "未就绪无 02 汇聚弧/点云": (activity_counts(off_session).get("birthArcs") or 0) == 0
                and (activity_counts(off_session).get("birthCloud") or 0) == 0,
                "就绪时数据路径与浮动点出现": (activity_counts(on_status).get("midPath") or 0) >= 1
                and (activity_counts(on_status).get("midDots") or 0) >= 1,
                "就绪时 02 汇聚弧与点云出现": (activity_counts(on_session).get("birthArcs") or 0) >= 1
                and (activity_counts(on_session).get("birthCloud") or 0) >= 1,
                "活动带无活动像素": int(off_band.get("hot130") or 0) == 0
                and int(on_band.get("hot130") or 0) >= 1,
                "02 点云像素随就绪出现": int(off_cloud.get("hot90") or 0) == 0
                and int(on_cloud.get("hot90") or 0) >= 1,
                "服务器在未就绪时仍可见": int(off_server.get("solid") or 0) >= 300
                and int(on_server.get("solid") or 0) >= 300,
            }
            env.reporter.add(
                "narrative",
                "机器未就绪只剩暗色硬件轮廓",
                all(ready_parts.values()),
                f"判定={ready_parts}；落笔 未就绪 status={activity_counts(off_status)}"
                f" session={activity_counts(off_session)}；就绪 status={activity_counts(on_status)}"
                f" session={activity_counts(on_session)}"
                f"；活动带 hot130 未就绪={off_band.get('hot130')} 就绪={on_band.get('hot130')}"
                f"（peak {off_band.get('peak')}/{on_band.get('peak')}）"
                f"；02 点云 hot90 未就绪={off_cloud.get('hot90')} 就绪={on_cloud.get('hot90')}"
                f"（peak {off_cloud.get('peak')}/{on_cloud.get('peak')}）"
                f"；服务器 solid 未就绪={off_server.get('solid')} 就绪={on_server.get('solid')}",
            )

            # ---- 视觉带中央的核心：不同时间的核心区像素必须完全一致 ----
            await page.set_reduced_motion(False)
            try:
                core_stable = await page.call(
                    _JS_CORE_STABILITY, {"facts": rich_facts, "scene": "config"}, timeout=30.0
                ) or {}
                samples = core_stable.get("samples") or []
                hashes = [row.get("hash") for row in samples]
                peaks = [int(row.get("peak") or 0) for row in samples]
                radii = [float(value) for value in (core_stable.get("radii") or [])]
                expected = core_stable.get("expected")
                ring_ok = (
                    len(radii) >= 5
                    and expected is not None
                    and all(abs(value - float(expected)) <= 0.5 for value in radii)
                )
                stable_ok = (
                    not core_stable.get("error")
                    and len(samples) == 5
                    and len(set(hashes)) == 1
                    and min(peaks) >= 100
                    and ring_ok
                )
                env.reporter.add(
                    "narrative",
                    "视觉带核心不随时间脉动",
                    stable_ok,
                    f"核心框={core_stable.get('box')} 采样哈希={hashes}（5 帧须完全一致）"
                    f" 稳定耗时={core_stable.get('stableMs')}ms"
                    f" 峰值 alpha={peaks}（须 ≥100，证明核心确实在画面里）"
                    f" 核心环半径={sorted(set(radii))}（取 {len(radii)} 帧，须全部等于 "
                    f"METRICS.core.r={expected}）"
                    f" 误差={core_stable.get('error')}",
                )
                log(
                    f"核心稳定性：哈希={hashes} 峰值={peaks} 框={core_stable.get('box')}"
                    f" 核心环半径={sorted(set(radii))} 帧数={len(radii)}"
                    f" 稳定耗时={core_stable.get('stableMs')}ms"
                )
            finally:
                await page.set_reduced_motion(True)
            # 采样把画面留在 04；后续窄屏断言会自己 update，但这里先归位到 01 的静止世界。
            await page.call(_JS_UPDATE_REGIONS, rich_facts, "status", 120)


        # 窄屏：抽象构图不再整体省略，而是缩成顶部右侧留白里的一份同构轨道。
        narrow_detail = ""
        narrow_ok = False
        try:
            await page.set_viewport(900, 640)
            await page.wait_for(
                "(() => { const cv = document.getElementById('story');"
                " return !!cv && window.innerWidth >= 850 && window.innerWidth <= 910; })()",
                timeout=8.0,
            )
            narrow_full = await segment(rich_facts, "config", 320)
            narrow_empty = await segment(facts(), "config", 320)
            # 页面光点层在 900 下同样逐页绘制：先用人+陪伴（未到金核）的事实取一对缩略点，
            # 再用 level 6 的事实反证“金核只是叠加、双点照旧运动”。
            narrow_orbit_facts = facts(humanPresent=True, sessionCount=2, memoryCount=4, activeDays=3)
            narrow_heart_facts = facts(
                humanPresent=True, sessionCount=3, memoryCount=6, activeDays=9,
                preferenceCount=2, correctionCount=1,
            )
            # 03 陪伴：缩略轨道必须真的落下蓝暖两枚点，而不是只有一圈淡椭圆。
            # 页面光点层是逐页画的，所以这里同时给出页键：900 下每页各走各的缩略路径。
            narrow_pair = await segment(narrow_orbit_facts, "memory", 320, "memories")
            pair_box = narrow_pair.get("link") or {}
            pair_cool = int(pair_box.get("cool") or 0)
            pair_warm = int(pair_box.get("warm") or 0)
            # 900 也逐页绘制：另外两屏（配置门形 / 遥测脉冲）同样要在缩略盒里落蓝暖两色墨。
            narrow_other = {
                key: await segment(narrow_orbit_facts, "memory", 320, key)
                for key in ("status", "approvals")
            }
            narrow_other_ink = {
                key: (
                    int(((row.get("link") or {}).get("cool")) or 0),
                    int(((row.get("link") or {}).get("warm")) or 0),
                )
                for key, row in narrow_other.items()
            }
            nW = int(narrow_full.get("W") or 0)
            nH = int(narrow_full.get("H") or 0)
            mini = narrow_full.get("mini") or {}
            band_full = ((narrow_full.get("band") or {}).get("opaque") or 0)
            band_empty = ((narrow_empty.get("band") or {}).get("opaque") or 0)
            band_warm = ((narrow_full.get("band") or {}).get("warm") or 0)
            tight = ((narrow_full.get("topLeft") or {}).get("hot110") or 0)
            loose = ((narrow_empty.get("topLeft") or {}).get("hot110") or 0)
            # 窄屏下 response/link/core 三个盒子都指向同一块缩略构图，用 core 代表其落墨。
            band_core = ((narrow_full.get("core") or {}).get("hot130") or 0)
            server_full = ((narrow_full.get("server") or {}).get("solid") or 0)
            # 缩略构图必须落在新闻条底与首屏正文顶之间的顶部留白里，右对齐世界虚线框。
            strip_top = nH * 0.12
            strip_bottom = nH * 0.28
            strip_ok = (
                nH > 0
                and float(mini.get("y0") or 0) >= strip_top
                and float(mini.get("y1") or 0) <= strip_bottom
                and float(mini.get("x0") or 0) >= nW - 320
                and float(mini.get("x1") or 0) <= nW - 22
            )
            narrow_ok = (
                nW < (gate_narrow or 1100)
                and nH >= 400
                and strip_ok
                # 03 有陪伴事实：缩略轨道里蓝暖双点都在（跟宽屏同一套颜色语义）。
                and pair_cool >= 6
                and pair_warm >= 6
                and all(cool >= 6 and warm >= 6 for cool, warm in narrow_other_ink.values())
                # 04 有事实：顶部留白真的落墨（金核），且带暖色。
                and band_full >= 3
                and band_warm >= 1
                and band_core >= 3
                # 没有事实时缩略构图不落墨。
                and band_empty <= 3
                # 缩略构图只占右侧，左侧正文顶端依旧干净。
                and tight <= 2
                and loose <= 2
                and server_full >= 200
            )
            # 900 也要逐页有区分、有真实运动：同一套取证，只是缩略盒里的墨量阈值更小。
            await page_orbit_audit(narrow_orbit_facts, need_ink=6)
            # level 6 的 900：缩略盒中心多一枚金核，双点照旧各自运动。
            await page_orbit_audit(
                narrow_heart_facts, need_ink=6, name="level 6 的 900 仍保留缩略红蓝双点与运动",
            )
            narrow_detail = (
                f"900 宽 缩略盒=({mini.get('x0')},{mini.get('y0')})-({mini.get('x1')},{mini.get('y1')})"
                f"（须落在 x≥{nW - 320}、y∈[{strip_top:.0f},{strip_bottom:.0f}]）"
                f"；视觉带实心像素 有事实={band_full}/暖={band_warm} 无事实={band_empty}"
                f"；顶部左侧条带 hot110 有事实={tight}/无事实={loose}（须≤2）"
                f"；缩略构图 hot130={band_core}（有事实须≥3，无事实须≤3）"
                f"；03 双点 蓝={pair_cool} 暖={pair_warm}（须各≥6）"
                f"；900 逐页落墨（status/approvals 蓝,暖）={narrow_other_ink}（须各≥6）"
                f"；服务器区域={server_full}（须仍可读）；画布={nW}×{nH}"
            )
        except (FixtureError, UiCheckError) as exc:
            measured: Any = {}
            try:
                measured = await page.evaluate(
                    "(() => { const cv = document.getElementById('story');"
                    " return { inner: window.innerWidth, cw: cv ? cv.clientWidth : 0,"
                    " ch: cv ? cv.clientHeight : 0 }; })()"
                )
            except (FixtureError, UiCheckError):
                measured = "无法读取"
            narrow_detail = f"窄屏视口切换失败：{exc}；实测 {measured}"
        finally:
            try:
                await page.restore_viewport()
            except (FixtureError, UiCheckError) as exc:
                narrow_detail = f"{narrow_detail}；还原视口失败：{exc}".strip("；")
        env.reporter.add("narrative", "窄屏保留缩略轨道", narrow_ok, narrow_detail)

        # 断点边界：1052–1100 之间画布已过断点（比视口宽 48px），视口还没到。
        # 门禁 story_is_wide 与绘制实现（story.js 用 window.innerWidth）必须同时判窄。
        boundary_ok = False
        boundary_detail = ""
        try:
            # 1076 而不是 1060：窄屏时页面可能出现纵向滚动条，画布宽 = innerWidth + 48 - 滚动条，
            # 1060 下若滚动条 10px 就只有 1098（画布没过断点，断言失去鉴别力）。1076 在任意
            # 0–24px 滚动条下画布都 ≥1100，视口仍 < 断点，前提稳定成立。
            await page.set_viewport(1076, 640)
            await page.wait_for(
                "(() => window.innerWidth >= 1070 && window.innerWidth <= 1082)()",
                timeout=8.0,
            )
            edge_gate = await story_gate(page)
            edge_row = await segment(rich_facts, "config", 320)
            edge_view = float(edge_gate.get("view") or 0)
            edge_canvas = float(edge_gate.get("canvas") or 0)
            edge_narrow = float(edge_gate.get("narrow") or 0)
            edge_gate_wide = await story_is_wide(page)
            edge_band = ((edge_row.get("band") or {}).get("opaque") or 0)
            edge_mini = edge_row.get("mini") or {}
            edge_h = float(edge_row.get("H") or 0)
            # 门禁判窄后，画布（1114 > 断点）仍按视口走缩略构图：盒子落在顶部留白，
            # 而不是被画布宽误判成宽屏、把标记推进右侧视觉带中段。
            edge_strip_ok = (
                edge_h > 0
                and float(edge_mini.get("y0") or 0) >= edge_h * 0.12
                and float(edge_mini.get("y1") or 0) <= edge_h * 0.28
            )
            boundary_ok = (
                edge_narrow > 0
                and edge_view < edge_narrow <= edge_canvas
                and not edge_gate_wide
                and edge_band >= 3
                and edge_strip_ok
            )
            boundary_detail = (
                f"1076 视口 视口宽={edge_view:.0f} 画布宽={edge_canvas:.0f}（{edge_canvas - edge_view:+.0f}px）"
                f" 断点={edge_narrow:.0f}；门禁判宽屏={edge_gate_wide}（须 False）"
                f"；视觉带实心={edge_band} 缩略盒=({edge_mini.get('x0')},{edge_mini.get('y0')})"
                f"-({edge_mini.get('x1')},{edge_mini.get('y1')})（须落在顶部留白 y∈[{edge_h * 0.12:.0f},{edge_h * 0.28:.0f}]）"
            )
        except (FixtureError, UiCheckError) as exc:
            boundary_detail = f"断点边界采样失败：{exc}"
        finally:
            try:
                await page.restore_viewport()
            except (FixtureError, UiCheckError) as exc:
                boundary_detail = f"{boundary_detail}；还原视口失败：{exc}".strip("；")
        env.reporter.add(
            "narrative", "宽窄按视口而非画布判定（1052–1100 边界）", boundary_ok, boundary_detail
        )


        # 连续世界轴：跨组不是背景淡入淡出，而是摄影机沿四段长轴横移。
        await page.set_reduced_motion(False)
        world = await page.call(
            """async () => {
              const canvas = document.getElementById('story');
              const ctx = canvas.getContext('2d');
              const sample = () => {
                const data = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
                const values = [];
                for (let i = 0; i < data.length; i += 997 * 4) values.push(data[i], data[i + 1], data[i + 2], data[i + 3]);
                return values;
              };
              window.BHStory.update({ scene: 'status' });
              /* 回位也要走完整的 1200ms 世界轴：轮询到停稳再取起点，别用固定等待猜时长。 */
              const deadline = performance.now() + 4000;
              while (performance.now() < deadline) {
                const cam = (window.BHStory.getState() || {}).camera || {};
                if (!cam.active) break;
                await new Promise((resolve) => setTimeout(resolve, 40));
              }
              const start = window.BHStory.getState().camera;
              const startPixels = sample();
              window.BHStory.update({ scene: 'config' });
              const rows = [];
              for (const delay of [120, 425, 730]) {
                await new Promise((resolve) => setTimeout(resolve, delay));
                rows.push({ state: window.BHStory.getState().camera, pixels: sample() });
              }
              await new Promise((resolve) => setTimeout(resolve, 300));
              const end = window.BHStory.getState().camera;
              const endPixels = sample();
              return { start, rows, end, startPixels, endPixels };
            }"""
        ) or {}
        await page.set_reduced_motion(True)
        xs = [float((world.get("start") or {}).get("x") or 0)]
        xs.extend(float((row.get("state") or {}).get("x") or 0) for row in world.get("rows") or [])
        xs.append(float((world.get("end") or {}).get("x") or 0))
        env.reporter.add(
            "narrative",
            "背景世界轴跨组持续位移",
            abs(xs[0]) <= 0.02
            and abs(xs[-1] - 3) <= 0.02
            and all(left <= right for left, right in zip(xs, xs[1:]))
            and any(0.05 < value < 2.95 for value in xs[1:-1]),
            f"摄影机 x={xs}（status=0、config=3，必须单调经过中间位置）",
        )
        layers = (world.get("end") or {}).get("layers") or {}
        far = abs(float(layers.get("far") or 0))
        mid = abs(float(layers.get("mid") or 0))
        near = abs(float(layers.get("near") or 0))
        pixel_rows = [world.get("startPixels") or []] + [row.get("pixels") or [] for row in world.get("rows") or []] + [world.get("endPixels") or []]
        pixel_diffs = []
        for left, right in zip(pixel_rows, pixel_rows[1:]):
            if left and len(left) == len(right):
                pixel_diffs.append(sum(1 for a, b in zip(left, right) if abs(int(a) - int(b)) > 10) / len(left))
            else:
                pixel_diffs.append(0.0)
        start_end_diff = (
            sum(1 for a, b in zip(pixel_rows[0], pixel_rows[-1]) if abs(int(a) - int(b)) > 10) / len(pixel_rows[0])
            if pixel_rows and pixel_rows[0] and len(pixel_rows[0]) == len(pixel_rows[-1])
            else 0.0
        )
        env.reporter.add(
            "narrative",
            "背景多层视差速度不同",
            near > mid > far > 0 and near >= mid * 1.3 and mid >= far * 1.3
            and pixel_diffs[0] >= 0.03 and pixel_diffs[1] >= 0.03 and start_end_diff >= 0.03,
            f"层位移 far/mid/near={far:.1f}/{mid:.1f}/{near:.1f}；运动期差异率={pixel_diffs[:2]}，起终点差异={start_end_diff}",
        )

        # ---- 时间沉淀：跨组 1200ms 内 accelerate→elapse→settle→idle（Task 3）----
        time_facts = {
            "machineReady": True,
            "humanPresent": True,
            "sessionCount": 3,
            "memoryCount": 3,
            "activeDays": 5,
            "preferenceCount": 2,
            "correctionCount": 1,
        }
        motion_before_time = bool(await page.evaluate(_JS_REDUCED))
        try:
            await page.set_reduced_motion(False)
            await page.evaluate(_JS_STORY_PROBE_INSTALL)
            sampled = await page.call(
                _JS_TIME_LAYER_SAMPLE, {"facts": time_facts}, timeout=45.0
            ) or {}
            if sampled.get("error"):
                raise UiCheckError(str(sampled["error"]))
            ok, detail, _ = time_layer_verdict(sampled)
            log(f"时间沉淀采样：{detail}")
            env.reporter.add("narrative", "时间沉淀镜头分阶段且终态清理", ok, detail)
            # N1：status→session 的汇聚线（drawTimePassage target=1）也必须随包络归零
            passage = await page.call(
                _JS_TIME_LAYER_SAMPLE,
                {"facts": time_facts, "target": "session"},
                timeout=45.0,
            ) or {}
            if passage.get("error"):
                raise UiCheckError(str(passage["error"]))
            passage_ok, passage_detail, _ = time_passage_verdict(passage)
            log(f"时间汇聚线采样：{passage_detail}")
            env.reporter.add(
                "narrative", "时间汇聚线随包络归零（status→session）", passage_ok, passage_detail
            )
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add("narrative", "时间沉淀镜头分阶段且终态清理", False, str(exc))
            env.reporter.add(
                "narrative", "时间汇聚线随包络归零（status→session）", False, str(exc)
            )

        # N2：两条负控各跑一遍，互不兜底
        try:
            neg_layer = await page.call(
                _JS_TIME_LAYER_SAMPLE,
                {"facts": time_facts, "negative": "layer"},
                timeout=45.0,
            ) or {}
            if neg_layer.get("error"):
                raise UiCheckError(str(neg_layer["error"]))
            layer_powered, layer_detail = time_layer_layer_negative_verdict(neg_layer)
            log(f"时间层 layer 负控：{layer_detail}")
            env.reporter.add(
                "narrative", "时间层落笔断言具备鉴别力（layer 负控）", layer_powered, layer_detail
            )
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add(
                "narrative", "时间层落笔断言具备鉴别力（layer 负控）", False, str(exc)
            )
        finally:
            try:
                await page.set_reduced_motion(True)
            except FixtureError as exc:
                log(f"恢复减少动态失败：{exc}")

        # ---- 减少动态：跨组直接终态，时间层不播放（画布不再重绘）----
        try:
            await page.set_reduced_motion(True)
            reduced_run = await page.call(_JS_REDUCED_TIME_SAMPLE, time_facts, timeout=30.0) or {}
            if reduced_run.get("error"):
                raise UiCheckError(str(reduced_run["error"]))
            immediate = reduced_run.get("immediate") or {}
            after = reduced_run.get("after") or {}
            immediate_time = immediate.get("time") or {}
            after_time = after.get("time") or {}
            reduced_diff = pixel_diff(reduced_run.get("pixelsA"), reduced_run.get("pixelsB"))
            reduced_before = reduced_run.get("before") or {}
            reduced_new = pixel_diff(reduced_before.get("pixels"), reduced_run.get("pixelsA"))
            reduced_ok = (
                immediate_time.get("phase") == "idle"
                and abs(float(immediate_time.get("progress", -1)) - 1.0) <= 0.001
                and immediate.get("active") is False
                and abs(float(immediate.get("x") or 0) - 3) <= 0.02
                and after_time.get("phase") == "idle"
                and abs(float(after.get("x") or 0) - 3) <= 0.02
                and int(reduced_run.get("draws") or 0) == 0
                and reduced_diff is not None
                and reduced_diff <= 0.02
                and reduced_new is not None
                and reduced_new >= 0.05
            )
            log(
                f"减少动态采样：立即 {immediate_time} x={immediate.get('x')}"
                f"；320ms 后 {after_time} x={after.get('x')}"
                f"；画布绘制次数={reduced_run.get('draws')} 静止差异={reduced_diff}"
                f"；新段差异={reduced_new}"
            )
            env.reporter.add(
                "narrative",
                "减少动态跳过时间沉淀",
                reduced_ok,
                f"跨组后立即 {immediate_time} x={immediate.get('x')} active={immediate.get('active')}"
                f"；320ms 后 {after_time} x={after.get('x')}"
                f"；期间画布绘制次数={reduced_run.get('draws')}（须为 0）"
                f"；跨组前 x={(reduced_before.get('cam') or {}).get('x')}"
                f" 与新段差异={reduced_new}（须≥0.05，证明终态不是旧画面）"
                f"；静止差异={reduced_diff}（须≤0.02）",
            )
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add("narrative", "减少动态跳过时间沉淀", False, str(exc))
        finally:
            try:
                await page.set_reduced_motion(motion_before_time)
            except FixtureError as exc:
                log(f"还原动态偏好失败：{exc}")

        # ---- 边缘动作：同组切页只重播该页的一次性短动作（Task 4）----
        # 边缘动作是宽屏视觉带的专属契约：窄屏按设计省略，相关断言显式 skip，
        # 窄屏契约由「窄屏省略边缘动作」「窄屏保留缩略轨道」两条真实断言覆盖。
        edge_sample: dict[str, Any] = {}
        edge_wide = await story_is_wide(page)
        edge_narrow_reason = (
            f"视口 {inner_w}px 未达断点 {gate_narrow:.0f}px，边缘动作按契约省略（不覆盖正文）"
        )
        # 宽屏也可能放不下视觉带（如 1440x700）：此时按契约省略，
        # 由「边缘带与回应构图净距≥8px」证明省略是几何必需，其余墨迹断言显式 skip。
        band_probe: dict[str, Any] = {}
        edge_draws = False
        edge_band_reason = "宽屏视觉带与回应构图净距不足，按契约省略（不压抽象构图）"
        edge_probe: dict[str, Any] = {}
        if edge_wide:
            try:
                # 是否落笔由生产 drawPageEdge 在离屏画布上按当前视口/画布高实画一次决定，
                # 不从真机画布上猜（1440x700 的背景半透明墨迹会被误判成边缘笔画）。
                edge_probe = await page.call(
                    _JS_EDGE_NARROW, {"page": "status"}, timeout=30.0
                ) or {}
                if edge_probe.get("error"):
                    raise UiCheckError(str(edge_probe["error"]))
                band_probe = await page.call(
                    _JS_EDGE_PROD_SAMPLE, {"facts": rich_facts}, timeout=30.0
                ) or {}
                edge_draws = int(edge_probe.get("narrowInk") or 0) > 0
            except (FixtureError, UiCheckError) as exc:
                log(f"边缘视觉带探测失败：{exc}")
        try:
            await page.set_reduced_motion(True)
            if not edge_wide:
                env.reporter.skip("narrative", "同组边缘动作不改主体与摄影机", edge_narrow_reason)
                raise _SkipEdge()
            if not edge_draws:
                env.reporter.skip("narrative", "同组边缘动作不改主体与摄影机", edge_band_reason)
                raise _SkipEdge()
            group = await page.call(
                _JS_EDGE_SAME_GROUP,
                {"facts": rich_facts, "pages": ["chat", "history"]},
                timeout=60.0,
            ) or {}
            if group.get("error"):
                raise UiCheckError(str(group["error"]))
            if group.get("narrow"):
                raise UiCheckError("边缘探针需要宽屏视觉带（当前视口被判定为窄屏）")
            first = group.get("first") or {}
            second = group.get("second") or {}
            x1 = float((first.get("cam") or {}).get("x") or 0)
            x2 = float((second.get("cam") or {}).get("x") or 0)
            rest_diff = pixel_diff(first.get("rest"), second.get("rest"))
            edge_diff = pixel_diff(first.get("edge"), second.get("edge"))
            same_group_ok = (
                abs(x1 - x2) <= 0.001
                and rest_diff is not None
                and rest_diff <= 0.001
                and edge_diff is not None
                and edge_diff >= 0.01
            )
            log(
                f"同组边缘：x {x1}→{x2}；整帧除边缘盒差异={rest_diff}"
                f"（样本={group.get('restSamples')}）；边缘终态差异={edge_diff}"
            )
            env.reporter.add(
                "narrative",
                "同组边缘动作不改主体与摄影机",
                same_group_ok,
                f"页面 {(group.get('pages') or [])} 切换后 world.x {x1}→{x2}（须不变）"
                f"；整帧减边缘盒与页面光点盒差异={rest_diff}（须≤0.001，人数/年轮/服务器若漂移即失败）"
                f"；右侧边缘终态差异={edge_diff}（须≥0.01）"
                f"；边缘带={group.get('box')}",
            )
        except _SkipEdge:
            pass
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add("narrative", "同组边缘动作不改主体与摄影机", False, str(exc))
        finally:
            # 同组比较要静止帧；紧接着的一次性动作断言要真实动画，这里必须还原。
            try:
                await page.set_reduced_motion(False)
            except FixtureError as exc:
                log(f"还原动态偏好失败：{exc}")

        try:
            if not edge_wide:
                env.reporter.skip("narrative", "边缘动作一次结束且稳定", edge_narrow_reason)
                raise _SkipEdge()
            if not edge_draws:
                env.reporter.skip("narrative", "边缘动作一次结束且稳定", edge_band_reason)
                raise _SkipEdge()
            oneshot = await page.call(_JS_EDGE_ONESHOT, {"facts": rich_facts}, timeout=45.0) or {}
            if oneshot.get("error"):
                raise UiCheckError(str(oneshot["error"]))
            rows = oneshot.get("rows") or []
            if len(rows) != 4:
                raise UiCheckError(f"边缘采样帧数={len(rows)}（须 4）")
            shift = pixel_diff((oneshot.get("home") or {}).get("edge"), rows[0].get("edge"))
            early = pixel_diff(rows[0].get("edge"), rows[1].get("edge"))
            late = pixel_diff(rows[1].get("edge"), rows[2].get("edge"))
            stable = pixel_diff(rows[2].get("edge"), rows[3].get("edge"))
            flow = pixel_diff(rows[2].get("flow"), rows[3].get("flow"))
            final_cam = oneshot.get("cam") or {}
            home_cam = (oneshot.get("home") or {}).get("cam") or {}
            oneshot_ok = (
                shift is not None and shift >= 0.004
                and early is not None and early >= 0.004
                and late is not None and late >= 0.004
                and stable is not None and stable <= 0.0005
                and abs(float(final_cam.get("x") or 0) - float(home_cam.get("x") or 0)) <= 0.001
            )
            log(
                f"边缘一次结束：换页后差异={shift} 120→420ms={early} 420→1100ms={late}"
                f" 1100→1550ms={stable}（须≤0.0005）数据流带差异={flow}（参考）"
            )
            env.reporter.add(
                "narrative",
                "边缘动作一次结束且稳定",
                oneshot_ok,
                f"采样时刻={[row.get('t') for row in rows]}"
                f"；换页后边缘差异={shift}（须≥0.004）"
                f"；120→420ms={early}、420→1100ms={late}（须≥0.004，动作在 800ms 内推进）"
                f"；1100→1550ms={stable}（须≤0.0005，终态不再变化）"
                f"；同时段 0.60–0.70H 数据流带差异={flow}（仅参考，边缘区与数据流带不重叠）"
                f"；world.x {(oneshot.get('home') or {}).get('cam', {}).get('x')}→{final_cam.get('x')}（须不变）",
            )
        except _SkipEdge:
            pass
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add("narrative", "边缘动作一次结束且稳定", False, str(exc))

        try:
            if not edge_wide:
                env.reporter.skip("narrative", f"{len(PAGE_KEYS)} 小栏目边缘终态可区分", edge_narrow_reason)
                raise _SkipEdge()
            if not edge_draws:
                env.reporter.skip("narrative", f"{len(PAGE_KEYS)} 小栏目边缘终态可区分", edge_band_reason)
                raise _SkipEdge()
            sig = await page.call(_JS_EDGE_SIGNATURES, {"pages": list(PAGE_KEYS)}, timeout=30.0) or {}
            if sig.get("error"):
                raise UiCheckError(str(sig["error"]))
            sig_ok, sig_detail, sig_extra = edge_signature_verdict(sig, list(PAGE_KEYS))
            edge_sample = sig_extra
            log(f"{len(PAGE_KEYS)} 页边缘终态：{sig_detail}")
            env.reporter.add("narrative", f"{len(PAGE_KEYS)} 小栏目边缘终态可区分", sig_ok, sig_detail)
        except _SkipEdge:
            pass
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add("narrative", f"{len(PAGE_KEYS)} 小栏目边缘终态可区分", False, str(exc))

        try:
            if not edge_wide:
                env.reporter.skip("narrative", "减少动态直接显示边缘终态", edge_narrow_reason)
                raise _SkipEdge()
            if not edge_draws:
                env.reporter.skip("narrative", "减少动态直接显示边缘终态", edge_band_reason)
                raise _SkipEdge()
            await page.set_reduced_motion(True)
            reduced_edge = await page.call(_JS_REDUCED_EDGE, {"facts": rich_facts}, timeout=40.0) or {}
            if reduced_edge.get("error"):
                raise UiCheckError(str(reduced_edge["error"]))
            home = reduced_edge.get("home") or {}
            immediate = reduced_edge.get("immediate") or {}
            after = reduced_edge.get("after") or {}
            visible = pixel_diff(home.get("edge"), immediate.get("edge"))
            frozen = pixel_diff(immediate.get("edge"), after.get("edge"))
            live_mask = _mask_set((immediate.get("mask") or {}).get("mask") or "")

            def _jaccard(left: set[int], right: set[int]) -> float:
                union = left | right
                return len(left & right) / len(union) if union else 0.0

            term_masks = (edge_sample.get("masks") or {})
            own = _jaccard(live_mask, term_masks.get("history") or set())
            other = _jaccard(live_mask, term_masks.get("chat") or set())
            instant_x = float((immediate.get("cam") or {}).get("x") or 0)
            home_x = float((home.get("cam") or {}).get("x") or 0)
            reduced_ok = (
                visible is not None and visible >= 0.01
                and frozen is not None and frozen <= 0.0005
                and int(reduced_edge.get("idle") or 0) == 0
                and abs(instant_x - home_x) <= 0.001
                and term_masks
                and own >= 0.55
                and own > other
            )
            log(
                f"减少动态边缘：换页差异={visible} 320ms 后差异={frozen}"
                f" 静置绘制={reduced_edge.get('idle')}（揭示期 {reduced_edge.get('draws')}）"
                f" 终态贴合 本页={own:.3f} 他页={other:.3f}"
            )
            env.reporter.add(
                "narrative",
                "减少动态直接显示边缘终态",
                reduced_ok,
                f"换页后差异={visible}（须≥0.01，终态可见）"
                f"；320ms 后差异={frozen}（须≤0.0005，无中间动画）"
                f"；静置 300ms 画布绘制次数={reduced_edge.get('idle')}（须为 0）"
                f"，换页揭示期绘制={reduced_edge.get('draws')}"
                f"；world.x {home_x}→{instant_x}（须不变）"
                f"；终态墨迹与 history 页终态重合={own:.3f}（须≥0.55）"
                f"，与 chat 页重合={other:.3f}（须更低，证明画的是本页终态而非空帧/他页）",
            )
        except _SkipEdge:
            pass
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add("narrative", "减少动态直接显示边缘终态", False, str(exc))
            env.reporter.add("narrative", f"{len(PAGE_KEYS)} 页真实切页边缘落墨可区分", False, str(exc))
            env.reporter.add("narrative", "边缘带与回应构图净距≥8px", False, str(exc))
            env.reporter.add("narrative", "窄屏省略边缘动作", False, str(exc))
        finally:
            try:
                await page.set_reduced_motion(motion_before_time)
            except FixtureError as exc:
                log(f"还原动态偏好失败：{exc}")

        # ---- 边缘动作真实生产链路：真实切页 → state.page → 生产画布落墨（Task 4 fix1）----
        try:
            def _jaccard2(left: set[int], right: set[int]) -> float:
                union = left | right
                return len(left & right) / len(union) if union else 0.0

            await page.set_reduced_motion(True)
            if not edge_wide:
                # 窄屏不是全 skip：用生产 drawPageEdge + 同一组坐标做真实断言，
                # 并把 viewW 抬到断点以上当负控，证明这套采样确实能看见落墨。
                narrow = await page.call(_JS_EDGE_NARROW, {"page": "chat"}, timeout=30.0) or {}
                if narrow.get("error"):
                    raise UiCheckError(str(narrow["error"]))
                live_band = await page.call(
                    _JS_EDGE_PROD_SAMPLE, {"facts": rich_facts, "withBand": True}, timeout=40.0
                ) or {}
                narrow_ok = (
                    float(narrow.get("viewW") or 0) < float(narrow.get("narrowGate") or 0)
                    and int(narrow.get("narrowInk") or 0) == 0
                    and int(narrow.get("narrowTallInk") or 0) == 0
                    and int(narrow.get("wideInk") or 0) > 0
                )
                log(
                    f"窄屏边缘：生产 drawPageEdge 窄视图墨迹={narrow.get('narrowInk')}"
                    f" 窄视图+900 高={narrow.get('narrowTallInk')}（均须 0）"
                    f" 宽视图负控={narrow.get('wideInk')}（须>0）"
                    f" 真机右缘带墨迹={live_band.get('bandInk')}"
                )
                env.reporter.add(
                    "narrative",
                    "窄屏省略边缘动作",
                    narrow_ok,
                    f"视口 {narrow.get('viewW')}px < 断点 {narrow.get('narrowGate')}px："
                    f"同一组坐标、同一个 BHStoryArt.drawPageEdge 在窄视图下墨迹={narrow.get('narrowInk')}"
                    f"、最大 alpha={narrow.get('narrowMaxA')}（须全 0）；同一窄视图把画布高抬到 "
                    f"{narrow.get('tallH')}px（视觉带放得下）墨迹={narrow.get('narrowTallInk')}（须仍为 0，"
                    f"证明省略是窄屏闸门而不是画布太矮）；只把 frame.viewW 抬到断点以上负控墨迹="
                    f"{narrow.get('wideInk')}、最大 alpha={narrow.get('wideMaxA')}（须>0，证明采样具备鉴别力）；"
                    f"真机画布右缘带半透明墨迹={live_band.get('bandInk')}（仅参考：世界轴滚动会带来背景差异）",
                )
                env.reporter.skip("narrative", f"{len(PAGE_KEYS)} 页真实切页边缘落墨可区分", edge_narrow_reason)
                env.reporter.skip("narrative", "边缘带与回应构图净距≥8px", edge_narrow_reason)
                raise _SkipEdge()

            prod = {}
            for index, key in enumerate(PAGE_KEYS):
                reached = await page.go_to(key)
                payload = {"facts": rich_facts} if index == 0 else {}
                sample = await page.call(_JS_EDGE_PROD_SAMPLE, payload, timeout=30.0) or {}
                if sample.get("error"):
                    raise UiCheckError(str(sample["error"]))
                sample["reached"] = reached
                prod[key] = sample

            term_masks = (edge_sample.get("masks") or {})
            prod_masks = {}
            prod_ink = {}
            problems: list[str] = []
            for key in PAGE_KEYS:
                sample = prod[key]
                if sample.get("reached") != key or sample.get("page") != key:
                    problems.append(f"{key} 终态页={sample.get('page')!r} 点击={sample.get('reached')!r}")
                mask = _mask_set((sample.get("live") or {}).get("mask") or "")
                prod_masks[key] = mask
                prod_ink[key] = len(mask)
                if len(mask) < 40:
                    problems.append(f"{key} 生产画布边缘墨迹={len(mask)}（须≥40，glyph 未落墨）")
                    continue
                own = _jaccard2(mask, term_masks.get(key) or set())
                others = max(
                    (_jaccard2(mask, term_masks.get(other) or set()) for other in PAGE_KEYS if other != key),
                    default=0.0,
                )
                if not term_masks:
                    problems.append(f"{key} 缺少离屏终态参考")
                elif own < 0.55 or own <= others:
                    problems.append(
                        f"{key} 与本页 glyph 重合={own:.3f}、最高他页={others:.3f}（须本页最高且≥0.55）"
                    )
            pairs: list[tuple[str, str, float]] = []
            for i, left in enumerate(PAGE_KEYS):
                for right in PAGE_KEYS[i + 1:]:
                    diff = _jaccard2(prod_masks[left], prod_masks[right])
                    pairs.append((left, right, round(1 - diff, 3)))
                    if 1 - diff < 0.30:
                        problems.append(f"生产画布 {left}/{right} 形状差异={1 - diff:.3f}（须≥0.30）")
            weakest = min(pairs, key=lambda row: row[2]) if pairs else ("", "", 0.0)
            log(
                f"真实切页边缘：墨迹={prod_ink}；最接近的一对 {weakest[0]}/{weakest[1]}"
                f" 形状差异={weakest[2]}（须≥0.30）"
            )
            if not edge_draws:
                env.reporter.skip("narrative", f"{len(PAGE_KEYS)} 页真实切页边缘落墨可区分", edge_band_reason)
            else:
                env.reporter.add(
                    "narrative",
                    f"{len(PAGE_KEYS)} 页真实切页边缘落墨可区分",
                    not problems and len(pairs) == len(PAGE_KEYS) * (len(PAGE_KEYS) - 1) // 2,
                    f"逐页真实点击 {len(PAGE_KEYS)} 次后读取生产画布（非离屏直调）："
                    f"墨迹={prod_ink}；最接近的一对 {weakest[0]}/{weakest[1]} 差异={weakest[2]}（须≥0.30）"
                    f"；每页画布边缘笔迹须与本页 glyph 最贴合；问题={problems if problems else '无'}",
                )

            # C1：边缘带必须给回应构图留出 ≥8px 净距；放不下就省略（并以几何证明省略是必需）。
            response_tops = [int(sample.get("responseTop")) for sample in prod.values()
                             if int(sample.get("responseTop") if sample.get("responseTop") is not None else -1) >= 0]
            edge_bottoms = [int(sample.get("edgeBottom")) for sample in prod.values()
                            if int(sample.get("edgeBottom") if sample.get("edgeBottom") is not None else -1) >= 0]
            first_box = prod["status"].get("box") or {}
            naive_bottom = int(first_box.get("y") or 0) + int(first_box.get("h") or 0)
            response_top = min(response_tops) if response_tops else -1
            edge_bottom = max(edge_bottoms) if edge_bottoms else -1
            if response_top < 0:
                raise UiCheckError("METRICS.response 未回写（回应构图几何缺失）")
            if edge_draws and edge_bottom >= 0:
                c1_ok = edge_bottom + 8 <= response_top
                c1_detail = (
                    f"边缘最低行={edge_bottom} + 8px 净距 ≤ 回应构图顶={response_top}（须成立）"
                    f"；盒={first_box}；逐页回应顶={ {key: prod[key].get('responseTop') for key in PAGE_KEYS} }"
                )
            else:
                c1_ok = response_top < naive_bottom
                c1_detail = (
                    f"边缘动作已省略（离屏实画 {len(prod)} 页均无边缘笔画）；回应构图顶={response_top}"
                    f" < 原版面盒底={naive_bottom}"
                    f"（须成立，证明省略是几何必需而不是漏画）；盒={first_box}"
                )
            log(
                f"边缘带净距：落笔={edge_draws} "
                f"edgeBottom={edge_bottom if edge_draws else -1} responseTop={response_top} 盒底={naive_bottom}"
            )
            env.reporter.add("narrative", "边缘带与回应构图净距≥8px", c1_ok, c1_detail)
        except _SkipEdge:
            pass
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add("narrative", f"{len(PAGE_KEYS)} 页真实切页边缘落墨可区分", False, str(exc))
            env.reporter.add("narrative", "边缘带与回应构图净距≥8px", False, str(exc))
            env.reporter.add("narrative", "窄屏省略边缘动作", False, str(exc))
        finally:
            try:
                await page.set_reduced_motion(motion_before_time)
            except FixtureError as exc:
                log(f"还原动态偏好失败：{exc}")
    except (FixtureError, UiCheckError) as exc:
        env.reporter.add("narrative", "六层状态由真实事实递增", False, str(exc))
        env.reporter.add("narrative", "旧私设预留框已移除", False, str(exc))
        env.reporter.add("narrative", "四段世界长卷构图可区分", False, str(exc))
        env.reporter.add("narrative", "段内真实事实可见性", False, str(exc))
        env.reporter.add("narrative", "绘制指标由 BHStoryArt.METRICS 单一来源提供", False, str(exc))
        env.reporter.add("narrative", "宽窄按视口而非画布判定（1052–1100 边界）", False, str(exc))
        env.reporter.add("narrative", "窄屏保留缩略轨道", False, str(exc))
        env.reporter.add("narrative", "切页光点连续渐进交接", False, str(exc))
        env.reporter.add("narrative", "背景世界轴跨组持续位移", False, str(exc))
        env.reporter.add("narrative", "背景多层视差速度不同", False, str(exc))
        env.reporter.add("narrative", "时间沉淀镜头分阶段且终态清理", False, str(exc))
        env.reporter.add("narrative", "时间汇聚线随包络归零（status→session）", False, str(exc))
        env.reporter.add("narrative", "时间层落笔断言具备鉴别力（layer 负控）", False, str(exc))
        env.reporter.add("narrative", "减少动态跳过时间沉淀", False, str(exc))
        env.reporter.add("narrative", "同组边缘动作不改主体与摄影机", False, str(exc))
        env.reporter.add("narrative", f"{len(PAGE_KEYS)} 小栏目边缘终态可区分", False, str(exc))
        env.reporter.add("narrative", "边缘动作一次结束且稳定", False, str(exc))
        env.reporter.add("narrative", "减少动态直接显示边缘终态", False, str(exc))
        env.reporter.add("narrative", f"{len(PAGE_KEYS)} 页真实切页边缘落墨可区分", False, str(exc))
        env.reporter.add("narrative", "边缘带与回应构图净距≥8px", False, str(exc))
        env.reporter.add("narrative", "窄屏省略边缘动作", False, str(exc))


# ---------------------------------------------------------------- 全站契约（Task 6）


def _static_source(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FixtureError(f"读取静态文件失败 {path}: {exc}") from exc


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def static_site_contract(reporter: Reporter) -> None:
    """静态契约：DOM 引用完整、旧符号清零、全部页面 loader 覆盖、脚本加载顺序。

    这些检查不需要浏览器，先把“实现层面是否真的只剩一套框架”钉死；
    动态套件再验证每屏 loader 落点、溢出与焦点。
    """
    html = _static_source(INDEX_HTML)
    app = _static_source(APP_JS)
    html_ids = set(_HTML_ID_RE.findall(html))
    sections = _SECTION_ID_RE.findall(html)

    # 1) app.js 的 $("…") 选择器必须都能在 index.html 找到 id（§Global Constraints）
    selectors = sorted({match.group(2) for match in _DOLLAR_SELECTOR_RE.finditer(app)})
    missing: list[str] = []
    for selector in selectors:
        raw = selector[1:]
        first = re.split(r"[\s>.:\[]", raw, maxsplit=1)[0]
        if not first or first not in html_ids:
            missing.append(selector)
    reporter.add(
        "site",
        'app.js 的 $("…") 选择器均在 index.html 中存在',
        not missing,
        f"共 {len(selectors)} 个选择器；index.html 缺失 {len(missing)} 个：{missing[:8]}",
    )

    # 2) 所有 section 与 PAGE_KEYS 一一对应
    reporter.add(
        "site",
        f"index.html 的 {len(PAGE_KEYS)} 个 section.panel 与 PAGE_KEYS 一致",
        len(sections) == len(PAGE_KEYS)
        and set(sections) == set(PAGE_KEYS)
        and len(set(sections)) == len(sections),
        f"实际 {len(sections)} 个：{sections}；PAGE_KEYS 缺失 {sorted(set(PAGE_KEYS) - set(sections))}"
        f" 多余 {sorted(set(sections) - set(PAGE_KEYS))}",
    )


    # 3) TAB_ORDER / TAB_LOADERS 必须完整覆盖全部页面
    order_match = _TAB_ORDER_RE.search(app)
    loaders_match = _TAB_LOADERS_RE.search(app)
    order = _JS_STRING_RE.findall(order_match.group(1)) if order_match else []
    loaders = re.findall(r"(\w+)\s*:", loaders_match.group(1)) if loaders_match else []
    reporter.add(
        "site",
        "TAB_ORDER 与 PAGE_KEYS 顺序一致",
        order == list(PAGE_KEYS),
        f"TAB_ORDER={order}；期望 {list(PAGE_KEYS)}",
    )
    reporter.add(
        "site",
        f"TAB_LOADERS 覆盖 {len(PAGE_KEYS)} 屏",
        len(loaders) == len(PAGE_KEYS) and set(loaders) == set(PAGE_KEYS),
        f"实际 {len(loaders)} 个：{loaders}；缺失 {sorted(set(PAGE_KEYS) - set(loaders))}",
    )
    anchored = set(SITE_ANCHORS)
    reporter.add(
        "site",
        f"验证器的 {len(PAGE_KEYS)} 屏 loader 落点与 TAB_ORDER 对齐",
        anchored == set(PAGE_KEYS) and all(SITE_ANCHORS[key] for key in PAGE_KEYS),
        f"锚点缺失 {sorted(set(PAGE_KEYS) - anchored)}；多余 {sorted(anchored - set(PAGE_KEYS))}",
    )

    # 4) 旧 track / 弹簧 / 幽灵阶段 / 脉冲在全部静态资源中无残留
    static_sources = {
        INDEX_HTML.name: html,
        APP_JS.name: app,
        NAVIGATION_JS.name: _static_source(NAVIGATION_JS),
        STORY_ART_JS.name: _static_source(STORY_ART_JS),
        STORY_JS.name: _static_source(STORY_JS),
        STYLE_CSS.name: _static_source(STYLE_CSS),
    }
    for label, pattern in LEGACY_SYMBOLS:
        regex = re.compile(pattern)
        hits: list[str] = []
        for name, text in static_sources.items():
            for match in regex.finditer(text):
                hits.append(f"{name}:{_line_of(text, match.start())}")
        reporter.add(
            "site",
            f"旧符号无残留（{label}）",
            not hits,
            f"仍在 {len(hits)} 处出现：{hits[:6]}",
        )

    # 5) 脚本必须以 defer 按 navigation → story-art → story → app 顺序加载
    parser = _ScriptTagParser()
    parser.feed(html)
    parser.close()
    names = [name for name, _ in parser.scripts]
    expected = ["navigation.js", "story-art.js", "story.js", "app.js"]
    order_ok = [name for name in names if name in expected] == expected
    defer_ok = all(deferred for name, deferred in parser.scripts if name in expected)
    reporter.add(
        "site",
        "脚本按 navigation → story-art → story → app 顺序 defer 加载",
        order_ok and defer_ok,
        f"实际顺序 {names}，defer={defer_ok}",
    )

    # 6) 撤下人物：静态资源里没有任何人物图片，也没有任何人物路径数据文件
    image_suffixes = (".svg", ".webp", ".png", ".jpg", ".jpeg", ".gif", ".avif", ".bmp", ".ico", ".tif", ".tiff")
    webp_left = sorted(
        path.relative_to(STATIC_DIR).as_posix()
        for path in STATIC_DIR.rglob("*")
        if path.is_file() and path.suffix.lower() in image_suffixes
    )
    figure_left = sorted(
        path.relative_to(ROOT).as_posix()
        for pattern in ("kaltsit-paths.js", "*kaltsit*", "*figure*", "*catgirl*")
        for path in STATIC_DIR.rglob(pattern)
    )
    reporter.add(
        "site",
        "静态资源无人物图片与人物路径数据",
        not webp_left and not figure_left,
        f"残留图片={webp_left}；残留人物文件={figure_left}（须为空，画面里没有人物）",
    )

    news_match = re.search(r'<div class="news"[^>]*>(?P<body>.*?)</div>', html, re.S)
    news_body = news_match.group("body") if news_match else ""
    reporter.add(
        "site",
        "顶部包含七项运行指标",
        bool(news_match)
        and all(f'id="{metric}"' in news_body for metric in (
            "metricBasic", "metricPlugins", "metricTokens", "metricErrors",
            "metricModelRate", "metricSandboxRate", "metricSandboxCalls",
        ))
        and "基本功能 读取中" in news_body
        and not re.search(r'id="(?:healthStatus|errtext|storyNote|storyStage|storyPath|storyReason)"|class="label"', news_body),
        f"news={news_body.strip()!r}",
    )

    # 7) 多平台底座：只在既有屏内加入口（人物页平台下拉、会话记录页放行开关），不新增屏
    bind_match = re.search(r"<select class='bind-platform'>(?P<body>.*?)</select>", app, re.S)
    bind_options = re.findall(r"<option value='([\w-]+)'", bind_match.group("body")) if bind_match else []
    names_match = re.search(r"const\s+platformNames\s*=\s*\{(?P<body>.*?)\}", app, re.S)
    named = re.findall(r"(\w+)\s*:", names_match.group("body")) if names_match else []
    reporter.add(
        "site",
        "人物页平台下拉含 qqbot/weixin 且有显示名",
        {"qq", "qqbot", "weixin"} <= set(bind_options) and {"qqbot", "weixin"} <= set(named),
        f"下拉={bind_options}；platformNames={named}",
    )
    reporter.add(
        "site",
        "会话记录页每行有放行/禁用开关并调用通用接口",
        "channel-gate" in app and "/api/channels/permission" in app,
        "app.js 须含 .channel-gate 按钮与 /api/channels/permission 调用",
    )

    # 8) QQ 官方 bot：卡片放在既有 QQ 接入屏内（不新增屏），字段齐全且密钥框不回显真实值
    qq_section = re.search(r'<section class="panel" id="page-qq">(?P<body>.*?)</section>', html, re.S)
    qq_body = qq_section.group("body") if qq_section else ""
    qqbot_ids = (
        "qqbotBadge", "qqbotState", "qqbotAppId", "qqbotAppSecret",
        "qqbotEnabled", "btnQqbotSave", "btnQqbotReload", "qqbotError",
    )
    qqbot_missing = [name for name in qqbot_ids if f'id="{name}"' not in qq_body]
    secret_tag = re.search(r'<input\b[^>]*\bid="qqbotAppSecret"[^>]*>', qq_body)
    secret_markup = secret_tag.group(0) if secret_tag else ""
    secret_fills = re.findall(r'setVal\(\s*"qqbotAppSecret"\s*,\s*([^)]*)\)', app)
    reporter.add(
        "site",
        "QQ 接入页内含官方 bot 卡片且密钥框不回显真实值",
        not qqbot_missing
        and 'type="password"' in secret_markup
        and "value=" not in secret_markup
        and secret_fills == ['s.qqbot_app_secret || ""']
        and "/api/qqbot/status" in app
        and "/api/qqbot/reload" in app,
        f"page-qq 内缺失 id={qqbot_missing}；密钥框标签={secret_markup!r}；"
        f"密钥回填来源={secret_fills}（须只来自打码后的设置快照 s.qqbot_app_secret）",
    )


async def _wait_site_ready(page: PageSession, key: str, timeout: float = 8.0) -> dict[str, Any]:
    """等某一屏的 loader 落点出现真实内容且不再有占位符；超时返回最后一次探测结果。"""
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while True:
        last = await page.call(
            _JS_SITE_SCREEN, {"key": key, "anchors": list(SITE_ANCHORS[key])}
        ) or {}
        if last.get("loaded") and not last.get("leftovers"):
            return last
        if time.monotonic() >= deadline:
            return last
        await asyncio.sleep(0.15)


async def suite_site(env: CheckEnv) -> None:
    """全站契约：全部屏加载、内容可见、无横向溢出、焦点不被裁到视口外。"""
    page = env.page
    reporter = env.reporter
    vw, vh = (int(value) for value in str(env.args.viewport).lower().split("x"))
    viewport_label = f"{vw}x{vh}"

    static_site_contract(reporter)

    structure = await page.evaluate(_JS_STRUCTURE) or {}
    reporter.add(
        "site",
        f"运行时 {len(PAGE_KEYS)} 屏与双界面框架同时存在",
        int(structure.get("panels") or 0) == len(PAGE_KEYS) and int(structure.get("clips") or 0) == len(PAGE_KEYS),
        f"panels={structure.get('panels')} clips={structure.get('clips')}",
    )
    try:
        await page.go_to("guardrails")
        behavior = await page.call(_JS_GUARDRAIL_BEHAVIOR) or {}
        for key, label in (
            ("paused", "全局暂停提示与计算费用"), ("invalid", "无效 JSON 不外发"),
            ("rejected", "显示服务器价格错误"), ("saved", "保存价格成功"),
            ("pro", "独立保存 pro 禁令"), ("blank", "恢复要求非空说明"),
            ("cost", "费用独立启停且失败回退"),
            ("stale", "过时事故恢复失败保持暂停"), ("resumed", "恢复当前事故保留审计且不重放"),
            ("independentPro", "费用接口未部署时 pro 仍可独立保存"),
            ("independentCost", "pro 读取失败显示未知且费用状态独立可用"),
        ):
            reporter.add("site", "禁令：" + label, behavior.get(key) is True, str(behavior))
    except (FixtureError, UiCheckError) as exc:
        reporter.add("site", "禁令真实行为场景", False, str(exc))

    try:
        await page.go_to("sandbox")
        behavior = await page.call(_JS_SANDBOX_BEHAVIOR) or {}
        for key, label in (
            ("saved", "独立保存仅三个沙盒设置且不写其他设置"),
            ("statusFailed", "运行状态失败清除旧成功状态且设置仍可用"),
            ("independent", "设置读取失败不覆盖运行状态成功"),
        ):
            reporter.add("site", "沙盒：" + label, behavior.get(key) is True, str(behavior))
    except (FixtureError, UiCheckError) as exc:
        reporter.add("site", "沙盒独立设置与失败隔离", False, str(exc))


    errors_before = len(page.cdp.page_errors)
    failures: list[str] = []

    for key in PAGE_KEYS:
        try:
            landed = await page.go_to(key)
            if landed != key:
                raise UiCheckError(f"未到达 {key!r}，停在 {landed!r}")
            await page.settle()
            probe = await _wait_site_ready(page, key)
            anchors = probe.get("anchors") or []
            content_ok = (
                bool(probe.get("panelFound"))
                and bool(probe.get("loaded"))
                and not probe.get("leftovers")
                and not probe.get("hidden")
                and int(probe.get("visibleText") or 0) > 0
            )
            reporter.add(
                "site",
                f"{len(PAGE_KEYS)} 屏 loader 与内容可见（{key}，{viewport_label}）",
                content_ok,
                f"可见文字={probe.get('visibleText')} 控件={probe.get('controls')}"
                f" 占位残留={probe.get('leftovers')} aria-hidden/inert={probe.get('hidden')}"
                f" 锚点={[(a.get('sel'), a.get('visible'), a.get('text') or a.get('value'), a.get('childCount')) for a in anchors]}",
            )

            doc = probe.get("doc") or {}
            overflow = probe.get("overflow")
            no_overflow = (
                int(probe.get("panelScrollW") or 0) <= int(probe.get("panelClientW") or 0) + 1
                and int(doc.get("scrollW") or 0) <= int(doc.get("clientW") or 0) + 1
                and overflow is None
            )
            reporter.add(
                "site",
                f"{len(PAGE_KEYS)} 屏无横向溢出（{key}，{viewport_label}）",
                no_overflow,
                f"panel {probe.get('panelClientW')}/{probe.get('panelScrollW')}"
                f" doc {doc.get('clientW')}/{doc.get('scrollW')} 越界={overflow}",
            )

            focus = await page.evaluate(_JS_SITE_FOCUS) or {}
            if focus.get("reason") == "no-focusable":
                reporter.skip(
                    "site",
                    f"{len(PAGE_KEYS)} 屏焦点不落在不可见处（{key}，{viewport_label}）",
                    "该屏没有可聚焦控件（跳过，不伪装通过）",
                )
            else:
                focus_ok = (
                    bool(focus.get("ok"))
                    and focus.get("key") == key
                    and int(focus.get("scrollLeft") or 0) == 0
                )
                reporter.add(
                    "site",
                    f"{len(PAGE_KEYS)} 屏焦点不落在不可见处（{key}，{viewport_label}）",
                    focus_ok,
                    f"焦点={focus.get('tag')}[{focus.get('label')!r}] 生效={focus.get('focused')}"
                    f" 在面板视口内={focus.get('inside')} 页={focus.get('key')}"
                    f" scrollLeft={focus.get('scrollLeft')} rect={focus.get('rect')} 面板={focus.get('panel')}"
                    f" outline={focus.get('outline')!r} focus-visible={focus.get('focusVisible')}",
                )
        except (FixtureError, UiCheckError) as exc:
            failures.append(f"{key}: {exc}")
            for name in (
                f"{len(PAGE_KEYS)} 屏 loader 与内容可见（{key}，{viewport_label}）",
                f"{len(PAGE_KEYS)} 屏无横向溢出（{key}，{viewport_label}）",
                f"{len(PAGE_KEYS)} 屏焦点不落在不可见处（{key}，{viewport_label}）",
            ):
                reporter.add("site", name, False, str(exc))

    new_errors = list(page.cdp.page_errors[errors_before:])
    reporter.add(
        "site",
        f"{len(PAGE_KEYS)} 屏切换无未捕获脚本异常",
        not new_errors,
        f"{len(new_errors)} 条：{new_errors[:4]}",
    )
    if failures:
        log(f"全站套件逐屏失败 {len(failures)} 屏：{failures[:4]}")


SUITES: dict[str, Callable[[CheckEnv], Awaitable[None]]] = {
    "geometry": suite_geometry,
    "navigation": suite_navigation,
    "accessibility": suite_accessibility,
    "narrative": suite_narrative,
    "site": suite_site,
}


# ---------------------------------------------------------------- 入口


async def run(args: argparse.Namespace) -> int:
    viewport = parse_viewport(args.viewport)
    run_dir = TMP_ROOT / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    run_dir.mkdir(parents=True, exist_ok=True)

    suites = list(ALL_SUITES) if args.suite == "all" else [args.suite]
    fresh = bool(args.fresh_data or "narrative" in suites)
    if fresh:
        reset_test_data()
    else:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    print(
        f"BotHeart 面板验证 | 套件={','.join(suites)} 视口={viewport[0]}x{viewport[1]} "
        f"缩放={args.zoom}% 减少动态={args.reduce_motion} fresh-data={fresh}",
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
        "--fresh-data",
        action="store_true",
        help="启动前只清空 .tmp/ui-check/data 测试库（narrative 套件自动启用，保证空库基线）",
    )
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



