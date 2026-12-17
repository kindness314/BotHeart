"""UI 结构优先布局、单一事实源与几何防碰撞门禁测试。

防止再次出现：
1. 卡片退回 padding: 1px + .card > * 伪边距，导致内部元素顶边/贴边碰撞；
2. display:flex/inline-flex 覆盖 HTML [hidden] 导致隐藏按钮泄漏显示；
3. 工具条/标题栏行内按钮、输入框、复选框基线错位；
4. 17 屏页面清单在 index.html / app.js / story.js / story-art.js / BOTHEART_UI.md 之间漂移；
5. Hub CSP 严格禁止 blob: 与 unsafe-eval，扩展自定义面板在 sandbox allow-scripts iframe 沙箱中隔离运行。
"""
from __future__ import annotations

import asyncio
import re
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from httpx import ASGITransport, AsyncClient

from botheart.config import settings
from botheart.core.db import DB
from botheart.main import create_app

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "botheart" / "web" / "static"


def _extract_js_string_array(text: str, var_name: str) -> list[str]:
    m = re.search(rf"\b{re.escape(var_name)}\s*=\s*\[([^\]]+)\]", text, re.S)
    assert m, f"未找到 {var_name}"
    return re.findall(r'"([^"]+)"', m.group(1))


def test_style_css_enforces_structure_first_card_box_model_and_hidden_rule():
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")

    # 1. 全局 [hidden] 不可被 flex/inline-flex 覆盖
    assert "[hidden] { display: none !important; }" in css

    # 2. 全局 .card 必须自带真实 padding 与 border-box，禁止退回 padding: 1px 伪边距
    card_block = re.search(r"(?m)^\.card\s*\{([^}]+)\}", css)
    assert card_block, "未找到全局 .card 规则"
    card_body = card_block.group(1)
    assert "box-sizing: border-box;" in card_body
    assert "padding: var(--s4) var(--s5);" in card_body
    assert "padding: 1px" not in card_body

    # 3. 确认旧伪边距黑魔法已退场
    assert ".card > *:not(h3)" not in css
    assert ".card > :first-child { margin-top: 0; }" in css
    assert ".card > :last-child { margin-bottom: 0; }" in css

    # 4. 标题栏/无堆叠标签行自动垂直居中
    assert ".row:not(:has(> label:not(.inline)))" in css
    assert ".row:has(> h3) > h3" in css


def test_seventeen_screens_single_source_of_truth_parity():
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    story_js = (STATIC_DIR / "story.js").read_text(encoding="utf-8")
    story_art_js = (STATIC_DIR / "story-art.js").read_text(encoding="utf-8")
    index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    ui_doc = (ROOT / "docs" / "BOTHEART_UI.md").read_text(encoding="utf-8")

    tab_order = _extract_js_string_array(app_js, "TAB_ORDER")
    story_pages = _extract_js_string_array(story_js, "PAGES")
    story_art_keys = _extract_js_string_array(story_art_js, "PAGE_KEYS")
    html_panels = re.findall(r'<section\s+class="panel"\s+id="page-([a-z0-9_-]+)"', index_html)
    doc_keys = re.findall(r"\|\s*\d{2}\s*\|\s*`([a-z0-9_-]+)`\s*\|", ui_doc)

    assert len(tab_order) == 17
    assert story_pages == tab_order
    assert story_art_keys == tab_order
    assert set(html_panels) == set(tab_order)
    assert len(html_panels) == 17
    assert doc_keys == tab_order
    assert ">01 / 17<" in index_html


