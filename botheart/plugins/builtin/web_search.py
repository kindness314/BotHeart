"""联网搜索插件：web_search 工具。

供应商：
- bing（默认）：免 key，抓取 bing.com 结果页 HTML。免配置即可用，但页面结构
  变动会失效（此时改配 bocha/tavily）。
- bocha（博查）：中文优化，POST api.bochaai.com，需 search_api_key。
- tavily：POST api.tavily.com，需 search_api_key。

结果以紧凑文本返回给 LLM（标题/摘要/链接），由 LLM 组织回答并注明来源。
"""
from __future__ import annotations

import html
import re
import time
from collections import OrderedDict

import httpx

from botheart.config import settings
from botheart.guardrails import GuardrailBlocked
from botheart.plugins.base import BotPlugin, PluginContext

plugin = BotPlugin(
    name="web_search",
    description="联网搜索",
    version="1.0",
    author="BotHeart",
)

_TIMEOUT = 15.0
_MAX_RESULTS = 5
_CACHE_TTL_S = 300.0
_CACHE_MAX = 64
_SEARCH_CACHE: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
_TAG_RE = re.compile(r"<[^>]+>")
_BING_BLOCK_RE = re.compile(r'<li class="b_algo".*?</li>', re.DOTALL)
_BING_TITLE_RE = re.compile(r'<h2[^>]*><a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL)
_BING_SNIPPET_RE = re.compile(r'<p[^>]*>(.*?)</p>', re.DOTALL)


def _strip_tags(raw: str) -> str:
    return html.unescape(_TAG_RE.sub("", raw)).strip()

def _unwrap_bing_url(url: str) -> str:
    """bing 结果链接是跳转壳（/ck/a?...&u=a1<base64url>），解码 u= 还原原始 URL；失败返回原样。"""
    url = html.unescape(url)  # href 里的查询串是 &amp; 转义的
    if "bing.com/ck/" not in url:
        return url
    try:
        from urllib.parse import parse_qs, urlparse

        u = parse_qs(urlparse(url).query).get("u", [""])[0]
        if u.startswith("a1"):
            import base64

            raw = u[2:]
            raw += "=" * (-len(raw) % 4)
            real = base64.urlsafe_b64decode(raw).decode("utf-8", errors="strict")
            if real.startswith(("http://", "https://")):
                return real
    except Exception:
        pass
    return url


def _format(results: list[tuple[str, str, str]]) -> str:
    """(title, snippet, url) 列表 → 紧凑文本。"""
    if not results:
        return "没搜到结果"
    lines = []
    for i, (title, snippet, url) in enumerate(results[:_MAX_RESULTS], 1):
        line = f"{i}. {title}"
        if snippet:
            line += f" — {snippet[:150]}"
        lines.append(f"{line}\n   {url}")
    return "\n".join(lines)


_MAX_SEARCH_BYTES = 2 * 1024 * 1024


async def _read_bounded_httpx_text(resp: httpx.Response) -> str:
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes(65536):
        total += len(chunk)
        if total > _MAX_SEARCH_BYTES:
            break
        chunks.append(chunk)
    return b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")


def _is_allowed_bing_url(url: httpx.URL) -> bool:
    host = (url.host or "").lower()
    return (
        url.scheme == "https"
        and not url.userinfo
        and url.port in (None, 443)
        and (host == "bing.com" or host.endswith(".bing.com"))
    )


async def _search_bing(ctx: PluginContext, query: str) -> list[tuple[str, str, str]]:
    """免 key 抓取必应结果页；仅允许同域 HTTPS *.bing.com 重定向（防地区 302 失败且杜绝跨站 SSRF）。"""
    async with ctx.guardrails.request("https://www.bing.com", operation="search", billable=False):
        async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, trust_env=False) as client:
            target = httpx.URL("https://www.bing.com/search", params={"q": query, "setlang": "zh-CN"})
            html_text = ""
            for _hop in range(4):
                if hasattr(client, "stream"):
                    async with client.stream("GET", target, headers={"User-Agent": _UA}) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            loc = resp.headers.get("location", "").strip()
                            if not loc or _hop == 3:
                                resp.raise_for_status()
                            next_url = target.join(loc)
                            if not _is_allowed_bing_url(next_url):
                                raise ValueError(f"已拒绝必应非同域重定向: {next_url.host}")
                            target = next_url
                            continue
                        resp.raise_for_status()
                        html_text = await _read_bounded_httpx_text(resp)
                        break
                else:
                    resp = await client.get(str(target), headers={"User-Agent": _UA})
                    resp.raise_for_status()
                    html_text = str(getattr(resp, "text", "") or "")[:_MAX_SEARCH_BYTES]
                    break
    out = []
    for block in _BING_BLOCK_RE.findall(html_text):
        m = _BING_TITLE_RE.search(block)
        if not m:
            continue
        url, title_html = m.group(1), m.group(2)
        p = _BING_SNIPPET_RE.search(block)
        out.append((_strip_tags(title_html), _strip_tags(p.group(1)) if p else "", _unwrap_bing_url(url)))
    return out


