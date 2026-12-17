"""语音合成（TTS）— 支持自建定制音色（OpenAI 兼容 /audio/speech）与自然神经语音（edge-tts）。

默认按「心」自述的声线定调（偏中低、清亮不甜腻、中等偏慢、常温微暖）配置参数；
后续训练好专属 CV/参考音色模型（如 GPT-SoVITS / CosyVoice / Fish-Speech）后，
仅需在 .env 配置 BOTHEART_TTS_BASE_URL（及可选 BOTHEART_TTS_VOICE / BOTHEART_TTS_MODEL）
即可无缝切换全端语音播报，无需改客户端代码。
"""
from __future__ import annotations

import asyncio
import logging
import re

import aiohttp

from botheart.config import settings

log = logging.getLogger(__name__)

MAX_TTS_TEXT_CHARS = 300
MAX_TTS_AUDIO_BYTES = 2 * 1024 * 1024
_TTS_SEM = asyncio.Semaphore(2)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_tts_text(raw: str) -> str:
    text = _CONTROL_RE.sub("", raw or "")
    text = re.sub(r"https?://\S+", "链接", text)
    text = re.sub(r"[*`#_~]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_TTS_TEXT_CHARS:
        text = text[:MAX_TTS_TEXT_CHARS]
    return text


def tts_configured() -> bool:
    if not settings.tts_enabled:
        return False
    if settings.tts_base_url.strip():
        return True
    try:
        import edge_tts  # noqa: F401
        return True
    except ImportError:
        return False


async def synthesize_speech(text: str) -> tuple[bytes, str]:
    """将短文本合成为音频字节，返回 (audio_bytes, mime_type)。"""
    clean = clean_tts_text(text)
    if not clean:
        raise ValueError("待合成语音文本为空。")
    if not settings.tts_enabled:
        raise RuntimeError("服务端语音合成未启用。")

    async with _TTS_SEM:
        base = settings.tts_base_url.strip().rstrip("/")
        if base:
            return await _synthesize_custom_openai(clean, base)
        return await _synthesize_edge_tts(clean)


async def _synthesize_custom_openai(text: str, base_url: str) -> tuple[bytes, str]:
    """调用自建或第三方 OpenAI 兼容 /audio/speech（适配 GPT-SoVITS / CosyVoice / Fish-Speech）。"""
    url = base_url if base_url.endswith("/audio/speech") else f"{base_url}/audio/speech"
    headers = {"Content-Type": "application/json"}
    if settings.tts_api_key:
        headers["Authorization"] = f"Bearer {settings.tts_api_key}"
    payload = {
        "model": settings.tts_model or "tts-1",
        "voice": settings.tts_voice or "xin",
        "input": text,
        "response_format": "mp3",
        "speed": settings.tts_speed,
    }
    async with aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar()) as session:
        async with session.post(
            url,
            json=payload,
            headers=headers,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            if resp.status != 200:
                detail = (await resp.text())[:160]
                raise RuntimeError(f"定制 TTS 返回 HTTP {resp.status}: {detail}")
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(32768):
                buf.extend(chunk)
                if len(buf) > MAX_TTS_AUDIO_BYTES:
                    raise RuntimeError("合成音频超出大小上限。")
            if not buf:
                raise RuntimeError("定制 TTS 返回空音频。")
            mime = (resp.headers.get("Content-Type") or "audio/mpeg").split(";", 1)[0].strip().lower()
            return bytes(buf), mime


async def _synthesize_edge_tts(text: str) -> tuple[bytes, str]:
    """使用微软自然神经语音（edge-tts），默认微调贴合「心」的声线：偏中低、干净克制、语速略慢。"""
    try:
        import edge_tts
    except ImportError as exc:
        raise RuntimeError("服务端未安装 edge-tts，且未配置定制 TTS 服务。") from exc

    voice = (settings.tts_voice or "zh-CN-XiaoxiaoNeural").strip()
    rate = (settings.tts_rate or "-6%").strip()
    pitch = (settings.tts_pitch or "-6Hz").strip()
    comm = edge_tts.Communicate(text, voice=voice, rate=rate, pitch=pitch)
    buf = bytearray()
    async with asyncio.timeout(15):
        async for chunk in comm.stream():
            if chunk.get("type") == "audio":
                data = chunk.get("data") or b""
                buf.extend(data)
                if len(buf) > MAX_TTS_AUDIO_BYTES:
                    raise RuntimeError("合成音频超出大小上限。")
    if not buf:
        raise RuntimeError("自然语音合成未返回音频数据。")
    return bytes(buf), "audio/mpeg"
