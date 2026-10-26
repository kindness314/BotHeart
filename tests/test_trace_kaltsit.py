"""离线描形的产物测试：kaltsit-paths.js 里的细节线必须真的散开在她身上。

细节线（脸、衣褶、靴子结构）是 Path2D 的开放折线。归一化时如果被换算两次，
所有点会坍缩到 (0, 0) 附近——长度仍然非零，但画出来只是几个点，
所以这里量的是**跨度**而不是点数。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

PATHS_JS = (
    Path(__file__).resolve().parents[1] / "botheart" / "web" / "static" / "kaltsit-paths.js"
)
FIGURES = ("e0", "e2")
_POINT = re.compile(r"[ML]([-\d.]+),([-\d.]+)")


def _block(name: str) -> str:
    text = PATHS_JS.read_text(encoding="utf-8")
    found = re.search(rf"\n  {name}: Object\.freeze\(\{{(.*?)\n  \}}\),", text, re.S)
    assert found, f"{PATHS_JS.name} 里没有 {name} 这一套路径"
    return found.group(1)


def _details(name: str) -> list[str]:
    block = _block(name)
    body = re.search(r"details: Object\.freeze\(\[(.*?)\n    \]\),", block, re.S)
    assert body, f"{name} 缺少 details"
    return re.findall(r'"([^"]*)"', body.group(1))


def _points(d: str) -> list[tuple[float, float]]:
    return [(float(x), float(y)) for x, y in _POINT.findall(d)]


@pytest.mark.parametrize("name", FIGURES)
def test_details_are_not_collapsed(name: str) -> None:
    details = _details(name)
    assert details, f"{name} 没有任何细节线"

    spans = []
    for d in details:
        pts = _points(d)
        assert len(pts) >= 2, f"{name} 的细节线点数不足：{d[:40]}"
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        span_x, span_y = max(xs) - min(xs), max(ys) - min(ys)
        assert span_x > 0 or span_y > 0, f"{name} 的细节线坍缩成一个点：{d[:60]}"
        spans.append((span_x, span_y))

    # 折线里允许出现近乎笔直的竖线/横线，但绝大多数细节线必须在两个方向上都铺开。
    flat = sum(1 for sx, sy in spans if min(sx, sy) <= 1e-9)
    assert flat <= len(spans) // 4, (
        f"{name} 有 {flat}/{len(spans)} 条细节线只在一个方向上铺开（疑似归一化坍缩）："
        f"{spans[:5]}"
    )


@pytest.mark.parametrize("name", FIGURES)
def test_details_cover_the_whole_body(name: str) -> None:
    pts = [p for d in _details(name) for p in _points(d)]
    assert pts, f"{name} 没有任何细节点"
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    # 细节线按“身高=1、脚底 y=0、身体轴 x=0”归一化：她整个人都要有细节，
    # 而不是全挤在原点附近的一小块。
    assert max(xs) - min(xs) > 0.2, f"{name} 细节点的横向分布={max(xs) - min(xs):.3f}（须>0.2）"
    assert max(ys) - min(ys) > 0.2, f"{name} 细节点的纵向分布={max(ys) - min(ys):.3f}（须>0.2）"
    assert all(-1.2 <= y <= 0.35 for y in ys), f"{name} 细节点跑出身高范围：{min(ys):.3f}..{max(ys):.3f}"
