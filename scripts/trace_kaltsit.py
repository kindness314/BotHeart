"""把凯尔希官方立绘描成矢量轮廓，生成 botheart/web/static/kaltsit-paths.js。

离线工具，不在运行时调用：输出只有简化后的 Path2D 路径字符串，项目里不分发原图。
轮廓来自真实像素（alpha 剪影 + 亮度等值线），不是手绘几何人：

    1. 取原图 alpha 的 0.5 等值线作为剪影外轮廓（marching squares + Douglas-Peucker）；
    2. 在剪影内部按亮度百分位分层，每层再取 0.5 等值线，得到头发的亮面、外套的层次；
    3. 坐标归一化到“人物身高 = 1、脚底为 y=0、身体轴为 x=0”，运行时按身高缩放。

用法：
    python scripts/trace_kaltsit.py --e0 .tmp/kaltsit-E0-src.png --e2 .tmp/kaltsit-E2-src.png

原图下载地址（PRTS 官方立绘）：
    https://media.prts.wiki/7/72/立绘_凯尔希_1.png
    https://media.prts.wiki/6/65/立绘_凯尔希_2.png
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

sys.setrecursionlimit(20000)

ROOT = Path(__file__).resolve().parents[1]
OUT_JS = ROOT / "botheart" / "web" / "static" / "kaltsit-paths.js"
PREVIEW_DIR = ROOT / ".tmp"

# 原图里人物所在的裁切框（原图分数，左/上/右/下）。E0 是透明剪影，E2 只取她与脚边少量冰晶，
# 左侧怪物头与右侧展开的肢体都留在框外。
CROPS = {
    "e0": (0.32, 0.00, 0.68, 1.00),
    # E2 只取她本人这一竖条：更宽的框会把她左边那只巨兽的下颌与脚边碎晶一起框进来，
    # 剪影框随之膨胀到整整 0.91 身高宽（运行时她会横着挤出画布，且“框”不再是她本人）。
    "e2": (0.435, 0.545, 0.618, 0.915),
}
# 人物在裁切框内的框（分数），用来把坐标归一化到她的身高与身体轴：
# E0 的 alpha 就是她本人，自动取 alpha 包围盒；E2 的裁切框里她是唯一的高墨迹团，
# 用 alpha 在框内的包围盒再往里收 6%，避开脚边冰晶。
CHAR_INSET = {"e0": 0.0, "e2": 0.02}
WORK_HEIGHT = 900
SIMPLIFY = 1.8
MIN_AREA = 55.0
LEVELS = 6
LEVEL_PCTS = (0.10, 0.28, 0.46, 0.62, 0.78, 0.90)


# ---------------------------------------------------------------- 等值线追踪


def marching_squares(field: np.ndarray, level: float) -> list[list[tuple[float, float]]]:
    """把标量场在 level 处的等值线拆成一组闭合折线（网格坐标，y 轴向下）。

    顶点落在网格边上，用边的整数编号做键，因此相邻单元的线段能精确接起来。
    """
    h, w = field.shape
    padded = np.zeros((h + 2, w + 2), dtype=np.float64)
    padded[1:-1, 1:-1] = field

    def val(x: int, y: int) -> float:
        return float(padded[y + 1, x + 1])

    def hkey(x: int, y: int) -> tuple[int, int, int]:
        """(x,y)-(x+1,y) 这条水平边。"""
        return (0, x, y)

    def vkey(x: int, y: int) -> tuple[int, int, int]:
        """(x,y)-(x,y+1) 这条竖直边。"""
        return (1, x, y)

    def edge_point(key: tuple[int, int, int]) -> tuple[float, float]:
        kind, x, y = key
        if kind == 0:
            a, b = val(x, y), val(x + 1, y)
        else:
            a, b = val(x, y), val(x, y + 1)
        t = 0.5 if a == b else (level - a) / (b - a)
        t = min(1.0, max(0.0, t))
        return (x + t, y) if kind == 0 else (x, y + t)

    links: dict[tuple[int, int, int], list[tuple[int, int, int]]] = {}
    cache: dict[tuple[int, int, int], tuple[float, float]] = {}

    def point(key: tuple[int, int, int]) -> tuple[float, float]:
        if key not in cache:
            cache[key] = edge_point(key)
        return cache[key]

    def link(a: tuple[int, int, int], b: tuple[int, int, int]) -> None:
        links.setdefault(a, []).append(b)
        links.setdefault(b, []).append(a)

    for y in range(-1, h):
        for x in range(-1, w):
            tl = val(x, y) >= level
            tr = val(x + 1, y) >= level
            br = val(x + 1, y + 1) >= level
            bl = val(x, y + 1) >= level
            code = (1 if tl else 0) | (2 if tr else 0) | (4 if br else 0) | (8 if bl else 0)
            if code in (0, 15):
                continue
            top, right = hkey(x, y), vkey(x + 1, y)
            bottom, left = hkey(x, y + 1), vkey(x, y)
            if code in (1, 14):
                link(left, top)
            elif code in (2, 13):
                link(top, right)
            elif code in (4, 11):
                link(right, bottom)
            elif code in (8, 7):
                link(bottom, left)
            elif code in (3, 12):
                link(left, right)
            elif code in (6, 9):
                link(top, bottom)
            else:
                # 5/10：鞍点，按四个角与中心的平均值决定连法。
                center = (val(x, y) + val(x + 1, y) + val(x + 1, y + 1) + val(x, y + 1)) / 4.0
                if (code == 5) == (center >= level):
                    link(left, top)
                    link(right, bottom)
                else:
                    link(top, right)
                    link(bottom, left)

    loops: list[list[tuple[float, float]]] = []
    used: set[tuple[int, int, int]] = set()
    for start in list(links.keys()):
        if start in used:
            continue
        used.add(start)
        chain = [start]
        prev = None
        current = start
        closed = False
        while True:
            nxt = None
            for candidate in links.get(current, ()):
                if candidate == prev:
                    continue
                if candidate == start:
                    closed = len(chain) >= 3
                    break
                if candidate in used:
                    continue
                nxt = candidate
                break
            if closed or nxt is None:
                break
            used.add(nxt)
            chain.append(nxt)
            prev, current = current, nxt
        if closed:
            loops.append([point(key) for key in chain])
    return loops


# ---------------------------------------------------------------- 简化与度量


def simplify(points: list[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    """Douglas-Peucker（闭合环按最远点对拆成两段）。"""
    if len(points) <= 3:
        return points

    def rdp(seq: list[tuple[float, float]]) -> list[tuple[float, float]]:
        if len(seq) < 3:
            return list(seq)
        a = np.array(seq[0])
        b = np.array(seq[-1])
        ab = b - a
        denom = float(ab @ ab)
        pts = np.array(seq)
        if denom == 0.0:
            dist = np.linalg.norm(pts - a, axis=1)
        else:
            t = np.clip(((pts - a) @ ab) / denom, 0.0, 1.0)
            proj = a + t[:, None] * ab
            dist = np.linalg.norm(pts - proj, axis=1)
        idx = int(np.argmax(dist))
        if dist[idx] <= tol:
            return [seq[0], seq[-1]]
        return rdp(seq[: idx + 1])[:-1] + rdp(seq[idx:])

    # 起点取最远点，避免把闭合环的“接缝”当成一条直边。
    pts = np.array(points)
    far = int(np.argmax(np.linalg.norm(pts - pts[0], axis=1)))
    first = rdp(points[: far + 1])
    second = rdp(points[far:] + points[:1])
    return first[:-1] + second[:-1]


def area(points: list[tuple[float, float]]) -> float:
    if len(points) < 3:
        return 0.0
    pts = np.array(points)
    x, y = pts[:, 0], pts[:, 1]
    return float(abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))) / 2.0)


def perimeter(points: list[tuple[float, float]]) -> float:
    pts = np.array(points + points[:1])
    return float(np.linalg.norm(np.diff(pts, axis=0), axis=1).sum())


def keep_loops(loops: list[list[tuple[float, float]]], min_area: float, min_perim: float):
    out = []
    for loop in loops:
        simple = simplify(loop, SIMPLIFY)
        if len(simple) < 3:
            continue
        if area(simple) < min_area and perimeter(simple) < min_perim:
            continue
        out.append(simple)
    return out


def gradient(field: np.ndarray) -> np.ndarray:
    gy, gx = np.gradient(field)
    return np.hypot(gx, gy)


def thin(mask: np.ndarray, rounds: int = 80) -> np.ndarray:
    """Zhang-Suen 细化：把边缘带压成 1px 骨架，便于作为描线路径。"""
    img = mask.copy()
    for _ in range(rounds):
        changed = False
        for step in (0, 1):
            p = np.pad(img, 1, mode="constant")
            p2 = p[:-2, 1:-1]
            p3 = p[:-2, 2:]
            p4 = p[1:-1, 2:]
            p5 = p[2:, 2:]
            p6 = p[2:, 1:-1]
            p7 = p[2:, :-2]
            p8 = p[1:-1, :-2]
            p9 = p[:-2, :-2]
            neigh = [p2, p3, p4, p5, p6, p7, p8, p9]
            count = sum(n.astype(np.int16) for n in neigh)
            seq = [p2, p3, p4, p5, p6, p7, p8, p9, p2]
            transitions = sum(((seq[i] == 0) & (seq[i + 1] == 1)).astype(np.int16) for i in range(8))
            if step == 0:
                cond = (p2 * p4 * p6 == 0) & (p4 * p6 * p8 == 0)
            else:
                cond = (p2 * p4 * p8 == 0) & (p2 * p6 * p8 == 0)
            remove = img & (count >= 2) & (count <= 6) & (transitions == 1) & cond
            if remove.any():
                img = img & ~remove
                changed = True
        if not changed:
            break
    return img


def trace_paths(skeleton: np.ndarray, min_len: float) -> list[list[tuple[float, float]]]:
    """把 1px 骨架拆成开放折线（遇到端点或分叉就断开）。"""
    ys, xs = np.where(skeleton)
    pixels = {(int(x), int(y)) for x, y in zip(xs, ys)}
    degree = {}
    for (x, y) in pixels:
        degree[(x, y)] = sum(
            1 for dx in (-1, 0, 1) for dy in (-1, 0, 1)
            if (dx or dy) and (x + dx, y + dy) in pixels
        )
    visited_edges: set[tuple[tuple[int, int], tuple[int, int]]] = set()
    paths = []

    def neighbours(node):
        x, y = node
        return [(x + dx, y + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                if (dx or dy) and (x + dx, y + dy) in pixels]

    def walk(start, nxt):
        path = [start]
        prev, current = start, nxt
        visited_edges.add((start, nxt))
        visited_edges.add((nxt, start))
        while True:
            path.append(current)
            options = [n for n in neighbours(current)
                       if n != prev and (current, n) not in visited_edges]
            if not options:
                break
            prev, current = current, options[0]
            visited_edges.add((prev, current))
            visited_edges.add((current, prev))
        return path

    starts = [node for node, deg in degree.items() if deg == 1]
    for node in starts:
        for nxt in neighbours(node):
            if (node, nxt) in visited_edges:
                continue
            path = walk(node, nxt)
            if len(path) >= 3:
                paths.append([(float(x), float(y)) for x, y in path])
    for node in pixels:
        for nxt in neighbours(node):
            if (node, nxt) in visited_edges:
                continue
            path = walk(node, nxt)
            if len(path) >= 3:
                paths.append([(float(x), float(y)) for x, y in path])
    out = []
    for path in paths:
        simple = simplify(path, 1.2)
        if perimeter(simple) >= min_len:
            out.append(simple)
    out.sort(key=perimeter, reverse=True)
    return out


def smooth_mask(mask: np.ndarray) -> np.ndarray:
    img = Image.fromarray((mask.astype(np.uint8) * 255), mode="L")
    img = img.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.MinFilter(3))
    return np.asarray(img, dtype=np.float32) / 255.0


def blur(field: np.ndarray, radius: float = 1.4) -> np.ndarray:
    img = Image.fromarray((np.clip(field, 0, 1) * 255).astype(np.uint8), mode="L")
    return np.asarray(img.filter(ImageFilter.GaussianBlur(radius)), dtype=np.float32) / 255.0


# ---------------------------------------------------------------- 单张立绘


def load_figure(path: Path, crop: tuple[float, float, float, float]) -> dict:
    im = Image.open(path).convert("RGBA")
    w, h = im.size
    left, top, right, bottom = crop
    box = (int(left * w), int(top * h), int(round(right * w)), int(round(bottom * h)))
    im = im.crop(box)
    scale = WORK_HEIGHT / float(im.height)
    im = im.resize((max(2, int(round(im.width * scale))), WORK_HEIGHT), Image.LANCZOS)
    arr = np.asarray(im, dtype=np.float32) / 255.0
    alpha = blur(arr[..., 3], 1.2)
    rgb = arr[..., :3]
    lum = 0.299 * rgb[..., 0] + 0.587 * rgb[..., 1] + 0.114 * rgb[..., 2]
    return {"alpha": alpha, "lum": lum, "rgb": rgb, "w": im.width, "h": im.height}


def figure_box(alpha: np.ndarray, inset: float) -> tuple[float, float, float, float]:
    ys, xs = np.where(alpha > 0.45)
    if len(xs) == 0:
        raise SystemExit("裁切框内没有任何不透明像素")
    x0, x1 = float(xs.min()), float(xs.max()) + 1.0
    y0, y1 = float(ys.min()), float(ys.max()) + 1.0
    pad_x = (x1 - x0) * inset
    pad_y = (y1 - y0) * inset
    return (x0 + pad_x, y0 + pad_y, x1 - pad_x, y1 - pad_y)


def build(path: Path, name: str) -> dict:
    crop = CROPS[name]
    fig = load_figure(path, crop)
    alpha = fig["alpha"]
    x0, y0, x1, y1 = figure_box(alpha, CHAR_INSET[name])
    char_h = max(1.0, y1 - y0)
    cx = (x0 + x1) / 2.0
    feet = y1

    inside = alpha > 0.42
    sil_field = smooth_mask(blur(alpha, 2.2)) * inside
    sil_loops = keep_loops(marching_squares(sil_field, 0.42), MIN_AREA, 24.0)
    if not sil_loops:
        raise SystemExit(f"{name}: 没有提取到剪影轮廓")
    sil_loops.sort(key=area, reverse=True)
    silhouette = sil_loops[:1]

    # 只描她本人：色阶与细节都必须落在剪影内部。立绘周围的前景碎块、怪物与晶体
    # 也在裁切框里，不裁剪的话它们会被当成“她的暗部”，运行时画出一圈碎渣状的硬角。
    body = (sil_field > 0.42) & inside
    lum_in = fig["lum"][inside]
    thresholds = [float(np.quantile(lum_in, p)) for p in LEVEL_PCTS]
    tones = []
    for idx, thr in enumerate(thresholds):
        band = (fig["lum"] >= thr).astype(np.float32) * body
        band = smooth_mask(blur(band * alpha, 1.0))
        loops = keep_loops(marching_squares(band, 0.5), MIN_AREA, 26.0)
        loops.sort(key=area, reverse=True)
        total = sum(area(loop) for loop in loops)
        if total < 0.004 * (x1 - x0) * char_h:
            continue
        upper = thresholds[idx + 1] if idx + 1 < len(thresholds) else 1.01
        sel = body & (fig["lum"] >= thr) & (fig["lum"] < upper)
        if sel.sum() < 40:
            sel = body & (fig["lum"] >= thr)
        median = np.median(fig["rgb"][sel], axis=0)
        colour = "#" + "".join(f"{int(round(float(c) * 255)):02x}" for c in median)
        tones.append({"level": round(thr, 3), "loops": loops[:14], "color": colour})
    tones.sort(key=lambda t: t["level"])

    def to_local(points):
        return [
            (round((x - cx) / char_h, 3), round((y - feet) / char_h, 3)) for x, y in points
        ]

    def path_d(loops) -> tuple[str, int]:
        parts = []
        count = 0
        for loop in loops:
            pts = to_local(loop)
            count += len(pts)
            seg = "M" + _num(pts[0][0]) + "," + _num(pts[0][1])
            seg += "".join("L" + _num(x) + "," + _num(y) for x, y in pts[1:])
            parts.append(seg + "Z")
        return "".join(parts), count

    def detail_d(points, closed=False):
        pts = to_local(points)
        if len(pts) < 2:
            return ""
        seg = "M" + _num(pts[0][0]) + "," + _num(pts[0][1])
        seg += "".join("L" + _num(x) + "," + _num(y) for x, y in pts[1:])
        return seg + ("Z" if closed else "")

    edge_field = gradient(blur(fig["lum"], 2.0))
    edge_in = np.asarray(
        Image.fromarray((body.astype(np.uint8) * 255), mode="L").filter(ImageFilter.MinFilter(7))
    ) > 128
    if edge_in.any():
        thr = float(np.quantile(edge_field[inside], 0.90))
        edges = (edge_field > max(thr, 0.03)) & edge_in
        skeleton = thin(edges)
        # 细节线以“身高的 5%”为最短长度：固定 90px 对平涂的 E0 太严，
        # 她身上只剩一条内部线，等于没有内部结构。
        detail_paths = trace_paths(skeleton, 0.05 * char_h)
    else:
        detail_paths = []
    # detail_d 内部已经把坐标归一化到她的身高/身体轴，这里只传原始像素点：
    # 再套一层 to_local 会把每个点压回原点附近，细节线全长坍缩成一个点。
    details = [detail_d(path, False) for path in detail_paths[:20]]

    outline_d, outline_pts = path_d(silhouette)
    tone_rows = []
    for tone in tones:
        d, n = path_d(tone["loops"])
        tone_rows.append({"level": tone["level"], "color": tone["color"], "d": d, "points": n})

    return {
        "name": name,
        "outline": outline_d,
        "outlinePoints": outline_pts,
        "tones": tone_rows,
        "details": [d for d in details if d],
        "detailPoints": sum(len([c for c in d.split("L")]) for d in details if d),
        "points": outline_pts + sum(row["points"] for row in tone_rows),
        "char": {
            "top": round((y0 - feet) / char_h, 4),
            "bottom": round((y1 - feet) / char_h, 4),
            "left": round((x0 - cx) / char_h, 4),
            "right": round((x1 - cx) / char_h, 4),
        },
        "scene": {
            "w": fig["w"],
            "h": fig["h"],
            "left": round((0.0 - cx) / char_h, 4),
            "right": round((fig["w"] - cx) / char_h, 4),
            "top": round((0.0 - feet) / char_h, 4),
            "bottom": round((fig["h"] - feet) / char_h, 4),
        },
    }


def _num(value: float) -> str:
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


# ---------------------------------------------------------------- 输出与预览


def write_js(figures: dict[str, dict]) -> None:
    lines = [
        "/* 凯尔希矢量轮廓 —— 由 scripts/trace_kaltsit.py 从官方立绘的 alpha 与亮度等值线离线描出。",
        " * 坐标单位：人物身高 = 1，脚底 y = 0，身体轴 x = 0（y 轴向上为负）。",
        " * 运行时只 new Path2D(d) 并缩放，不加载任何原图。",
        " */",
        "window.BHKaltsitPaths = Object.freeze({",
    ]
    for name, fig in figures.items():
        lines.append(f"  {name}: Object.freeze({{")
        lines.append(f'    outline: "{fig["outline"]}",')
        lines.append("    tones: Object.freeze([")
        for tone in fig["tones"]:
            lines.append(
                f'      Object.freeze({{ level: {tone["level"]}, '
                f'color: "{tone["color"]}", d: "{tone["d"]}" }}),'
            )
        lines.append("    ]),")
        lines.append("    details: Object.freeze([")
        for detail in fig["details"]:
            lines.append(f'      "{detail}",')
        lines.append("    ]),")
        c = fig["char"]
        lines.append(
            "    char: Object.freeze({ left: %s, right: %s, top: %s, bottom: %s }),"
            % (c["left"], c["right"], c["top"], c["bottom"])
        )
        sc = fig["scene"]
        lines.append(
            "    scene: Object.freeze({ left: %s, right: %s, top: %s, bottom: %s }),"
            % (sc["left"], sc["right"], sc["top"], sc["bottom"])
        )
        lines.append("  }),")
    lines.append("});")
    lines.append("")
    OUT_JS.write_text("\n".join(lines), encoding="utf-8")


def preview(fig: dict) -> Path:
    """按运行时的方式画一张 PNG：用于离线目检构图与可读性（不进仓库）。"""
    w, h = 1100, 780
    img = Image.new("RGB", (w, h), (7, 8, 10))
    draw = ImageDraw.Draw(img, "RGBA")
    # 背景里模拟世界轴：底部环形与右侧刻度线。
    draw.ellipse([w * 0.60, h * 0.74, w * 1.20, h * 1.34], outline=(50, 60, 64, 220), width=3)
    draw.ellipse([w * 0.72, h * 0.86, w * 1.08, h * 1.22], outline=(40, 50, 54, 200), width=2)
    for i in range(7):
        y = h * (0.14 + i * 0.11)
        draw.line([(w * 0.02, y), (w * 0.26, y)], fill=(48, 56, 60, 160), width=2)
    scale = (h * 0.66) / 1.0
    cx = w * 0.70
    feet = h * 0.92

    def points(d: str):
        out = []
        for seg in d.split("M")[1:]:
            pts = []
            for chunk in seg.split("L"):
                x, y = chunk.strip("Z").split(",")
                pts.append((cx + float(x) * scale, feet + float(y) * scale))
            out.append(pts)
        return out

    sil = points(fig["outline"])
    for poly in sil:
        draw.polygon(poly, fill=(26, 33, 40, 255))
    for tone in fig["tones"]:
        raw = tone["color"].lstrip("#")
        rgb = tuple(int(raw[i : i + 2], 16) for i in (0, 2, 4))
        for poly in points(tone["d"]):
            draw.polygon(poly, fill=rgb + (238,))
    for poly in sil:
        draw.line(poly + poly[:1], fill=(150, 234, 202, 200), width=2)
    for detail in fig.get("details", []):
        pts = []
        for seg in detail.split("M")[1:]:
            for chunk in seg.split("L"):
                x, y = chunk.strip("Z").split(",")
                pts.append((cx + float(x) * scale, feet + float(y) * scale))
        if len(pts) > 1:
            draw.line(pts, fill=(24, 30, 34, 170), width=1)
    for tone in fig["tones"]:
        for poly in points(tone["d"]):
            draw.line(poly + poly[:1], fill=(20, 26, 30, 160), width=1)
    out = PREVIEW_DIR / f"trace-{fig['name']}.png"
    img.save(out)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="凯尔希立绘 → 矢量轮廓")
    parser.add_argument("--e0", default=str(ROOT / ".tmp" / "kaltsit-E0-src.png"))
    parser.add_argument("--e2", default=str(ROOT / ".tmp" / "kaltsit-E2-src.png"))
    parser.add_argument("--report", default="")
    args = parser.parse_args()

    figures = {}
    for name, raw in (("e0", args.e0), ("e2", args.e2)):
        path = Path(raw)
        if not path.exists():
            raise SystemExit(f"缺少原图：{path}（见文件头的 PRTS 下载地址）")
        fig = build(path, name)
        figures[name] = fig
        shot = preview(fig)
        print(
            f"{name}: 轮廓点={fig['outlinePoints']} 总点={fig['points']} "
            f"层={[row['level'] for row in fig['tones']]} 预览={shot}"
        )
    write_js(figures)
    stats = {
        name: {
            "outlinePoints": fig["outlinePoints"],
            "points": fig["points"],
            "tones": len(fig["tones"]),
            "bytes": len(fig["outline"]) + sum(len(t["d"]) for t in fig["tones"]),
        }
        for name, fig in figures.items()
    }
    if args.report:
        Path(args.report).write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已写入 {OUT_JS}")
    print(f"统计：{json.dumps(stats, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