async def _search_bocha(ctx: PluginContext, query: str) -> list[tuple[str, str, str]]:
    """博查 Web Search API（按请求固定计费）。"""
    async with ctx.guardrails.request("https://api.bochaai.com/v1", operation="search") as call:
        async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, trust_env=False) as client:
            async with client.stream(
                "POST",
                "https://api.bochaai.com/v1/web-search",
                json={"query": query, "count": _MAX_RESULTS, "summary": True},
                headers={"Authorization": f"Bearer {settings.search_api_key}"},
            ) as resp:
                resp.raise_for_status()
                body_text = await _read_bounded_httpx_text(resp)
        call.record_usage({})
    import json
    pages = ((json.loads(body_text).get("data") or {}).get("webPages") or {}).get("value") or []
    return [(p.get("name", ""), p.get("summary") or p.get("snippet", ""), p.get("url", "")) for p in pages]


async def _search_tavily(ctx: PluginContext, query: str) -> list[tuple[str, str, str]]:
    """Tavily Search API（按请求固定计费）。"""
    async with ctx.guardrails.request("https://api.tavily.com", operation="search") as call:
        async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, trust_env=False) as client:
            async with client.stream(
                "POST",
                "https://api.tavily.com/search",
                json={"query": query, "max_results": _MAX_RESULTS},
                headers={"Authorization": f"Bearer {settings.search_api_key}"},
            ) as resp:
                resp.raise_for_status()
                body_text = await _read_bounded_httpx_text(resp)
        call.record_usage({})
    import json
    return [(r.get("title", ""), r.get("content", ""), r.get("url", "")) for r in json.loads(body_text).get("results") or []]


@plugin.tool(
    "web_search",
    description=(
        "需要核实外部事实、出处或会变化的信息且来源未知时使用，返回标题、摘要和链接。"
        "已有明确链接优先直接读取；闲聊、改写已有文本、查询自己的任务或记忆无需联网搜索。"
        "搜索摘要可能过时或不准确，关键结论应读取官方或原始来源并核对日期；"
        "已有足够证据不重复搜索，来源无法访问或证据不足时明确说明。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "搜索关键词，精炼一点"},
        },
        "required": ["query"],
    },
)
async def _web_search(ctx: PluginContext, query: str = "") -> str:
    q = (query or "").strip()
    if not q:
        return "缺少搜索关键词"
    provider = settings.search_provider
    cache_key = (provider, q.lower())
    now = time.monotonic()
    cached = _SEARCH_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < _CACHE_TTL_S:
        _SEARCH_CACHE.move_to_end(cache_key)
        return cached[1]
    try:
        if provider == "bocha":
            if not settings.search_api_key:
                return "bocha 搜索需要配置 search_api_key"
            results = await _search_bocha(ctx, q)
        elif provider == "tavily":
            if not settings.search_api_key:
                return "tavily 搜索需要配置 search_api_key"
            results = await _search_tavily(ctx, q)
        else:
            results = await _search_bing(ctx, q)
    except GuardrailBlocked:
        raise
    except Exception as exc:
        return f"搜索失败（{type(exc).__name__}），请稍后重试"
    formatted = _format(results)
    if results:
        _SEARCH_CACHE[cache_key] = (time.monotonic(), formatted)
        if len(_SEARCH_CACHE) > _CACHE_MAX:
            _SEARCH_CACHE.popitem(last=False)
    return formatted
