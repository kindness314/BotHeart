"""Fetch video inputs for an already authorized turn."""
from __future__ import annotations

import asyncio
import base64
import binascii
import html
import ipaddress
import json
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urljoin

import aiohttp
from yarl import URL

from botheart.media.images import _attachment_url
from botheart.plugins.builtin.public_reader import _LABEL, _public_ip, _public_session
from botheart.sandbox.docker_backend import DockerBackend
from botheart.sandbox.executor_network import DENIED_IPV4

if TYPE_CHECKING:
    from botheart.sandbox.manager import SandboxManager

_MAX_URL = 4096
_MAX_MEDIA_BYTES = DockerBackend.MAX_FILE_BYTES
_MAX_CAPTION_BYTES = 256 * 1024
_MAX_CAPTION_TEXT = 10_000
_DIRECT_TIMEOUT = 18
_MAX_REDIRECTS = 3
_PLATFORM_TIMEOUT = 55
_PLATFORM_TASK_TIMEOUT = 35
_YOUTUBE_HOSTS = frozenset({'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtu.be'})
_BILIBILI_HOSTS = frozenset({'bilibili.com', 'www.bilibili.com', 'm.bilibili.com', 'b23.tv'})
_YOUTUBE_ID = r'[A-Za-z0-9_-]{11}'
_BILIBILI_VIDEO = r'/video/(BV[A-Za-z0-9]{10}|av[1-9][0-9]{0,15})/?'
_BILIBILI_EPISODE = r'/bangumi/play/(ep[1-9][0-9]{0,15})/?'
_BILIBILI_SHORT = r'/([A-Za-z0-9]{1,32})/?'
_MP4_TYPES = frozenset({'video/mp4', 'application/mp4', 'application/octet-stream'})
_TIMESTAMP = r'(?:(\d{2,4}):)?([0-5]\d):([0-5]\d)[.,](\d{3})'
_CUE = re.compile(rf'^{_TIMESTAMP}[ \t]+-->[ \t]+{_TIMESTAMP}(?:[ \t]+.*)?$')
_OVERSIZE = '视频文件超过 4 MiB 大小上限，无法完整读取。'
_UNAVAILABLE = '无法读取平台公开视频，视频可能需要登录、受到平台限制，或没有可用的视频流。'


class VideoSourceError(ValueError):
    """A video source failed with a message safe to show in chat."""


def _video_url(source: str) -> URL:
    if not source or len(source) > _MAX_URL or any(not 33 <= ord(c) <= 126 or c == '\\' for c in source):
        raise VideoSourceError('视频链接无效，请使用公开 HTTPS 链接。')
    try:
        url = URL(source, encoded=True)
        host = url.raw_host or ''
        if (url.scheme != 'https' or '@' in url.raw_authority or not 1 <= (url.port or 0) <= 65535
                or len(host) > 253):
            raise ValueError
        try:
            ipaddress.ip_address(host)
        except ValueError:
            domain = host.lower().removesuffix('.')
            if ('.' not in domain or all(c in '0123456789.' for c in domain)
                    or any(not _LABEL.fullmatch(label) for label in domain.split('.'))):
                raise ValueError from None
        else:
            if not _public_ip(host):
                raise ValueError
        return url.with_fragment(None)
    except (ValueError, UnicodeError):
        raise VideoSourceError('视频链接无效，请使用公开 HTTPS 链接。') from None


def _platform_url(url: URL) -> str | None:
    """Convert an approved share URL to a single video, discarding all tracking parameters."""
    host = (url.raw_host or '').lower()
    path = url.raw_path
    if host not in _YOUTUBE_HOSTS and host not in _BILIBILI_HOSTS:
        return None
    if url.port != 443:
        raise VideoSourceError('平台视频链接必须使用标准 HTTPS 端口。')
    if host in _YOUTUBE_HOSTS:
        if host == 'youtu.be':
            match = re.fullmatch(rf'/({_YOUTUBE_ID})/?', path)
            ids = [match[1]] if match else []
        elif path == '/watch':
            ids = url.query.getall('v', [])
        else:
            match = re.fullmatch(rf'/(?:shorts|live|embed)/({_YOUTUBE_ID})/?', path)
            ids = [match[1]] if match else []
        if len(ids) == 1 and re.fullmatch(_YOUTUBE_ID, ids[0]):
            return f'https://www.youtube.com/watch?v={ids[0]}'
    elif host == 'b23.tv':
        if match := re.fullmatch(_BILIBILI_SHORT, path):
            return f'https://b23.tv/{match[1]}'
    elif match := re.fullmatch(_BILIBILI_VIDEO, path):
        parts = url.query.getall('p', [])
        if not parts or len(parts) == 1 and re.fullmatch(r'[1-9][0-9]{0,3}', parts[0]):
            return f'https://www.bilibili.com/video/{match[1]}?p={parts[0] if parts else 1}'
    elif match := re.fullmatch(_BILIBILI_EPISODE, path):
        return f'https://www.bilibili.com/bangumi/play/{match[1]}'
    raise VideoSourceError('请提供单个 B 站或 YouTube 视频的分享链接。')


