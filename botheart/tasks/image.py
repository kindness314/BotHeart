"""Synchronous, bounded task board PNG rendering (call via asyncio.to_thread)."""
from __future__ import annotations

from collections import OrderedDict
import re
import threading
from io import BytesIO
from pathlib import Path
from typing import Iterator

from PIL import Image, ImageDraw, ImageFont

from .models import label_priority, label_status

MAX_TASKS_PER_IMAGE = 40
MAX_HEIGHT = 15000

# 限制同时执行的 Pillow 任务板栅格化线程数，避免突发并发造成数百 MB 画布尖峰与 GIL 饥饿
_RENDER_CONCURRENCY = threading.BoundedSemaphore(2)
_WIDTH = 1000
_MARGIN = 40
_PADDING = 22
_BACKGROUND = "#eef2f6"
_INK = "#18283e"
_MUTED = "#52647b"
_ACCENT = "#2463a5"
_SECTION_COLORS = ("#2463a5", "#28776a", "#7855a1", "#98651d", "#a14f65", "#526b83")


_THREAD_LOCAL = threading.local()
_MAX_FONT_CACHE = 16
_MAX_ADVANCE_CACHE = 4096
FontKey = tuple[str, int, int, int]


def _load_font_for_thread(font_key: FontKey) -> ImageFont.FreeTypeFont:
    """Per-thread FreeTypeFont cache so concurrent workers never share an FT_Face."""
    cache: OrderedDict[FontKey, ImageFont.FreeTypeFont] | None = getattr(_THREAD_LOCAL, "fonts", None)
    if cache is None:
        cache = OrderedDict()
        _THREAD_LOCAL.fonts = cache
    font = cache.get(font_key)
    if font is not None:
        cache.move_to_end(font_key)
        return font
    font = ImageFont.truetype(font_key[0], font_key[3])
    cache[font_key] = font
    if len(cache) > _MAX_FONT_CACHE:
        cache.popitem(last=False)
    return font


def _char_advance(font: ImageFont.FreeTypeFont, font_key: FontKey, char: str) -> float:
    cache: OrderedDict[tuple[FontKey, str], float] | None = getattr(_THREAD_LOCAL, "advances", None)
    if cache is None:
        cache = OrderedDict()
        _THREAD_LOCAL.advances = cache
    key = (font_key, char)
    val = cache.get(key)
    if val is not None:
        cache.move_to_end(key)
        return val
    val = float(font.getlength(char))
    cache[key] = val
    if len(cache) > _MAX_ADVANCE_CACHE:
        cache.popitem(last=False)
    return val


def _section_order(value: str) -> list[tuple[int, int | str]]:
    out: list[tuple[int, int | str]] = []
    for part in re.split(r"(\d+)", value):
        if part.isdecimal() and len(part) <= 18:
            out.append((0, int(part)))
        else:
            out.append((1, part))
    return out


def _task_sections(tasks: list[dict], project: str) -> dict[str, dict[str, list[dict]]]:
    sections: dict[str, dict[str, list[dict]]] = {}
    for task in tasks:
        tags = [tag for tag in task.get("tags", []) if isinstance(tag, str)]
        raw_module = next((tag for tag in tags if tag.startswith("模块") and tag[2:].strip()), "其他任务")
        module = " ".join(raw_module.split())[:40] or "其他任务"
        group = ""
        for tag in tags:
            if tag.startswith(project + ":"):
                match = re.fullmatch(r"([A-Za-z]+\d+)\.\d+(?:\.\d+)*", tag[len(project) + 1:])
                if match:
                    group = match.group(1)
                    break
        sections.setdefault(module, {}).setdefault(group, []).append(task)
    return sections


def _wrap(
    text: str,
    font: ImageFont.FreeTypeFont,
    width: int,
    *,
    font_key: FontKey | None = None,
) -> Iterator[str]:
    """O(L) cached-advance glyph wrapping, retaining characters and explicit lines."""
    line = ""
    line_width = 0.0
    for char in text:
        if char == "\n":
            yield line
            line = ""
            line_width = 0.0
            continue
        adv = _char_advance(font, font_key, char) if font_key is not None else float(font.getlength(char))
        if line and (len(line) >= 256 or line_width + adv > width):
            # 仅在接近换行边界时对整行做一次精确度量，兼顾 kerning 精度与 O(L) 性能
            if len(line) >= 256:
                yield line
                line = char
                line_width = adv
                continue
            measured = float(font.getlength(line + char))
            if measured > width:
                yield line
                line = char
                line_width = adv
                continue
            line += char
            line_width = measured
            continue
        line += char
        line_width += adv
    yield line


def render_task_group(
    stats: dict,
    tasks: list[dict],
    *,
    project: str,
    title: str,
    font_path: str | Path,
    page_label: str = "",
) -> bytes:
    """Render one page of a project, with stats for the entire filtered project.

    ``font_path`` must point to a Chinese TrueType/OpenType font (TTC supported).
    There is deliberately no fallback font: configuration errors remain visible.
    """
    if len(tasks) > MAX_TASKS_PER_IMAGE:
        raise ValueError(f"每张任务板图片最多 {MAX_TASKS_PER_IMAGE} 条任务")
    path = Path(font_path)
    if not path.is_file():
        raise FileNotFoundError(
            f"任务板中文字体不存在：{path}；请配置 BOTHEART_TASK_BOARD_FONT"
        )
    with _RENDER_CONCURRENCY:
        return _render_task_group_locked(
            stats, tasks, project=project, title=title, path=path, page_label=page_label
        )


