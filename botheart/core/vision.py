"""图片理解：视觉模型描述图片内容。

配置 vision_model 后启用；base_url/api_key 留空时复用主 LLM 的接口。
描述以文本注入上下文（而非多模态内联）——QQ 图片地址会过期，文本描述可随
历史落库，后续轮次仍能引用图片内容。

`file://` 地址（适配器解密后落在 data_dir 下的入站图片）视觉接口拉不到，
在这里读成 data URL 再发送。
"""
from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path
from urllib.parse import urlparse, urlsplit
from urllib.request import url2pathname

import aiohttp
from openai import AsyncOpenAI

from botheart.config import settings
from botheart.guardrails import GuardrailBlocked, get_guardrails

log = logging.getLogger(__name__)

_DESCRIBE_PROMPT = (
    "用一两句话描述这张图片：画面主体是什么、图中文字（如有）、整体语境。"
    "是表情包就点出它表达的情绪或调侃意味。只输出描述本身，不要多余解释。"
)

# 本地图片上限：超过则不送视觉模型（base64 后请求体过大）
_LOCAL_IMAGE_MAX_BYTES = 4 * 1024 * 1024


def _sniff_image_mime(head: bytes) -> str:
    """按文件头判断图片类型；不认识返回空串。"""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _local_image_data_url(url: str) -> str:
    """file:// 图片 → data URL。只读 data_dir 之下且非符号链接/非 UNC 的文件；越界/过大/非图片返回空串。"""
    parsed = urlparse(url)
    if parsed.netloc not in ("", "localhost"):
        return ""
    try:
        local_str = url2pathname(parsed.path)
        if not local_str or local_str.startswith(("\\\\", "//")):
            log.warning("拒绝读取 UNC 网络共享本地图片路径")
            return ""
        raw_path = Path(local_str)
        if raw_path.drive.startswith("\\\\") or raw_path.is_symlink():
            log.warning("拒绝读取 UNC 或符号链接本地图片: %s", raw_path)
            return ""
        path = raw_path.resolve()
        root = Path(settings.data_dir).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            log.warning("拒绝读取 data_dir 之外或不存在的本地图片: %s", path)
            return ""
        if path.stat().st_size > _LOCAL_IMAGE_MAX_BYTES:
            log.warning("本地图片超过 %d 字节，跳过视觉描述: %s", _LOCAL_IMAGE_MAX_BYTES, path)
            return ""
        data = path.read_bytes()
    except (OSError, ValueError):
        log.warning("读取本地图片失败: %s", url, exc_info=True)
        return ""
    mime = _sniff_image_mime(data[:12])
    if not mime:
        return ""
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


_ALLOWED_DATA_IMAGE_PREFIXES = (
    "data:image/png;base64,",
    "data:image/jpeg;base64,",
    "data:image/gif;base64,",
    "data:image/webp;base64,",
)


async def _fetch_public_image_data_url(raw_url: str) -> str:
    """安全拉取公网图片并转为 data URL，阻断本地视觉后端 DNS 重绑定/302 SSRF。"""
    from botheart.media.images import _PublicResolver

    connector = aiohttp.TCPConnector(resolver=_PublicResolver(), use_dns_cache=False, force_close=True)
    timeout = aiohttp.ClientTimeout(total=10, connect=4, sock_read=6)
    try:
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            trust_env=False,
            auto_decompress=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            headers={"Accept-Encoding": "identity"},
        ) as session:
            async with session.get(raw_url, allow_redirects=False) as resp:
                if resp.status != 200:
                    return ""
                if resp.headers.get("Content-Encoding", "identity").lower() not in ("", "identity"):
                    return ""
                if resp.content_length is not None and resp.content_length > _LOCAL_IMAGE_MAX_BYTES:
                    return ""
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    if len(buf) + len(chunk) > _LOCAL_IMAGE_MAX_BYTES:
                        return ""
                    buf.extend(chunk)
                data = bytes(buf)
    except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
        return ""
    mime = _sniff_image_mime(data[:12])
    if not mime:
        return ""
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _is_local_or_private_endpoint(raw_url: str) -> bool:
    """判断视觉模型后端是否指向本机/内网/NAT64 地址（Ollama/vLLM 等）；无法解析的占位主机返回 False。"""
    import socket
    from botheart.core.asr import _is_public_ip

    parsed = urlsplit((raw_url or "").strip())
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or host.endswith((".local", ".internal", ".ts.net")):
        return True
    try:
        import ipaddress
        ipaddress.ip_address(host.split("%", 1)[0])
        return not _is_public_ip(host)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme.lower() == "https" else 80), type=socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        if not _is_public_ip(str(info[4][0])):
            return True
    return False


