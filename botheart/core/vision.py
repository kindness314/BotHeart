"""图片理解：视觉模型描述图片内容。

配置 vision_model 后启用；base_url/api_key 留空时复用主 LLM 的接口。
描述以文本注入上下文（而非多模态内联）——QQ 图片地址会过期，文本描述可随
历史落库，后续轮次仍能引用图片内容。
"""
from __future__ import annotations

import logging

from openai import AsyncOpenAI

from botheart.config import settings
from botheart.guardrails import GuardrailBlocked, get_guardrails

log = logging.getLogger(__name__)

_DESCRIBE_PROMPT = (
    "用一两句话描述这张图片：画面主体是什么、图中文字（如有）、整体语境。"
    "是表情包就点出它表达的情绪或调侃意味。只输出描述本身，不要多余解释。"
)


async def describe_image(url: str) -> str:
    """视觉模型描述图片；未配置或失败返回空串（调用方走 OCR 兜底）。"""
    if not settings.vision_model:
        return ""
    api_key = settings.vision_api_key or settings.llm_api_key
    if not api_key:
        return ""
    try:
        client = AsyncOpenAI(
            base_url=settings.vision_base_url or settings.llm_base_url,
            api_key=api_key,
            max_retries=0,
        )
        kwargs: dict = {}
        # deepseek-flash 是推理模型：不关 thinking 时推理会烧光 max_tokens 导致输出为空
        # （实测 800 token 全被 reasoning 吃掉，finish_reason=length）。描述任务不需要深思
        if "deepseek" in settings.vision_model:
            kwargs["extra_body"] = {"thinking": {"type": "disabled"}}
        async with get_guardrails().request(
            settings.vision_base_url or settings.llm_base_url, settings.vision_model, "vision"
        ) as call:
            resp = await client.chat.completions.create(
                model=settings.vision_model,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": _DESCRIBE_PROMPT},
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
