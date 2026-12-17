"""前端 CSS 令牌完整性、别名退役、文案与安全不变量护栏测试（B12）。"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from botheart import __version__
from botheart.config import settings
from botheart.core.db import DB
from botheart.main import create_app

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "botheart" / "web" / "static"

# 运行时由 navigation.js 动态写入 style 属性的过渡变量，不在 :root 静态声明
RUNTIME_CSS_VARS = {"--shot-dir", "--shot-o", "--shot-p", "--shot-u", "--shot-x"}

# 已退役的重复别名与无叙事装饰令牌（禁止重新引入）
RETIRED_ALIAS_VARS = ("--fg", "--success", "--primary", "--cyan", "--orange", "--pink", "--cat-mask")

# --heart-gold 仅允许在 :root 定义及白名单心核选择器中引用
HEART_GOLD_ALLOWED_SELECTORS = (":root", ".heart-core", ".story-heart")


def _parse_root_vars(css_text: str) -> set[str]:
    m = re.search(r":root\s*\{([^}]+)\}", css_text, re.S)
    assert m, "style.css 缺少 :root 定义"
    return set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", m.group(1)))


def _find_undefined_vars(static_root: Path, root_vars: set[str], extra_local: set[str]) -> list[tuple[str, str]]:
    undefined: list[tuple[str, str]] = []
    for path in sorted(static_root.rglob("*")):
        if path.suffix not in (".css", ".js", ".html"):
            continue
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"var\(\s*(--[a-zA-Z0-9_-]+)", text):
            name = m.group(1)
            if name not in root_vars and name not in extra_local and name not in RUNTIME_CSS_VARS:
                undefined.append((str(path.relative_to(static_root)), name))
    return undefined


def test_all_css_vars_are_defined_in_root():
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    root_vars = _parse_root_vars(css)
    local_defs = set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", css))
    undefined = _find_undefined_vars(STATIC_DIR, root_vars, local_defs)
    assert undefined == [], f"发现未定义的 CSS 变量引用：{undefined}"


def test_css_var_linter_catches_undefined_var_negative_control(tmp_path):
    """负控：故意引入未定义变量时护栏必须抓出。"""
    sample = tmp_path / "broken.css"
    sample.write_text(".x { color: var(--does-not-exist); }\n", encoding="utf-8")
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    root_vars = _parse_root_vars(css)
    found = _find_undefined_vars(tmp_path, root_vars, set())
    assert found == [("broken.css", "--does-not-exist")]


def test_retired_css_aliases_are_gone():
    hits: list[tuple[str, str]] = []
    for path in sorted(STATIC_DIR.rglob("*")):
        if path.suffix not in (".css", ".js", ".html"):
            continue
        text = path.read_text(encoding="utf-8")
        for alias in RETIRED_ALIAS_VARS:
            # 精确匹配变量名（排除 --fg-hi / --fg-dim / --primary-hover）
            if re.search(rf"{re.escape(alias)}(?![a-zA-Z0-9_-])", text):
                hits.append((str(path.relative_to(STATIC_DIR)), alias))
    assert hits == [], f"发现已退役的 CSS 别名残留：{hits}"


def test_index_html_has_no_manual_cache_bust_or_dev_jargon():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "?v=" not in html, "index.html 不应保留手写 ?v= 版本号（由 /static/releases/<id> 接管）"
    for jargon in (
        ".env",
        "BOTHEART_ADMIN_TOKEN",
        "localStorage",
        "BOTHEART_SANDBOX_ENABLED",
        "Runtime status",
        "测试 bot",
        'class="spark',
    ):
        assert jargon not in html, f"index.html 不应暴露内部运维术语或已退役装饰：{jargon}"


def test_bipolar_semantic_tokens_and_heart_gold_whitelist():
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    root_vars = _parse_root_vars(css)
    for required in ("--theme", "--human", "--human-dim", "--human-line", "--heart-gold"):
        assert required in root_vars, f"缺少双极语义令牌：{required}"

    # 检查 --heart-gold 只出现在 :root 或白名单选择器内
    for path in sorted(STATIC_DIR.rglob("*")):
        if path.suffix not in (".css", ".js", ".html"):
            continue
        text = path.read_text(encoding="utf-8")
        for line_no, line in enumerate(text.splitlines(), 1):
            if "--heart-gold" not in line:
                continue
            if path.name == "style.css" and re.match(r"^\s*--heart-gold\s*:", line):
                continue
            assert any(sel in line for sel in HEART_GOLD_ALLOWED_SELECTORS), (
                f"{path.name}:{line_no} 违规将 --heart-gold 用作普通装饰：{line.strip()}"
            )


def test_pager_dots_use_native_buttons_with_24px_hit_target():
    nav_js = (STATIC_DIR / "navigation.js").read_text(encoding="utf-8")
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    assert "<button type='button' class='dot-btn'" in nav_js
    assert "<i role='button'" not in nav_js
    assert ".pager .dots .dot-btn" in css
    assert "min-width: 24px;" in css


def test_version_single_source_of_truth():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{__version__}"' in pyproject
    assert __version__ != "0.1.0"


@pytest.mark.asyncio
async def test_gzip_middleware_and_legacy_static_301_redirect(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "admin_token", "b-batch-test-token")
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
            # 1. 旧 /static/app.js 必须 301 重定向到 /static/releases/<id>/app.js
            redir = await client.get("/static/app.js", follow_redirects=False)
            assert redir.status_code == 301
            loc = redir.headers.get("location", "")
            assert loc.startswith("/static/releases/") and loc.endswith("/app.js")

            # 2. 跟随重定向获取版本化静态资源，GZip 压缩生效且带 immutable 缓存头
            resp = await client.get(loc, headers={"Accept-Encoding": "gzip"})
            assert resp.status_code == 200
            assert "immutable" in resp.headers.get("cache-control", "")
            assert resp.headers.get("content-encoding") == "gzip"
            # 通过原始 ASGI 响应体测量真实 gzip 传输体积（FileResponse 为分块流式，无固定 Content-Length）
            raw_wire = bytearray()
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": loc,
                "raw_path": loc.encode("ascii"),
                "query_string": b"",
                "headers": [(b"accept-encoding", b"gzip"), (b"host", b"test")],
                "client": ("127.0.0.1", 12345),
                "server": ("test", 80),
            }

            async def _recv():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def _send(msg):
                if msg["type"] == "http.response.body":
                    raw_wire.extend(msg.get("body", b""))

            await app(scope, _recv, _send)
            raw_size = (STATIC_DIR / "app.js").stat().st_size
            compressed_size = len(raw_wire)
            assert 0 < compressed_size < raw_size * 0.4, f"压缩后体积偏大: {compressed_size} vs {raw_size}"

            # 3. 路径穿越必须拒绝
            bad = await client.get("/static/../../config.py", follow_redirects=False)
            assert bad.status_code == 404


def test_host_bridge_encapsulation_and_no_raw_token_leak():
    """A1 + A2 护栏：window.pywebview 仅允许出现在 core/host.js；BHPanel 严禁暴露 getToken；feature-center 严禁使用 blob:。"""
    for path in sorted(STATIC_DIR.rglob("*.js")):
        rel = str(path.relative_to(STATIC_DIR)).replace("\\", "/")
        text = path.read_text(encoding="utf-8")
        if rel != "core/host.js":
            assert "window.pywebview" not in text, f"{rel} 违规直接访问 window.pywebview，应改经 BHHost"
        assert "getToken" not in text, f"{rel} 违规暴露或引用 getToken"
    fc = (STATIC_DIR / "features" / "feature-center.js").read_text(encoding="utf-8")
    assert "createObjectURL" not in fc
    assert 'sandbox", "allow-scripts"' in fc
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "localStorage.setItem(TOKEN_KEY" not in app_js
    assert "localStorage.setItem('botheart_admin_token'" not in app_js
    bridge_js = (STATIC_DIR / "core" / "ext-bridge.js").read_text(encoding="utf-8")
    assert "currentAuthGen = msg.authGen" not in bridge_js


