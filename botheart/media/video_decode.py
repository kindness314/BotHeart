"""Bounded local media extraction and offline speech recognition."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import wave
from fractions import Fraction
from pathlib import Path

_AUDIO_SECONDS = 120
_SAMPLE_RATE = 16_000
_MAX_PIXELS = 4096 * 2304
_MAX_FRAME_EDGE = 640
_MAX_TRANSCRIPT_CHARS = 12_000
_MAX_FRAME_BYTES = 512 * 1024
_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,wav,mp3,aac,flac,ogg"
_INPUT_OPTIONS = (
    "-protocol_whitelist", "file", "-format_whitelist", _FORMATS,
    "-probesize", "5000000", "-analyzeduration", "5000000", "-threads", "1",
)
_PROCESS_OPTIONS = ("-hide_banner", "-max_alloc", "67108864")
_FRAME_TIME = re.compile(rb"\bn:\s*0\s+pts:\s*-?\d+\s+pts_time:([\d.eE+-]+)")


def _run(command: list[str], *, stage: str, timeout: int, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, env=env)
    except FileNotFoundError as exc:
        raise ValueError(f"{stage}失败，找不到 {Path(command[0]).name}，请检查本机安装。") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{stage}超时，请尝试较短或分辨率较低的文件。") from exc
    except OSError as exc:
        raise ValueError(f"{stage}失败，请检查本机执行权限与可用资源。") from exc
    if result.returncode:
        raise ValueError(f"{stage}失败，请检查文件格式或本机组件。")
    return result


def _positive_number(value: object) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def _probe(source: Path) -> tuple[float, dict | None, dict | None]:
    result = _run([
        "ffprobe", *_PROCESS_OPTIONS, "-v", "error", *_INPUT_OPTIONS,
        "-show_entries",
        "format=duration:stream=index,codec_type,duration,width,height,avg_frame_rate:stream_disposition=attached_pic",
        "-of", "json", "-i", str(source),
    ], stage="FFprobe 媒体探测", timeout=10)
    try:
        data = json.loads(result.stdout)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("FFprobe 未返回有效的媒体信息。") from exc
    streams = data.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"
                  and not stream.get("disposition", {}).get("attached_pic")), None)
    audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
    if video is None and audio is None:
        raise ValueError("文件没有可读取的视频流或音轨。")
    duration = _positive_number(data.get("format", {}).get("duration")) or max(
        _positive_number((stream or {}).get("duration")) for stream in (video, audio)
    )
    if not duration:
        raise ValueError("FFprobe 无法确定媒体时长，请重新封装文件后重试。")
    return duration, video, audio


def _frame(source: Path, stream: dict, target: float, *, timeout: int) -> tuple[float, bytes] | None:
    idx = stream.get("index")
    if type(idx) is not int or idx < 0:
        raise ValueError("视频流索引无效。")
    result = _run([
        "ffmpeg", *_PROCESS_OPTIONS, "-nostdin", "-nostats", "-v", "info", "-filter_threads", "1",
        "-copyts", "-start_at_zero", "-ss", f"{target:.6f}", *_INPUT_OPTIONS,
        "-max_pixels", str(_MAX_PIXELS), "-i", str(source), "-map", f"0:{idx}",
        "-vf", f"scale=w='min(iw,{_MAX_FRAME_EDGE})':h='min(ih,{_MAX_FRAME_EDGE})':"
        "force_original_aspect_ratio=decrease:force_divisible_by=2,showinfo=checksum=0",
        "-frames:v", "1", "-threads", "1", "-c:v", "mjpeg",
        # Keep encoder initialization valid even when the seek yields zero frames.
        "-pix_fmt", "yuvj420p", "-q:v", "4", "-f", "image2pipe", "pipe:1",
    ], stage="FFmpeg 画面提取", timeout=timeout)
    if not result.stdout:
        return None
    match = _FRAME_TIME.search(result.stderr)
    if not match or len(result.stdout) > _MAX_FRAME_BYTES or not result.stdout.startswith(b"\xff\xd8"):
        raise ValueError("FFmpeg 未返回有效的 JPEG 画面及时间戳。")
    return float(match[1]), result.stdout


def _frames(source: Path, stream: dict, duration: float, target: float | None) -> list[tuple[float, bytes]]:
    if int(stream.get("width") or 0) * int(stream.get("height") or 0) > _MAX_PIXELS:
        raise ValueError("视频分辨率超过本机画面提取限制，请降低分辨率后重试。")
    if target is not None:
        frame = _frame(source, stream, target, timeout=8)
        if frame is None:
            # The final picture can still be displayed after its presentation timestamp.
            try:
                rate = Fraction(stream.get("avg_frame_rate") or "0/0")
                frame_interval = float(1 / rate) if rate > 0 else 1.0
            except (ValueError, ZeroDivisionError, OverflowError):
                frame_interval = 1.0
            frame = _frame(source, stream, max(0.0, target - max(frame_interval, 0.000001)), timeout=8)
        if frame is None:
            raise ValueError("指定时点附近没有可读取的画面。")
        return [frame]

    video_duration = min(duration, _positive_number(stream.get("duration")) or duration)
    frames: list[tuple[float, bytes]] = []
    for index in range(6):
        frame = _frame(source, stream, video_duration * index / 6, timeout=8)
        if frame is not None and (not frames or frame[0] > frames[-1][0]):
            frames.append(frame)
    if not frames:
        raise ValueError("视频没有可读取的画面。")
    return frames


def _extract_audio(source: Path, stream: dict, audio: Path, duration: float) -> float:
    idx = stream.get("index")
    if type(idx) is not int or idx < 0:
        raise ValueError("音频流索引无效。")
    _run([
        "ffmpeg", *_PROCESS_OPTIONS, "-nostdin", "-v", "error", "-filter_threads", "1",
        *_INPUT_OPTIONS, "-i", str(source), "-map", f"0:{idx}",
        "-t", f"{min(duration, _AUDIO_SECONDS):.6f}", "-ac", "1", "-ar", str(_SAMPLE_RATE),
        "-threads", "1", "-c:a", "pcm_s16le", "-f", "wav", str(audio),
    ], stage="FFmpeg 音轨提取", timeout=25)
    try:
        with wave.open(str(audio), "rb") as handle:
            return min(handle.getnframes() / _SAMPLE_RATE, duration, _AUDIO_SECONDS)
    except (OSError, EOFError, wave.Error) as exc:
        raise ValueError("FFmpeg 未生成可读取的 WAV 音轨。") from exc


def _transcribe(audio: Path, model: str) -> str:
    model_path = Path(model).expanduser().resolve()
    # faster-whisper can fetch a tokenizer when the model directory lacks one.
    if not model or not all((model_path / name).is_file() for name in ("model.bin", "config.json", "tokenizer.json")):
        raise ValueError("本地语音识别模型缺失，请配置包含 model.bin、config.json 和 tokenizer.json 的模型目录。")
    base_env = {
        k: v for k, v in os.environ.items()
        if k.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR",
            "HOME", "USERPROFILE", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
        }
    }
    env = {**base_env, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "OMP_NUM_THREADS": "1",
           "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
    result = _run([
        sys.executable, "-I", "-B", str(Path(__file__).resolve()), str(model_path), str(audio),
    ], stage="本地语音识别（faster-whisper）", timeout=90, env=env)
    return result.stdout.decode("utf-8").strip()


def _asr_worker(model: str, audio: str) -> None:
    import numpy as np
    from faster_whisper import WhisperModel

    recognizer = WhisperModel(model, device="cpu", compute_type="int8", cpu_threads=1, num_workers=1,
                              local_files_only=True)
    # The extractor already produced 16 kHz mono PCM. Skip a second decode pass.
    with wave.open(audio, "rb") as wav:
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").astype(np.float32)
    samples *= 1.0 / 32768.0
    segments, _ = recognizer.transcribe(samples, beam_size=1, vad_filter=True)
    lines = []
    remaining = _MAX_TRANSCRIPT_CHARS
    for segment in segments:
        if not segment.text.strip():
            continue
        line = f"[{segment.start:.1f}–{segment.end:.1f}s] {segment.text.strip()}\n"
        lines.append(line[:remaining])
        remaining -= len(line)
        if remaining <= 0:
            break
    sys.stdout.buffer.write("".join(lines).encode("utf-8"))


def decode_video(source: Path, *, visual: bool, at_seconds: float | None, asr_model: str) -> dict:
    """Return local media duration, timed speech text, audio coverage and JPEG samples."""
    try:
        source = source.resolve(strict=True)
        if not source.is_file():
            raise ValueError("媒体来源必须是本地文件。")
    except OSError as exc:
        raise ValueError("媒体文件不存在或无法读取。") from exc
    duration, video, audio = _probe(source)
    if at_seconds is not None and (not math.isfinite(at_seconds) or not 0 <= at_seconds < duration):
        raise ValueError("指定时点超出媒体时长范围。")
    result = {"duration_seconds": duration, "transcript": "", "coverage_seconds": 0.0, "frames": []}
    if visual:
        if video is None:
            raise ValueError("媒体仅含音轨，没有可读取的画面。")
        result["frames"] = _frames(source, video, duration, at_seconds)
    elif audio is not None:
        try:
            with tempfile.TemporaryDirectory(prefix="botheart-video-", dir=str(source.parent)) as directory:
                wav_path = Path(directory) / "audio.wav"
                coverage = _extract_audio(source, audio, wav_path, duration)
                if coverage:
                    result["transcript"] = _transcribe(wav_path, asr_model)
                    result["coverage_seconds"] = coverage
        except OSError as exc:
            raise ValueError("无法读取语音识别所需的临时文件，请检查本地存储。") from exc
    return result


if __name__ == "__main__":
    _asr_worker(sys.argv[1], sys.argv[2])
