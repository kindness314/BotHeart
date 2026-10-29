"""语音转写（ASR）— OpenAI 兼容 /audio/transcriptions 接口。

链路：onebot get_record（NapCat 直接输出 mp3，免 ffmpeg 转 silk）
→ multipart POST {asr_base_url}/audio/transcriptions → 文字。
默认关闭（asr_enabled=False）；转写失败返回 None，调用方降级为 [语音] 占位。
"""
from __future__ import annotations

from pathlib import Path
import asyncio
from urllib.parse import urlsplit

import aiohttp

from botheart.config import settings
from botheart.logging import get_logger
from botheart.guardrails import GuardrailBlocked, get_guardrails

log = get_logger(__name__)

_MAX_AUDIO_BYTES = 25 * 1024 * 1024  # 与 whisper 类接口的常见上限对齐


async def transcribe_voice(client, file_id: str) -> str | None:
    """把 onebot record 段的 file 标识转写为文字；失败返回 None（不阻断消息流）。

    client: OneBot11Client（用 call_action 调 get_record）。
    """
    if not settings.asr_enabled or not settings.asr_model:
        return None
    if not file_id:
        return None
    get_guardrails().check_open()
    audio = await _fetch_audio(client, file_id)
    if audio is None:
        return None
    return await _transcribe(audio)


async def _fetch_audio(client, file_id: str) -> bytes | None:
    """get_record 拿音频字节（out_format=mp3：NapCat 侧转码，免本机 silk 解码）。"""
    try:
        resp = await client.call_action(
            "get_record", {"file": file_id, "out_format": "mp3"}
        )
    except GuardrailBlocked:
        raise
    except Exception:
        log.warning("get_record 调用异常", exc_info=True)
        return None
    if not resp or resp.get("status") == "failed":
        log.warning("get_record 失败: %s", file_id)
        return None
    data = resp.get("data") or {}
    # NapCat 返回容器/本机内路径（同进程可读）；http(s) url 则走下载
    path = data.get("file") or data.get("path") or ""
    url = data.get("url") or ""
    try:
        if path and not path.startswith("http"):
            p = Path(path.replace("file://", ""))
            # 同步 stat/read 最大 25MB：放线程池，避免阻塞事件循环
            def _read_local() -> bytes | None:
                if p.exists() and p.stat().st_size <= _MAX_AUDIO_BYTES:
                    return p.read_bytes()
                return None
            return await asyncio.to_thread(_read_local)
        if url or path.startswith("http"):
            source = urlsplit(url or path)
            provider = f"{source.scheme}://{source.netloc}"
            async with get_guardrails().request(provider, operation="audio_download", billable=False):
                async with aiohttp.ClientSession() as s:
                    async with s.get(url or path, timeout=aiohttp.ClientTimeout(total=15)) as r:
                        if r.status == 200:
                            # 流式读取并硬性截断，避免全量读入超大文件。
                            buf = bytearray()
                            async for chunk in r.content.iter_chunked(65536):
                                buf.extend(chunk)
                                if len(buf) > _MAX_AUDIO_BYTES:
                                    return None
                            return bytes(buf)
    except GuardrailBlocked:
        raise
    except Exception:
        log.warning("读取语音文件失败: %s", file_id, exc_info=True)
    return None


async def _transcribe(audio: bytes) -> str | None:
    """POST OpenAI 兼容 /audio/transcriptions（multipart）。"""
    if not audio:
        return None
    base = (settings.asr_base_url or settings.llm_base_url).rstrip("/")
    key = settings.asr_api_key or settings.llm_api_key
    if not key:
        log.warning("ASR 已开启但无可用 API Key")
        return None
    url = base + "/audio/transcriptions"
    form = aiohttp.FormData()
    form.add_field("model", settings.asr_model)
    form.add_field("file", audio, filename="voice.mp3", content_type="audio/mpeg")
    try:
        async with get_guardrails().request(base, settings.asr_model, "asr") as call:
            async with aiohttp.ClientSession() as s:
                async with s.post(
                    url,
                    data=form,
                    headers={"Authorization": f"Bearer {key}"},
                    timeout=aiohttp.ClientTimeout(total=settings.llm_timeout_s),
                ) as r:
                    r.raise_for_status()
                    data = await r.json(content_type=None)
                    call.record_usage(data.get("usage"))
                    text = (data.get("text") or "").strip()
            return text or None
    except GuardrailBlocked:
        raise
    except Exception:
        log.warning("ASR 请求失败", exc_info=True)
        return None
