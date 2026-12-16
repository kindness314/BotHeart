"""Select video input from the current conversation and collect turn-local evidence."""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from botheart.config import settings
from botheart.core.vision import describe_image
from botheart.guardrails import get_guardrails
from botheart.schemas.message import ChannelType, ChatMessage, Segment, SegmentType

_URL = re.compile(r'https://[^\s<>"，。？！、]+', re.IGNORECASE)
_QUESTION = re.compile(r'[?？]|帮我|总结|概括|看看|讲了|说了|听一下|画面|视频内容|第\s*\d')
_VISUAL = re.compile(r'画面|镜头|字幕上|屏幕|什么颜色|长什么样|动作|visual|on.screen', re.IGNORECASE)
_TIME = re.compile(r'(?<![\d:])(?:(\d{1,2}):)?(\d{1,3}):([0-5]\d)(?![\d:])')
_SLOT = asyncio.Lock()


@dataclass(frozen=True)
class VideoRequest:
    source: str
    attachment: bool
    visual: bool
    at_seconds: float | None


def _source(segments: list[Segment]) -> tuple[str, bool] | None:
    for segment in segments:
        if segment.type == SegmentType.VIDEO:
            return segment.data.get('url') or segment.data.get('file', ''), True
    for segment in segments:
        if segment.type != SegmentType.TEXT:
            continue
        for match in _URL.findall(segment.data.get('text', '')):
            link = match.rstrip(').,;]）】')
            try:
                parts = urlsplit(link)
            except ValueError:
                continue
            host, path = parts.hostname, parts.path
            if (path.lower().endswith('.mp4')
                    or host in {'b23.tv', 'youtu.be'} and path != '/'
                    or host in {'bilibili.com', 'www.bilibili.com', 'm.bilibili.com'} and path.startswith('/video/')
                    or host in {'youtube.com', 'www.youtube.com', 'm.youtube.com'} and
                    (path == '/watch' or path.startswith(('/shorts/', '/live/')))):
                return link, False
    return None


def video_request(msg: ChatMessage, quoted: list[Segment] | None = None) -> VideoRequest | None:
    text = ' '.join(_URL.sub('', item.data.get('text', '')) for item in msg.segments if item.type == SegmentType.TEXT)
    explicit = bool(_QUESTION.search(text))
    if msg.channel.channel_type == ChannelType.GROUP and not explicit:
        return None
    found = _source(msg.segments) or (_source(quoted) if explicit and quoted else None)
    if found is None:
        return None
    stamp = _TIME.search(text)
    seconds = None
    if stamp:
        hours, minutes, seconds_text = stamp.groups()
        seconds = float(int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds_text))
    visual = bool(_VISUAL.search(text)) or (explicit and seconds is not None)
    return VideoRequest(*found, visual, seconds)


async def _decode(directory: Path, request: VideoRequest) -> dict:
    env = {name: os.environ[name] for name in ('PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR')
           if name in os.environ}
    raw_model = (settings.video_asr_model or "").strip()
    resolved_model = str(Path(raw_model).expanduser().resolve()) if raw_model else ""
    process = await asyncio.create_subprocess_exec(
        sys.executable, '-m', 'botheart.media.video_worker', str(directory),
        json.dumps({'visual': request.visual, 'at_seconds': request.at_seconds, 'asr_model': resolved_model}),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=os.name == 'posix',
    )
    try:
        async with asyncio.timeout(150):
            status = await process.wait()
    finally:
        if process.returncode is None:
            try:
                if os.name == 'posix':
                    os.killpg(process.pid, signal.SIGKILL)
                elif os.name == 'nt':
                    # Windows 下异步杀整棵子进程树，避免阻塞事件循环并防止孙进程占住临时目录句柄
                    await asyncio.to_thread(
                        subprocess.run,
                        ['taskkill', '/F', '/T', '/PID', str(process.pid)],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=5, check=False,
                    )
                else:
                    process.kill()
            except (OSError, subprocess.SubprocessError):
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                await asyncio.shield(asyncio.wait_for(process.wait(), timeout=5))
            except BaseException:
                pass
    result_path = directory / 'result.json'
    if status or not result_path.is_file() or result_path.stat().st_size > 64 * 1024:
        raise ValueError('本地视频处理进程未完成，可能超出资源限制')
    try:
        result = json.loads(result_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError('本地视频处理结果损坏') from exc
    if not isinstance(result, dict):
        raise ValueError('本地视频处理结果格式无效')
    if 'error' in result:
        raise ValueError(result['error'])
    return result


async def read_video(request: VideoRequest, sandbox, allowed) -> dict:
    """Return subtitles, transcript, or visual description scoped to one turn."""
    from botheart.media.video_source import fetch_video

    if _SLOT.locked():
        raise ValueError('视频处理正忙，请稍后再试')
    if not request.source:
        raise ValueError('QQ 消息没有提供可读取的视频附件地址')
    async with _SLOT:
        if not await allowed():
            raise ValueError('这条视频消息已不可读取')
        with TemporaryDirectory(prefix='video-', dir=Path(settings.data_dir).resolve()) as folder:
            directory = Path(folder)
            try:
                url = urlsplit(request.source)
                origin = f'https://{url.hostname}'
            except ValueError:
                raise ValueError('视频地址无效') from None
            if url.scheme != 'https' or not url.hostname or url.username is not None:
                raise ValueError('视频地址必须是公开 HTTPS 地址')
            async with get_guardrails().request(origin, operation='public_fetch', billable=False):
                subtitle = await fetch_video(request.source, directory / 'input.media', attachment=request.attachment,
                                             visual=request.visual, sandbox=sandbox)
            if not await allowed():
                raise ValueError('这条视频消息已不可读取')
            if subtitle:
                return {'source': '字幕', 'text': subtitle[:10000]}
            result = await _decode(directory, request)
            if not await allowed():
                raise ValueError('这条视频消息已不可读取')
            if not request.visual:
                if not result['transcript']:
                    raise ValueError('检查的音轨中没有识别到人声，可以明确要求查看画面')
                return {'source': '本机语音转写', 'duration_seconds': result['duration_seconds'],
                        'coverage_seconds': result['coverage_seconds'], 'text': result['transcript'][:10000]}
            description = await describe_image((directory / 'frames.jpg').as_uri(),
                                               prompt='这是一组带视频时间戳的截图。描述各截图中可见的动作、物体和文字，保留时间戳，标明不确定处，不推断截图之间的事件。',
                                               allow_local=True)
            if not description:
                raise ValueError('没有取得视觉模型的画面描述')
            if not await allowed():
                raise ValueError('这条视频消息已不可读取')
            return {'source': '带时间戳的关键帧', 'frame_times': result['frame_times'], 'text': description[:6000]}