def _render_task_group_locked(
    stats: dict,
    tasks: list[dict],
    *,
    project: str,
    title: str,
    path: Path,
    page_label: str = "",
) -> bytes:
    try:
        st = path.stat()
        resolved = str(path.resolve())
        heading_key: FontKey = (resolved, st.st_mtime_ns, st.st_size, 38)
        body_key: FontKey = (resolved, st.st_mtime_ns, st.st_size, 28)
        meta_key: FontKey = (resolved, st.st_mtime_ns, st.st_size, 23)
        heading_font = _load_font_for_thread(heading_key)
        body_font = _load_font_for_thread(body_key)
        meta_font = _load_font_for_thread(meta_key)
        font_keys = {id(heading_font): heading_key, id(body_font): body_key, id(meta_font): meta_key}
    except OSError as exc:
        raise OSError(
            f"无法加载任务板中文字体：{path}；请检查 BOTHEART_TASK_BOARD_FONT"
        ) from exc

    # Stop measuring before an oversized layout can allocate a canvas.
    text_runs: list[tuple[int, int, str, ImageFont.FreeTypeFont, str]] = []
    cards: list[tuple[int, int]] = []
    bands: list[tuple[int, int, str]] = []
    y = _MARGIN

    def add(text: str, font: ImageFont.FreeTypeFont, color: str, *, inset: int = 0) -> None:
        nonlocal y
        ascent, descent = font.getmetrics()
        line_height = ascent + descent + 9
        for line in _wrap(text, font, _WIDTH - 2 * (_MARGIN + inset), font_key=font_keys.get(id(font))):
            text_runs.append((_MARGIN + inset, y, line, font, color))
            y += line_height
            if y + _MARGIN > MAX_HEIGHT:
                raise ValueError(f"任务板图片高度超过 {MAX_HEIGHT} 像素")

    add(project, heading_font, _INK)
    y += 12
    add(f"筛选：{title}", body_font, _ACCENT)
    add("本项目本次筛选的统计", meta_font, _MUTED)
    add(f"总量 {stats['total']}", body_font, _INK)
    counts = list(stats["counts"].items())
    for offset in range(0, len(counts), 3):
        add("   ·   ".join(f"{label_status(status)} {count}"
                          for status, count in counts[offset:offset + 3]), meta_font, _MUTED)
    add(f"有认领人 {stats['assigned']}   ·   无人认领 {stats['unassigned']}   ·   逾期 {stats['overdue']}",
        meta_font, _MUTED)
    y += 18
    add(f"{page_label} · 本图 {len(tasks)} 条" if page_label else f"本图 {len(tasks)} 条", meta_font, _MUTED)
    y += 24

    if not tasks:
        start = y
        y += _PADDING
        add("暂无任务", body_font, _MUTED, inset=_PADDING)
        y += _PADDING
        cards.append((start, y))
    sections = _task_sections(tasks, project)
    for index, module in enumerate(sorted(sections, key=lambda name: (name == "其他任务", _section_order(name)))):
        groups = sections[module]
        color = _SECTION_COLORS[index % len(_SECTION_COLORS)]
        y += 14
        start = y
        y += 18
        count = sum(len(items) for items in groups.values())
        add(f"{module}   ·   {count} 项", heading_font, "#ffffff", inset=_PADDING)
        y += 18
        bands.append((start, y, color))
        y += 20
        for group in sorted(groups, key=_section_order):
            items = groups[group]
            if group or len(groups) > 1:
                add(f"{group or '其他任务'}   /   {len(items)} 项", body_font, color, inset=8)
                y += 12
            for task in items:
                start = y
                y += _PADDING
                add(f"{task['id']}   ·   {label_status(task['status'])}   ·   优先级：{label_priority(task.get('priority', 'normal'))}",
                    meta_font, color, inset=_PADDING)
                y += 6
                task_title = str(task['title'])
                if project and task_title.startswith(project):
                    suffix = task_title[len(project):]
                    if suffix and suffix[0].isspace() and suffix.strip():
                        task_title = suffix.lstrip()
                add(task_title, body_font, _INK, inset=_PADDING)
                y += 10
                assignee = task.get('assignee_name') or task.get('assignee_person_id') or '—'
                add(f"认领人：{assignee}", meta_font, _MUTED, inset=_PADDING)
                y += _PADDING
                cards.append((start, y))
                y += 18
            y += 12
        y += 20

    height = y + 20 + _MARGIN
    if height > MAX_HEIGHT:
        raise ValueError(f"任务板图片高度超过 {MAX_HEIGHT} 像素")
    image = Image.new("RGB", (_WIDTH, height), _BACKGROUND)
    draw = ImageDraw.Draw(image)
    for top, bottom, color in bands:
        draw.rounded_rectangle((_MARGIN, top, _WIDTH - _MARGIN, bottom), radius=14, fill=color)
    for top, bottom in cards:
        draw.rounded_rectangle((_MARGIN, top, _WIDTH - _MARGIN, bottom),
                               radius=16, fill="#ffffff", outline="#dce4ee", width=1)
    for x, top, text, font, color in text_runs:
        # Use an ascender anchor so blank lines and mixed glyphs share a baseline.
        left = font.getbbox(text)[0]
        draw.text((x - min(left, 0), top), text, font=font, fill=color, anchor="la")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()
