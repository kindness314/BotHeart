"""语音合成（TTS）— 支持自建定制音色（OpenAI 兼容 /audio/speech）与自然神经语音（edge-tts）。

默认按「心」自述的声线定调（偏中低、清亮不甜腻、中等偏慢、常温微暖）配置参数；
后续训练好专属 CV/参考音色模型（如 GPT-SoVITS / CosyVoice / Fish-Speech）后，
仅需在 .env 配置 BOTHEART_TTS_BASE_URL（及可选 BOTHEART_TTS_VOICE / BOTHEART_TTS_MODEL）
即可无缝切换全端语音播报，无需改客户端代码。
"""
from __future__ import annotations

import asyncio
import collections
import logging
import re
import time
from urllib.parse import urlparse

import aiohttp

from botheart.config import settings

log = logging.getLogger(__name__)

MAX_TTS_TEXT_CHARS = 300
MAX_TTS_AUDIO_BYTES = 2 * 1024 * 1024
MAX_TTS_PER_MIN_PER_DEVICE = 30
MAX_TTS_QUEUE_WAITERS = 8
TTS_TOTAL_BUDGET_SEC = 16.0

_TTS_SEM = asyncio.Semaphore(2)
_TTS_WAITERS = 0
_TTS_RATE_BUCKETS: dict[str, collections.deque[float]] = {}
_SHARED_HTTP_SESSION: aiohttp.ClientSession | None = None
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class TtsRateLimited(RuntimeError):
    """单设备或全局 TTS 请求过频 / 队列拥挤。"""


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


def _check_device_rate_limit(device_id: str) -> None:
    key = device_id or "_global"
    now = time.monotonic()
    bucket = _TTS_RATE_BUCKETS.get(key)
    if bucket is None:
        if len(_TTS_RATE_BUCKETS) > 128:
            # 清理过期桶，防内存增长
            stale = [k for k, dq in _TTS_RATE_BUCKETS.items() if not dq or now - dq[-1] > 60.0]
            for k in stale:
                _TTS_RATE_BUCKETS.pop(k, None)
        bucket = collections.deque()
        _TTS_RATE_BUCKETS[key] = bucket
    while bucket and now - bucket[0] > 60.0:
        bucket.popleft()
    if len(bucket) >= MAX_TTS_PER_MIN_PER_DEVICE:
        raise TtsRateLimited("语音合成请求过于频繁，请稍后再试。")
    bucket.append(now)


def _get_shared_http_session() -> aiohttp.ClientSession:
    global _SHARED_HTTP_SESSION
    if _SHARED_HTTP_SESSION is None or _SHARED_HTTP_SESSION.closed:
        _SHARED_HTTP_SESSION = aiohttp.ClientSession(
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
        )
    return _SHARED_HTTP_SESSION


async def synthesize_speech_stream(text: str, *, device_id: str = ""):
    """流式语音合成生成器：逐块 yield (audio_chunk_bytes, mime_type)，降低首音等待。"""
    global _TTS_WAITERS
    clean = clean_tts_text(text)
    if not clean:
        raise ValueError("待合成语音文本为空。")
    if not settings.tts_enabled:
        raise RuntimeError("服务端语音合成未启用。")

    _check_device_rate_limit(device_id)
    if _TTS_WAITERS >= MAX_TTS_QUEUE_WAITERS:
        raise TtsRateLimited("当前语音合成排队较多，请稍后重试。")

    deadline = time.monotonic() + TTS_TOTAL_BUDGET_SEC
    _TTS_WAITERS += 1
    try:
        rem = deadline - time.monotonic()
        if rem <= 0.5:
            raise TimeoutError("语音合成排队超时。")
        async with asyncio.timeout(rem):
            async with _TTS_SEM:
                inner_rem = deadline - time.monotonic()
                if inner_rem <= 0.5:
                    raise TimeoutError("语音合成超时。")
                base = settings.tts_base_url.strip().rstrip("/")
                if base:
                    async for chunk, mime in _stream_custom_openai(clean, base, timeout_sec=inner_rem):
                        yield chunk, mime
                else:
                    async for chunk, mime in _stream_edge_tts(clean, timeout_sec=inner_rem):
                        yield chunk, mime
    finally:
        _TTS_WAITERS = max(0, _TTS_WAITERS - 1)


async def _stream_custom_openai(text: str, base_url: str, *, timeout_sec: float = 15.0):
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise RuntimeError("BOTHEART_TTS_BASE_URL 必须是合法的 http/https 地址。")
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
    session = _get_shared_http_session()
    total = 0
    async with session.post(
        url,
        json=payload,
        headers=headers,
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=max(1.0, timeout_sec)),
    ) as resp:
        if resp.status != 200:
            raw_err = await resp.content.read(4096)
            detail = raw_err.decode("utf-8", errors="replace")[:160]
            raise RuntimeError(f"定制 TTS 返回 HTTP {resp.status}: {detail}")
        mime = (resp.headers.get("Content-Type") or "audio/mpeg").split(";", 1)[0].strip().lower()
        async for chunk in resp.content.iter_chunked(8192):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_TTS_AUDIO_BYTES:
                raise RuntimeError("合成音频超出大小上限。")
            yield chunk, mime
        if total == 0:
            raise RuntimeError("定制 TTS 返回空音频。")