async def _save_response(response: aiohttp.ClientResponse, target: Path, *, attachment: bool) -> None:
    if response.status != 200:
        raise VideoSourceError(f'视频下载失败（HTTP {response.status}）。')
    if response.headers.get('Content-Encoding', 'identity').strip().lower() not in {'', 'identity'}:
        raise VideoSourceError('视频服务器返回了不支持的压缩响应。')
    mime = response.content_type
    if mime not in _MP4_TYPES and not (attachment and mime.startswith('video/')):
        raise VideoSourceError('服务器没有返回可读取的视频文件。')
    if response.content_length is not None and response.content_length > _MAX_MEDIA_BYTES:
        raise VideoSourceError(_OVERSIZE)

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
            temp_path = Path(output.name)
            size = 0
            prefix = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                size += len(chunk)
                if size > _MAX_MEDIA_BYTES:
                    raise VideoSourceError(_OVERSIZE)
                if len(prefix) < 12:
                    prefix.extend(chunk[:12 - len(prefix)])
                output.write(chunk)
        if not size or response.content_length is not None and size != response.content_length:
            raise VideoSourceError('视频文件为空或下载不完整。')
        if mime in _MP4_TYPES and (len(prefix) < 12 or prefix[4:8] != b'ftyp'):
            raise VideoSourceError('服务器没有返回有效的 MP4 文件。')
        temp_path.replace(target)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


async def _download_direct(url: URL, target: Path, *, attachment: bool) -> None:
    try:
        async with asyncio.timeout(_DIRECT_TIMEOUT), _public_session() as session:
            for redirect_count in range(_MAX_REDIRECTS + 1):
                async with session.get(url, allow_redirects=False, headers={
                    'Accept': 'video/*, application/mp4, application/octet-stream',
                    'Accept-Encoding': 'identity',
                    'User-Agent': 'BotHeart',
                }) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get('Location')
                        # Signed QQ attachment URLs are only sent to their original CDN endpoint.
                        if attachment or not location or redirect_count >= _MAX_REDIRECTS:
                            raise VideoSourceError('视频下载遇到了不支持的重定向。')
                        url = _video_url(urljoin(str(url), location))
                        continue
                    await _save_response(response, target, attachment=attachment)
                    return
    except VideoSourceError:
        raise
    except TimeoutError:
        raise VideoSourceError('视频下载超时。') from None
    except (aiohttp.ClientError, OSError, ValueError):
        raise VideoSourceError('无法从公开视频地址下载文件。') from None


def _timestamped_subtitles(data: bytes) -> str:
    # VTT and SRT both delimit cues with blank lines. Cue IDs and VTT settings are optional.
    lines = []
    previous = None
    total = 0
    normalized = data.decode('utf-8-sig', errors='replace').replace('\r\n', '\n').replace('\r', '\n')
    for block in re.split(r'\n[ \t]*\n', normalized):
        parts = block.strip().split('\n')
        if not parts or parts[0].startswith(('WEBVTT', 'NOTE', 'STYLE', 'REGION')):
            continue
        for index in range(min(2, len(parts))):
            if cue := _CUE.fullmatch(parts[index].strip()):
                break
        else:
            continue
        start_h, start_m, start_s, start_ms, end_h, end_m, end_s, end_ms = cue.groups()
        start = (start_h or '00').zfill(4), start_m, start_s, start_ms
        end = (end_h or '00').zfill(4), end_m, end_s, end_ms
        if end <= start:
            continue
        text = ' '.join(html.unescape(re.sub(r'<[^<>]*>', '', ' '.join(parts[index + 1:]))).split())
        text = ''.join(c for c in text if c.isprintable())
        if not text or previous == (start, end, text):
            continue
        start_tag = f'{start_h or "00"}:{start_m}:{start_s}.{start_ms}'
        end_tag = f'{end_h or "00"}:{end_m}:{end_s}.{end_ms}'
        line = f'[{start_tag}–{end_tag}] {text}'
        if total + len(line) + 1 > _MAX_CAPTION_TEXT - len('[字幕已截断]\n'):
            if not lines:
                lines.append(line[:_MAX_CAPTION_TEXT - len('[字幕已截断]\n')])
            lines.append('[字幕已截断]')
            break
        lines.append(line)
        previous = (start, end, text)
        total += len(line) + 1
    return '\n'.join(lines)


