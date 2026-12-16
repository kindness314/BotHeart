"""语音转写（ASR）— OpenAI 兼容 /audio/transcriptions 接口。

链路：onebot get_record（NapCat 直接输出 mp3，免 ffmpeg 转 silk）
→ multipart POST {asr_base_url}/audio/transcriptions → 文字。
默认关闭（asr_enabled=False）；转写失败返回 None，调用方降级为 [语音] 占位。
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from botheart.config import settings
from botheart.logging import get_logger
from botheart.guardrails import GuardrailBlocked, get_guardrails

log = get_logger(__name__)

_MAX_AUDIO_BYTES = 25 * 1024 * 1024  # 与 whisper 类接口的常见上限对齐


def _is_public_ip(raw_addr: str) -> bool:
    """严格判定 IP 属于公网地址，拦截内网、回环、链路本地、NAT64/6to4/Teredo 及 DENY 网段。"""
    if "%" in raw_addr:
        return False
    try:
        addr = ipaddress.ip_address(raw_addr)
    except ValueError:
        return False
    nat64_wk = ipaddress.IPv6Network("64:ff9b::/96")
    nat64_local = ipaddress.IPv6Network("64:ff9b:1::/48")
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.scope_id is not None or addr.sixtofour or addr.teredo or addr in nat64_wk or addr in nat64_local:
            return False
        if addr.ipv4_mapped:
            addr = addr.ipv4_mapped
    if (
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False
    denied = os.environ.get("SANDBOX_DENY_IPV4", "").strip()
    if denied and isinstance(addr, ipaddress.IPv4Address):
        for item in denied.split(","):
            item = item.strip()
            if not item:
                continue
            try:
                if addr in ipaddress.IPv4Network(item, strict=False):
                    return False
            except ValueError:
                continue
    return True


def _is_public_http_url(raw_url: str) -> bool:
    """仅允许指向公网 IP 的 http/https URL，阻断内网/回环/元数据/NAT64 SSRF。"""
    try:
        parsed = urlsplit((raw_url or "").strip())
    except ValueError:
        return False
    if (parsed.scheme or "").lower() not in {"http", "https"}:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").strip()
    if not host:
        return False
    try:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError:
        return False
    if not (1 <= port <= 65535):
        return False
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        if not _is_public_ip(str(info[4][0])):
            return False
    return True


_ALLOWED_AUDIO_EXTENSIONS = frozenset({
    ".mp3", ".wav", ".ogg", ".opus", ".m4a", ".aac", ".amr", ".flac", ".webm", ".silk", ".slk", ".mp4",
})


def _looks_like_audio(head: bytes) -> bool:
    """魔数嗅探常见语音格式，拒绝把数据库/日志/密钥文件上传给外部 ASR 接口。"""
    if len(head) < 4:
        return False
    if head.startswith((b"ID3", b"OggS", b"fLaC", b"#!AMR", b"#!SILK", b"\x02#!SILK")):
        return True
    if head[:4] == b"RIFF" and len(head) >= 12 and head[8:12] == b"WAVE":
        return True
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return True
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return True
    # MP3 / ADTS AAC 帧同步头（0xFFE0 掩码，排除全 0xFF 填充）
    if head[0] == 0xFF and (head[1] & 0xE0) == 0xE0 and head[1] != 0xFF:
        return True
    return False


def _is_allowed_local_audio(raw_path: str) -> Path | None:
    """本地音频路径必须位于 data_dir 内、非符号链接且后缀为音频白名单，防任意文件外泄。"""
    cleaned = raw_path.strip()
    if cleaned.lower().startswith("file://"):
        cleaned = cleaned[7:]
    if not cleaned or cleaned.startswith(("\\\\", "//")):
        return None
    try:
        candidate = Path(cleaned)
        if candidate.drive.startswith("\\\\") or candidate.is_symlink():
            log.warning("拒绝读取 UNC 或符号链接本地音频路径: %s", candidate)
            return None
        resolved = candidate.resolve()
        allowed_root = Path(settings.data_dir).resolve()
        if not resolved.is_relative_to(allowed_root):
            log.warning("拒绝读取 data_dir 之外的本地音频路径: %s", resolved)
            return None
        if resolved.suffix.lower() not in _ALLOWED_AUDIO_EXTENSIONS:
            log.warning("拒绝读取非音频后缀的本地文件: %s", resolved.name)
            return None
        return resolved
    except OSError:
        return None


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
        if path and not path.lower().startswith(("http://", "https://")):
            # 同步 resolve/stat/read 最大 25MB：放线程池并限定 data_dir 边界；范围外时允许回退尝试 url（R8-10）
            def _read_local() -> bytes | None:
                p = _is_allowed_local_audio(path)
                if p is not None and p.is_file() and p.stat().st_size <= _MAX_AUDIO_BYTES:
                    raw = p.read_bytes()
                    if not _looks_like_audio(raw[:16]):
                        log.warning("拒绝上传非音频魔数的本地文件到 ASR: %s", p.name)
                        return None
                    return raw
                return None
            local_bytes = await asyncio.to_thread(_read_local)
            if local_bytes is not None:
                return local_bytes
        remote_url = url or (path if path.lower().startswith(("http://", "https://")) else "")
        if remote_url:
            get_guardrails().check_open()
            if not await asyncio.to_thread(_is_public_http_url, remote_url):
                log.warning("拒绝下载非公网音频 URL: %s", file_id)
                return None
            source = urlsplit(remote_url)
            provider = f"{source.scheme}://{source.netloc}"
            from botheart.media.images import _PublicResolver
            connector = aiohttp.TCPConnector(resolver=_PublicResolver(), use_dns_cache=False)
            async with get_guardrails().request(provider, operation="audio_download", billable=False):
                async with aiohttp.ClientSession(
                    connector=connector,
                    trust_env=False,
                    auto_decompress=False,
                    cookie_jar=aiohttp.DummyCookieJar(),
                ) as s:
                    async with s.get(
                        remote_url,
                        allow_redirects=False,
                        headers={"Accept-Encoding": "identity"},
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as r:
                        if r.status == 200:
                            if r.headers.get("Content-Encoding", "identity").lower() not in ("", "identity"):
                                return None
                            if r.content_length is not None and r.content_length > _MAX_AUDIO_BYTES:
                                return None
                            # 流式读取并硬性截断，避免全量读入超大文件。
                            buf = bytearray()
                            async for chunk in r.content.iter_chunked(65536):
                                buf.extend(chunk)
                                if len(buf) > _MAX_AUDIO_BYTES:
                                    return None
                            if not _looks_like_audio(bytes(buf[:16])):
                                log.warning("拒绝上传非音频魔数的远端文件到 ASR: %s", file_id)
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
            async with aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar()) as s:
                async with s.post(
                    url,
                    data=form,
                    headers={"Authorization": f"Bearer {key}"},
                    allow_redirects=False,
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
