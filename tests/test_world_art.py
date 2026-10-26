"""世界长卷的静态契约：用户已彻底撤下人物，画面只剩抽象世界。

这些断言只读源码，先于浏览器套件给出最快的失败信号：
  * 人物路径数据、描摹脚本与人物贴图资源都不再存在；
  * story-art.js 的重心是回应、连接、核心三个抽象层，不再有 figure/cat/chest；
  * 四段世界、机器、年轮、时间层与 13 页边缘动作仍然保留。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "botheart" / "web" / "static"
INDEX = STATIC / "index.html"
STORY_ART = STATIC / "story-art.js"
STORY = STATIC / "story.js"

FIGURE_FILES = (
    STATIC / "kaltsit-paths.js",
    ROOT / "scripts" / "trace_kaltsit.py",
    ROOT / "tests" / "test_trace_kaltsit.py",
    ROOT / "docs" / "ASSETS.md",
)

FIGURE_TOKENS = (
    "BHKaltsitPaths",
    "Path2D",
    "drawFigure",
    "figureOf",
    "CAT_H",
    "CHEST",
    "kaltsit",
    "human-figure",
    "猫娘",
    "凯尔希",
)


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_figure_assets_are_gone() -> None:
    remaining = [str(path.relative_to(ROOT)) for path in FIGURE_FILES if path.exists()]
    assert remaining == [], f"人物资产必须全部删除：{remaining}"


def test_static_sources_have_no_figure_tokens() -> None:
    hits: list[str] = []
    for path in (INDEX, STORY_ART, STORY):
        text = _source(path)
        for token in FIGURE_TOKENS:
            if token in text:
                hits.append(f"{path.name}:{token}")
    assert hits == [], f"静态源仍含人物符号：{hits}"


def test_index_loads_abstract_world_scripts_in_order() -> None:
    html = _source(INDEX)
    order = [
        "navigation.js",
        "story-art.js",
        "story.js",
        "app.js",
    ]
    positions = [html.find(f'/static/{name}"') for name in order]
    assert all(pos >= 0 for pos in positions), f"脚本缺失：{list(zip(order, positions))}"
    assert positions == sorted(positions), f"脚本顺序错误：{list(zip(order, positions))}"
    assert "kaltsit-paths.js" not in html


def test_metrics_expose_abstract_layers_only() -> None:
    text = _source(STORY_ART)
    start = text.index("var METRICS")
    metrics = text[start : text.index("window.BHStoryArt", start)]
    for key in ("band", "response", "link", "core", "server", "ringCx", "ringCy", "narrow"):
        assert f"{key}:" in metrics, f"METRICS 缺少 {key}"
    for key in ("figure", "catX", "catH", "chest"):
        assert f"{key}:" not in metrics, f"METRICS 仍暴露人物指标 {key}"


def test_story_art_keeps_world_and_drops_figure_view() -> None:
    art = _source(STORY_ART)
    for name in (
        "drawSky",
        "drawFar",
        "drawMid",
        "drawServer",
        "drawRings",
        "drawTimeLayer",
        "drawPageEdge",
        "drawResponseSlot",
        "drawCompanionSlot",
        "drawCoreSlot",
    ):
        assert f"function {name}(" in art, f"story-art.js 缺少 {name}"
    story = _source(STORY)
    assert "view.figure" not in story
    assert "targetFigure" not in story
    assert "var view = { warm:" in story


def test_no_figure_images_in_static_tree() -> None:
    images = sorted(
        str(path.relative_to(STATIC))
        for pattern in ("*.svg", "*.webp", "*.png", "*.jpg")
        for path in STATIC.rglob(pattern)
        if "fonts" not in path.parts
    )
    assert images == [], f"静态资源不得有人物图片：{images}"
