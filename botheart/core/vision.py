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
from urllib.parse import urlparse
from urllib.request import url2pathname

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
    """file:// 图片 → data URL。只读 data_dir 之下的文件；越界/过大/非图片返回空串。"""
    parsed = urlparse(url)
    if parsed.netloc not in ("", "localhost"):
        return ""
    try:
        path = Path(url2pathname(parsed.path)).resolve()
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


async def describe_image(url: str, *, prompt: str = _DESCRIBE_PROMPT) -> str:
    """视觉模型描述图片；未配置或失败返回空串（调用方走 OCR 兜底）。"""
    if not settings.vision_model:
        return ""
    api_key = settings.vision_api_key or settings.llm_api_key
    if not api_key:
        return ""
    base_url = settings.vision_base_url or settings.llm_base_url
    if url.startswith("file://"):
        url = await asyncio.to_thread(_local_image_data_url, url)
        if not url:
            return ""
    elif url.lower().startswith(("http://", "https://")):
        # 若视觉接口部署在本地/内网（如 Ollama/vLLM），拒绝把非公网入站 image_url 透传给后端防 SSRF
        from botheart.core.asr import _is_public_http_url
        if not await asyncio.to_thread(_is_public_http_url, base_url):
            if not await asyncio.to_thread(_is_public_http_url, url):
                log.warning("本地视觉接口拒绝访问非公网图片 URL")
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
