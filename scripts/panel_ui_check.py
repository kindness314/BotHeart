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
KALTSIT_PATHS_JS = STATIC_DIR / "kaltsit-paths.js"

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
    ("human-figure.svg", r"human-figure\.svg"),
)

# 13 屏的 loader 落点：任一锚点显示真实内容（文字/子节点/输入值，且不是占位符）即视为已加载。
SITE_ANCHORS: dict[str, tuple[str, ...]] = {
    "status": ("#statusGrid", "#shState", "#shLine"),
    "chat": ("#chatEmpty", "#chatMessages"),
    "history": ("#historyChannels",),
    "tasks": ("#taskStats", "#taskRows", "#taskEmpty"),
    "logs": ("#logContent",),
    "memories": ("#memRows", "#memEmpty"),
    "persons": ("#personList",),
    "persona": ("#pName", "#pConstitution"),
    "settings": ("#settingsStatus", "#setLlmBaseUrl"),
    "qq": ("#qqBadge", "#napcatProcessStatus", "#qqConnState"),
    "qqadmin": ("#qqReqList", "#qqChatList", "#qqAccountHint"),
    "plugins": ("#pluginList",),
    "approvals": ("#apprRows", "#apprEmpty"),
}

# 静态解析：``$("#x")`` 选择器、index.html 的 id、TAB_ORDER/TAB_LOADERS 与脚本顺序。
_DOLLAR_SELECTOR_RE = re.compile(r"""\$\(\s*(['"])(#[^'"]+)\1\s*\)""")
_HTML_ID_RE = re.compile(r'\bid="([^"]+)"')
_SECTION_ID_RE = re.compile(r'<section class="panel" id="page-([\w-]+)"')
_TAB_ORDER_RE = re.compile(r"const\s+TAB_ORDER\s*=\s*\[(.*?)\]\s*;", re.S)
_TAB_LOADERS_RE = re.compile(r"const\s+TAB_LOADERS\s*=\s*\{(.*?)\n\}\s*;", re.S)
_JS_STRING_RE = re.compile(r"""["']([\w-]+)["']""")
_SCRIPT_TAG_RE = re.compile(r"<script\b[^>]*>", re.I)
_SCRIPT_SRC_RE = re.compile(r"""\bsrc\s*=\s*["']([^"']+)["']""", re.I)
_GROUND_Y_RE = re.compile(r"var\s+GROUND_Y\s*=\s*([0-9.]+)\s*;")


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


COPY_NEWS_INITIAL = "正在读取本机状态…"
COPY_HISTORY_EMPTY = "还没有会话。第一段对话会从这里开始。"
COPY_MEMORY_EMPTY = "还没有记忆。随着真实对话积累，这里会留下共同的轨迹。"
COPY_READ_FAILED = re.compile(r"^读取失败：\S.*。可稍后重试。$")
COPY_REPLY_FAILED = re.compile(r"^回复未完成：\S.*。输入内容仍可继续修改。$")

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
  return { frames: samples, stageW: window.__uiCheck.stageW || null, error: window.__uiCheck.error || null };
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

# 人物残影探针：drawFigure 只在人脸处用 rgba(150,174,196,…) 填充，因此按帧统计这套填充
# 就能判断“同一帧里出现过几份人物、每份是不是半透明副本”。帧边界取 draw() 的 clearRect。
# 同一探针顺便统计 fillText/strokeText：时间刻痕不得写出虚构年份、日期或计数。
_JS_FIGURE_PROBE_INSTALL = """
(() => {
  const proto = CanvasRenderingContext2D.prototype;
  window.__bhFaceFrames = window.__bhFaceFrames || [];
  if (proto.__botheartFaceProbe) return true;
  let current = [];
  /* 汇聚线（drawTimePassage target=1）：一条 beginPath → moveTo → 单个 quadraticCurveTo 的
     横跨大半幅画面的曲线。只记这种形状的落笔墨量，别的图层不会被算进来；
     每帧的相位取“这一帧开始绘制时”的快照（flush 在下一帧 clearRect 时结算，不能读当下的状态）。 */
  let passage = [];
  /* 复用同一个对象，避免每帧上百条路径都分配内存把浏览器拖慢（采样节奏一慢，墨量统计就失真）。 */
  const path = { live: false, x0: null, x1: null, quads: 0, others: 0 };
  let painted = 0;
  let prevCam = null;
  const flush = () => {
    const state = (window.BHStory && window.BHStory.getState && window.BHStory.getState()) || {};
    const cam = state.camera || {};
    /* 记下摄影机与世界宽度：人物随世界轴平移，判叠影前要把屏幕坐标换算回世界坐标。 */
    if (current.length || painted) {
      const time = (prevCam || cam).time || {};
      window.__bhFaceFrames.push({
        camX: Number((prevCam || cam).x) || 0,
        w: (document.getElementById('story') || {}).clientWidth || 0,
        faces: current,
        passage: passage.slice(),
        phase: time.phase == null ? 'missing' : String(time.phase),
        local: Number.isFinite(Number(time.local)) ? Number(time.local) : null,
      });
    }
    prevCam = cam;
    current = [];
    passage = [];
    painted = 0;
    path.live = false;
    if (window.__bhFaceFrames.length > 900) window.__bhFaceFrames.splice(0, 300);
  };
  const originalClear = proto.clearRect;
  proto.clearRect = function () {
    const canvas = this.canvas;
    if (canvas && canvas.id === 'story') flush();
    return originalClear.apply(this, arguments);
  };
  /* 人物是实图：一次 drawImage 就是“画了一份人”。记下全局透明度与贴图左上角屏幕 x，
     同一世界位置在一帧里贴两次即叠影。负控注入的离屏画布同样记进来，否则 ghost 负控会没有样本。 */
  const originalDrawImage = proto.drawImage;
  proto.drawImage = function (img) {
    const canvas = this.canvas;
    const src = img && (img.currentSrc || img.src || (img.tagName ? String(img.tagName).toLowerCase() : ''));
    if (canvas && canvas.id === 'story' && src) {
      painted += 1;
      const m = this.getTransform();
      current.push({
        a: +Number(this.globalAlpha).toFixed(3),
        x: +m.e.toFixed(1),
        w: +Math.abs(m.a).toFixed(3),
        src: String(src),
      });
    }
    return originalDrawImage.apply(this, arguments);
  };
  /* 人物是矢量轮廓：一帧里把同一个 Path2D 在同一变换、同一线宽、同一画法下画两遍，
     就是“一份人画了两遍”的叠影。Path2D 用 WeakMap 编号（弱引用，不阻碍回收）；
     编号 + 变换 + 线宽 + 样式一起构成一次落笔的身份，所以同一条路径先描墨再描薄荷边
     （线宽不同）不会被误判成叠影。 */
  const pathIds = typeof WeakMap === 'function' ? new WeakMap() : null;
  let nextPathId = 1;
  const pathIdOf = (p) => {
    if (!pathIds) return 0;
    let id = pathIds.get(p);
    if (!id) {
      id = nextPathId++;
      pathIds.set(p, id);
    }
    return id;
  };
  const recordPath = (ctx, arg, op) => {
    const canvas = ctx.canvas;
    if (!canvas || canvas.id !== 'story') return;
    if (typeof Path2D === 'undefined' || !(arg instanceof Path2D)) return;
    painted += 1;
    const m = ctx.getTransform();
    current.push({
      a: +Number(ctx.globalAlpha).toFixed(3),
      x: +m.e.toFixed(1),
      y: +m.f.toFixed(1),
      w: +Math.abs(m.a).toFixed(3),
      lw: +Number(ctx.lineWidth).toFixed(2),
      st: String(op === 'stroke' ? ctx.strokeStyle : ctx.fillStyle),
      op: op,
      id: pathIdOf(arg),
      src: 'path',
    });
  };
  const originalPathFill = proto.fill;
  proto.fill = function (arg) {
    recordPath(this, arg, 'fill');
    return originalPathFill.apply(this, arguments);
  };
  const originalPathStroke = proto.stroke;
  proto.stroke = function (arg) {
    recordPath(this, arg, 'stroke');
    return originalPathStroke.apply(this, arguments);
  };
  const originalFillRect = proto.fillRect;
  proto.fillRect = function () {
    const canvas = this.canvas;
    if (canvas && canvas.id === 'story') painted += 1;
    return originalFillRect.apply(this, arguments);
  };
  /* 时间层的落笔指纹：drawTimeRings 是唯一画“压扁地面弧”的地方（ry≈0.2rx 且起止角固定），
     真实年轮用 arc 画同心圆、服务器投影与人物肩部椭圆的 ry/rx 都不是 0.2，因此不会误命中。 */
  window.__bhArcStrokes = window.__bhArcStrokes || [];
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
  proto.moveTo = function (x, y) {
    if (path.live) {
      if (path.x0 === null) path.x0 = Number(x);
      path.others += 1;
    }
    return originalMoveTo.apply(this, arguments);
  };
  const originalQuad = proto.quadraticCurveTo;
  proto.quadraticCurveTo = function (cx, cy, x, y) {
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
  proto.ellipse = function (x, y, rx, ry, rotation, start, end) {
    const canvas = this.canvas;
    if (
      canvas && canvas.id === 'story'
      && Math.abs(ry - 0.2 * rx) < 0.01
      && Math.abs(Number(start) - Math.PI * 1.04) < 0.01
    ) {
      window.__bhTimeArcs = (window.__bhTimeArcs || 0) + 1;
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
        /* 记下赋值时的原始字符串：canvas 会把 alpha=1 的颜色规范化成十六进制，读回来就丢了墨量。 */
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
      painted += 1;
      /* 汇聚线：单条二次曲线、横跨 ≥30% 画布宽、没有直线段。
         机身轮廓/人物手臂都是 moveTo+lineTo，人物前的地面弧线跨度不到 30%，都不会命中。 */
      if (path.live && path.quads === 1 && path.others === 1 && path.x0 !== null && path.x1 !== null) {
        /* 只在候选路径上取一次变换矩阵：整条曲线中间没有换过坐标系，两端用同一个矩阵换算即可。 */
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
    const canvas = this.canvas;
    if (canvas && canvas.id === 'story') {
      painted += 1;
      trailing = [];
      window.__bhTextDraws = (window.__bhTextDraws || 0) + 1;
    }
    return originalText.apply(this, arguments);
  };
  const originalStrokeText = proto.strokeText;
  proto.strokeText = function () {
    const canvas = this.canvas;
    if (canvas && canvas.id === 'story') {
      painted += 1;
      trailing = [];
      window.__bhTextDraws = (window.__bhTextDraws || 0) + 1;
    }
    return originalStrokeText.apply(this, arguments);
  };
  proto.__botheartFaceProbe = true;
  return true;
})()
"""

_JS_FIGURE_FRAMES = """
(() => ({
  frames: window.__bhFaceFrames || [],
  textDraws: window.__bhTextDraws || 0,
}))()
"""