def _is_safe_http_image_syntax(raw_url: str) -> bool:
    """同步拦截明显不安全的 http(s) 图片 URL（凭据、控制字符、非标准数字/十六进制/八进制 IP、非公网字面量 IP）。"""
    import ipaddress
    import re as _re
    from botheart.core.asr import _is_public_ip

    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return False
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in raw_url):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "0.0.0.0") or host.endswith((".local", ".internal")):
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    if _re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9a-fx]+))*", host):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return False
        return _is_public_ip(host)
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        return _is_public_ip(host)
    except ValueError:
        return True


def _validate_data_image_url(cleaned: str) -> bool:
    """校验内联 data:image/* URL 大小上限与魔数，阻断伪造或超大 data URL。"""
    low = cleaned.lower()
    matched_prefix = next((p for p in _ALLOWED_DATA_IMAGE_PREFIXES if low.startswith(p)), None)
    if matched_prefix is None:
        return False
    max_len = 64 + (_LOCAL_IMAGE_MAX_BYTES + 2) // 3 * 4
    if len(cleaned) > max_len:
        return False
    expected_mime = matched_prefix[5:].split(";", 1)[0]
    encoded = cleaned[len(matched_prefix):]
    try:
        raw = base64.b64decode(encoded, validate=True)
    except Exception:
        return False
    if not raw or len(raw) > _LOCAL_IMAGE_MAX_BYTES:
        return False
    return _sniff_image_mime(raw[:12]) == expected_mime


async def describe_image(url: str, *, prompt: str = _DESCRIBE_PROMPT, allow_local: bool = False) -> str:
    """视觉模型描述图片；未配置或失败返回空串（调用方走 OCR 兜底）。"""
    if not settings.vision_model:
        return ""
    api_key = settings.vision_api_key or settings.llm_api_key
    if not api_key:
        return ""
    get_guardrails().check_open()
    base_url = settings.vision_base_url or settings.llm_base_url
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    scheme = urlsplit(cleaned).scheme.lower()
    if scheme == "data":
        if not _validate_data_image_url(cleaned):
            log.warning("拒绝非法或魔数不匹配的 data URL 送入视觉模型")
            return ""
        url = cleaned
    elif scheme == "file":
        if not allow_local:
            log.warning("拒绝未经内部授权的 file:// 图片送入视觉模型")
            return ""
        url = await asyncio.to_thread(_local_image_data_url, cleaned)
        if not url:
            return ""
    elif scheme in ("http", "https"):
        if not _is_safe_http_image_syntax(cleaned):
            log.warning("拒绝明显不安全的图片 URL 送入视觉模型")
            return ""
        # 若视觉接口部署在本地/内网（如 Ollama/vLLM），由本侧经公网解析器先拉取并转 data URL，防重定向/DNS 重绑定 SSRF
        from botheart.core.asr import _is_public_http_url
        if await asyncio.to_thread(_is_local_or_private_endpoint, base_url):
            if not await asyncio.to_thread(_is_public_http_url, cleaned):
                log.warning("本地视觉接口拒绝访问非公网图片 URL")
                return ""
            url = await _fetch_public_image_data_url(cleaned)
            if not url:
                log.warning("本地视觉接口安全预拉取图片失败，已拒绝透传原始 URL")
                return ""
        else:
            url = cleaned
    else:
        log.warning("拒绝不支持的图片 URL 协议: %s", scheme)
        return ""
    client: AsyncOpenAI | None = None
    try:
        from botheart.core.llm import LLMClient
        client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            max_retries=0,
        )
        kwargs: dict = {}
        # 仅在受支持供应商白名单上为 deepseek 模型关闭 thinking，避免第三方兼容接口报 400
        vision_host = (urlparse(base_url).hostname or "").lower()
        if "deepseek" in settings.vision_model.lower() and vision_host in LLMClient._THINKING_OFF_HOSTS:
            kwargs["extra_body"] = {"thinking": {"type": "disabled"}}
        async with get_guardrails().request(
            base_url, settings.vision_model, "vision"
        ) as call:
            resp = await client.chat.completions.create(
                model=settings.vision_model,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": url}},
                        ]
                    }
                ],
                max_tokens=800,
                timeout=settings.llm_timeout_s,
                **kwargs,
            )
            call.record_usage(getattr(resp, "usage", None))
        return (resp.choices[0].message.content or "").strip()
    except GuardrailBlocked:
        raise
    except Exception:
        log.warning("视觉模型描述图片失败", exc_info=True)
        return ""
    finally:
        if client is not None:
            try:
                await client.close()
            except Exception:
                pass