@pytest.mark.asyncio
async def test_hub_csp_blocks_blob_and_unsafe_directives(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "admin_token", "ui-invariant-admin-token")
    monkeypatch.setattr(settings, "sandbox_enabled", False)
    monkeypatch.setattr(settings, "napcat_enabled", False)
    monkeypatch.setattr(settings, "qqbot_enabled", False)
    monkeypatch.setattr(settings, "llm_mock", True)

    db = DB(tmp_path / "botheart.db")
    await db.init()
    await db.close()

    app = create_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/")
            assert resp.status_code == 200
            csp = resp.headers.get("content-security-policy", "")
            assert "script-src 'self';" in csp
            assert "blob:" not in csp
            assert "unsafe-eval" not in csp
            assert "object-src 'none'" in csp


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_rendered_geometry_zero_card_edge_collision_and_overflow(tmp_path, monkeypatch):
    """在真实无头 Chromium 中遍历全站 17 屏，数学验收防顶边/防贴边、同行对齐、隐藏属性与零横向溢出。"""
    pw = pytest.importorskip("playwright.sync_api")

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "admin_token", "geom-gate-token")
    monkeypatch.setattr(settings, "sandbox_enabled", False)
    monkeypatch.setattr(settings, "napcat_enabled", False)
    monkeypatch.setattr(settings, "qqbot_enabled", False)
    monkeypatch.setattr(settings, "llm_mock", True)

    async def _init_db() -> None:
        db = DB(tmp_path / "botheart.db")
        await db.init()
        await db.close()

    asyncio.run(_init_db())

    port = _free_port()
    app = create_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 15.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "测试用本地 Hub 启动超时"

    try:
        with pw.sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True)
            except Exception as exc:  # pragma: no cover - CI without chromium binary
                pytest.skip(f"Chromium 不可用，跳过渲染几何门禁: {exc}")

            try:
                for width, height in ((1280, 800), (960, 720), (480, 844)):
                    ctx = browser.new_context(viewport={"width": width, "height": height})
                    page = ctx.new_page()
                    page.add_init_script("localStorage.setItem('botheart_admin_token', 'geom-gate-token');")
                    page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                    page.wait_for_selector("#page-status", timeout=10000)
                    page.wait_for_timeout(350)

                    # 遍历全部 17 屏并收集几何违例
                    report = page.evaluate(
                        """async () => {
                          const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
                          const tabs = [
                            'status', 'sandbox', 'logs', 'chat', 'history', 'tasks',
                            'memories', 'persons', 'reading', 'settings', 'persona',
                            'qq', 'qqadmin', 'plugins', 'guardrails', 'approvals', 'features'
                          ];
                          const violations = [];
                          const isVisible = (el) => {
                            if (!el || el.nodeType !== 1) return false;
                            const st = getComputedStyle(el);
                            if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) return false;
                            const r = el.getBoundingClientRect();
                            return r.width > 1 && r.height > 1;
                          };

                          for (const key of tabs) {
                            if (window.BHNav && typeof window.BHNav.go === 'function') {
                              window.BHNav.go(key);
                            } else {
                              const sec = document.getElementById('page-' + key);
                              if (sec) sec.scrollIntoView();
                            }
                            await sleep(120);

                            // 1. 文档级横向溢出检查
                            const overflowX = document.documentElement.scrollWidth - document.documentElement.clientWidth;
                            if (overflowX > 2) {
                              violations.push({ page: key, kind: 'doc_overflow_x', overflowX });
                            }

                            const panel = document.getElementById('page-' + key);
                            if (!panel || !isVisible(panel)) continue;

                            // 2. [hidden] 泄漏检查
                            for (const h of panel.querySelectorAll('[hidden]')) {
                              if (isVisible(h)) {
                                violations.push({ page: key, kind: 'hidden_leaked', tag: h.tagName, id: h.id, cls: h.className });
                              }
                            }

                            // 3. 非满出血 .card 内边界防顶边/防贴边碰撞检查
                            for (const card of panel.querySelectorAll('.card:not(.chat-box):not(.log-card)')) {
                              if (!isVisible(card)) continue;
                              const cr = card.getBoundingClientRect();
                              if (cr.width < 40 || cr.height < 24) continue;
                              for (const child of card.children) {
                                if (!isVisible(child)) continue;
                                const cst = getComputedStyle(child);
                                if (cst.position === 'absolute' || cst.position === 'fixed') continue;
                                const r = child.getBoundingClientRect();
                                const leftGap = r.left - cr.left;
                                const rightGap = cr.right - r.right;
                                const topGap = r.top - cr.top;
                                const bottomGap = cr.bottom - r.bottom;
                                if (leftGap < 11.5 || rightGap < 11.5 || topGap < 9.5 || bottomGap < 9.5) {
                                  violations.push({
                                    page: key,
                                    kind: 'card_edge_collision',
                                    cardId: card.id || card.className,
                                    childTag: child.tagName,
                                    childId: child.id || child.className,
                                    gaps: {
                                      left: +leftGap.toFixed(1),
                                      right: +rightGap.toFixed(1),
                                      top: +topGap.toFixed(1),
                                      bottom: +bottomGap.toFixed(1),
                                    },
                                  });
                                }
                              }
                            }

                            // 4. 卡片标题栏/功能中心菜单条同行垂直居中对齐检查
                            for (const row of panel.querySelectorAll('.card > .row:has(> h3), .fc-menu-inner')) {
                              if (!isVisible(row)) continue;
                              const kids = Array.from(row.children).filter(isVisible);
                              if (kids.length < 2) continue;
                              // 仅检查落在同一水平行（top 差 <= 20px）的直系子元素
                              const firstTop = kids[0].getBoundingClientRect().top;
                              const sameLine = kids.filter((k) => Math.abs(k.getBoundingClientRect().top - firstTop) <= 20);
                              if (sameLine.length < 2) continue;
                              const centers = sameLine.map((k) => {
                                const r = k.getBoundingClientRect();
                                return (r.top + r.bottom) / 2;
                              });
                              const spread = Math.max(...centers) - Math.min(...centers);
                              if (spread > 4.0) {
                                violations.push({
                                  page: key,
                                  kind: 'row_misaligned',
                                  rowClass: row.className,
                                  spread: +spread.toFixed(1),
                                });
                              }
                            }
                          }
                          return violations;
                        }"""
                    )
                    ctx.close()
                    assert not report, f"视口 {width}x{height} 存在几何布局违例: {report[:10]}"
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