# 跨组 1200ms 采样：每 ~28ms 取一次 camera.time 与整幅画布抽样像素，
# 结束时再取两帧静止样本，用来证明临时时间层已经清理。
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
  if (window.__bhFaceFrames) window.__bhFaceFrames.length = 0;
  window.__bhTextDraws = 0;
  window.__bhTimeArcs = 0;
  drain();
  /* 负控（只在测试探针里，不写进任何产品文件）：
     - layer：只吞掉时间层的压扁地面弧，证明“落笔/墨量/收尾”三条断言各自真的有鉴别力；
     - ghost：只在人物位置多画一层同色填充，证明人物叠影断言单独也有鉴别力。
     两者分开跑，任何一条都不能靠另一条的失败来兜底。 */
  let restore = null;
  if (negative === 'layer') {
    const wrappedEllipse = proto.ellipse;
    proto.ellipse = function (x, y, rx, ry, rotation, start, end) {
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
  let ghost = false;
  const ghostRestore = [];
  const maybeGhost = () => {
    if (negative !== 'ghost' || ghost) return;
    ghost = true;
    /* 叠影在矢量世界里等于“同一条轮廓在同一变换下被画了两遍”：把第一笔 Path2D 描边
       原地补一次，别的一律不动。这样负控与人物绘制方式同源，不会因为换成轮廓就失去意义。 */
    let doubled = false;
    const wrap = (name) => {
      const orig = proto[name];
      proto[name] = function (arg) {
        const hit = typeof Path2D !== 'undefined' && arg instanceof Path2D
          && this.canvas && this.canvas.id === 'story';
        const out = orig.apply(this, arguments);
        if (hit && !doubled) {
          doubled = true;
          orig.apply(this, arguments);
        }
        return out;
      };
      ghostRestore.push(() => {
        proto[name] = orig;
      });
    };
    wrap('stroke');
    wrap('fill');
  };
  const beforeSnap = sample();
  const before = { cam: cam(), pixels: beforeSnap.pixels, band: beforeSnap.band };
  window.BHStory.update({ scene: scene });
  maybeGhost();
  const rows = [];
  const started = performance.now();
  while (performance.now() - started < 1460) {
    const state = cam();
    const time = state.time || {};
    const snap = sample();
    rows.push({
      t: +(performance.now() - started).toFixed(1),
      phase: String(time.phase == null ? 'missing' : time.phase),
      p: Number.isFinite(Number(time.progress)) ? Number(time.progress) : null,
      l: Number.isFinite(Number(time.local)) ? Number(time.local) : null,
      x: Number(state.x),
      active: Boolean(state.active),
      pixels: snap.pixels,
      band: snap.band,
      arcs: snap.arcs,
      alphas: snap.alphas,
    });
    await new Promise((resolve) => setTimeout(resolve, 28));
  }
  await new Promise((resolve) => setTimeout(resolve, 320));
  const idleASnap = sample();
  const idleA = { cam: cam(), pixels: idleASnap.pixels, band: idleASnap.band, arcs: idleASnap.arcs };
  await new Promise((resolve) => setTimeout(resolve, 260));
  const idleBSnap = sample();
  const idleB = { cam: cam(), pixels: idleBSnap.pixels, band: idleBSnap.band, arcs: idleBSnap.arcs };
  if (restore) restore();
  while (ghostRestore.length) ghostRestore.pop()();
  return {
    before: before,
    rows: rows,
    idleA: idleA,
    idleB: idleB,
    negative: negative,
    ghost: ghost,
    target: scene,
    frames: window.__bhFaceFrames || [],
    textDraws: window.__bhTextDraws || 0,
  };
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

# 新闻条轮播：/api/logs 返回多条错误行，让 6s 轮播真正跑起来。
_JS_NEWS_MULTI_LOGS = """
() => {
  if (!window.__bhOriginalFetch) window.__bhOriginalFetch = window.fetch;
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    if (url.indexOf('/api/logs') >= 0) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ lines: 'ERROR 磁盘写入失败\\nWARN 模型响应慢\\nERROR 插件加载失败' }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        )
      );
    }
    return window.__bhOriginalFetch.call(window, input, init);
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
    news: text('#errtext'),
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

# 段内事实探针：按视觉带/胸中核心/年轮节点/服务器区域取真实画布像素，
# 证明“画出来的东西”随段位与真实事实变化，而不是只读状态字段。
# 所有锚点与断点都来自 BHStoryArt.METRICS，测试不再自带一套可漂移的数字。
_JS_REGION_MEASURE = """(() => {
  const cv = document.querySelector('#story');
  if (!cv || !cv.getContext) return null;
  const m = window.BHStoryArt && window.BHStoryArt.METRICS;
  if (!m) return { error: 'BHStoryArt.METRICS 缺失' };
  const g = cv.getContext('2d');
  const dpr = cv.width / Math.max(1, cv.clientWidth);
  const W = cv.clientWidth, H = cv.clientHeight;
  if (!(W > 1 && H > 1)) return null;
  const box = (x0, y0, x1, y1) => {
    const px = Math.max(0, Math.round(x0 * dpr));
    const py = Math.max(0, Math.round(y0 * dpr));
    const w = Math.min(cv.width - px, Math.max(1, Math.round((x1 - x0) * dpr)));
    const h = Math.min(cv.height - py, Math.max(1, Math.round((y1 - y0) * dpr)));
    let dim = 0, solid = 0, warm = 0, opaque = 0, hot90 = 0, hot110 = 0, hot130 = 0, peak = 0;
    let data;
    try { data = g.getImageData(px, py, w, h).data; } catch (e) { return null; }
    for (let i = 0; i < data.length; i += 4) {
      const a = data[i + 3];
      if (a >= 80) dim++;
      if (a >= 100) solid++;
      if (a >= 180) opaque++;
      if (a >= 90) hot90++;
      if (a >= 110) hot110++;
      if (a >= 130) hot130++;
      if (a > peak) peak = a;
      if (a >= 120 && data[i] > 170 && data[i + 1] > 120 && data[i + 2] < 190) warm++;
    }
    return {
      dim: dim, solid: solid, warm: warm, opaque: opaque, pixels: w * h,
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
  const F = H * (m.catH || 0.48);
  const catCx = W - (m.catX || 150);
  const coreY = feet - F * m.chest;
  /* 人物与连接符号都是路径：几何由 METRICS.figure / METRICS.link 回写，
     缺失时退回到按契约常数算出的框，让判据读到“空”而不是崩溃。 */
  const fig = m.figure || {};
  const figBox = fig.box || {};
  const figChar = fig.char || {};
  const rect = (r, dflt) => {
    const x0 = Number(r.x0), y0 = Number(r.y0), x1 = Number(r.x1), y1 = Number(r.y1);
    if ([x0, y0, x1, y1].every((v) => Number.isFinite(v)) && x1 > x0 && y1 > y0) {
      return { x0: x0, y0: y0, x1: x1, y1: y1 };
    }
    return dflt;
  };
  const imageBox = rect(figBox, { x0: catCx - 0.26 * F, y0: feet - 1.06 * F, x1: catCx + 0.26 * F, y1: feet + 0.02 * F });
  const charBox = rect(figChar, imageBox);
  const linkM = m.link || {};
  const linkBox = rect(linkM, { x0: catCx - 0.6 * F, y0: feet - 1.0 * F, x1: catCx - 0.15 * F, y1: feet - 0.7 * F });
  const srv = m.server || {};
  const sRight = Number(srv.rightInset || 0) || 234;
  const sW = Number(srv.width || 0) || 58;
  const sH = Number(srv.height || 0) || H * 0.3;
  return {
    W: W,
    H: H,
    band: box(W - 240, H * 0.12, W - 2, feet - 2),
    /* 人物框 = 整条矢量轮廓的外接框；人物墨迹框 = 只包住她身体的轮廓框（不含连接符号）。 */
    figure: box(imageBox.x0, imageBox.y0, imageBox.x1, imageBox.y1),
    cat: box(charBox.x0, charBox.y0, charBox.x1, charBox.y1),
    /* 连接符号：冷色节点 + 暖色节点 + 一段弧，是她与机器之间唯一的“手”。 */
    link: box(linkBox.x0, linkBox.y0, linkBox.x1, linkBox.y1),
    core: box(catCx - 16, coreY - 16, catCx + 16, coreY + 16),
    ring: box(W * m.ringCx - 170, H * m.ringCy - 180, W * m.ringCx + 170, H * m.ringCy - 6),
    server: box(W - sRight - sW, feet - sH, W - sRight, feet + 2),
    /* 活动数据带：地平线下方、服务器左侧；不含服务器与人物，只可能有数据路径与浮动点。 */
    activity: box(W * 0.04, H * 0.58, W - 330, H * 0.71),
    /* 02 点云右半：从她胸口的中心向右取，避开左侧服务器剪影，只留尚未成形的人。 */
    cloud: box(catCx + 30, coreY - 70, Math.min(W - 4, catCx + 150), coreY + 70),
    ticks: strip(0, feet + 9, W, feet + 24),
  };
})()"""

_JS_UPDATE_REGIONS = (
    """async (patch, scene, settle) => {
  window.BHStory.update(Object.assign({}, patch, { scene: scene }));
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
  window.__bhActivity = { midPath: 0, midDots: 0, birthArcs: 0, birthCloud: 0, coreRadii: [] };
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
      /* 胸中核心的外环与核心点都以本地坐标 (0, -CHEST·f) 为圆心：
         外环 r/y ≈ 0.034/CHEST，核心点 ≈0.015/CHEST。只收外环半径，供“不随时间脉动”取证。 */
      const ry = Number(y);
      if (Number(x) === 0 && ry < 0 && arcR > 0) {
        const ratio = arcR / -ry;
        if (ratio > 0.035 && ratio < 0.09) {
          window.__bhActivity.coreRadii.push({ ratio: +ratio.toFixed(6), r: +arcR.toFixed(3) });
        }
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
      if (lines >= 100 && quads === 0) {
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
    """async (patch, scene, settle) => {
  window.__bhActivity = { midPath: 0, midDots: 0, birthArcs: 0, birthCloud: 0, coreRadii: [] };
  window.BHStory.update(Object.assign({}, patch, { scene: scene }));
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
    birthCloud: window.__bhActivity.birthCloud
  }, regions: """
    + _JS_REGION_MEASURE
    + """ };
}"""
)

# 胸中核心区域的时间稳定性：场景停稳后每隔 300ms 取一次核心外框的像素哈希，连续五帧必须完全一致；
# 同时从绘制调用侧采集外环半径比（须恒为 0.034/CHEST）。核心点/光晕用 peaks 自证“确实画出来了”，
# 避免“什么都没画也算稳定”。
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
  const g = cv.getContext('2d');
  const dpr = cv.width / Math.max(1, cv.clientWidth);
  const W = cv.clientWidth, H = cv.clientHeight;
  const F = H * m.catH;
  const cx = W - m.catX;
  const cy = H * m.groundY - F * m.chest;
  const x0 = Math.max(0, Math.round((cx - 22) * dpr));
  const y0 = Math.max(0, Math.round((cy - 20) * dpr));
  const w = Math.max(1, Math.min(cv.width - x0, Math.round(44 * dpr)));
  const h = Math.max(1, Math.min(cv.height - y0, Math.round(40 * dpr)));
  const grab = () => {
    const data = g.getImageData(x0, y0, w, h).data;
    let hash = 0, peak = 0;
    for (let i = 0; i < data.length; i += 4) {
      hash = (hash + data[i] + data[i + 1] * 3 + data[i + 2] * 7 + data[i + 3] * 11) | 0;
      if (data[i + 3] > peak) peak = data[i + 3];
    }
    return { hash: hash, peak: peak };
  };
  /* 04 的淡入（人物/心核透明度）收敛后才开始计时；稳定核心的判据是“场景停稳之后
     连续五帧完全一致”，不是“把入场动画也算作脉动”。旧实现的呼吸外环永不收敛，
     只会留下单帧并让末态比值出现多个取值。 */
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
  const radii = (window.__bhActivity && window.__bhActivity.coreRadii) || [];
  return {
    samples: samples,
    radii: radii,
    box: { x: x0, y: y0, w: w, h: h },
    cx: cx, cy: cy, f: F, chest: m.chest, stableMs: stableMs,
  };
}
"""


# Task 4A 人物审计：一次往返换景取样，返回几何（视口/画布/卡片右缘/指标）、
# 逐区像素统计、人物实图签名、以及运行期图片请求清单。断点与锚点全部取
# BHStoryArt.METRICS，视口可见范围用画布真实 left 偏移换算，画布比视口宽出来的
# 那 24px 不计入可见区。人物不再由路径描摹：本审计只认实图（WebP）与它的贴图盒。
_JS_CAT_AUDIT = """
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
  const boxes = Array.isArray(p.boxes) ? p.boxes : [];
  const out = {};
  for (const item of boxes) {
    const name = String((item && item.name) || 'box');
    const px = Math.max(0, Math.round(Number(item.x0) * dpr));
    const py = Math.max(0, Math.round(Number(item.y0) * dpr));
    const ex = Math.min(canvas.width, Math.round(Number(item.x1) * dpr));
    const ey = Math.min(canvas.height, Math.round(Number(item.y1) * dpr));
    const w = ex - px;
    const h = ey - py;
    if (!(w > 0 && h > 0)) { out[name] = { pixels: 0, dim: 0, solid: 0, opaque: 0, warm: 0, sumA: 0 }; continue; }
    let dim = 0, solid = 0, opaque = 0, warm = 0, sumA = 0;
    let minX = null, maxX = null, minY = null, maxY = null;
    for (let y = py; y < ey; y++) {
      for (let x = px; x < ex; x++) {
        const i = (y * canvas.width + x) * 4;
        const a = data[i + 3];
        sumA += a;
        if (a >= 80) dim++;
        if (a >= 100) solid++;
        if (a >= 180) {
          opaque++;
          if (minX === null || x < minX) minX = x;
          if (maxX === null || x > maxX) maxX = x;
          if (minY === null || y < minY) minY = y;
          if (maxY === null || y > maxY) maxY = y;
        }
        if (a >= 120 && data[i] > 170 && data[i + 1] > 120 && data[i + 2] < 190) warm++;
      }
    }
    out[name] = {
      pixels: w * h, dim: dim, solid: solid, opaque: opaque, warm: warm,
      meanA: +(sumA / (w * h * 255)).toFixed(4),
      minX: minX === null ? null : +(minX / dpr).toFixed(1),
      maxX: maxX === null ? null : +(maxX / dpr).toFixed(1),
      minY: minY === null ? null : +(minY / dpr).toFixed(1),
      maxY: maxY === null ? null : +(maxY / dpr).toFixed(1),
    };
  }
  /* 视觉带墨迹归属：带内 alpha≥180 的实心像素里，落在任何“已声明部件框”之外的残余占比。
     旧几何人（第二个人）会在这里留下成千上万像素，新构图下残余必须趋近于 0。 */
  const band = p.band || null;
  let bandStats = null;
  if (band) {
    const ex0 = Math.max(0, Math.round(Number(band.x0) * dpr));
    const ey0 = Math.max(0, Math.round(Number(band.y0) * dpr));
    const ex1 = Math.min(canvas.width, Math.round(Number(band.x1) * dpr));
    const ey1 = Math.min(canvas.height, Math.round(Number(band.y1) * dpr));
    const rects = (Array.isArray(band.exclude) ? band.exclude : []).map((r) => [
      Math.round(Number(r.x0) * dpr), Math.round(Number(r.y0) * dpr),
      Math.round(Number(r.x1) * dpr), Math.round(Number(r.y1) * dpr),
    ]);
    let total = 0, outside = 0;
    for (let y = ey0; y < ey1; y++) {
      for (let x = ex0; x < ex1; x++) {
        if (data[(y * canvas.width + x) * 4 + 3] < 180) continue;
        total++;
        let inside = false;
        for (const r of rects) {
          if (x >= r[0] && x <= r[2] && y >= r[1] && y <= r[3]) { inside = true; break; }
        }
        if (!inside) outside++;
      }
    }
    bandStats = {
      opaque: total,
      outside: outside,
      ratio: total > 0 ? +(outside / total).toFixed(4) : 0,
    };
  }
  /* 人物墨量：像素 alpha 会被天空、光晕、跨段叠加一起抬满（02 的淡影在像素上
     和 03 的实心一样亮），所以“她画得多实”只能量绘制指令本身：钩住 Path2D 填充的
     globalAlpha，两帧内取最大值。02 是 0.72 的淡影、03/04 是 0.96 的实心站姿。 */
  let inkAlpha = null;
  const proto2d = CanvasRenderingContext2D.prototype;
  const origFill = proto2d.fill;
  proto2d.fill = function (arg) {
    if (arg && typeof arg === 'object' && this.canvas && this.canvas.id === 'story') {
      const a = Number(this.globalAlpha);
      if (Number.isFinite(a) && (inkAlpha === null || a > inkAlpha)) inkAlpha = a;
    }
    return origFill.apply(this, arguments);
  };
  /* 减少动态时画布只在状态变化时重绘，采样窗口里可能一笔都没有：先按一个空镜头事件
     逼出一次真实重绘，量到的才是她此刻落的墨。 */
  document.dispatchEvent(new CustomEvent('bh:shot', { detail: { active: false } }));
  await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  proto2d.fill = origFill;
  /* 人物轮廓签名：在 METRICS.figure.char 声明的身体轮廓框里按 16×16 网格取样。
     02 是同一套 E0 路径的淡影、03 是同一套路径的实心、04 换成 E2 路径，
     签名读的是像素本身，因此“画的东西真的变了”才有差异。 */
  const fig = m.figure && typeof m.figure === 'object' ? m.figure : null;
  let sig = null;
  const COLS = 16, ROWS = 16;
  const sigBox = (fig && (fig.char || fig.box)) || null;
  if (sigBox) {
    const bx0 = Number(sigBox.x0) * dpr;
    const by0 = Number(sigBox.y0) * dpr;
    const bw = Math.max(1, (Number(sigBox.x1) - Number(sigBox.x0)) * dpr);
    const bh = Math.max(1, (Number(sigBox.y1) - Number(sigBox.y0)) * dpr);
    const cells = [];
    for (let cy = 0; cy < ROWS; cy++) {
      for (let cx = 0; cx < COLS; cx++) {
        const sx = Math.round(bx0 + (cx + 0.5) * bw / COLS);
        const sy = Math.round(by0 + (cy + 0.5) * bh / ROWS);
        const v = (sx < 0 || sy < 0 || sx >= canvas.width || sy >= canvas.height)
          ? [0, 0, 0, 0] : [
            data[(sy * canvas.width + sx) * 4],
            data[(sy * canvas.width + sx) * 4 + 1],
            data[(sy * canvas.width + sx) * 4 + 2],
            data[(sy * canvas.width + sx) * 4 + 3],
          ];
        cells.push(v);
      }
    }
    sig = { cols: COLS, rows: ROWS, cells: cells };
  }
  const cardRight = (() => {
    /* 只认真正落在视口里的当前屏卡片：13 个页面同时存在，隐藏屏的 rect 会跑到视口外。 */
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
  /* 只收网络图片请求：二维码等 data: 内联图不算资源，人物贴图必须是本站文件。 */
  const requests = performance.getEntriesByType('resource')
    .filter((e) => e.initiatorType === 'img' || e.initiatorType === 'image')
    .map((e) => e.name)
    .filter((name) => /^https?:/i.test(name));
  return {
    view: { w: window.innerWidth, h: window.innerHeight },
    origin: window.location.origin,
    canvas: { w: W, h: H, left: +rect.left.toFixed(1), top: +rect.top.toFixed(1), right: +rect.right.toFixed(1) },
    cardRight: cardRight,
    metrics: {
      keys: Object.keys(m),
      catX: Number(m.catX), catH: Number(m.catH), chest: Number(m.chest),
      groundY: Number(m.groundY),
      server: m.server || null,
      figure: fig,
      link: m.link || null,
    },
    /* 轮廓数据只以路径字符串形式存在：这里读的是 window.BHKaltsitPaths 的内容，
       不是任何图片解码结果。Path2D 真的能用、点集真的够多，人物才算被画出来。 */
    paths: (() => {
      const data = window.BHKaltsitPaths;
      if (!data || typeof data !== 'object') return null;
      const out = {};
      for (const mode of ['e0', 'e2']) {
        const shape = data[mode];
        if (!shape || typeof shape !== 'object') { out[mode] = null; continue; }
        const outline = String(shape.outline || '');
        out[mode] = {
          outlineLen: outline.length,
          outlinePoints: outline ? outline.split(/[MLZ]/).filter((t) => t.trim()).length : 0,
          outlinePath2D: (() => {
            try { return typeof Path2D === 'function' && new Path2D(outline) instanceof Path2D; } catch (e) { return false; }
          })(),
          tones: Array.isArray(shape.tones) ? shape.tones.length : 0,
          details: Array.isArray(shape.details) ? shape.details.length : 0,
          char: shape.char || null,
          scene: shape.scene || null,
        };
      }
      return out;
    })(),
    requests: requests,
    boxes: out,
    band: bandStats,
    sig: sig,
    inkAlpha: inkAlpha,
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
            raise FixtureError(f"rAF 采样为空：页面未渲染、requestAnimationFrame 未运行或采样异常：{(data or {}).get('error')}")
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
}))()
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
    """从 rAF 帧序列量一次转场：时长、双裁切宽度守恒、内层宽度与中间页。"""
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
        "duration": None if started is None or ended is None else ended - started,
        "max_sum_error": max_sum_error,
        "inner_spread": spread,
        "intermediates": sorted(intermediates),
        "shot_frames": shot_frames,
        "max_shot_u": max_shot_u,
        "parallax_frames": parallax_frames,
        "clean_end": clean_end,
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
            for name in ("跨组转场时长 1200ms", "同组转场时长 240ms", "跨组电影镜头层", "同组不播放电影镜头层"):
                env.reporter.skip("geometry", name, "--reduce-motion 下直接交换，不测量时长和镜头层")
            env.reporter.add(
                "geometry",
                "减少动态不播放电影镜头层",
                cross["shot_frames"] == 0 and same["shot_frames"] == 0 and cross["parallax_frames"] == 0,
                f"跨组镜头帧={cross['shot_frames']} 前景错位帧={cross['parallax_frames']}；同组镜头帧={same['shot_frames']}",
            )
        else:
            cross_ms = cross["duration"]
            env.reporter.add(
                "geometry",
                "跨组转场时长 1200ms",
                cross_ms is not None and 1080 <= cross_ms <= 1320,
                f"实测 {cross_ms} ms（期望 1200±120）",
            )
            same_ms = same["duration"]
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
    const text = (el.textContent || '').trim();
    if (text.length < 6) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 80 || rect.height < 12) continue;
    if (rect.top < box.top + 8 || rect.bottom > box.bottom - 8) continue;
    if (rect.left < box.left + 8 || rect.right > box.right - 8) continue;
    const x = Math.round(rect.left + Math.min(rect.width / 2, 80));
    const y = Math.round(rect.top + rect.height / 2);
    const hit = document.elementFromPoint(x, y);
    if (!hit || !el.contains(hit)) continue;
    if (hit.closest && hit.closest('button, a, input, textarea, select, [contenteditable], [role="button"]')) continue;
    return { x: x, y: y, text: text.slice(0, 16) };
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
            "13 屏均可通过导航到达",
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
    for key in PAGE_KEYS:
        try:
            await page.go_to(key)
        except UiCheckError as exc:
            failures.append(f"{key}: {exc}")
    reporter.add(
        "navigation",
        "13 屏均可通过导航到达",
        not failures,
        "; ".join(failures[:4]),
    )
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
            int(internal.get("top") or 0) > 0 and landed == "memories",
            f"内部首滚 scrollTop={internal.get('top')}；内部到底后落在 {landed!r}（期望 memories）",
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
            short_landed == "memories",
            f"短日志一次向下滚轮后落在 {short_landed!r}（期望 memories）",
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

    # ---- 连续导航：快速三次 next 必须累计到 +3 ----
    try:
        await page.go_to("status")
        await page.settle()
        result = await page.call(_JS_RAPID_NEXT, 3)
        if not result or not result.get("ok"):
            raise UiCheckError(f"连续 next 触发失败: {(result or {}).get('reason')}")
        await page.settle()
        await asyncio.sleep(1.1)
        landed_raw = await page.active_page()
        expected = PAGE_KEYS[min(3, len(PAGE_KEYS) - 1)]
        reporter.add(
            "navigation",
            "连续导航最终目标正确",
            landed_raw == expected,
            f"三次快速 next 后停在 {landed_raw!r}（期望 {expected!r}，意图需按顺序累计）",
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
        text_page = "history" if "history" in PAGE_KEYS else PAGE_KEYS[0]
        await page.go_to(text_page)
        await page.settle()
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
        frames, stage_w = await page.click_and_sample("logs", 500)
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
        labels_ok = visible_pages.get("labels") == ["测试对话", "会话", "任务", "日志"]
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
    """跨组 1200ms：三段时间层真的落笔、终态清理、收尾无残墨、人物无叠影。"""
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
    # 收尾连续性：沉积段每帧取该帧最浓的一笔，序列必须单调衰减、最后一帧肉眼不可见。
    # 这里刻意按帧取，不按“最后 6 笔”的滚动窗口：窗口跨度随帧率变化，同一份代码在快机上
    # 读到 0.008、慢机上读到 0.02——测到的是帧率而不是产品。帧内最大值才是真正的收尾墨量。
    settle_series: list[float] = []
    for row in rows:
        if str(row.get("phase")) != "settle":
            continue
        alphas = [float(a) for a in (row.get("alphas") or []) if isinstance(a, (int, float))]
        if alphas:
            settle_series.append(max(alphas))
    tail_ink = settle_series[-1] if settle_series else None
    settle_ink = max(settle_series) if settle_series else float(ink.get("settle") or 0)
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

    # 人物叠影：人物随世界轴平移，先把屏幕 x 换算回世界坐标再判重；
    # 同一世界位置在一帧里出现两次 = 半透明叠影，与 alpha 高低无关（合法淡入不算）。
    frames = [
        frame
        for frame in (sampled.get("frames") or [])
        if isinstance(frame, dict) and (frame.get("faces") or [])
    ]
    duplicate = 0
    paints: list[int] = []
    face_alpha: list[float] = []
    for frame in frames:
        cam_x = float(frame.get("camX") or 0)
        width = float(frame.get("w") or 0)
        keys = []
        for face in frame.get("faces") or []:
            face = face or {}
            alpha = float(face.get("a") or 0)
            face_alpha.append(alpha)
            x = round(float(face.get("x") or 0), 1)
            y = round(float(face.get("y") or 0), 1)
            if str(face.get("src") or "") == "path":
                # 矢量人物：一次落笔的身份是「哪条路径 × 在哪个变换 × 哪种画法」。
                keys.append((
                    "path", face.get("id"), face.get("op"), x, y,
                    round(float(face.get("lw") or 0), 3), str(face.get("st") or ""),
                ))
            else:
                # 旧位图落笔（若有人偷偷贴图）：同一张图在同一世界位置出现两次即叠影。
                keys.append(("img", str(face.get("src") or ""), round(x + cam_x * width, 1), y))
        paints.append(len(keys))
        duplicate += len(keys) - len(set(keys))
    # 有鉴别力前提：记录器真的看见了人物那一层（每帧至少 8 笔轮廓落笔），
    # 否则“没有重复”只是因为什么都没记到。
    ghost_free = bool(frames) and duplicate == 0 and max(paints) >= 8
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
        and ghost_free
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
        "ghost_free": ghost_free,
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
        "figure_frames": len(frames),
        "duplicate_faces": duplicate,
        "face_paints": (min(paints), max(paints)) if paints else None,
        "face_alpha_min": round(min(face_alpha), 3) if face_alpha else None,
        "text_draws": text_draws,
    }
    text = (
        f"阶段顺序={order_ok} 采样帧数={counts} 首现下标={first}"
        f"；时间层落笔 {arcs}（前三段每段须≥3，idle 须为 0）最大墨量 {detail['ink']}"
        f"；收尾墨量={detail['tail_ink']}（须≤0.02）占本段峰值={detail['tail_ratio']}（须≤0.5）"
        f" 逐帧衰减={'是' if detail.get('fade_monotonic') else '否'}"
        f"；整幅差异 {detail['phase_diff']}（须≥0.03，仅作旁证）"
        f"；进度单调={monotonic} 终值=1 判定={reached_one}"
        f"；终态 {idle_time} x={idle_a.get('x')} active={idle_a.get('active')}"
        f"；静止差异={detail['idle_diff']}（须≤0.02）"
        f"；跨组前 x={before_x} 与终帧差异={detail['before_diff']}（须≥0.05）"
        f"；人物帧 {len(frames)} 每帧落笔={detail['face_paints']} 同位置重复={duplicate}"
        f" 最低 alpha={detail['face_alpha_min']}（须重复 0 且每帧 ≥8 笔，记录器确实看见轮廓）"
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
    """layer 负控：只吞时间层落笔、不注入人物重绘。

    时间层的三条断言（落笔/墨量/收尾）必须各自判 False，且人物重复必须为 0——
    也就是说这个负控不能靠“人物叠影必然失败”来兜底。
    """
    ok, _, detail = time_layer_verdict(neg)
    arcs = detail.get("arcs") or {}
    arcs_zero = all(int(arcs.get(name) or 0) == 0 for name in ("accelerate", "elapse", "settle", "idle"))
    duplicate = int(detail.get("duplicate_faces") or 0)
    layer_off = detail.get("layer") is False
    ink_off = detail.get("ink_ok") is False
    tail_off = detail.get("tail_ok") is False
    powered = (
        (not ok)
        and arcs_zero
        and layer_off
        and ink_off
        and tail_off
        and duplicate == 0
        and bool(detail.get("order"))
        and neg.get("negative") == "layer"
        and not neg.get("ghost")
    )
    return powered, (
        f"负控判定={ok}（须为 False）；落笔={arcs}（须全 0，共 {arcs_zero}）"
        f"；时间层三断言 layer={detail.get('layer')} 墨量={detail.get('ink_ok')} 收尾={detail.get('tail_ok')}"
        f"（须全为 False）"
        f"；人物重复={duplicate} 叠影判定={detail.get('ghost_free')}（须为 0/True，禁止靠叠影兜底）"
        f"；注入={neg.get('negative')} 人物重绘={bool(neg.get('ghost'))}（须不注入）"
        f"；阶段顺序={detail.get('order')}（须为 True）"
    )


def time_layer_ghost_negative_verdict(neg: dict[str, Any]) -> tuple[bool, str]:
    """ghost 负控：只注入一帧人物重绘、不动时间层。

    人物叠影断言必须单独判 False，而时间层三条断言仍为 True——
    也就是说人物判据不能靠“时间层不出墨”来兜底。
    """
    ok, _, detail = time_layer_verdict(neg)
    duplicate = int(detail.get("duplicate_faces") or 0)
    ghost_off = detail.get("ghost_free") is False
    layer_on = (
        detail.get("layer") is True
        and detail.get("ink_ok") is True
        and detail.get("tail_ok") is True
    )
    powered = (
        (not ok)
        and duplicate > 0
        and ghost_off
        and layer_on
        and neg.get("negative") == "ghost"
        and bool(neg.get("ghost"))
    )
    return powered, (
        f"负控判定={ok}（须为 False）；人物重复={duplicate}（须>0）叠影判定={detail.get('ghost_free')}"
        f"（须为 False）"
        f"；时间层三断言 layer={detail.get('layer')} 墨量={detail.get('ink_ok')} 收尾={detail.get('tail_ok')}"
        f"（须仍为 True，禁止靠时间层不出墨兜底）"
        f"；注入={neg.get('negative')} 人物重绘={bool(neg.get('ghost'))}（须为 True）"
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
            "首屏新闻条初始文案",
            doc_copy.get("news") == COPY_NEWS_INITIAL,
            f"#errtext 初始={doc_copy.get('news')!r}（期望 {COPY_NEWS_INITIAL!r}）",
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
            "首屏新闻条初始文案",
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
        # 新闻条与横幅同源：不能停在引导语“正在读取本机状态…”
        await page.wait_for(
            "(() => { const el = document.querySelector('#errtext');"
            " return !!el && el.textContent.trim().indexOf('读取失败') === 0; })()",
            timeout=15.0,
        )
        line = str(await page.evaluate("(document.querySelector('#shLine')||{}).textContent||''")).strip()
        state_text = str(await page.evaluate("(document.querySelector('#shState')||{}).textContent||''")).strip()
        news_text = str(await page.evaluate("(document.querySelector('#errtext')||{}).textContent||''")).strip()
        reporter.add(
            "narrative",
            "读取失败文案（运行状态）",
            bool(COPY_READ_FAILED.match(line))
            and news_text == line
            and "读取失败" in state_text,
            f"#shState={state_text!r} #shLine={line!r} #errtext={news_text!r}（期望与横幅一致）",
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

    # ---- 3b) 已有轮播时判失败：6s 之后失败文案仍与横幅一致（不被轮播/扰动写回）----
    name = "轮播中被判失败后文案保持"
    try:
        await page.call(_JS_NEWS_MULTI_LOGS)
        await page.evaluate(_JS_REFRESH_STATUS)
        await page.wait_for(
            "(() => { const el = document.querySelector('#errtext');"
            " return !!el && el.textContent.trim().indexOf('ERROR') === 0; })()",
            timeout=15.0,
        )
        await asyncio.sleep(0.9)  # 第一条扰动落定
        first = str(await page.evaluate("(document.querySelector('#errtext')||{}).textContent||''")).strip()
        await asyncio.sleep(6.3)  # 跨过一次 6s 轮播
        rotated = str(await page.evaluate("(document.querySelector('#errtext')||{}).textContent||''")).strip()
        await page.call(_JS_FAIL_READS, ["/api/status"])
        await page.evaluate(_JS_REFRESH_STATUS)
        await page.wait_for(
            "(() => { const el = document.querySelector('#errtext');"
            " return !!el && el.textContent.trim().indexOf('读取失败') === 0; })()",
            timeout=15.0,
        )
        failed_at = str(await page.evaluate("(document.querySelector('#errtext')||{}).textContent||''")).strip()
        await asyncio.sleep(6.8)  # 若轮播没停，这里会被下一次 6s 写入覆盖
        later = str(await page.evaluate("(document.querySelector('#errtext')||{}).textContent||''")).strip()
        line = str(await page.evaluate("(document.querySelector('#shLine')||{}).textContent||''")).strip()
        ok = (
            rotated != first
            and failed_at.startswith("读取失败")
            and later == failed_at
            and line == failed_at
        )
        reporter.add(
            "narrative",
            name,
            ok,
            f"轮播 {first[:12]!r}→{rotated[:12]!r}；失败时={failed_at!r} 6.8s 后={later!r} #shLine={line!r}",
        )
        log(f"轮播失败保持：{first[:14]!r} → {rotated[:14]!r}；失败文案={failed_at!r}；6.8s 后={later!r}")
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
# 边缘动作只在宽屏视觉带的右上留白绘制：右缘 240px 视觉带内、人物头顶之上，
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
  /* I1：整帧减去边缘盒——少女、我、年轮、服务器都在里面，主体一动就会变。 */
  const restValues = () => {
    const step = 4;
    const full = ctx.getImageData(0, 0, canvas.width, canvas.height);
    const sw = canvas.width;
    const out = [];
    for (let y = 0; y < ch; y += step) {
      const inBand = y >= gy - 2 && y <= gy + gh + 2;
      for (let x = 0; x < cw; x += step) {
        if (inBand && x >= gx - 2 && x <= gx + gw + 2) continue;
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
  /* 视觉带 x∈[W-252,W-32]、y∈[132,240]：新闻条下方到人物胸前，只用来看
     「边缘带是否压到人物」与「窄屏是否真的没有边缘墨迹」。 */
  const bx = Math.round(cw - 252), bw = 220, by = 132, bh = 108;
  const bwD = Math.round(bw * dpr);
  const bhD = Math.round(bh * dpr);
  const band = ctx.getImageData(Math.round(bx * dpr), Math.round(by * dpr), bwD, bhD).data;
  const bandMask = columnMask(band, bwD, bhD, 120);
  /* 人物头顶：在她自己的列带里从上往下扫第一行实心墨迹（alpha≥180，世界层≤120）。
     列带按 METRICS 推导、不写死 y 区间——旧写法扫的是画布坐标 y∈[132,240]，
     只对 851px 高的画布成立，1440x900 下她的头顶在该窗口之外，被误判成
     “视觉带内未测到人物墨迹”。列带只取她头部宽度（±0.12·catH），机身、卡片都不在里面。 */
  const fCx = cw - art.METRICS.catX;
  const fHalf = Math.max(24, art.METRICS.catH * 0.12);
  const fwD = Math.round(Math.min(cw, fCx + fHalf) * dpr) - Math.round(Math.max(0, fCx - fHalf) * dpr);
  const figData = ctx.getImageData(Math.round(Math.max(0, fCx - fHalf) * dpr), 0,
    Math.max(1, fwD), canvas.height).data;
  const fhD = canvas.height;
  let figTop = -1;
  let edgeTop = -1;
  let edgeBottom = -1;
  for (let y = 0; y < fhD && figTop < 0; y++) {
    for (let x = 0; x < fwD; x++) {
      if (figData[(y * fwD + x) * 4 + 3] < 180) continue;
      figTop = Math.round(y / dpr);
      break;
    }
  }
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
    figTop: figTop,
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
    """13 页边缘终态必须形状互不相同：只比墨迹网格，颜色换色不算差异。"""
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
        f"13 页终态墨迹={inks}；最接近的一对 {weakest[0]}/{weakest[1]} 形状差异={weakest[2]}（须≥0.30）"
        f"；问题={problems if problems else '无'}"
    ), {"masks": masks, "inks": inks}


# ---------------------------------------------------------------- 人物探针（Task 4A）
# 契约：宽屏只画一个完整的凯尔希实图 + 一只伸向她的手；机器退到右侧视觉带成为起源。
# 判定全部基于画布真实像素与真实视口几何，不看源码里有没有某个形状名称。
_CAT_LEGACY_ME_X = 176.0
_CAT_VIEW_MARGIN = 16.0
_CAT_HAND_MARGIN = 24.0


def _cat_frame(audit: dict[str, Any]) -> dict[str, float]:
    """审计结果 → 人物坐标系：身高 f、脚底线、中心线、画布尺寸与视口偏移。"""
    canvas = audit.get("canvas") or {}
    metrics = audit.get("metrics") or {}
    W = float(canvas.get("w") or 0)
    H = float(canvas.get("h") or 0)
    ground = float(metrics.get("groundY") or 0.72)
    cat_h = float(metrics.get("catH") or 0) or 0.48
    cat_x = float(metrics.get("catX") or 0) or 78.0
    return {
        "W": W,
        "H": H,
        "f": H * cat_h,
        "feet": H * ground,
        "cx": W - cat_x,
        "left": float(canvas.get("left") or 0),
    }


def _figure_of(audit: dict[str, Any]) -> dict[str, Any]:
    fig = (audit.get("metrics") or {}).get("figure")
    return fig if isinstance(fig, dict) else {}


def _box_of(raw: Any) -> tuple[float, float, float, float] | None:
    """把 {x0,y0,x1,y1} 读成四元组；缺字段或退化框返回 None。"""
    if not isinstance(raw, dict):
        return None
    try:
        box = (float(raw["x0"]), float(raw["y0"]), float(raw["x1"]), float(raw["y1"]))
    except (KeyError, TypeError, ValueError):
        return None
    return box if box[2] > box[0] and box[3] > box[1] else None


def _figure_box(audit: dict[str, Any]) -> tuple[float, float, float, float] | None:
    """人物轮廓的外接框（画布 CSS px）：由 METRICS.figure.box 回写，缺失时返回 None。"""
    return _box_of(_figure_of(audit).get("box"))


def _figure_char_box(audit: dict[str, Any]) -> tuple[float, float, float, float] | None:
    """只包住她身体（不含场景装饰）的轮廓框：由 METRICS.figure.char 回写。"""
    return _box_of(_figure_of(audit).get("char")) or _figure_box(audit)


def _link_box(audit: dict[str, Any]) -> tuple[float, float, float, float] | None:
    """连接符号的外接框：由 METRICS.link 回写。"""
    return _box_of((audit.get("metrics") or {}).get("link"))


def _cat_layout(audit: dict[str, Any]) -> dict[str, Any]:
    """把契约里的几何算成画布坐标矩形：人物轮廓框、她的身体框、连接符号框、机身框、视觉带。

    人物不再是一张贴图：`figure` 是整条矢量轮廓的外接框，`cat` 只包住她自己的身体，
    `link` 是替代“手”的连接符号（冷节点 + 暖节点 + 一段弧）。三者互不重叠，
    视觉带的“未归属墨迹”才能证明右侧带里没有第二个东西。
    """
    fr = _cat_frame(audit)
    W, feet, cx = fr["W"], fr["feet"], fr["cx"]
    metrics = audit.get("metrics") or {}
    fig = _figure_of(audit)
    server = metrics.get("server") or {}
    s_right = float(server.get("rightInset") or 0) or 150.0
    s_w = float(server.get("width") or 0) or 76.0
    s_h = float(server.get("height") or 0) or 0.30 * fr["H"]
    server_box = (W - s_right - s_w, feet - s_h, W - s_right, feet + 2)
    figure = _figure_box(audit)
    if figure is None:
        half = 0.27 * fr["f"]
        figure = (cx - half, feet - 1.06 * fr["f"], cx + half, feet)
    char = _figure_char_box(audit)
    if char is None:
        half = 0.20 * fr["f"]
        char = (cx - half, feet - fr["f"], cx + half, feet)
    link = _link_box(audit)
    if link is None:
        link = (char[0] - 0.5 * fr["f"], char[1], char[0] - 0.1 * fr["f"], char[1] + 0.2 * fr["f"])
    boxes = {"figure": figure, "cat": char, "link": link, "server": server_box}
    return {
        "frame": fr,
        "figure": fig,
        "image": figure,
        "char": char,
        "link": link,
        "boxes": boxes,
        "server": server_box,
        "band": (W - 300, fr["H"] * 0.12, W - 2, feet + 2),
        "exclude": [
            (figure[0] - 3.0, figure[1] - 3.0, figure[2] + 3.0, figure[3] + 3.0),
            (char[0] - 3.0, char[1] - 3.0, char[2] + 3.0, char[3] + 3.0),
            (link[0] - 3.0, link[1] - 3.0, link[2] + 3.0, link[3] + 3.0),
            server_box,
        ],
    }


def image_requests_problems(urls: Any) -> list[str]:
    """画面上不允许有任何图片请求：凯尔希是矢量路径，她不是被“贴”上去的位图。"""
    if urls is None:
        return []
    if not isinstance(urls, (list, tuple)):
        return [f"图片请求清单不可读={urls!r}"]
    bad = [str(u) for u in urls if str(u or "") and not str(u).startswith("data:")]
    return [f"出现图片请求={bad[:3]}（人物必须是矢量轮廓，画面不加载任何位图）"] if bad else []


def _sample_problems(samples: dict[str, dict[str, Any]], required: tuple[str, ...]) -> list[str]:
    """采样清单本身要成立：一个都不能缺，一个都不能报错（否则判据读到的是空气）。"""
    problems = [f"{label} 采样缺失（须真的采到）" for label in required if label not in samples]
    for label, audit in samples.items():
        if not audit:
            problems.append(f"{label} 采样为空")
        elif audit.get("error"):
            problems.append(f"{label} 采样失败={audit.get('error')}")
    return problems


def viewport_required_labels(cur_w: float, big_label: str = "1800px") -> tuple[str, ...]:
    """必须采到的视口样本：当前视口一个 + 1800 补充样本一个（当前视口就是 1800 时合一）。

    标签跟着真实视口走，不写死 1266：否则任何非 1266 的宽屏 narrative 都会因为
    “1266px 采样缺失”而假红，和画面好坏无关。
    """
    labels = [f"{int(cur_w)}px"]
    if big_label not in labels:
        labels.append(big_label)
    return tuple(labels)


_FIG_STAGE_MODE = {"02": "e0", "03": "e0", "04": "e2"}
# 阶段差异：02 是同一套 E0 路径的淡影，03 是同一套路径的实心站姿，04 换成 E2 路径。
_FIG_DIFF_MIN = {"02|03": 0.05, "03|04": 0.15}
# 02 是“数据正在成形”的淡影：她本人的 Path2D 填充只用 0.72 的不透明度，
# 03/04 是 0.96 的实心站姿。量的是绘制指令的 globalAlpha，不是像素 alpha：
# 天空、光晕与跨段叠加会把像素 alpha 一起抬满，像素法分不出淡影与实心。
_FIG_INK_SOLID = 0.9
_FIG_INK_LIGHT_MAX = 0.8
# 轮廓数据的最低规模：少于此就不可能是可辨认的人形。
_FIG_OUTLINE_MIN = 2000
_FIG_TONES_MIN = 4
_FIG_DETAILS_MIN = 1


def _sig_diff(a: dict[str, Any] | None, b: dict[str, Any] | None) -> float | None:
    """两张 16×16 实图签名的差异占比：显隐变化 + 同格颜色差 >90 都算不同。"""
    ca = (a or {}).get("cells") or []
    cb = (b or {}).get("cells") or []
    if not ca or len(ca) != len(cb):
        return None
    diff = 0
    for pa, pb in zip(ca, cb):
        aa, ab = int(pa[3]), int(pb[3])
        if (aa >= 80) != (ab >= 80):
            diff += 1
        elif aa >= 80 and ab >= 80:
            if abs(int(pa[0]) - int(pb[0])) + abs(int(pa[1]) - int(pb[1])) + abs(int(pa[2]) - int(pb[2])) > 90:
                diff += 1
    return round(diff / float(len(ca)), 4)


def figure_outline_verdict(
    stages: dict[str, dict[str, Any]],
    required: tuple[str, ...] = ("02", "03", "04"),
) -> tuple[bool, str, dict[str, Any]]:
    """人物是凯尔希的矢量轮廓：路径数据、按阶段换轮廓、逐段真实可见，且不加载任何位图。

    所有读数都来自浏览器：`window.BHKaltsitPaths` 的路径字符串与 Path2D 是否真的可用、
    `METRICS.figure` 回写的轮廓框与身体框、框内实心墨迹，以及 16×16 轮廓签名。
    02/03 共用 E0 路径（02 是淡影），04 换成 E2 路径——三段的签名必须各不相同。
    """
    problems: list[str] = _sample_problems(stages, required)
    rows: dict[str, Any] = {}
    diffs: dict[str, Any] = {}
    paths_seen: dict[str, Any] = {}
    for label in required:
        audit = stages.get(label) or {}
        if not audit or audit.get("error"):
            continue
        layout = _cat_layout(audit)
        fr = layout["frame"]
        fig = layout["figure"]
        figure = layout["image"]
        char = layout["char"]
        view_w = float((audit.get("view") or {}).get("w") or 0)
        view_h = float((audit.get("view") or {}).get("h") or 0)
        stats = (audit.get("boxes") or {}).get("figure") or {}
        char_stats = (audit.get("boxes") or {}).get("cat") or {}
        row: dict[str, Any] = {
            "mode": fig.get("mode"),
            "figure": [round(v, 1) for v in figure],
            "char": [round(v, 1) for v in char],
            "charH": fig.get("charH"),
            "meanA": char_stats.get("meanA"),
            "opaque": char_stats.get("opaque"),
            "inkAlpha": audit.get("inkAlpha"),
            "opaque_ratio": None if not char_stats.get("pixels") else round(
                int(char_stats.get("opaque") or 0) / float(char_stats["pixels"]), 3),
        }
        rows[label] = row
        if not fig:
            problems.append(f"{label} 缺少 METRICS.figure（矢量轮廓没有回写几何）")
            continue
        mode = str(fig.get("mode") or "")
        if mode != _FIG_STAGE_MODE[label]:
            problems.append(f"{label} 轮廓模式={mode or '空'}（须为 {_FIG_STAGE_MODE[label]}）")
        char_h = float(fig.get("charH") or 0)
        char_feet = float(fig.get("charFeet") or 0)
        char_top = float(fig.get("charTop") or 0)
        if not (0.30 * fr["H"] <= char_h <= 0.56 * fr["H"]):
            problems.append(
                f"{label} 人物身高={char_h:.0f}（须在画布高的 30%~56%，不能被缩成装饰小品）"
            )
        if abs(char_feet - fr["feet"]) > 3:
            problems.append(f"{label} 脚底={char_feet:.1f}（须站在地平线 {fr['feet']:.1f} 上）")
        if abs((char_feet - char_top) - char_h) > 3:
            problems.append(
                f"{label} 身体框高={char_feet - char_top:.1f} 与身高 {char_h:.1f} 不符"
                "（须±3px，轮廓框必须真的包住她）"
            )
        left = fr["left"]
        top = float((audit.get("canvas") or {}).get("top") or 0)
        spans = {
            "左": left + figure[0],
            "右": view_w - (left + figure[2]),
            "上": top + figure[1],
            "下": view_h - (top + figure[3]),
        }
        row["view_gaps"] = {k: round(v, 1) for k, v in spans.items()}
        for side, value in spans.items():
            if value < _CAT_VIEW_MARGIN:
                problems.append(
                    f"{label} 轮廓{side}侧距视口={value:.1f}px（须≥{_CAT_VIEW_MARGIN:.0f}，整个人要被看见）"
                )
        # 轮廓框：墨迹必须落在声明框内，并且填得够满（空框说明人没画出来）。
        opaque = int(char_stats.get("opaque") or 0)
        pixels = int(char_stats.get("pixels") or 0)
        if opaque < 4000:
            problems.append(f"{label} 身体框内实心像素={opaque}（须≥4000，人物真的画出来了）")
        if pixels and opaque < 0.15 * pixels:
            problems.append(
                f"{label} 身体框实心占比={opaque / pixels:.3f}（须≥0.15，轮廓没有被裁成一条）"
            )
        for name, box, bucket in (
            ("身体框", char, char_stats),
            ("轮廓框", figure, stats),
        ):
            if bucket.get("minX") is None:
                problems.append(f"{label} {name}内没有任何实心墨迹（人没画出来）")
                continue
            ink = (
                float(bucket["minX"]), float(bucket["minY"] or 0),
                float(bucket["maxX"]), float(bucket["maxY"] or 0),
            )
            row[f"{name}_ink"] = [round(v, 1) for v in ink]
            if (
                ink[0] < box[0] - 4 or ink[1] < box[1] - 4
                or ink[2] > box[2] + 4 or ink[3] > box[3] + 4
            ):
                problems.append(
                    f"{label} {name}={[round(v, 1) for v in box]} 装不下墨迹={[round(v, 1) for v in ink]}"
                    "（须±4px，回写的几何必须就是画出来的东西）"
                )
            # 描线有笔宽（1.1/f）与发梢的细尖，墨迹外接框会比路径外接框内收几个像素：
            # 容差按身高取 3%，仍然远小于“旧实图框/场景装饰框”的偏差。
            slack = max(6.0, 0.03 * char_h)
            if name == "身体框" and (
                abs(ink[0] - box[0]) > slack or abs(ink[2] - box[2]) > slack
                or abs(ink[1] - box[1]) > slack or abs(ink[3] - box[3]) > slack
            ):
                problems.append(
                    f"{label} 身体框={[round(v, 1) for v in box]} 与墨迹={[round(v, 1) for v in ink]} 不符"
                    f"（须±{slack:.0f}px，身体框只包住她本人，不含场景装饰）"
                )
            if name == "轮廓框":
                fill_w = (ink[2] - ink[0]) / max(1.0, box[2] - box[0])
                fill_h = (ink[3] - ink[1]) / max(1.0, box[3] - box[1])
                row["ink_fill"] = (round(fill_w, 3), round(fill_h, 3))
                if fill_w < 0.55 or fill_h < 0.75:
                    problems.append(
                        f"{label} 轮廓框内墨迹填充={row['ink_fill']}（须宽≥0.55 且高≥0.75，"
                        "框里不能只有一个角"
                    )
    # 路径数据：没有位图，只有 window.BHKaltsitPaths 里的轮廓字符串与 Path2D。
    for label in required:
        audit = stages.get(label) or {}
        if not audit or audit.get("error"):
            continue
        mode = _FIG_STAGE_MODE[label]
        block = (audit.get("paths") or {}).get(mode) if isinstance(audit.get("paths"), dict) else None
        paths_seen[label] = block
        if not block:
            problems.append(f"{label} 缺少 {mode} 轮廓路径数据（window.BHKaltsitPaths.{mode}）")
            continue
        if int(block.get("outlineLen") or 0) < _FIG_OUTLINE_MIN:
            problems.append(
                f"{label} {mode} 轮廓字符串长度={block.get('outlineLen')}（须≥{_FIG_OUTLINE_MIN}）"
            )
        if int(block.get("outlinePoints") or 0) < 100:
            problems.append(
                f"{label} {mode} 轮廓点数={block.get('outlinePoints')}（须≥100，太粗就不是轮廓）"
            )
        if not block.get("outlinePath2D"):
            problems.append(f"{label} {mode} 轮廓无法被 Path2D 解析（浏览器画不出来）")
        if int(block.get("tones") or 0) < _FIG_TONES_MIN:
            problems.append(
                f"{label} {mode} 色阶层={block.get('tones')}（须≥{_FIG_TONES_MIN}，只有外框没有明暗）"
            )
        if int(block.get("details") or 0) < _FIG_DETAILS_MIN:
            problems.append(
                f"{label} {mode} 细节线={block.get('details')}（须≥{_FIG_DETAILS_MIN}，五官/折线不能全靠猜）"
            )
        if not isinstance(block.get("char"), dict) or not isinstance(block.get("scene"), dict):
            problems.append(f"{label} {mode} 缺少 char/scene 比例框（无法换算身高与站位）")
    # 请求清单：一个人物位图都不许有。
    requests: list[str] = []
    for label in required:
        audit = stages.get(label) or {}
        if not audit or audit.get("error"):
            continue
        requests.extend(str(u) for u in (audit.get("requests") or []))
    problems.extend(image_requests_problems(requests))
    # 逐段签名差异：02/03 同一套 E0 路径的淡影与实心，03/04 换成 E2 路径。
    for pair, minimum in _FIG_DIFF_MIN.items():
        left_label, right_label = pair.split("|")
        value = _sig_diff((stages.get(left_label) or {}).get("sig"),
                          (stages.get(right_label) or {}).get("sig"))
        diffs[pair] = value
        if value is None:
            problems.append(f"{left_label}/{right_label} 轮廓签名不可比（缺采样）")
        elif value < minimum:
            problems.append(
                f"{left_label}/{right_label} 轮廓签名差异={value}（须≥{minimum}，两个阶段必须看得出不同）"
            )
    # 02 是“数据正在成形”的淡影：她本人的填充不透明度必须明显低于 03/04 的实心站姿。
    ink_02 = rows.get("02", {}).get("inkAlpha")
    ink_03 = rows.get("03", {}).get("inkAlpha")
    ink_04 = rows.get("04", {}).get("inkAlpha")
    ink_ratio = None
    if ink_02 is None or ink_03 is None or ink_04 is None:
        problems.append("02/03/04 轮廓绘制不透明度不可读（无法证明 02 更轻）")
    else:
        for label, value in (("03", ink_03), ("04", ink_04)):
            if float(value) < _FIG_INK_SOLID:
                problems.append(
                    f"{label} 轮廓绘制不透明度={value}（须≥{_FIG_INK_SOLID}，成形的人必须是实心墨）"
                )
        if float(ink_03) < _FIG_INK_SOLID:
            pass
        elif float(ink_02) / float(ink_03) > _FIG_INK_LIGHT_MAX:
            ink_ratio = round(float(ink_02) / float(ink_03), 3)
            problems.append(
                f"02 轮廓绘制不透明度={ink_02} 占 03 的 {ink_03} 的 {ink_ratio}"
                f"（须≤{_FIG_INK_LIGHT_MAX:.2f}×，02 是还没成形的人）"
            )
        else:
            ink_ratio = round(float(ink_02) / float(ink_03), 3)
    ok = not problems
    text = (
        f"阶段轮廓={rows}；签名差异={diffs}（{_FIG_DIFF_MIN}）；轮廓不透明度={ink_02}/{ink_03}/{ink_04}"
        f"（02 须≤{_FIG_INK_LIGHT_MAX:.2f}×03 且 03/04 ≥{_FIG_INK_SOLID}，比值={ink_ratio}）"
        f"；路径={ {k: (v or {}).get('outlinePoints') for k, v in paths_seen.items()} } 点"
        f"；图片请求={len(requests)} 条（须为 0）；问题={problems or '无'}"
    )
    return ok, text, {"rows": rows, "diffs": diffs, "paths": paths_seen, "problems": problems}


def link_clearance_verdict(
    samples: dict[str, dict[str, Any]],
    required: tuple[str, ...],
    min_gap: float = 6.0,
    max_gap: float = 140.0,
) -> tuple[bool, str, dict[str, Any]]:
    """连接符号独立成件：整段弧落在视口内、不压在她身上、不从机器身上穿过。

    读数全部来自像素与回写的几何：符号框四边距视口 ≥16px；符号墨迹最右缘与她身体墨迹
    最左缘之间必须留出净距；符号下沿必须高过机身上沿（弧不穿过机器）。
    """
    problems: list[str] = _sample_problems(samples, required)
    rows: dict[str, Any] = {}
    for label, audit in samples.items():
        if not audit or audit.get("error"):
            continue
        layout = _cat_layout(audit)
        fr = layout["frame"]
        link = layout["link"]
        char = layout["char"]
        boxes = audit.get("boxes") or {}
        stats = boxes.get("link") or {}
        char_stats = boxes.get("cat") or {}
        view_w = float((audit.get("view") or {}).get("w") or 0)
        view_h = float((audit.get("view") or {}).get("h") or 0)
        canvas_top = float((audit.get("canvas") or {}).get("top") or 0)
        gaps = {
            "左": fr["left"] + link[0],
            "右": view_w - (fr["left"] + link[2]),
            "上": canvas_top + link[1],
            "下": view_h - (canvas_top + link[3]),
        }
        dim = int(stats.get("dim") or 0)
        opaque = int(stats.get("opaque") or 0)
        link_max = stats.get("maxX")
        char_min = char_stats.get("minX")
        gap = None
        if link_max is not None and char_min is not None:
            gap = round(float(char_min) - float(link_max), 1)
        machine_top = layout["server"][1]
        link_bottom = stats.get("maxY")
        rows[label] = {
            "link": [round(v, 1) for v in link],
            "gaps": {k: round(v, 1) for k, v in gaps.items()},
            "dim": dim, "opaque": opaque, "gap_to_body": gap,
            "link_bottom": link_bottom, "machine_top": round(machine_top, 1),
        }
        for side, value in gaps.items():
            if value < _CAT_VIEW_MARGIN:
                problems.append(
                    f"{label} 连接符号{side}侧距视口={value:.1f}px（须≥{_CAT_VIEW_MARGIN:.0f}，符号要整段可见）"
                )
        if dim < 300:
            problems.append(f"{label} 连接符号墨迹={dim}（须≥300，弧必须真的画出来）")
        if gap is None:
            problems.append(f"{label} 净距无法测量（符号或身体没有实心墨迹）")
        elif gap < min_gap:
            problems.append(
                f"{label} 符号右缘 canvas x={link_max} 与她身体左缘 x={char_min} 的净距={gap}px"
                f"（须≥{min_gap:.0f}px，符号不能压在她身上）"
            )
        elif gap > max_gap:
            problems.append(f"{label} 净距={gap}px（须≤{max_gap:.0f}px，符号不能离她太远）")
        if link_bottom is not None and float(link_bottom) > machine_top - 4:
            problems.append(
                f"{label} 符号下沿 canvas y={link_bottom}（须高过机身上沿 {machine_top:.0f}，弧不能穿过机器）"
            )
    return (not problems), (
        f"连接符号= { {k: (v['gap_to_body'], v['dim'], v['gaps']) for k, v in rows.items()} }"
        f"（净距(dim, 视口四边)；须 {min_gap:.0f}~{max_gap:.0f}px）；问题={problems or '无'}"
    ), {"rows": rows, "problems": problems}


def cat_viewport_verdict(
    samples: dict[str, dict[str, Any]],
    required: tuple[str, ...],
) -> tuple[bool, str, dict[str, Any]]:
    """凯尔希整个人完整落在真实视口内：轮廓盒四边都留 ≥16px，盒内墨迹铺满整条轮廓。

    画布比视口宽 48px 且左上角偏移 -24px：净距必须按 `canvas.left + 盒边` 换算回视口，
    直接用画布宽度会凭空多算 24px（这正是旧构图被裁却仍能“通过”的原因）。
    """
    parts: dict[str, Any] = {}
    problems: list[str] = _sample_problems(samples, required)
    for label, audit in samples.items():
        if not audit or audit.get("error"):
            continue
        layout = _cat_layout(audit)
        fr = layout["frame"]
        image = layout["image"]
        fig = layout["figure"]
        view_w = float((audit.get("view") or {}).get("w") or 0)
        view_h = float((audit.get("view") or {}).get("h") or 0)
        canvas_top = float((audit.get("canvas") or {}).get("top") or 0)
        stats = (audit.get("boxes") or {}).get("figure") or {}
        mode = str(fig.get("mode") or "")
        if mode not in ("e0", "e2"):
            problems.append(f"{label} 轮廓模式={mode or '空'}（须为 e0/e2）")
        gaps = {
            "左": fr["left"] + image[0],
            "右": view_w - (fr["left"] + image[2]),
            "上": canvas_top + image[1],
            "下": view_h - (canvas_top + image[3]),
        }
        for side, value in gaps.items():
            if value < _CAT_VIEW_MARGIN:
                problems.append(
                    f"{label} 轮廓{side}侧距视口={value:.1f}px（须≥{_CAT_VIEW_MARGIN:.0f}，整个人要被看见）"
                )
        opaque = int(stats.get("opaque") or 0)
        pixels = int(stats.get("pixels") or 0)
        if opaque < 4000:
            problems.append(f"{label} 轮廓盒内实心像素={opaque}（须≥4000，人物真的画出来了）")
        if pixels and opaque < 0.15 * pixels:
            problems.append(
                f"{label} 轮廓盒实心占比={opaque / pixels:.3f}（须≥0.15，轮廓没有被裁成一条）"
            )
        if stats.get("minX") is None:
            problems.append(f"{label} 轮廓盒内没有任何实心墨迹")
        else:
            ink = (
                float(stats["minX"]), float(stats["minY"] or 0),
                float(stats["maxX"]), float(stats["maxY"] or 0),
            )
            if (
                ink[0] < image[0] - 4 or ink[1] < image[1] - 4
                or ink[2] > image[2] + 4 or ink[3] > image[3] + 4
            ):
                problems.append(
                    f"{label} 轮廓盒={[round(v, 1) for v in image]} 装不下墨迹={[round(v, 1) for v in ink]}"
                    "（须±4px，回写的框必须真的包住画出来的轮廓）"
                )
            fill_w = (ink[2] - ink[0]) / max(1.0, image[2] - image[0])
            fill_h = (ink[3] - ink[1]) / max(1.0, image[3] - image[1])
            parts.setdefault(label, {})["ink_fill"] = (round(fill_w, 3), round(fill_h, 3))
            if fill_w < 0.55 or fill_h < 0.75:
                problems.append(
                    f"{label} 轮廓框内墨迹填充={(round(fill_w, 3), round(fill_h, 3))}"
                    "（须宽≥0.55 且高≥0.75，框里不能只有一个角）"
                )
        if fr["left"] > -12 or fr["W"] - view_w < 12:
            problems.append(
                f"{label} 画布偏移={fr['left']} 画布宽-视口宽={fr['W'] - view_w:.0f}"
                "（须保持 -24/+48，否则净距换算失效）"
            )
        parts[label] = {"gaps": {k: round(v, 1) for k, v in gaps.items()},
                        "opaque": opaque, "pixels": pixels, "mode": mode}
    ok = not problems and all(label in parts for label in required)
    text = (
        f"视口样本={list(samples)}（须含 {list(required)}）；轮廓盒到视口四边净距={ {k: v['gaps'] for k, v in parts.items()} }"
        f"；实心像素={ {k: v['opaque'] for k, v in parts.items()} }"
        f"；问题={problems or '无'}"
    )
    return ok, text, {"parts": parts, "problems": problems}


def server_band_verdict(samples: dict[str, dict[str, Any]]) -> tuple[bool, str, dict[str, Any]]:
    """机器活在右侧视觉带：01 完整、02 缩小，且机身整块落在卡片右缘之外（不被字卡压住）。"""
    problems: list[str] = []
    rows: dict[str, Any] = {}
    for label, audit in samples.items():
        if not audit or audit.get("error"):
            problems.append(f"{label} 采样失败")
            continue
        layout = _cat_layout(audit)
        fr = layout["frame"]
        stats = (audit.get("boxes") or {}).get("server") or {}
        solid = int(stats.get("solid") or 0)
        opaque = int(stats.get("opaque") or 0)
        min_x = stats.get("minX")
        max_x = stats.get("maxX")
        card_right = float(audit.get("cardRight") or 0)
        view_w = float((audit.get("view") or {}).get("w") or 0)
        rows[label] = {
            "solid": solid, "opaque": opaque,
            "canvas_left_edge": min_x, "canvas_right_edge": max_x,
            "viewport_left_edge": None if min_x is None else round(fr["left"] + float(min_x), 1),
            "card_right": card_right,
            "pixels": int(stats.get("pixels") or 0),
        }
        if solid < 400:
            problems.append(f"{label} 机身墨迹={solid}（须≥400，机身真的画出来了）")
        if min_x is None:
            problems.append(f"{label} 机身没有任何实心像素")
            continue
        if fr["left"] + float(min_x) < card_right + 4:
            problems.append(
                f"{label} 机身左缘视口 x={fr['left'] + float(min_x):.1f} 未越过卡片右缘={card_right}"
                "（须在卡片之外，否则被字卡遮挡）"
            )
        if float(max_x) > fr["W"] - 24:
            problems.append(f"{label} 机身右缘 canvas x={max_x}（须≤{fr['W'] - 24:.0f}，不得伸进画布溢出条）")
        if float(min_x) < fr["W"] - 300:
            problems.append(f"{label} 机身左缘 canvas x={min_x}（须≥{fr['W'] - 300:.0f}，留在右侧视觉带）")
        del view_w
    if "status" in rows and "session" in rows:
        full, small = rows["status"], rows["session"]
        if not (int(full.get("solid") or 0) > int(small.get("solid") or 0) * 1.4):
            problems.append(
                f"01 机身墨迹={full.get('solid')} 未明显大于 02 的 {small.get('solid')}"
                "（02 须缩小，让位给猫娘）"
            )
    ok = not problems
    return ok, (
        f"机身={ {k: (v['solid'], v['opaque'], v['viewport_left_edge'], v['card_right']) for k, v in rows.items()} }"
        f"（solid/opaque/视口左缘/卡片右缘）；问题={problems or '无'}"
    ), {"rows": rows, "problems": problems}


def companion_link_verdict(
    samples: dict[str, dict[str, Any]],
    required: tuple[str, ...] = ("on03", "off03", "on04", "off04", "band02"),
) -> tuple[bool, str, dict[str, Any]]:
    """陪伴只剩“凯尔希 + 一个连接符号”：符号随陪伴事实出现，02 段绝不出现。

    符号是冷节点 + 暖节点 + 一段弧，像素上表现为框内一批半透明墨迹（dim）与两点全实墨（opaque）。
    没有陪伴事实时框内 opaque 必须归零；02 段人物还没成形，同样不许有符号。
    """
    problems: list[str] = _sample_problems(samples, required)
    ink: dict[str, Any] = {}
    residual: dict[str, Any] = {}
    for label, audit in samples.items():
        if not audit or audit.get("error"):
            continue
        stats = (audit.get("boxes") or {}).get("link") or {}
        opaque = int(stats.get("opaque") or 0)
        dim = int(stats.get("dim") or 0)
        ink[label] = (opaque, dim)
        band = audit.get("band") or {}
        residual[label] = (band.get("outside"), band.get("ratio"))
        if label.startswith("on"):
            if opaque < 60:
                problems.append(
                    f"{label} 连接符号全实墨={opaque}（须≥60，两个节点要真的点亮）"
                )
            if opaque > 2200:
                problems.append(
                    f"{label} 连接符号全实墨={opaque}（须≤2200，符号只是两点一弧，不能糊成第二个人）"
                )
            if dim < 800:
                problems.append(f"{label} 连接符号墨迹={dim}（须≥800，弧要连起来）")
        if label.startswith("off") and opaque > 20:
            problems.append(f"{label} 连接符号全实墨={opaque}（须≤20，无陪伴事实时不画符号）")
        if label.startswith("band") and opaque > 20:
            problems.append(
                f"{label} 连接符号全实墨={opaque}（须≤20，02 段人物还没成形，符号不该出现）"
            )
        if int(band.get("opaque") or 0) < 800:
            problems.append(f"{label} 视觉带实心墨迹={band.get('opaque')}（须≥800，凯尔希真的在带内）")
        if float(band.get("ratio") or 0) > 0.02:
            problems.append(
                f"{label} 视觉带未归属墨迹={band.get('outside')} 占比={band.get('ratio')}"
                "（须≤2%，多出来的墨迹就是第二个东西）"
            )
    ok = not problems and any(label.startswith("on") for label in ink)
    return ok, (
        f"连接符号（全实墨, 墨迹）={ink}（on 段须 60~2200 且墨迹≥800，off/band 段全实墨须≤20）"
        f"；视觉带未归属=（像素, 占比）{residual}（须≤2%）；问题={problems or '无'}"
    ), {"ink": ink, "residual": residual, "problems": problems}


_SHAPE_FRACTIONS = {
    # 与 scripts/trace_kaltsit.py 的元数据一致：char 只包住她本人，scene 是整条轮廓的外接框。
    "e0": {
        "char": (-0.148, -1.0, 0.148, 0.0),
        "scene": (-0.2116, -1.0085, 0.2001, 0.0838),
    },
    "e2": {
        "char": (-0.2517, -1.0, 0.2517, 0.0),
        "scene": (-0.2622, -1.0374, 0.2622, 0.0208),
    },
}
_FAKE_PATH_POINTS = {"e0": 152, "e2": 244}


def _fake_stage_audit(
    stage: str,
    *,
    view: tuple[float, float] = (1266.0, 803.0),
    with_link: bool = True,
) -> dict[str, Any]:
    """造一份几何/签名/路径都合法的审计读数（1266×803 或 1800×1125），只用来给判据做负控。"""
    view_w, view_h = view
    W = view_w + 48.0
    H = view_h + 48.0
    feet = H * 0.72
    f = H * 0.44
    cat_x = max(150.0, 0.125 * H + 40.0)
    cx = W - cat_x
    scale = {"02": 0.955, "03": 1.0, "04": 1.0}[stage]
    mode = _FIG_STAGE_MODE[stage]
    shape = _SHAPE_FRACTIONS[mode]
    char_h = f * scale
    ch = shape["char"]
    sc = shape["scene"]
    char_box = {
        "x0": round(cx + ch[0] * char_h, 1),
        "y0": round(feet + ch[1] * char_h, 1),
        "x1": round(cx + ch[2] * char_h, 1),
        "y1": round(feet + ch[3] * char_h, 1),
    }
    figure_box = {
        "x0": round(cx + sc[0] * char_h, 1),
        "y0": round(feet + sc[1] * char_h, 1),
        "x1": round(cx + sc[2] * char_h, 1),
        "y1": round(feet + sc[3] * char_h, 1),
    }
    cool = (char_box["x0"] - 0.42 * char_h, feet - 1.0 * char_h)
    warm = (char_box["x0"] - 0.06 * char_h, feet - 0.86 * char_h)
    link_box = {
        "x0": round(cool[0] - 0.055 * char_h, 1),
        "y0": round(min(cool[1], warm[1]) - 0.12 * char_h, 1),
        "x1": round(warm[0] + 0.045 * char_h, 1),
        "y1": round(max(cool[1], warm[1]) + 0.06 * char_h, 1),
        "w": round(warm[0] + 0.045 * char_h - (cool[0] - 0.055 * char_h), 2),
        "h": round(max(cool[1], warm[1]) + 0.06 * char_h - (min(cool[1], warm[1]) - 0.12 * char_h), 2),
        "coolX": round(cool[0], 2), "coolY": round(cool[1], 2),
        "warmX": round(warm[0], 2), "warmY": round(warm[1], 2),
    }
    char_stats = {
        "pixels": int((char_box["x1"] - char_box["x0"]) * (char_box["y1"] - char_box["y0"])),
        "dim": 22000, "solid": 20000, "opaque": 19000,
        "meanA": {"02": 0.45, "03": 0.61, "04": 0.71}[stage],
        "minX": round(char_box["x0"] + 1.0, 1), "maxX": round(char_box["x1"] - 1.0, 1),
        "minY": round(char_box["y0"] + 1.0, 1), "maxY": round(char_box["y1"] - 1.0, 1),
    }
    figure_stats = {
        "pixels": int((figure_box["x1"] - figure_box["x0"]) * (figure_box["y1"] - figure_box["y0"])),
        "dim": 30000, "solid": 26000, "opaque": 24000,
        "meanA": char_stats["meanA"],
        "minX": round(figure_box["x0"] + 0.01 * char_h, 1),
        "maxX": round(figure_box["x1"] - 0.01 * char_h, 1),
        "minY": round(figure_box["y0"] + 0.05 * char_h, 1),
        "maxY": round(figure_box["y1"] - 0.09 * char_h, 1),
    }
    on = bool(with_link) and stage in ("03", "04")
    link_stats = (
        {
            "pixels": int((link_box["x1"] - link_box["x0"]) * (link_box["y1"] - link_box["y0"])),
            "dim": 2558, "solid": 900, "opaque": 380, "meanA": 0.24,
            "minX": round(link_box["x0"] + 0.03 * char_h, 1), "maxX": round(warm[0], 1),
            "minY": round(cool[1], 1), "maxY": round(warm[1], 1),
        }
        if on
        else {
            "pixels": int((link_box["x1"] - link_box["x0"]) * (link_box["y1"] - link_box["y0"])),
            "dim": 0, "solid": 0, "opaque": 0, "meanA": 0.0,
            "minX": None, "maxX": None, "minY": None, "maxY": None,
        }
    )
    masks = {
        # 02 是同一套 E0 路径的淡影：比 03 更窄更浅；04 换成 E2 的整条轮廓。
        "02": lambda r, c: 3 <= r <= 12 and 6 <= c <= 9,
        "03": lambda r, c: 2 <= r <= 13 and 5 <= c <= 10,
        "04": lambda r, c: 1 <= r <= 14 and 3 <= c <= 12,
    }
    cells = []
    mask = masks[stage]
    for row in range(16):
        for col in range(16):
            on_cell = mask(row, col)
            cells.append([30, 40, 50, 255] if on_cell else [0, 0, 0, 0])
    server = {"rightInset": 234.0, "width": 58.0, "height": H * 0.3}
    return {
        "origin": "http://127.0.0.1:8300",
        "canvas": {"w": W, "h": H, "left": -24.0, "top": -24.0},
        "view": {"w": view_w, "h": view_h},
        "cardRight": 984.0,
        "metrics": {
            "groundY": 0.72, "catX": round(cat_x, 1), "catH": 0.44, "chest": 0.62,
            "server": server,
            "figure": {
                "mode": mode, "scale": scale,
                "charH": round(char_h, 1),
                "charTop": char_box["y0"],
                "charFeet": round(feet, 1),
                "bodyHalf": round(0.148 * char_h, 1),
                "box": figure_box,
                "char": char_box,
            },
            "link": link_box,
        },
        "paths": {
            mode: {
                "outlineLen": 19521 if mode == "e0" else 37730,
                "outlinePoints": _FAKE_PATH_POINTS[mode],
                "outlinePath2D": True,
                "tones": 6,
                "details": 12,
                "char": dict(zip(("left", "top", "right", "bottom"), ch)),
                "scene": dict(zip(("left", "top", "right", "bottom"), sc)),
            }
        },
        "requests": [],
        "boxes": {
            "figure": figure_stats,
            "cat": char_stats,
            "link": link_stats,
            "server": {"opaque": 3000, "solid": 3200, "minX": round(W - 292.0, 1), "maxX": round(W - 234.0, 1)},
        },
        "band": {"opaque": 5000, "outside": 0, "ratio": 0.0},
        "sig": {"cols": 16, "rows": 16, "cells": cells},
        # 02 是 0.72 的淡影、03/04 是 0.96 的实心站姿（drawFigure 的 globalAlpha）
        "inkAlpha": {"02": 0.69, "03": 0.96, "04": 0.96}[stage],
        "scene": "config" if stage == "04" else ("memory" if stage == "03" else "session"),
        "level": 7,
    }


def _fake_stages(
    view: tuple[float, float] = (1266.0, 803.0), *, with_link: bool = True
) -> dict[str, dict[str, Any]]:
    return {stage: _fake_stage_audit(stage, view=view, with_link=with_link)
            for stage in ("02", "03", "04")}


def t4a_rule_controls() -> tuple[bool, str, dict[str, Any]]:
    """Task 4A 各条判据的负控：用合成输入证明它们真的会否掉坏的轮廓/几何（不是永远为真的伪测试）。

    只测判据本身，不碰画布：缺路径数据、外链图片、两段同一签名、02 不够轻、人物过小、
    身体框装不下墨迹、符号压身、符号穿机、视口裁剪、缺 1800 样本、02 段出现符号。
    """
    checks: dict[str, bool] = {}
    notes: list[str] = []

    good = _fake_stages()
    ok_fig, text_fig, _ = figure_outline_verdict(good)
    checks["合法轮廓读数通过"] = ok_fig
    notes.append(f"正样本={text_fig}")

    no_paths = _fake_stages()
    no_paths["03"]["paths"] = {}
    checks["缺轮廓路径数据被否掉"] = not figure_outline_verdict(no_paths)[0]

    weak_paths = _fake_stages()
    weak_paths["04"]["paths"]["e2"]["tones"] = 2
    checks["色阶不足被否掉"] = not figure_outline_verdict(weak_paths)[0]

    bad_p2d = _fake_stages()
    bad_p2d["03"]["paths"]["e0"]["outlinePath2D"] = False
    checks["Path2D 不可解析被否掉"] = not figure_outline_verdict(bad_p2d)[0]

    foreign = _fake_stages()
    foreign["04"]["requests"] = ["https://example.com/kaltsit-e2.webp"]
    checks["外链图片被否掉"] = not figure_outline_verdict(foreign)[0]

    same_sig = _fake_stages()
    same_sig["04"]["sig"] = same_sig["03"]["sig"]
    checks["03/04 同一签名被否掉"] = not figure_outline_verdict(same_sig)[0]

    heavy_02 = _fake_stages()
    heavy_02["02"]["inkAlpha"] = heavy_02["03"]["inkAlpha"]
    checks["02 不够轻被否掉"] = not figure_outline_verdict(heavy_02)[0]

    faint_03 = _fake_stages()
    faint_03["03"]["inkAlpha"] = 0.6
    checks["03 站姿不够实被否掉"] = not figure_outline_verdict(faint_03)[0]

    tiny = _fake_stages()
    for stage in tiny.values():
        fig = stage["metrics"]["figure"]
        fig["charH"] = stage["canvas"]["h"] * 0.2
    checks["人物过小被否掉"] = not figure_outline_verdict(tiny)[0]

    spill = _fake_stages()
    spill["04"]["boxes"]["cat"]["minX"] = spill["04"]["metrics"]["figure"]["char"]["x0"] - 40.0
    checks["身体框装不下墨迹被否掉"] = not figure_outline_verdict(spill)[0]

    on_link = {"1266px": good["04"], "1800px": _fake_stage_audit("04", view=(1800.0, 1125.0))}
    ok_clear, text_clear, _ = link_clearance_verdict(on_link, required=())
    checks["连接符号净距合格即被接受"] = ok_clear
    notes.append(f"净距={text_clear}")

    pressed = {"1266px": _fake_stage_audit("04")}
    pressed["1266px"]["boxes"]["link"]["maxX"] = pressed["1266px"]["boxes"]["cat"]["minX"]
    checks["符号压在她身上被否掉"] = not link_clearance_verdict(pressed, required=())[0]

    through = {"1266px": _fake_stage_audit("04")}
    through["1266px"]["boxes"]["link"]["maxY"] = through["1266px"]["boxes"]["link"]["maxY"] + 400.0
    checks["符号穿过机器被否掉"] = not link_clearance_verdict(through, required=())[0]

    offscreen = {"1266px": _fake_stage_audit("04")}
    offscreen["1266px"]["boxes"]["link"]["maxX"] = offscreen["1266px"]["view"]["w"] + 60.0
    checks["符号越出视口被否掉"] = not link_clearance_verdict(offscreen, required=())[0]

    missing_problems = _sample_problems({"1266px": good["04"]}, ("1266px", "1800px"))
    error_problems = _sample_problems({"1266px": good["04"], "1800px": {"error": "采不到"}},
                                      ("1266px", "1800px"))
    ok_missing = cat_viewport_verdict({"1266px": good["04"]}, required=("1266px", "1800px"))[0]
    checks["缺 1800 样本被否掉"] = bool(missing_problems) and not ok_missing
    checks["1800 采样异常被否掉"] = bool(error_problems)
    notes.append(f"缺样本={missing_problems}；异常={error_problems}")

    clipped = _fake_stages()
    for stage in clipped.values():
        stage["metrics"]["figure"]["box"]["x1"] = stage["view"]["w"] + 40.0
    checks["轮廓越出视口被否掉"] = not cat_viewport_verdict(
        {"1266px": clipped["04"]}, required=("1266px",))[0]

    ok_1440 = link_clearance_verdict(
        {"1440px": _fake_stage_audit("03", view=(1440.0, 900.0)),
         "1800px": _fake_stage_audit("03", view=(1800.0, 1125.0))},
        required=viewport_required_labels(1440))
    bad_1440 = link_clearance_verdict(
        {"1440px": _fake_stage_audit("03", view=(1440.0, 900.0))},
        required=viewport_required_labels(1440))
    merged = viewport_required_labels(1800)
    checks["1440 宽屏样本齐全即通过"] = ok_1440[0]
    checks["1440 缺 1800 补充样本被否掉"] = not bad_1440[0]
    checks["当前视口就是 1800 时标签合一"] = merged == ("1800px",)

    companion_clean, text_clean, _ = companion_link_verdict({
        "on03": good["03"], "off03": _fake_stages(with_link=False)["03"],
        "on04": good["04"], "off04": _fake_stages(with_link=False)["04"],
        "band02": _fake_stages(with_link=False)["02"],
    })
    dirty_02 = _fake_stages(with_link=False)["02"]
    dirty_02["boxes"]["link"] = {"opaque": 40, "dim": 300, "minX": 1230.0, "maxX": 1260.0,
                                 "minY": 400.0, "maxY": 430.0}
    ok_02_dirty, text_02_dirty, _ = companion_link_verdict({
        "on03": good["03"], "off03": _fake_stages(with_link=False)["03"],
        "on04": good["04"], "off04": _fake_stages(with_link=False)["04"],
        "band02": dirty_02,
    })
    checks["02 段符号 0 墨迹通过"] = companion_clean
    checks["02 段符号 40 墨迹被否掉"] = not ok_02_dirty
    notes.append(f"02 干净={text_clean}")
    notes.append(f"02 脏={text_02_dirty}")

    ok = all(checks.values())
    return ok, f"负控={checks}；" + "；".join(notes), {"checks": checks}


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
            "六层状态均有直白层级与事实说明",
            "旧私设预留框已移除",
            "切页同步叙事 page",
            "13 屏宽屏视觉带",
            "窄屏不为人物压缩正文",
            "四段世界长卷构图可区分",
            "段内真实事实可见性",
            "绘制指标由 BHStoryArt.METRICS 单一来源提供",
            "宽窄按视口而非画布判定（1052–1100 边界）",
            "窄屏不绘制人物局部",
            "背景世界轴跨组持续位移",
            "背景多层视差速度不同",
            "时间沉淀镜头分阶段且终态清理",
            "时间汇聚线随包络归零（status→session）",
            "时间层落笔断言具备鉴别力（layer 负控）",
            "人物叠影断言具备鉴别力（ghost 负控）",
            "减少动态跳过时间沉淀",
            "同组边缘动作不改主体与摄影机",
            "13 小栏目边缘终态可区分",
            "边缘动作一次结束且稳定",
            "减少动态直接显示边缘终态",
            "13 页真实切页边缘落墨可区分",
            "边缘带与人物头顶净距≥8px",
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
            "首屏新闻条初始文案",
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
            "轮播中被判失败后文案保持",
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

    # ---- 页面契约 + 世界视觉带：一次遍历 13 屏，同时取页键与面板右缘 ----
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
            f"13 屏 getState().page 与页键不一致={page_errors}"
            f" 全部=[{[(key, row.get('page')) for key, row in band_rows]}]",
        )
        if not gate_narrow or inner_w < gate_narrow:
            env.reporter.skip(
                "narrative",
                "13 屏宽屏视觉带",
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
                "13 屏宽屏视觉带",
                not band_errors,
                f"innerWidth={inner_w} 库内人物事实={human} 越界={band_errors}"
                f" 右缘/宽度={[(key, row.get('right'), row.get('width'), row.get('marginRight')) for key, row in band_rows]}",
            )
        if not gate_narrow or inner_w >= gate_narrow:
            env.reporter.skip(
                "narrative",
                "窄屏不为人物压缩正文",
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
                "窄屏不为人物压缩正文",
                not narrow_errors,
                f"innerWidth={inner_w} 仍套用视觉带的屏={narrow_errors}"
                f" 右边距={[(key, row.get('marginRight')) for key, row in band_rows]}",
            )
    except (FixtureError, UiCheckError) as exc:
        env.reporter.add("narrative", "切页同步叙事 page", False, str(exc))
        env.reporter.add("narrative", "13 屏宽屏视觉带", False, str(exc))
        env.reporter.add("narrative", "窄屏不为人物压缩正文", False, str(exc))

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

    # ---- 运行时 reduced-motion：停止/启动画布循环，而不是只读一次常量 ----
    initial_reduced = bool(await page.evaluate(_JS_REDUCED))
    try:
        await page.set_reduced_motion(False)
        await asyncio.sleep(0.2)
        moving_a = await page.canvas_signature()
        await asyncio.sleep(0.35)
        moving_b = await page.canvas_signature()
        env.reporter.add(
            "narrative",
            "动态偏好开启时画布持续绘制",
            moving_a is not None and moving_a != moving_b,
            f"签名 {moving_a} → {moving_b}（期望不同）",
        )

        await page.set_reduced_motion(True)
        await asyncio.sleep(0.2)
        frozen_a = await page.canvas_signature()
        await asyncio.sleep(0.5)
        frozen_b = await page.canvas_signature()
        env.reporter.add(
            "narrative",
            "运行时切换减少动态立即停止画布",
            frozen_a is not None and frozen_a == frozen_b,
            f"签名 {frozen_a} → {frozen_b}（期望相同）",
        )

        await page.set_reduced_motion(False)
        await asyncio.sleep(0.2)
        resumed_a = await page.canvas_signature()
        await asyncio.sleep(0.35)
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

    # ---- 六层世界：同一组真实事实必须同时改变构图和直白说明 ----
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
                  const state = window.BHStory.getState();
                  return {
                    level: state.level,
                    stage: (document.getElementById('storyStage') || {}).textContent || '',
                    reason: (document.getElementById('storyReason') || {}).textContent || '',
                    path: Array.from(document.querySelectorAll('#storyPath [data-stage]')).map((el) => (el.textContent || '').trim()),
                    activePath: Number((document.querySelector('#storyPath .on') || {}).dataset?.stage || 0),
                  };
                }""",
                patch,
            ) or {}
            stage_rows.append(row)
        expected_reasons = ("系统", "会话", "记忆", "日期", "偏好", "共同")
        descriptions_ok = len(stage_rows) == 6 and all(
            row.get("level") == index + 1
            and str(row.get("stage") or "").startswith(f"0{index + 1} ")
            and expected_reasons[index] in str(row.get("reason") or "")
            and row.get("path") == ["机器", "人", "成长", "陪伴", "爱", "心"]
            and row.get("activePath") == index + 1
            for index, row in enumerate(stage_rows)
        )
        env.reporter.add(
            "narrative",
            "六层状态均有直白层级与事实说明",
            descriptions_ok,
            f"层级/说明={[(r.get('level'), r.get('stage'), r.get('reason')) for r in stage_rows]}",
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
            "（人物是矢量轮廓，画面不加载任何图片）",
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

        async def segment(patched: dict[str, Any], scene: str, settle: int = 260) -> dict[str, Any]:
            return await page.call(_JS_UPDATE_REGIONS, patched, scene, settle) or {}

        async def region(patched: dict[str, Any], scene: str, name: str, settle: int = 260) -> dict[str, Any]:
            row = await segment(patched, scene, settle)
            return (row.get(name) or {}) if row else {}


        # 宽屏判定只有 story_is_wide 一个入口（断点来自 BHStoryArt.METRICS）；
        # 窄屏的契约是“不画人物局部”，由后面的窄屏断言单独验证。
        metrics_probe = await page.evaluate(
            "(() => { const m = window.BHStoryArt && window.BHStoryArt.METRICS;"
            " return m ? { frozen: Object.isFrozen(m), keys: Object.keys(m),"
            " values: Object.values(m) } : null; })()"
        )
        metrics_required = (
            "groundY", "catX", "catH", "chest", "ringCx", "ringCy", "slots", "narrow", "link", "figure",
            "server",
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
                    "人物与年轮按契约为宽屏专属",
                )
        else:
            # 人物/年轮/刻度的像素断言都在静止帧上取；本块自己设减少动态，不依赖前序断言的遗留状态。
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

            # 段内真实事实可见性：猫娘、那只手、年轮、胸中核心只在契约允许的段×事实出现。
            stat_row = await segment(rich_facts, "status")
            stat_01 = (stat_row.get("cat") or {}) if stat_row else {}
            cat_full = {
                scene: ((await region(rich_facts, scene, "cat")).get("opaque") or 0)
                for scene in ("session", "memory", "config")
            }
            cat_empty = {
                scene: ((await region(facts(), scene, "cat")).get("opaque") or 0)
                for scene in ("session", "memory", "config")
            }
            ring0 = await region(facts(humanPresent=True, sessionCount=1), "memory", "ring", 1100)
            ring1 = await region(facts(humanPresent=True, sessionCount=1, memoryCount=1), "memory", "ring", 1100)
            ring4 = await region(facts(humanPresent=True, sessionCount=1, memoryCount=4), "memory", "ring", 1100)
            companion_off = facts(humanPresent=True, sessionCount=2, memoryCount=4, activeDays=1)
            companion_on = facts(humanPresent=True, sessionCount=2, memoryCount=4, activeDays=3)
            link_off = {
                scene: ((await region(companion_off, scene, "link")).get("opaque") or 0)
                for scene in ("memory", "config")
            }
            link_on = {
                scene: ((await region(companion_on, scene, "link")).get("opaque") or 0)
                for scene in ("memory", "config")
            }
            heart_off = facts(humanPresent=True, sessionCount=3, memoryCount=4, activeDays=5, preferenceCount=2)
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
                "01 机器永无猫娘": (stat_01.get("opaque") or 0) <= 20,
                "02/03/04 有人物事实才有猫娘": (
                    all(cat_full[scene] >= 4000 for scene in cat_full)
                    and all(cat_empty[scene] <= 20 for scene in cat_empty)
                ),
                "03 年轮随有效记忆增长": (
                    ring0.get("dim") or 0
                ) <= 5 and (ring1.get("dim") or 0) >= 50 and (ring4.get("dim") or 0) >= (ring1.get("dim") or 0) * 1.8,
                "03/04 陪伴事实后才有连接符号": (
                    all(link_off[scene] <= 20 for scene in link_off)
                    and all(60 <= link_on[scene] <= 2200 for scene in link_on)
                ),
                # 凯尔希立绘在她的胸口本身就有暖色衣料，绝对值阈值不再有鉴别力；
                # 改成同一张 04 立绘上“心层齐备 vs 无心意”的差分：金核只在有事实时点亮。
                "胸中核心只在 04 且心层齐备": (
                    (core_on.get("warm") or 0) >= 40
                    and (core_on.get("warm") or 0) - (core_off.get("warm") or 0) >= 60
                ),
                "03 日期刻度只在陪伴事实后出现": (
                    tick_one_diff == 0 and tick_three_diff >= 0.002
                ),
            }
            env.reporter.add(
                "narrative",
                "段内真实事实可见性",
                all(visibility_parts.values()),
                f"判定={visibility_parts}；人物轮廓像素 有人物={cat_full} 无人物={cat_empty}"
                f"；01 视觉带={stat_01.get('opaque')}"
                f"；年轮 dim 0/1/4 条={ring0.get('dim')}/{ring1.get('dim')}/{ring4.get('dim')}"
                f"；连接符号全实墨 无陪伴={link_off} 有陪伴={link_on}（opaque≥180，60~2200 证明只有两点一弧）"
                f"；核心暖像素 无心意={core_off.get('warm')} 03段={core_memory.get('warm')} 04段={core_on.get('warm')}"
                f"；03 刻度带差异 1天={tick_one_diff:.4f} 3天={tick_three_diff:.4f}（1 天须为 0，3 天须 >0）",
            )

            # ---- Task 4A：凯尔希矢量轮廓、连接符号与右侧视觉带 ----
            # 每条断言都落在真实画布像素 + 真实视口几何上：先读一次几何拿 METRICS 与卡片右缘，
            # 再逐段采样轮廓框内的墨迹、运行期图片请求与 16×16 轮廓签名。
            async def cat_audit(patched: dict[str, Any], scene: str, layout: dict[str, Any],
                                settle: int = 320) -> dict[str, Any]:
                """按该样本自己的几何取框：02 是 E0 淡影、03 是 E0 实心、04 是 E2，不能共用一份 layout。"""
                probe = await page.call(
                    _JS_CAT_AUDIT,
                    {"facts": patched, "scene": scene, "boxes": [], "settle": 160},
                    timeout=45.0,
                ) or {}
                own = _cat_layout(probe)
                boxes = [
                    {"name": name, "x0": box[0], "y0": box[1], "x1": box[2], "y1": box[3]}
                    for name, box in own["boxes"].items()
                ]
                band = {
                    "x0": own["band"][0], "y0": own["band"][1],
                    "x1": own["band"][2], "y1": own["band"][3],
                    "exclude": [
                        {"x0": r[0], "y0": r[1], "x1": r[2], "y1": r[3]} for r in own["exclude"]
                    ],
                }
                payload = {
                    "facts": patched, "scene": scene, "boxes": boxes, "band": band,
                    "settle": settle,
                }
                audit = await page.call(_JS_CAT_AUDIT, payload, timeout=45.0) or {}
                # 框是按 probe 帧的几何定的，指标也用同一帧，避免两次取样间微动导致自相矛盾。
                if probe.get("metrics"):
                    audit["metrics"] = probe["metrics"]
                return audit

            await page.set_reduced_motion(True)
            geometry = await page.call(
                _JS_CAT_AUDIT,
                {"facts": rich_facts, "scene": "config", "boxes": [], "settle": 240},
                timeout=45.0,
            ) or {}
            layout_now = _cat_layout(geometry)
            audit_01 = await cat_audit(facts(machineReady=True), "status", layout_now)
            audit_02 = await cat_audit(rich_facts, "session", layout_now)
            audit_03 = await cat_audit(rich_facts, "memory", layout_now)
            audit_03_off = await cat_audit(companion_off, "memory", layout_now)
            audit_04 = await cat_audit(rich_facts, "config", layout_now)
            audit_04_off = await cat_audit(companion_off, "config", layout_now)
            log(
                "人物几何："
                f"{ {k: round(v, 1) for k, v in layout_now['frame'].items()} }"
                f" 卡片右缘={geometry.get('cardRight')} 指标键={((geometry.get('metrics') or {}).get('keys'))}"
            )

            # 样本标签跟着真实视口走（不写死 1266），判据再按这组标签要求“必须采到”。
            view_required = viewport_required_labels(inner_w)
            viewport_samples = {view_required[0]: audit_04}
            big_detail = ""
            try:
                await page.set_viewport(1800, 1125)
                await page.wait_for("(() => window.innerWidth >= 1790)()", timeout=8.0)
                geometry_big = await page.call(
                    _JS_CAT_AUDIT,
                    {"facts": rich_facts, "scene": "config", "boxes": [], "settle": 320},
                    timeout=45.0,
                ) or {}
                layout_big = _cat_layout(geometry_big)
                viewport_samples["1800px"] = await cat_audit(rich_facts, "config", layout_big)
                big_detail = f"；大视口 画布={layout_big['frame']['W']:.0f}x{layout_big['frame']['H']:.0f}"
            except (FixtureError, UiCheckError) as exc:
                # 采样失败必须写进样本里：两个视口都得真的采到，缺一个 / 报一次错就是 FAIL。
                viewport_samples["1800px"] = {"error": str(exc)}
                big_detail = f"；1800x1125 采样失败：{exc}"
            finally:
                try:
                    await page.restore_viewport()
                    await page.set_reduced_motion(True)
                except (FixtureError, UiCheckError) as exc:
                    big_detail = f"{big_detail}；还原视口失败：{exc}".strip("；")

            ok_parts, text_parts, _ = cat_viewport_verdict(viewport_samples, required=view_required)
            env.reporter.add("narrative", "凯尔希轮廓完整落在实际视口内", ok_parts, text_parts + big_detail)
            ok_server, text_server, _ = server_band_verdict({"status": audit_01, "session": audit_02})
            env.reporter.add("narrative", "机器退入右侧视觉带且不被卡片遮挡", ok_server, text_server)
            ok_link, text_link, _ = companion_link_verdict({
                "on03": audit_03, "off03": audit_03_off,
                "on04": audit_04, "off04": audit_04_off, "band02": audit_02,
            })
            env.reporter.add("narrative", "陪伴只有凯尔希与一个连接符号（没有手）", ok_link, text_link)
            ok_clear, text_clear, _ = link_clearance_verdict(viewport_samples, required=view_required)
            env.reporter.add(
                "narrative", "连接符号不压在她身上也不穿过机器（当前视口/1800）", ok_clear, text_clear
            )
            ok_fig, text_fig, _ = figure_outline_verdict({
                "02": audit_02, "03": audit_03, "04": audit_04,
            })
            env.reporter.add(
                "narrative", "四段人物用凯尔希矢量轮廓并逐段变化（02 成形中/03 E0/04 E2）", ok_fig, text_fig
            )
            ok_ctrl, text_ctrl, _ = t4a_rule_controls()
            env.reporter.add("narrative", "4A 判据具备鉴别力（负控）", ok_ctrl, text_ctrl)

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

            # ---- 胸中核心外环：不同时间的核心区像素必须完全一致 ----
            await page.set_reduced_motion(False)
            try:
                core_stable = await page.call(
                    _JS_CORE_STABILITY, {"facts": rich_facts, "scene": "config"}, timeout=30.0
                ) or {}
                samples = core_stable.get("samples") or []
                hashes = [row.get("hash") for row in samples]
                peaks = [int(row.get("peak") or 0) for row in samples]
                radii = core_stable.get("radii") or []
                ratios = [row.get("ratio") for row in radii]
                expected_ratio = (
                    0.034 / float(core_stable["chest"])
                    if core_stable.get("chest")
                    else None
                )
                ring_ok = (
                    len(radii) >= 5
                    and len(set(ratios)) == 1
                    and expected_ratio is not None
                    and abs(float(ratios[0]) - expected_ratio) <= 1e-4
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
                    "胸中核心外环不随时间脉动",
                    stable_ok,
                    f"核心框={core_stable.get('box')} 采样哈希={hashes}（5 帧须完全一致）"
                    f" 稳定耗时={core_stable.get('stableMs')}ms"
                    f" 峰值 alpha={peaks}（须 ≥100，证明核心确实在画面里）"
                    f" 外环半径比={sorted(set(ratios))}（取 {len(radii)} 帧，须单一且 "
                    f"≈{expected_ratio}，即 r=0.034·f）"
                    f" 误差={core_stable.get('error')}",
                )
                log(
                    f"核心稳定性：哈希={hashes} 峰值={peaks} 框={core_stable.get('box')}"
                    f" 外环半径比={sorted(set(ratios))} 帧数={len(radii)}"
                    f" 稳定耗时={core_stable.get('stableMs')}ms"
                )
            finally:
                await page.set_reduced_motion(True)
            # 采样把画面留在 04；后续窄屏断言会自己 update，但这里先归位到 01 的静止世界。
            await page.call(_JS_UPDATE_REGIONS, rich_facts, "status", 120)


        # 窄屏：人物事实变化不生成任何人物局部，服务器与数据仍在画布上。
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
            band_full = ((narrow_full.get("band") or {}).get("opaque") or 0)
            band_empty = ((narrow_empty.get("band") or {}).get("opaque") or 0)
            band_cat = ((narrow_full.get("cat") or {}).get("opaque") or 0)
            band_link = ((narrow_full.get("link") or {}).get("opaque") or 0)
            server_full = ((narrow_full.get("server") or {}).get("solid") or 0)
            # 半透明世界层叠加最多到 alpha≈120；alpha≥180 的实心像素只可能来自人物或机身。
            narrow_ok = (
                int(narrow_full.get("W") or 0) < (gate_narrow or 1100)
                and int(narrow_full.get("H") or 0) >= 400
                and band_full <= 20
                and band_empty <= 20
                and band_cat <= 20
                and band_link <= 20
                and server_full >= 200
            )
            narrow_detail = (
                f"900 宽 视觉带实心像素 有事实={band_full} 无事实={band_empty}"
                f"；人物框={band_cat} 连接符号框={band_link}（opaque 实心像素须为 0 级）"
                f"；服务器区域={server_full}（须仍可读）；画布={narrow_full.get('W')}×{narrow_full.get('H')}"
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
        env.reporter.add("narrative", "窄屏不绘制人物局部", narrow_ok, narrow_detail)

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
            edge_cat = ((edge_row.get("cat") or {}).get("opaque") or 0)
            edge_link = ((edge_row.get("link") or {}).get("opaque") or 0)
            boundary_ok = (
                edge_narrow > 0
                and edge_view < edge_narrow <= edge_canvas
                and not edge_gate_wide
                and max(edge_band, edge_cat, edge_link) <= 20
            )
            boundary_detail = (
                f"1076 视口 视口宽={edge_view:.0f} 画布宽={edge_canvas:.0f}（{edge_canvas - edge_view:+.0f}px）"
                f" 断点={edge_narrow:.0f}；门禁判宽屏={edge_gate_wide}（须 False）"
                f"；视觉带/人物框/连接符号框 实心像素={edge_band}/{edge_cat}/{edge_link}（须为 0 级）"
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
            await page.evaluate(_JS_FIGURE_PROBE_INSTALL)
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
        try:
            neg_ghost = await page.call(
                _JS_TIME_LAYER_SAMPLE,
                {"facts": time_facts, "negative": "ghost"},
                timeout=45.0,
            ) or {}
            if neg_ghost.get("error"):
                raise UiCheckError(str(neg_ghost["error"]))
            ghost_powered, ghost_detail = time_layer_ghost_negative_verdict(neg_ghost)
            log(f"人物叠影 ghost 负控：{ghost_detail}")
            env.reporter.add(
                "narrative", "人物叠影断言具备鉴别力（ghost 负控）", ghost_powered, ghost_detail
            )
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add(
                "narrative", "人物叠影断言具备鉴别力（ghost 负控）", False, str(exc)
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
        # 窄屏契约由「窄屏省略边缘动作」「窄屏不绘制人物局部」两条真实断言覆盖。
        edge_sample: dict[str, Any] = {}
        edge_wide = await story_is_wide(page)
        edge_narrow_reason = (
            f"视口 {inner_w}px 未达断点 {gate_narrow:.0f}px，边缘动作按契约省略（不覆盖正文）"
        )
        # 宽屏也可能放不下视觉带（如 1440x700）：此时按契约省略，
        # 由「边缘带与人物头顶净距≥8px」证明省略是几何必需，其余墨迹断言显式 skip。
        band_probe: dict[str, Any] = {}
        edge_draws = False
        edge_band_reason = "宽屏视觉带与人物头顶净距不足，按契约省略（不压人物）"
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
                f"；整帧减边缘盒差异={rest_diff}（须≤0.001，人数/年轮/服务器若漂移即失败）"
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
                env.reporter.skip("narrative", "13 小栏目边缘终态可区分", edge_narrow_reason)
                raise _SkipEdge()
            if not edge_draws:
                env.reporter.skip("narrative", "13 小栏目边缘终态可区分", edge_band_reason)
                raise _SkipEdge()
            sig = await page.call(_JS_EDGE_SIGNATURES, {"pages": list(PAGE_KEYS)}, timeout=30.0) or {}
            if sig.get("error"):
                raise UiCheckError(str(sig["error"]))
            sig_ok, sig_detail, sig_extra = edge_signature_verdict(sig, list(PAGE_KEYS))
            edge_sample = sig_extra
            log(f"13 页边缘终态：{sig_detail}")
            env.reporter.add("narrative", "13 小栏目边缘终态可区分", sig_ok, sig_detail)
        except _SkipEdge:
            pass
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add("narrative", "13 小栏目边缘终态可区分", False, str(exc))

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
            env.reporter.add("narrative", "13 页真实切页边缘落墨可区分", False, str(exc))
            env.reporter.add("narrative", "边缘带与人物头顶净距≥8px", False, str(exc))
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
                env.reporter.skip("narrative", "13 页真实切页边缘落墨可区分", edge_narrow_reason)
                env.reporter.skip("narrative", "边缘带与人物头顶净距≥8px", edge_narrow_reason)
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
                env.reporter.skip("narrative", "13 页真实切页边缘落墨可区分", edge_band_reason)
            else:
                env.reporter.add(
                    "narrative",
                    "13 页真实切页边缘落墨可区分",
                    not problems and len(pairs) == len(PAGE_KEYS) * (len(PAGE_KEYS) - 1) // 2,
                    f"逐页真实点击 {len(PAGE_KEYS)} 次后读取生产画布（非离屏直调）："
                    f"墨迹={prod_ink}；最接近的一对 {weakest[0]}/{weakest[1]} 差异={weakest[2]}（须≥0.30）"
                    f"；每页画布边缘笔迹须与本页 glyph 最贴合；问题={problems if problems else '无'}",
                )

            # C1：边缘带必须给人物头顶留出 ≥8px 净距；放不下就省略（并以几何证明省略是必需）。
            fig_tops = [int(sample.get("figTop")) for sample in prod.values()
                        if int(sample.get("figTop") if sample.get("figTop") is not None else -1) >= 0]
            edge_bottoms = [int(sample.get("edgeBottom")) for sample in prod.values()
                            if int(sample.get("edgeBottom") if sample.get("edgeBottom") is not None else -1) >= 0]
            first_box = prod[PAGE_KEYS[0]].get("box") or {}
            naive_bottom = int(first_box.get("y") or 0) + int(first_box.get("h") or 0)
            fig_top = min(fig_tops) if fig_tops else -1
            edge_bottom = max(edge_bottoms) if edge_bottoms else -1
            if fig_top < 0:
                raise UiCheckError("视觉带内未测到人物墨迹（rich 事实下人物应可见）")
            if edge_draws and edge_bottom >= 0:
                c1_ok = edge_bottom + 8 <= fig_top
                c1_detail = (
                    f"边缘最低行={edge_bottom} + 8px 净距 ≤ 人物头顶={fig_top}（须成立）"
                    f"；盒={first_box}；逐页头顶={ {key: prod[key].get('figTop') for key in PAGE_KEYS} }"
                )
            else:
                c1_ok = fig_top < naive_bottom
                c1_detail = (
                    f"边缘动作已省略（离屏实画 {len(prod)} 页均无边缘笔画）；人物头顶={fig_top}"
                    f" < 原版面盒底={naive_bottom}"
                    f"（须成立，证明省略是几何必需而不是漏画）；盒={first_box}"
                )
            log(
                f"边缘带净距：落笔={edge_draws} "
                f"edgeBottom={edge_bottom if edge_draws else -1} figTop={fig_top} 盒底={naive_bottom}"
            )
            env.reporter.add("narrative", "边缘带与人物头顶净距≥8px", c1_ok, c1_detail)
        except _SkipEdge:
            pass
        except (FixtureError, UiCheckError) as exc:
            env.reporter.add("narrative", "13 页真实切页边缘落墨可区分", False, str(exc))
            env.reporter.add("narrative", "边缘带与人物头顶净距≥8px", False, str(exc))
            env.reporter.add("narrative", "窄屏省略边缘动作", False, str(exc))
        finally:
            try:
                await page.set_reduced_motion(motion_before_time)
            except FixtureError as exc:
                log(f"还原动态偏好失败：{exc}")
    except (FixtureError, UiCheckError) as exc:
        env.reporter.add("narrative", "六层状态均有直白层级与事实说明", False, str(exc))
        env.reporter.add("narrative", "旧私设预留框已移除", False, str(exc))
        env.reporter.add("narrative", "四段世界长卷构图可区分", False, str(exc))
        env.reporter.add("narrative", "段内真实事实可见性", False, str(exc))
        env.reporter.add("narrative", "绘制指标由 BHStoryArt.METRICS 单一来源提供", False, str(exc))
        env.reporter.add("narrative", "宽窄按视口而非画布判定（1052–1100 边界）", False, str(exc))
        env.reporter.add("narrative", "窄屏不绘制人物局部", False, str(exc))
        env.reporter.add("narrative", "背景世界轴跨组持续位移", False, str(exc))
        env.reporter.add("narrative", "背景多层视差速度不同", False, str(exc))
        env.reporter.add("narrative", "时间沉淀镜头分阶段且终态清理", False, str(exc))
        env.reporter.add("narrative", "时间汇聚线随包络归零（status→session）", False, str(exc))
        env.reporter.add("narrative", "时间层落笔断言具备鉴别力（layer 负控）", False, str(exc))
        env.reporter.add("narrative", "人物叠影断言具备鉴别力（ghost 负控）", False, str(exc))
        env.reporter.add("narrative", "减少动态跳过时间沉淀", False, str(exc))
        env.reporter.add("narrative", "同组边缘动作不改主体与摄影机", False, str(exc))
        env.reporter.add("narrative", "13 小栏目边缘终态可区分", False, str(exc))
        env.reporter.add("narrative", "边缘动作一次结束且稳定", False, str(exc))
        env.reporter.add("narrative", "减少动态直接显示边缘终态", False, str(exc))
        env.reporter.add("narrative", "13 页真实切页边缘落墨可区分", False, str(exc))
        env.reporter.add("narrative", "边缘带与人物头顶净距≥8px", False, str(exc))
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
    """静态契约：DOM 引用完整、旧符号清零、13 屏 loader 覆盖、脚本加载顺序。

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

    # 2) 13 屏 section 与 PAGE_KEYS 一一对应
    reporter.add(
        "site",
        "index.html 的 13 个 section.panel 与 PAGE_KEYS 一致",
        len(sections) == 13
        and set(sections) == set(PAGE_KEYS)
        and len(set(sections)) == len(sections),
        f"实际 {len(sections)} 个：{sections}；PAGE_KEYS 缺失 {sorted(set(PAGE_KEYS) - set(sections))}"
        f" 多余 {sorted(set(sections) - set(PAGE_KEYS))}",
    )

    # 标题编号是用户看到的实际页序，不能保留重排前的旧编号。
    numbered = dict(re.findall(
        r'<section class="panel" id="page-([\w-]+)">.*?<span class="no"[^>]*>(\d+)</span>',
        html,
        re.S,
    ))
    wrong_numbers = [
        (key, numbered.get(key), f"{index + 1:02d}")
        for index, key in enumerate(PAGE_KEYS)
        if numbered.get(key) != f"{index + 1:02d}"
    ]
    reporter.add(
        "site",
        "13 屏标题编号与实际 TAB_ORDER 页序一致",
        not wrong_numbers,
        f"错误项（页面/实际/期望）={wrong_numbers}",
    )

    # 3) TAB_ORDER / TAB_LOADERS 必须完整覆盖 13 屏（不能有“迁移中漏挂 loader”的屏）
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
        "TAB_LOADERS 覆盖 13 屏",
        len(loaders) == 13 and set(loaders) == set(PAGE_KEYS),
        f"实际 {len(loaders)} 个：{loaders}；缺失 {sorted(set(PAGE_KEYS) - set(loaders))}",
    )
    anchored = set(SITE_ANCHORS)
    reporter.add(
        "site",
        "验证器的 13 屏 loader 落点与 TAB_ORDER 对齐",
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

    # 5) 脚本必须以 defer 按 navigation → kaltsit-paths → story-art → story → app 顺序加载
    #    （路径数据必须先于 story-art：它一进 IIFE 就把 window.BHKaltsitPaths 抓成 SHAPES）
    scripts: list[tuple[str, str]] = []
    for tag in _SCRIPT_TAG_RE.findall(html):
        src_match = _SCRIPT_SRC_RE.search(tag)
        if src_match:
            scripts.append((src_match.group(1), tag))
    names = [src.rsplit("/", 1)[-1] for src, _ in scripts]
    expected = ["navigation.js", "kaltsit-paths.js", "story-art.js", "story.js", "app.js"]
    order_ok = [name for name in names if name in expected] == expected
    defer_ok = all(" defer" in tag.lower() or "defer=" in tag.lower() for src, tag in scripts
                   if src.rsplit("/", 1)[-1] in expected)
    reporter.add(
        "site",
        "脚本按 navigation → kaltsit-paths → story-art → story → app 顺序 defer 加载",
        order_ok and defer_ok,
        f"实际顺序 {names}，defer={defer_ok}",
    )

    # 6) 人物必须是矢量轮廓：静态资源里不再有任何人物图片，路径文件真的带 BHKaltsitPaths
    webp_left = sorted(path.name for path in STATIC_DIR.rglob("*.webp"))
    paths_text = _static_source(KALTSIT_PATHS_JS) if KALTSIT_PATHS_JS.exists() else ""
    reporter.add(
        "site",
        "人物只用矢量轮廓，静态资源无人物图片",
        not webp_left and "BHKaltsitPaths" in paths_text,
        f"残留图片={webp_left}；kaltsit-paths.js={len(paths_text)} 字节"
        f"，含 BHKaltsitPaths={'BHKaltsitPaths' in paths_text}",
    )

    note_pos = html.find('id="storyNote"')
    viewport_pos = html.find('<main class="viewport"')
    note_in_news = re.search(r'<div class="news">(?:(?!</div>).)*<div class="story-note" id="storyNote"', html, re.S)
    reporter.add(
        "site",
        "世界层级说明位于状态条且不覆盖正文",
        bool(note_in_news) and viewport_pos > note_pos >= 0,
        f"note_in_news={bool(note_in_news)} storyNote={note_pos} viewport={viewport_pos}",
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
    """全站契约：13 屏加载、内容可见、无横向溢出、焦点不被裁到视口外。"""
    page = env.page
    reporter = env.reporter
    vw, vh = (int(value) for value in str(env.args.viewport).lower().split("x"))
    viewport_label = f"{vw}x{vh}"

    static_site_contract(reporter)

    structure = await page.evaluate(_JS_STRUCTURE) or {}
    reporter.add(
        "site",
        "运行时 13 屏与双界面框架同时存在",
        int(structure.get("panels") or 0) == 13 and int(structure.get("clips") or 0) == 13,
        f"panels={structure.get('panels')} clips={structure.get('clips')}",
    )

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
                f"13 屏 loader 与内容可见（{key}，{viewport_label}）",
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
                f"13 屏无横向溢出（{key}，{viewport_label}）",
                no_overflow,
                f"panel {probe.get('panelClientW')}/{probe.get('panelScrollW')}"
                f" doc {doc.get('clientW')}/{doc.get('scrollW')} 越界={overflow}",
            )

            focus = await page.evaluate(_JS_SITE_FOCUS) or {}
            if focus.get("reason") == "no-focusable":
                reporter.skip(
                    "site",
                    f"13 屏焦点不落在不可见处（{key}，{viewport_label}）",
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
                    f"13 屏焦点不落在不可见处（{key}，{viewport_label}）",
                    focus_ok,
                    f"焦点={focus.get('tag')}[{focus.get('label')!r}] 生效={focus.get('focused')}"
                    f" 在面板视口内={focus.get('inside')} 页={focus.get('key')}"
                    f" scrollLeft={focus.get('scrollLeft')} rect={focus.get('rect')} 面板={focus.get('panel')}"
                    f" outline={focus.get('outline')!r} focus-visible={focus.get('focusVisible')}",
                )
        except (FixtureError, UiCheckError) as exc:
            failures.append(f"{key}: {exc}")
            for name in (
                f"13 屏 loader 与内容可见（{key}，{viewport_label}）",
                f"13 屏无横向溢出（{key}，{viewport_label}）",
                f"13 屏焦点不落在不可见处（{key}，{viewport_label}）",
            ):
                reporter.add("site", name, False, str(exc))

    new_errors = list(page.cdp.page_errors[errors_before:])
    reporter.add(
        "site",
        "13 屏切换无未捕获脚本异常",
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