def _artifact(files: list[dict] | None, names: set[str], limit: int) -> bytes:
    if not files or len(files) != 1 or files[0].get('name') not in names:
        raise VideoSourceError('视频读取沙盒未返回有效文件。')
    encoded = files[0].get('b64')
    if not isinstance(encoded, str) or len(encoded) > 4 * ((limit + 2) // 3):
        raise VideoSourceError('视频读取沙盒返回的文件超过大小上限。')
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise VideoSourceError('视频读取沙盒返回了无效文件。') from None
    if not 0 < len(data) <= limit:
        raise VideoSourceError('视频读取沙盒返回的文件为空或超过大小上限。')
    return data


async def _download_platform(source: str, target: Path, *, visual: bool, sandbox: SandboxManager | None) -> str | None:
    if sandbox is None or sandbox.backend_name != 'gvisor' or not sandbox.available:
        raise VideoSourceError('读取平台视频需要可用的 gVisor 公网沙盒。')
    options = {
        'source': source, 'visual': visual, 'captions': not visual,
        'media_limit': _MAX_MEDIA_BYTES, 'caption_limit': _MAX_CAPTION_BYTES, 'deny': DENIED_IPV4,
    }
    try:
        async with asyncio.timeout(_PLATFORM_TIMEOUT):
            # An empty or malformed subtitle file should still allow the audio path.
            for _ in range(2):
                code = f'import json\nconfig = json.loads({json.dumps(options)!r})\n' + _SANDBOX_SCRIPT
                result = await sandbox.run(code, timeout=_PLATFORM_TASK_TIMEOUT)
                if not result.ok:
                    raise VideoSourceError('视频读取沙盒执行失败，可能超时或暂不可用。')
                status = result.stdout.strip()
                if status == 'subtitles' and options['captions']:
                    data = _artifact(result.files, {'captions.srt', 'captions.vtt'}, _MAX_CAPTION_BYTES)
                    if text := _timestamped_subtitles(data):
                        return text
                    options['captions'] = False
                elif status == 'media':
                    data = _artifact(result.files, {'media'}, _MAX_MEDIA_BYTES)
                    target.write_bytes(data)
                    return None
                elif status == 'oversize':
                    raise VideoSourceError(_OVERSIZE)
                elif status == 'missing-downloader':
                    raise VideoSourceError('视频读取沙盒未安装 yt-dlp。')
                else:
                    raise VideoSourceError(_UNAVAILABLE)
    except VideoSourceError:
        raise
    except TimeoutError:
        raise VideoSourceError('平台视频读取超时。') from None
    except (aiohttp.ClientError, OSError, ValueError):
        raise VideoSourceError('无法完成平台视频读取。') from None
    raise VideoSourceError(_UNAVAILABLE)


async def fetch_video(
    source: str, target: Path, *, attachment: bool, visual: bool, sandbox: SandboxManager | None,
) -> str | None:
    """Return timestamped subtitles, or save the complete bounded media file to target."""
    if attachment:
        url = _attachment_url(source)
        if url is None:
            raise VideoSourceError('QQ 视频附件下载地址无效。')
    else:
        url = _video_url(source)
        if platform_url := _platform_url(url):
            return await _download_platform(platform_url, target, visual=visual, sandbox=sandbox)
        if not url.path.lower().endswith('.mp4'):
            raise VideoSourceError('仅支持 B 站、YouTube 或公开 HTTPS MP4 视频链接。')
    await _download_direct(url, target, attachment=attachment)
    return None


# Sent to the existing public gVisor task as Python. Only the validated, canonical
# share URL and fixed limits are interpolated above. All site responses stay in the task.
_SANDBOX_SCRIPT = r'''
import ipaddress
import os
import re
import socket
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    from yt_dlp import YoutubeDL
    from yt_dlp.networking import Request
    from yt_dlp.networking._urllib import RedirectHandler, UrllibRH
except ImportError:
    print('missing-downloader')
    raise SystemExit

MEDIA_LIMIT = config['media_limit']
CAPTION_LIMIT = config['caption_limit']
NETWORK_LIMIT = 16 * 1024 * 1024
DENIED = tuple(ipaddress.IPv4Network(cidr) for cidr in config['deny'])
OUT = Path(os.environ['SANDBOX_OUT'])


class SizeLimit(Exception):
    pass


class QuietLogger:
    def debug(self, _):
        pass

    warning = error = debug


def https_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.port not in (None, 443)
            or parsed.username is not None or re.search(r'[\x00-\x20\x7f\\]', url)):
        raise ValueError('HTTPS URL required')
    return parsed


resolve = socket.getaddrinfo


def public_addresses(host, port, family=0, type=0, proto=0, flags=0):
    # Python connects to the checked sockaddrs directly. The executor firewall
    # additionally blocks the configured server IPs and every nonpublic route.
    answers = resolve(host, port, socket.AF_INET, type, proto, flags)
    if not answers:
        raise OSError('No IPv4 address')
    for answer in answers:
        address = ipaddress.IPv4Address(answer[4][0])
        if not address.is_global or any(address in network for network in DENIED):
            raise OSError('Nonpublic DNS address')
    return answers


socket.getaddrinfo = public_addresses


class PublicRedirect(RedirectHandler):
    handler_order = 400
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            https_url(newurl)
            request_url = urlsplit(req.full_url)
            if request_url.hostname == 'b23.tv' or (request_url.hostname == 'www.bilibili.com'
                    and request_url.path.startswith(('/video/', '/bangumi/play/'))):
                newurl = bili_url(newurl)
        finally:
            # urllib otherwise reads the whole redirect body before following it.
            fp.close()
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class BoundResponses(urllib.request.BaseHandler):
    # Run ahead of yt-dlp's content decoder and urllib's error/redirect handlers.
    handler_order = 100
    remaining = NETWORK_LIMIT

    def https_response(self, req, response):
        if response.headers.get('Content-Encoding', 'identity').lower().strip() not in ('', 'identity'):
            response.close()
            raise urllib.error.URLError('Unexpected content encoding')
        read = response.read

        def bounded_read(amt=None):
            limit = BoundResponses.remaining + 1
            data = read(limit if amt is None or amt < 0 else min(amt, limit))
            if len(data) > BoundResponses.remaining:
                response.close()
                raise urllib.error.URLError('Network byte limit')
            BoundResponses.remaining -= len(data)
            return data

        response.read = bounded_read
        return response


class PublicHTTPSRH(UrllibRH):
    _SUPPORTED_URL_SCHEMES = ('https',)

    def _get_proxies(self, request):
        return {}

    def _prepare_headers(self, request, headers):
        headers['Accept-Encoding'] = 'identity'

    def _create_instance(self, proxies, cookiejar, legacy_ssl_support=None):
        opener = super()._create_instance(proxies, cookiejar, legacy_ssl_support)
        opener.add_handler(BoundResponses())
        opener.add_handler(PublicRedirect())
        return opener

    def _send(self, request):
        https_url(request.url)
        return super()._send(request)


class PublicDownloader(YoutubeDL):
    def build_request_director(self, handlers, preferences=None):
        return super().build_request_director([PublicHTTPSRH])


def read_file(downloader, url, limit, headers=None):
    safe_headers = {key: value for key, value in (headers or {}).items()
                    if key.lower() in {'referer', 'origin', 'user-agent'}}
    with downloader.urlopen(Request(url, headers=safe_headers)) as response:
        if response.status != 200:
            raise OSError('Incomplete download')
        length = response.get_header('Content-Length')
        length = int(length) if length is not None else None
        if length is not None and length > limit:
            raise SizeLimit
        body = response.read(limit + 1)
        if len(body) > limit:
            raise SizeLimit
        if not body or length is not None and length != len(body):
            raise OSError('Incomplete download')
        return body


def bili_url(url):
    parsed = https_url(url)
    if parsed.hostname not in {'bilibili.com', 'www.bilibili.com', 'm.bilibili.com'}:
        raise ValueError('Unsupported Bilibili destination')
    if match := re.fullmatch(r'/video/(BV[A-Za-z0-9]{10}|av[1-9][0-9]{0,15})/?', parsed.path):
        parts = parse_qs(parsed.query).get('p', ['1'])
        if len(parts) == 1 and re.fullmatch(r'[1-9][0-9]{0,3}', parts[0]):
            return f'https://www.bilibili.com/video/{match[1]}?p={parts[0]}'
    if match := re.fullmatch(r'/bangumi/play/(ep[1-9][0-9]{0,15})/?', parsed.path):
        return f'https://www.bilibili.com/bangumi/play/{match[1]}'
    raise ValueError('Unsupported Bilibili destination')


def extract(downloader, source):
    host = https_url(source).hostname
    if host == 'b23.tv':
        with downloader.urlopen(Request(source)) as response:
            source = bili_url(response.url)
        host = 'www.bilibili.com'
    for _ in range(3):
        info = downloader.extract_info(source, download=False, process=False)
        if not isinstance(info, dict):
            break
        kind = info.get('_type', 'video')
        if kind == 'video' and not info.get('is_live') and info.get('live_status') not in ('is_live', 'is_upcoming'):
            return info
        if kind not in ('url', 'url_transparent') or host != 'www.bilibili.com':
            break
        source = bili_url(info.get('url') or '')
    raise ValueError('No single public video')


def language_rank(language):
    base = language.lower().split('-', 1)[0]
    return (not language.endswith('-orig'), {'zh': 0, 'en': 1}.get(base, 2), language)


def captions(downloader, info):
    attempts = 0
    for field in ('subtitles', 'automatic_captions'):
        tracks = info.get(field) or {}
        for language in sorted(tracks, key=language_rank):
            for entry in tracks[language]:
                ext = entry.get('ext')
                if ext not in ('vtt', 'srt'):
                    continue
                attempts += 1
                if attempts > 4:
                    return False
                try:
                    if isinstance(entry.get('data'), str):
                        body = entry['data'].encode('utf-8')
                    elif entry.get('url'):
                        body = read_file(downloader, entry['url'], CAPTION_LIMIT, entry.get('http_headers'))
                    else:
                        continue
                except Exception:
                    continue
                if 0 < len(body) <= CAPTION_LIMIT and b'-->' in body:
                    (OUT / f'captions.{ext}').write_bytes(body)
                    return True
    return False


def media(downloader, info):
    formats = info.get('formats') or [info]
    suitable = []
    for fmt in formats:
        url = fmt.get('url') or ''
        if (not url.startswith('https://') or fmt.get('protocol') not in (None, 'https')
                or fmt.get('fragments') or fmt.get('has_drm')):
            continue
        video = fmt.get('vcodec') not in ('none', None)
        audio = fmt.get('acodec') not in ('none', None)
        if config['visual']:
            height = fmt.get('height')
            bitrate = fmt.get('tbr') or fmt.get('vbr')
            if not video or not (height and height <= 480 or bitrate and bitrate <= 600):
                continue
            rank = (not audio, bitrate or 601, height or 481)
        elif audio:
            rank = (video, fmt.get('abr') or fmt.get('tbr') or 999, 0)
        else:
            continue
        size = fmt.get('filesize')
        suitable.append((rank, size, fmt))

    oversize = False
    attempted = 0
    for _, size, fmt in sorted(suitable, key=lambda entry: entry[0]):
        if size and size > MEDIA_LIMIT:
            oversize = True
            continue
        attempted += 1
        if attempted > 3:
            break
        headers = {**(info.get('http_headers') or {}), **(fmt.get('http_headers') or {})}
        try:
            body = read_file(downloader, fmt['url'], MEDIA_LIMIT, headers)
        except SizeLimit:
            oversize = True
        except Exception:
            continue
        else:
            (OUT / 'media').write_bytes(body)
            return 'media'
    return 'oversize' if oversize else 'unavailable'


try:
    with PublicDownloader({
        'allowed_extractors': ['youtube', 'bilibili', 'bilibilibangumi'],
        'logger': QuietLogger(), 'quiet': True, 'no_warnings': True,
        'noplaylist': True, 'skip_download': True, 'proxy': '', 'cachedir': False,
        'geo_bypass': False, 'allow_unplayable_formats': False,
        'retries': 0, 'extractor_retries': 0, 'socket_timeout': 6,
        'writesubtitles': config['captions'], 'writeautomaticsub': config['captions'],
        'remote_components': set(),
    }) as downloader:
        info = extract(downloader, config['source'])
        if config['captions'] and captions(downloader, info):
            print('subtitles')
        else:
            print(media(downloader, info))
except Exception:
    # yt-dlp and transport errors can contain full signed media URLs.
    print('unavailable')
'''