async def _stream_edge_tts(text: str, *, timeout_sec: float = 15.0):
    try:
        import edge_tts
    except ImportError as exc:
        raise RuntimeError("服务端未安装 edge-tts，且未配置定制 TTS 服务。") from exc

    voice = (settings.tts_voice or "zh-CN-XiaoyiNeural").strip()
    rate = (settings.tts_rate or "+6%").strip()
    pitch = (settings.tts_pitch or "-5Hz").strip()
    comm = edge_tts.Communicate(text, voice=voice, rate=rate, pitch=pitch)
    total = 0
    async with asyncio.timeout(max(1.0, timeout_sec)):
        async for chunk in comm.stream():
            if chunk.get("type") == "audio":
                data = chunk.get("data") or b""
                if not data:
                    continue
                total += len(data)
                if total > MAX_TTS_AUDIO_BYTES:
                    raise RuntimeError("合成音频超出大小上限。")
                yield data, "audio/mpeg"
    if total == 0:
        raise RuntimeError("自然语音合成未返回音频数据。")


async def synthesize_speech(text: str, *, device_id: str = "") -> tuple[bytes, str]:
    """将短文本合成为音频字节，返回 (audio_bytes, mime_type)。带单设备限流、有界排队与总时长预算。"""
    global _TTS_WAITERS
    clean = clean_tts_text(text)
    if not clean:
        raise ValueError("待合成语音文本为空。")
    if not settings.tts_enabled:
        raise RuntimeError("服务端语音合成未启用。")

    _check_device_rate_limit(device_id)
    if _TTS_WAITERS >= MAX_TTS_QUEUE_WAITERS:
        raise TtsRateLimited("当前语音合成排队较多，请稍后重试。")

    deadline = time.monotonic() + TTS_TOTAL_BUDGET_SEC
    _TTS_WAITERS += 1
    try:
        rem = deadline - time.monotonic()
        if rem <= 0.5:
            raise TimeoutError("语音合成排队超时。")
        async with asyncio.timeout(rem):
            async with _TTS_SEM:
                inner_rem = deadline - time.monotonic()
                if inner_rem <= 0.5:
                    raise TimeoutError("语音合成超时。")
                base = settings.tts_base_url.strip().rstrip("/")
                if base:
                    return await _synthesize_custom_openai(clean, base, timeout_sec=inner_rem)
                return await _synthesize_edge_tts(clean, timeout_sec=inner_rem)
    finally:
        _TTS_WAITERS = max(0, _TTS_WAITERS - 1)


async def _synthesize_custom_openai(text: str, base_url: str, *, timeout_sec: float = 15.0) -> tuple[bytes, str]:
    """调用自建或第三方 OpenAI 兼容 /audio/speech（适配 GPT-SoVITS / CosyVoice / Fish-Speech）。"""
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise RuntimeError("BOTHEART_TTS_BASE_URL 必须是合法的 http/https 地址。")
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
    session = _get_shared_http_session()
    async with session.post(
        url,
        json=payload,
        headers=headers,
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=max(1.0, timeout_sec)),
    ) as resp:
        if resp.status != 200:
            raw_err = await resp.content.read(4096)
            detail = raw_err.decode("utf-8", errors="replace")[:160]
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


async def _synthesize_edge_tts(text: str, *, timeout_sec: float = 15.0) -> tuple[bytes, str]:
    """使用微软自然神经语音（edge-tts），默认微调贴合「心」的声线：偏中低、干净克制、语速略慢。"""
    try:
        import edge_tts
    except ImportError as exc:
        raise RuntimeError("服务端未安装 edge-tts，且未配置定制 TTS 服务。") from exc

    voice = (settings.tts_voice or "zh-CN-XiaoyiNeural").strip()
    rate = (settings.tts_rate or "+6%").strip()
    pitch = (settings.tts_pitch or "-5Hz").strip()
    comm = edge_tts.Communicate(text, voice=voice, rate=rate, pitch=pitch)
    buf = bytearray()
    async with asyncio.timeout(max(1.0, timeout_sec)):
        async for chunk in comm.stream():
            if chunk.get("type") == "audio":
                data = chunk.get("data") or b""
                buf.extend(data)
                if len(buf) > MAX_TTS_AUDIO_BYTES:
                    raise RuntimeError("合成音频超出大小上限。")
    if not buf:
        raise RuntimeError("自然语音合成未返回音频数据。")
    return bytes(buf), "audio/mpeg"
