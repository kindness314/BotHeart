"""Bound CPU and address space before decoding local media."""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path


def _contact_sheet(frames: list[tuple[float, bytes]], target: Path) -> None:
    from PIL import Image, ImageDraw, ImageOps

    columns = min(2, len(frames))
    tile_width, tile_height = (800, 480) if len(frames) == 1 else (480, 300)
    sheet = Image.new('RGB', (tile_width * columns, tile_height * ((len(frames) + columns - 1) // columns)), 'black')
    draw = ImageDraw.Draw(sheet)
    for index, (at, frame) in enumerate(frames):
        x = index % columns * tile_width
        y = index // columns * tile_height
        with Image.open(io.BytesIO(frame), formats=['JPEG']) as source:
            preview = ImageOps.contain(source, (tile_width, tile_height - 22))
            sheet.paste(preview, (x + (tile_width - preview.width) // 2, y + 22))
        minutes, seconds = divmod(at, 60)
        draw.text((x + 7, y + 4), f'{int(minutes):02}:{seconds:04.1f}', fill='white')
    sheet.save(target, 'JPEG', quality=85)


def main(directory: Path, options: dict) -> None:
    if sys.platform.startswith('linux'):
        import resource

        os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
        limit = 1536 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    from botheart.media.video_decode import decode_video

    try:
        result = decode_video(directory / 'input.media', **options)
        frames = result.pop('frames')
        if options['visual']:
            if not frames:
                raise ValueError('没有可读取的画面')
            _contact_sheet(frames, directory / 'frames.jpg')
            result['frame_times'] = [at for at, _ in frames]
        result['transcript'] = result['transcript'][:10000]
    except ValueError as exc:
        result = {'error': str(exc)}
    (directory / 'result.json').write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    main(Path(sys.argv[1]), json.loads(sys.argv[2]))
