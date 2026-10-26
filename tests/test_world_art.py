"""世界长卷的静态契约：用户已彻底撤下人物，画面只剩抽象世界与红蓝光点。

这些断言先于浏览器套件给出最快的失败信号：
  * 人物路径数据、描摹脚本与人物贴图资源都不再存在；
  * story-art.js 的重心是回应、轨道、核心三个抽象层，不再有 figure/cat/chest；
  * 02 用蓝点为主、暖点弱地建立轨道，03 两点沿约 15 秒椭圆互相环绕并在陪伴事实后
    连一条细线，04 收束成稳定金核、不继续旋转；
  * 减少动态时轨道停在静态双点，静帧之间逐笔一致；
  * 四段世界、机器、年轮、时间层与 13 页边缘动作仍然保留。
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "botheart" / "web" / "static"
INDEX = STATIC / "index.html"
STORY_ART = STATIC / "story-art.js"
STORY = STATIC / "story.js"
PANEL = ROOT / "scripts" / "panel_ui_check.py"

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

# 位图后缀统一小写比对：`.JPEG`/`.Gif` 同样属于“人物图片”。
IMAGE_SUFFIXES = (".svg", ".webp", ".png", ".jpg", ".jpeg", ".gif", ".avif", ".bmp", ".ico", ".tif", ".tiff")

VIEW_W = 1266
VIEW_H = 803
HUMAN = {
    "machineReady": True,
    "humanPresent": True,
    "sessionCount": 3,
    "memoryCount": 0,
    "activeDays": 1,
    "preferenceCount": 0,
    "correctionCount": 0,
}
COMPANION = dict(HUMAN, activeDays=5)
HEART = dict(COMPANION, preferenceCount=2, correctionCount=1)
COMPANION_VIEW = {"warm": 1.0, "rings": 0.0, "companion": 1.0, "love": 0.0, "heart": 0.0}

_RGBA_RE = re.compile(r"rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([0-9.]+))?\)")
_PERIOD_RE = re.compile(r"var\s+ORBIT_PERIOD\s*=\s*(\d+)\s*;")

# 在 node 里加载生产 story-art.js：window 与 CanvasRenderingContext2D 用记录型替身，
# 逐笔记下真实的 fill/stroke 与坐标。translate 会叠加到坐标上，所以断言用的是
# 与 METRICS 同一套画布坐标，而不是某个槽内的局部坐标。
_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const artPath = process.argv[2];
const payload = JSON.parse(fs.readFileSync(0, "utf8"));

function makeCtx(clip) {
  const events = [];
  const state = { fillStyle: "#000", strokeStyle: "#000", lineWidth: 1, lineCap: "butt" };
  const stack = [];
  let tx = 0, ty = 0;
  let path = [];
  const inside = (x, y) => !clip || (x >= clip[0] && x <= clip[2] && y >= clip[1] && y <= clip[3]);
  const gradient = () => ({ stops: [], addColorStop(o, c) { this.stops.push([o, c]); } });
  const ctx = {
    get fillStyle() { return state.fillStyle; }, set fillStyle(v) { state.fillStyle = v; },
    get strokeStyle() { return state.strokeStyle; }, set strokeStyle(v) { state.strokeStyle = v; },
    get lineWidth() { return state.lineWidth; }, set lineWidth(v) { state.lineWidth = v; },
    get lineCap() { return state.lineCap; }, set lineCap(v) { state.lineCap = v; },
    lineDashOffset: 0,
    createLinearGradient: gradient,
    createRadialGradient: gradient,
    fillRect() {}, strokeRect() {},
    beginPath() { path = []; },
    closePath() { path.push(["Z"]); },
    moveTo(x, y) { path.push(["M", x + tx, y + ty]); },
    lineTo(x, y) { path.push(["L", x + tx, y + ty]); },
    quadraticCurveTo(a, b, x, y) { path.push(["Q", a + tx, b + ty, x + tx, y + ty]); },
    bezierCurveTo(a, b, c, d, x, y) { path.push(["B", a + tx, b + ty, c + tx, d + ty, x + tx, y + ty]); },
    arc(x, y, r) { path.push(["A", x + tx, y + ty, r]); },
    ellipse(x, y, rx, ry) { path.push(["E", x + tx, y + ty, rx, ry]); },
    save() { stack.push([tx, ty]); },
    restore() { const p = stack.pop(); if (p) { tx = p[0]; ty = p[1]; } },
    translate(x, y) { tx += x; ty += y; },
    rotate() {}, scale() {}, setTransform() {}, setLineDash() {},
    fill() {
      const arcs = path.filter((p) => p[0] === "A");
      const raw = arcs.length ? arcs[arcs.length - 1] : null;
      if (raw && !inside(raw[1], raw[2])) return;
      events.push({ op: "fill", style: state.fillStyle, arc: raw ? { x: raw[1], y: raw[2], r: raw[3] } : null });
    },
    stroke() {
      const pts = [];
      let ok = true;
      for (const seg of path) {
        for (let i = 1; i + 1 < seg.length; i += 2) {
          if (!inside(seg[i], seg[i + 1])) { ok = false; break; }
          pts.push([seg[i], seg[i + 1]]);
        }
        if (!ok) break;
      }
      if (!ok) return;
      events.push({ op: "stroke", style: state.strokeStyle, width: state.lineWidth, path: path.slice() });
    },
  };
  return { ctx, events };
}

const sandbox = {
  window: {},
  Math, JSON, Number, Boolean, Array, Object, String, isFinite, console,
  performance: { now: () => 0 },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(artPath, "utf8"), sandbox, { filename: artPath });
const art = sandbox.window.BHStoryArt;
if (!art || typeof art.drawWorld !== "function") {
  console.log(JSON.stringify({ error: "BHStoryArt.drawWorld 缺失" }));
  process.exit(0);
}

function frameOf(spec) {
  const W = spec.W || 1266;
  const H = spec.H || 803;
  return {
    W: W, H: H,
    now: spec.now || 0,
    dt: spec.dt == null ? 16 : spec.dt,
    state: spec.state || {},
    level: spec.level || 1,
    viewW: spec.viewW == null ? W : spec.viewW,
    view: Object.assign({ warm: 1, rings: 0, companion: 0, love: 0, heart: 0 }, spec.view || {}),
    world: { x: spec.x || 0 },
    time: { phase: "idle", progress: 1, local: 1 },
  };
}

const out = (payload.scenarios || []).map((spec) => {
  const { ctx, events } = makeCtx(spec.clip || null);
  art.drawWorld(ctx, frameOf(spec));
  const m = art.METRICS;
  return {
    name: spec.name,
    events: events,
    metrics: {
      link: {
        x0: m.link.x0, y0: m.link.y0, x1: m.link.x1, y1: m.link.y1,
        ax: m.link.ax, ay: m.link.ay, radius: m.link.radius, halo: m.link.halo, width: m.link.width,
      },
      mini: {
        cx: m.mini.cx, cy: m.mini.cy, ax: m.mini.ax, ay: m.mini.ay,
        dot: m.mini.dot, halo: m.mini.halo, x0: m.mini.x0, y0: m.mini.y0, x1: m.mini.x1, y1: m.mini.y1,
      },
      core: {
        cx: m.core.cx, cy: m.core.cy, r: m.core.r, dot: m.core.dot,
        glow: m.core.glow, x0: m.core.x0, y0: m.core.y0, x1: m.core.x1, y1: m.core.y1,
      },
      response: {
        cx: m.response.cx, cy: m.response.cy, r: m.response.r, out: m.response.out,
        x0: m.response.x0, y0: m.response.y0, x1: m.response.x1, y1: m.response.y1,
      },
    },
  };
});
console.log(JSON.stringify({ scenarios: out }));
"""


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _draw(tmp_path: Path, scenarios: list[dict]) -> list[dict]:
    """在 node 里按生产绘制模块画一帧，返回逐笔记录与 METRICS 快照。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过轨道运行期断言")
    harness = tmp_path / "orbit_probe.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    proc = subprocess.run(
        [node, str(harness), str(STORY_ART)],
        input=json.dumps({"scenarios": scenarios}, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    data = json.loads(proc.stdout)
    assert "error" not in data, data.get("error")
    return data["scenarios"]


def _fills(events: list[dict]) -> list[dict]:
    out: list[dict] = []
    for event in events:
        if event.get("op") != "fill" or not event.get("arc"):
            continue
        match = _RGBA_RE.match(str(event.get("style")))
        if not match:
            continue
        out.append(
            {
                "x": float(event["arc"]["x"]),
                "y": float(event["arc"]["y"]),
                "r": float(event["arc"]["r"]),
                "rgb": tuple(int(match.group(i)) for i in (1, 2, 3)),
                "a": float(match.group(4) or 1),
            }
        )
    return out


def _solid_dots(events: list[dict]) -> list[dict]:
    """实心光点：半透明光晕 alpha 低、半径大，光点本体 alpha 高。"""
    return [dot for dot in _fills(events) if dot["a"] >= 0.5 and dot["r"] >= 3]


def _blue_dots(dots: list[dict]) -> list[dict]:
    return [dot for dot in dots if dot["rgb"][2] - dot["rgb"][0] >= 40]


def _warm_dots(dots: list[dict]) -> list[dict]:
    return [dot for dot in dots if dot["rgb"][0] - dot["rgb"][2] >= 40]


def _one(dots: list[dict], what: str) -> dict:
    assert len(dots) == 1, f"{what} 应恰好一枚，实测 {len(dots)}"
    return dots[0]


def _path_points(path: list) -> list[tuple[float, float]]:
    """展开路径上的落点：A/E 只取圆心，线宽与半径不参与框内判定。"""
    points: list[tuple[float, float]] = []
    for seg in path or []:
        tag = seg[0]
        if tag in ("M", "L"):
            points.append((float(seg[1]), float(seg[2])))
        elif tag == "Q":
            points.extend([(float(seg[1]), float(seg[2])), (float(seg[3]), float(seg[4]))])
        elif tag == "B":
            points.extend([
                (float(seg[1]), float(seg[2])),
                (float(seg[3]), float(seg[4])),
                (float(seg[5]), float(seg[6])),
            ])
        elif tag in ("A", "E"):
            points.append((float(seg[1]), float(seg[2])))
    return points


def _box_signature(events: list[dict], box: tuple[float, float, float, float]) -> tuple:
    """只结算给定框内的落笔，逐笔（顺序 + 样式 + 坐标 + 线宽）完全一致才算静止。"""
    x0, y0, x1, y1 = box
    inside = lambda x, y: x0 <= x <= x1 and y0 <= y <= y1  # noqa: E731
    ops: list[tuple] = []
    for event in events:
        if event.get("op") == "fill":
            arc = event.get("arc")
            if not arc or not inside(arc["x"], arc["y"]):
                continue
            ops.append(("fill", json.dumps(event.get("style"), sort_keys=True), round(arc["r"], 3),
                        round(arc["x"], 2), round(arc["y"], 2)))
        elif event.get("op") == "stroke":
            points = _path_points(event.get("path") or [])
            if not points or any(not inside(x, y) for x, y in points):
                continue
            ops.append(("stroke", json.dumps(event.get("style"), sort_keys=True), round(event.get("width") or 0, 3),
                        tuple(round(value, 2) for point in points for value in point)))
    return tuple(ops)


def _link_box(scene: dict) -> tuple[float, float, float, float]:
    link = scene["metrics"]["link"]
    return (link["x0"], link["y0"], link["x1"], link["y1"])


def _core_box(scene: dict) -> tuple[float, float, float, float]:
    core = scene["metrics"]["core"]
    return (core["x0"], core["y0"], core["x1"], core["y1"])


def _style_alpha(style) -> float:
    """渐变（光晕）整圆都算墨迹，所以非 rgba 字串一律按不透明处理。"""
    if not isinstance(style, str):
        return 1.0
    match = _RGBA_RE.match(style)
    return float(match.group(4) or 1) if match else 1.0


def _response_ink_circles(scene: dict) -> list[dict]:
    """02 回应层真正落笔的圆：一圈外弧 + 两枚光点本体 + 各自的光晕。

    外弧是描边：中心线半径之外还有半个线宽，墨迹最外沿是 `radius + width/2`。
    汇聚弧是 alpha 0.14–0.2 的贝塞尔（`< 0.3` 不算可见墨迹），机器剪影的椭圆
    只记录圆心没有半径，两者都不会混进来。
    """
    circles: list[dict] = []
    for event in scene["events"]:
        if event.get("op") == "stroke":
            path = event.get("path") or []
            arcs = [seg for seg in path if seg[0] == "A"]
            if len(path) == 1 and len(arcs) == 1 and _style_alpha(event.get("style")) >= 0.3:
                radius = float(arcs[0][3])
                width = float(event.get("width") or 0)
                circles.append({
                    "kind": "arc",
                    "x": float(arcs[0][1]),
                    "y": float(arcs[0][2]),
                    "radius": radius,
                    "width": width,
                    "r": radius + width / 2,
                })
        elif event.get("op") == "fill" and event.get("arc"):
            radius = float(event["arc"]["r"])
            if radius >= 2:
                circles.append({
                    "kind": "fill",
                    "x": float(event["arc"]["x"]),
                    "y": float(event["arc"]["y"]),
                    "r": radius,
                })
    return circles


def _response_envelope(circles: list[dict]) -> tuple[float, float, float, float]:
    return (
        min(circle["x"] - circle["r"] for circle in circles),
        min(circle["y"] - circle["r"] for circle in circles),
        max(circle["x"] + circle["r"] for circle in circles),
        max(circle["y"] + circle["r"] for circle in circles),
    )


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


def test_level_two_copy_and_audit_names_speak_of_light_points() -> None:
    story = _source(STORY)
    match = re.search(r"level === 2\)[^\n]*?textContent\s*=\s*(.+?);", story)
    assert match, "story.js 必须有 level 2 的可见理由文案"
    copy = match.group(1)
    assert "人物" not in copy and "人形" not in copy, f"level 2 文案不得再提人物：{copy}"
    assert "回应" in copy and "蓝" in copy, f"level 2 文案须描述蓝暖回应：{copy}"

    panel = _source(PANEL)
    for stale in ("两圈弧", "两个节点", "中心点）"):
        assert stale not in panel, f"panel_ui_check.py 仍留着旧构图文案：{stale}"
    assert "02 回应构图（蓝" in panel, "02 的审计名必须写成蓝主暖点"
    assert "03 连接构图（红蓝轨道" in panel, "03 的审计名必须写成红蓝轨道"
    assert "连接线" in panel, "03 的审计名必须说明连接线"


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
        path.relative_to(STATIC).as_posix()
        for path in STATIC.rglob("*")
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES and "fonts" not in path.parts
    )
    assert images == [], f"静态资源不得有人物图片：{images}"


def test_response_slot_serves_the_band_at_045_scale() -> None:
    art = _source(STORY_ART)
    start = art.index("function drawResponseSlot(")
    end = art.index("function drawRings(", start)
    segment = art[start:end]
    scales = [float(value) for value in re.findall(r"drawServer\(ctx, rt, [0-9.]+, ([0-9.]+)\)", segment)]
    assert scales == [0.45], f"02 的机器必须缩到 0.45 把视觉带让给回应空间：{scales}"


def test_orbit_period_stays_in_the_slow_band() -> None:
    match = _PERIOD_RE.search(_source(STORY_ART))
    assert match, "story-art.js 需要 ORBIT_PERIOD 常量"
    period = int(match.group(1))
    assert 12000 <= period <= 18000, f"轨道周期必须是 12–18s 的慢速环绕：{period}"


def test_response_slot_has_blue_primary_and_weak_warm_dot(tmp_path: Path) -> None:
    [scene] = _draw(
        tmp_path,
        [{"name": "02", "x": 1, "state": HUMAN, "view": {"warm": 0.4}, "level": 2}],
    )
    dots = _solid_dots(scene["events"])
    blue = _one(_blue_dots(dots), "02 蓝点")
    warm = _one(_warm_dots(dots), "02 暖点")
    assert blue["r"] >= warm["r"] * 1.3, f"蓝点应为主：蓝 r={blue['r']} 暖 r={warm['r']}"
    assert blue["a"] >= warm["a"] + 0.15, f"蓝点墨量应强于暖点：{blue['a']} / {warm['a']}"
    assert math.hypot(blue["x"] - warm["x"], blue["y"] - warm["y"]) >= blue["r"] + warm["r"], (
        "两个光点必须各自可辨，不能叠成一个 loading 点"
    )


def test_companion_orbit_moves_slowly_and_wraps_on_its_period(tmp_path: Path) -> None:
    match = _PERIOD_RE.search(_source(STORY_ART))
    assert match, "story-art.js 需要 ORBIT_PERIOD 常量"
    period = int(match.group(1))
    times = (0, 1000, period // 4, period)
    scenes = _draw(
        tmp_path,
        [
            {"name": f"t{now}", "x": 2, "now": now, "state": COMPANION, "view": COMPANION_VIEW, "level": 4}
            for now in times
        ],
    )
    points = []
    for scene in scenes:
        dots = _solid_dots(scene["events"])
        points.append((_one(_blue_dots(dots), "03 蓝点"), _one(_warm_dots(dots), "03 红暖点")))

    def gap(a: tuple[float, float], b: tuple[float, float]) -> float:
        return math.hypot(a[0] - b[0], a[1] - b[1])

    start_blue = (points[0][0]["x"], points[0][0]["y"])
    one_second = (points[1][0]["x"], points[1][0]["y"])
    quarter = (points[2][0]["x"], points[2][0]["y"])
    wrapped = (points[3][0]["x"], points[3][0]["y"])

    assert gap(start_blue, one_second) >= 1.0, "03 的位置必须随真实时间变化"
    assert gap(start_blue, quarter) >= VIEW_H * 0.05, (
        f"四分之一周期内应真实绕行：位移={gap(start_blue, quarter):.1f}px"
    )
    assert gap(start_blue, one_second) <= gap(start_blue, quarter) * 0.6, "环绕必须是慢速的"
    assert gap(start_blue, wrapped) <= 0.6, f"周期回到原点：偏差={gap(start_blue, wrapped):.2f}px"

    # 两个点始终以视觉带中心为共同圆心互绕：中点不漂移。
    link = scenes[0]["metrics"]["link"]
    cx = (link["x0"] + link["x1"]) / 2
    cy = (link["y0"] + link["y1"]) / 2
    for blue, warm in points:
        assert gap(((blue["x"] + warm["x"]) / 2, (blue["y"] + warm["y"]) / 2), (cx, cy)) <= 1.0
        assert gap((blue["x"], blue["y"]), (warm["x"], warm["y"])) >= VIEW_H * 0.04, "两点必须分开在轨道两侧"


def test_orbit_and_link_appear_only_after_companion(tmp_path: Path) -> None:
    scenes = _draw(
        tmp_path,
        [
            {"name": "off", "x": 2, "state": HUMAN, "view": {"warm": 0.4, "companion": 0}, "level": 2},
            {"name": "on", "x": 2, "state": COMPANION, "view": COMPANION_VIEW, "level": 4},
        ],
    )
    off, on = scenes
    assert _blue_dots(_solid_dots(off["events"])) == []
    assert _warm_dots(_solid_dots(off["events"])) == []
    on_dots = _solid_dots(on["events"])
    blue = _one(_blue_dots(on_dots), "03 蓝点")
    warm = _one(_warm_dots(on_dots), "03 红暖点")

    expect = {(round(blue["x"], 1), round(blue["y"], 1)), (round(warm["x"], 1), round(warm["y"], 1))}
    lines = [
        event for event in on["events"]
        if event.get("op") == "stroke"
        and [seg[0] for seg in event["path"]] == ["M", "L"]
        and float(event["width"]) <= 2.0
        and {
            (round(event["path"][0][1], 1), round(event["path"][0][2], 1)),
            (round(event["path"][1][1], 1), round(event["path"][1][2], 1)),
        } == expect
    ]
    assert len(lines) == 1, f"陪伴事实后两点之间应有且只有一条细线：{len(lines)}"
    (start_x, start_y), (end_x, end_y) = lines[0]["path"][0][1:], lines[0]["path"][1][1:]
    ends = {(round(start_x, 1), round(start_y, 1)), (round(end_x, 1), round(end_y, 1))}
    assert ends == expect, f"连接线必须正好落在两个光点上：{ends} vs {expect}"


def test_core_merges_into_stable_gold_without_rotation(tmp_path: Path) -> None:
    heart_view = dict(COMPANION_VIEW, love=1.0, heart=1.0)
    scenes = _draw(
        tmp_path,
        [
            {"name": f"t{now}", "x": 3, "now": now, "state": HEART, "view": heart_view, "level": 6}
            for now in (0, 5000, 7300)
        ],
    )
    core = scenes[0]["metrics"]["core"]
    box = _core_box(scenes[0])
    signatures = [_box_signature(scene["events"], box) for scene in scenes]
    assert signatures[0], "04 的核心区必须真的落笔"
    assert signatures[0] == signatures[1] == signatures[2], "04 已收束：不同时刻核心必须逐笔一致，不再旋转"

    dots = _solid_dots(scenes[0]["events"])
    gold = [dot for dot in dots if math.hypot(dot["x"] - core["cx"], dot["y"] - core["cy"]) <= 1.0]
    assert len(gold) == 1, f"核心必须是视觉带中央的一枚金核：{gold}"
    dot = gold[0]
    assert dot["r"] == pytest.approx(core["dot"], rel=0.05), f"金核半径应与 METRICS.core.dot 一致：{dot['r']}"
    red, green, blue = dot["rgb"]
    assert red >= 200 and green >= 150 and blue <= 190, f"金核必须是暖金：{dot['rgb']}"
    assert red > blue + 40 and green > blue + 20, f"金核不得偏蓝：{dot['rgb']}"
    assert _blue_dots(dots) == [], "红蓝已汇成金核，04 不再有单独的蓝点"


def test_reduced_motion_keeps_the_orbit_static(tmp_path: Path) -> None:
    scenes = _draw(
        tmp_path,
        [
            {"name": f"snap{now}", "x": 2, "now": now, "dt": 0, "state": COMPANION, "view": COMPANION_VIEW, "level": 4}
            for now in (0, 7300)
        ],
    )
    box = _link_box(scenes[0])
    assert _box_signature(scenes[0]["events"], box) == _box_signature(scenes[1]["events"], box), (
        "减少动态时轨道不许运动：静帧必须逐笔一致"
    )
    for scene in scenes:
        dots = _solid_dots(scene["events"])
        _one(_blue_dots(dots), "静态蓝点")
        _one(_warm_dots(dots), "静态红暖点")


# ---------------------------------------------------------------- 响应式轨道
# 画布是固定背景层，比视口四周各大 24px（style.css `.bg-layers { inset: -24px }`）。
# 因此 900×640 视口的画布是 948×688，新闻条底边在画布 y=130，首屏正文从 y≈166 起。
CANVAS_BLEED = 24
SMALL = {"W": 948, "H": 688, "viewW": 900}
MID = {"W": 1314, "H": 851, "viewW": 1266}
BIG = {"W": 1848, "H": 1173, "viewW": 1800}
NEWS_BOTTOM = CANVAS_BLEED + 76 + 30  # 130：新闻条底边（画布坐标）
CONTENT_TOP = NEWS_BOTTOM + 36        # 166：首屏正文上沿（画布坐标）


def _orbit_at(tmp_path: Path, viewport: dict, now: int = 0, dt: int = 16, level: int = 4,
              state: dict | None = None, view: dict | None = None, slot: int = 2) -> dict:
    spec = {
        "name": f"{viewport.get('viewW')}@{now}",
        "x": slot,
        "now": now,
        "dt": dt,
        "state": state or COMPANION,
        "view": view or COMPANION_VIEW,
        "level": level,
    }
    spec.update(viewport)
    return _draw(tmp_path, [spec])[0]


def _orbit_pair(scene: dict) -> tuple[dict, dict]:
    dots = _solid_dots(scene["events"])
    return _one(_blue_dots(dots), "轨道蓝点"), _one(_warm_dots(dots), "轨道红暖点")


def test_orbit_scales_up_from_small_to_big_viewports(tmp_path: Path) -> None:
    small = _orbit_at(tmp_path, SMALL)
    mid = _orbit_at(tmp_path, MID)
    big = _orbit_at(tmp_path, BIG)

    s_blue, s_warm = _orbit_pair(small)
    m_blue, m_warm = _orbit_pair(mid)
    b_blue, b_warm = _orbit_pair(big)

    spans = [scene["metrics"]["link"]["ax"] for scene in (small, mid, big)]
    assert spans[0] < spans[1] < spans[2], f"轨道半径必须随界面变大：{spans}"

    radii = [dot["r"] for dot in (s_blue, m_blue, b_blue)]
    assert radii[0] < radii[1] < radii[2], f"光点必须随界面变大：{radii}"
    assert s_warm["r"] < m_warm["r"] < b_warm["r"], "红暖光点同样随界面变大"

    boxes = [scene["metrics"]["link"] for scene in (small, mid, big)]
    heights = [(box["y1"] - box["y0"]) for box in boxes]
    assert heights[0] < heights[1] < heights[2], f"轨道与光晕的整体尺度必须变大：{heights}"

    widths = [box["width"] for box in boxes]
    assert widths[0] < widths[1] < widths[2], f"连接线必须随界面加粗：{widths}"

    halos = [box["halo"] for box in boxes]
    assert halos[0] < halos[1] < halos[2], f"光晕必须随界面变大：{halos}"


def test_narrow_orbit_is_a_visible_thumbnail_in_the_top_right(tmp_path: Path) -> None:
    small = _orbit_at(tmp_path, SMALL)
    link = small["metrics"]["link"]
    assert link["y0"] >= NEWS_BOTTOM, f"缩略轨道不得压到新闻条：y0={link['y0']}"
    assert link["y1"] <= CONTENT_TOP, f"缩略轨道必须停在首屏正文上方：y1={link['y1']}"
    assert 0 <= link["x0"] < link["x1"] <= SMALL["W"] - 22, f"缩略轨道不得横向溢出：{link}"
    assert link["x1"] >= SMALL["W"] - 140, f"缩略轨道必须落在顶部右侧：x1={link['x1']}"

    blue, warm = _orbit_pair(small)
    for dot in (blue, warm):
        assert NEWS_BOTTOM <= dot["y"] <= CONTENT_TOP, f"光点必须留在顶部留白里：{dot}"
        assert SMALL["W"] - 160 <= dot["x"] <= SMALL["W"] - 22, f"光点必须落在右侧缩略区：{dot}"
    assert abs(blue["x"] - warm["x"]) >= 3.0, "缩略图里蓝暖两点必须各自可辨"


def test_narrow_orbit_still_moves_and_reduced_motion_freezes_it(tmp_path: Path) -> None:
    first = _orbit_at(tmp_path, SMALL, now=0)
    later = _orbit_at(tmp_path, SMALL, now=1000)
    a = _orbit_pair(first)[0]
    b = _orbit_pair(later)[0]
    moved = math.hypot(a["x"] - b["x"], a["y"] - b["y"])
    assert moved >= 2.0, f"900 宽缩略轨道必须真的在动：位移={moved:.2f}px"

    snap_a = _orbit_at(tmp_path, SMALL, now=0, dt=0)
    snap_b = _orbit_at(tmp_path, SMALL, now=7300, dt=0)
    box = _link_box(snap_a)
    assert _box_signature(snap_a["events"], box) == _box_signature(snap_b["events"], box), (
        "减少动态时缩略轨道同样必须静止"
    )
    _orbit_pair(snap_a)


def test_narrow_response_and_core_scale_down_into_the_strip(tmp_path: Path) -> None:
    response = _orbit_at(
        tmp_path, SMALL, level=2, state=HUMAN, view={"warm": 0.4, "companion": 0}, slot=1,
    )
    dots = _solid_dots(response["events"])
    blue = _one(_blue_dots(dots), "02 缩略蓝点")
    warm = _one(_warm_dots(dots), "02 缩略暖点")
    assert blue["r"] > warm["r"], "缩略回应仍以蓝点为主"
    for dot in (blue, warm):
        assert NEWS_BOTTOM <= dot["y"] <= CONTENT_TOP, f"02 缩略光点必须留在顶部留白：{dot}"

    heart_view = dict(COMPANION_VIEW, love=1.0, heart=1.0)
    core_a = _orbit_at(tmp_path, SMALL, now=0, level=6, state=HEART, view=heart_view, slot=3)
    core_b = _orbit_at(tmp_path, SMALL, now=7300, level=6, state=HEART, view=heart_view, slot=3)
    beam = core_a["metrics"]["core"]
    assert NEWS_BOTTOM <= beam["y0"] and beam["y1"] <= CONTENT_TOP, f"04 缩略金核必须留在顶部留白：{beam}"
    assert _box_signature(core_a["events"], _core_box(core_a)) == _box_signature(core_b["events"], _core_box(core_b)), (
        "04 缩略金核同样不旋转、不脉动"
    )
    gold = [
        dot for dot in _solid_dots(core_a["events"])
        if math.hypot(dot["x"] - beam["cx"], dot["y"] - beam["cy"]) <= 1.5
    ]
    assert len(gold) == 1, "缩略 04 仍须是一枚稳定金核"


def test_orbit_sizes_are_clamped_on_extreme_viewports(tmp_path: Path) -> None:
    tiny = {"W": 368, "H": 528, "viewW": 320}
    huge = {"W": 2608, "H": 1488, "viewW": 2560}
    for viewport, scene in ((tiny, _orbit_at(tmp_path, tiny)), (huge, _orbit_at(tmp_path, huge))):
        link = scene["metrics"]["link"]
        blue, warm = _orbit_pair(scene)
        assert 3.0 <= blue["r"] <= 16.0, f"{viewport['viewW']} 光点半径必须落在上下限内：{blue['r']}"
        assert 18.0 <= link["ax"] <= 130.0, f"{viewport['viewW']} 轨道半径必须落在上下限内：{link['ax']}"
        assert 0 <= link["x0"] and link["x1"] <= viewport["W"], f"{viewport['viewW']} 轨道横向溢出：{link}"
        assert 0 <= link["y0"] and link["y1"] <= viewport["H"], f"{viewport['viewW']} 轨道纵向溢出：{link}"
        assert link["y0"] >= NEWS_BOTTOM, f"{viewport['viewW']} 的轨道必须避开新闻条"
        assert warm["r"] >= 2.5, "红暖光点在任何界面都必须看得见"


# “窄屏…省略”只在三种情况下成立：已否定、已标注被取代的历史条目，或指另一层
# 契约（边缘动作、数据空间等）。任何新的“窄屏整层省略回应”都会立刻失败。
_OMISSION_OK = ("不再", "删除", "取代", "当时", "旧口径", "历史", "边缘", "动作", "数据空间", "汇聚弧", "地面线")


def test_response_box_wraps_the_boosted_arc_and_glow_halos(tmp_path: Path) -> None:
    specs = []
    for name, viewport in (("mid", MID), ("big", BIG)):
        spec = {
            "name": name, "x": 1, "now": 0, "dt": 0, "level": 2,
            "state": HUMAN, "view": {"warm": 1.0, "companion": 0.0},
        }
        spec.update(viewport)
        specs.append(spec)
    scenes = {scene["name"]: scene for scene in _draw(tmp_path, specs)}

    reaches: dict[str, float] = {}
    for name in ("mid", "big"):
        scene = scenes[name]
        box = scene["metrics"]["response"]
        circles = _response_ink_circles(scene)
        assert circles, f"{name}: 02 必须真的画出外弧与两枚光点"
        x0, y0, x1, y1 = _response_envelope(circles)
        assert box["x0"] <= x0 + 0.01, f"{name}: 指标盒左边界 {box['x0']} 漏掉墨迹 {x0}"
        assert box["y0"] <= y0 + 0.01, f"{name}: 指标盒上边界 {box['y0']} 漏掉墨迹 {y0}"
        assert box["x1"] >= x1 - 0.01, f"{name}: 指标盒右边界 {box['x1']} 漏掉墨迹 {x1}"
        assert box["y1"] >= y1 - 0.01, f"{name}: 指标盒下边界 {box['y1']} 漏掉墨迹 {y1}"
        # 边界必须由绘制几何推出来，而不是一个跟 boost 无关的常数兜底。
        for edge, ink in (("x0", x0), ("y0", y0), ("x1", x1), ("y1", y1)):
            assert abs(box[edge] - ink) <= 0.75, (
                f"{name}: 指标盒 {edge}={box[edge]} 未贴合真实墨迹 {ink}"
            )
        reaches[name] = x1 - x0

    assert reaches["mid"] < reaches["big"], f"1800 的回应墨迹必须明显大于 1266：{reaches}"


# 视口再大也画不出画布之外：这里取一档让弧线线宽撞到 2px 上限的视口，
# 外弧最外沿＝中心线半径 + 1px，包络必须覆盖这 1px，而不是靠整体 padding 掩盖。
STROKE_CAP = {"W": 1968, "H": 1248, "viewW": 1920}


def test_response_arc_envelope_includes_the_stroke_width(tmp_path: Path) -> None:
    spec = {
        "name": "stroke-cap", "x": 1, "now": 0, "dt": 0, "level": 2,
        "state": HUMAN, "view": {"warm": 1.0, "companion": 0.0},
    }
    spec.update(STROKE_CAP)
    scene = _draw(tmp_path, [spec])[0]
    box = scene["metrics"]["response"]
    arcs = [circle for circle in _response_ink_circles(scene) if circle["kind"] == "arc"]
    assert len(arcs) == 1, f"02 必须恰好画一圈外弧：{arcs}"
    arc = arcs[0]
    assert arc["width"] == pytest.approx(2.0), f"这一档外弧线宽必须撞到 2px 上限：{arc['width']}"
    assert arc["r"] == pytest.approx(arc["radius"] + 1.0)

    right_ink = arc["x"] + arc["r"]
    assert box["x1"] >= right_ink - 0.01, (
        f"指标盒右边界 {box['x1']} 漏掉含线宽的外弧墨迹 {right_ink}（半线宽 1px）"
    )
    assert abs(box["x1"] - right_ink) <= 0.5, (
        f"指标盒右边界 {box['x1']} 与真实墨迹 {right_ink} 不符：不允许整体 padding"
    )
    for edge, ink in (("x0", arc["x"] - arc["r"]), ("y0", arc["y"] - arc["r"]), ("y1", arc["y"] + arc["r"])):
        assert abs(box[edge] - ink) <= 0.5, f"指标盒 {edge}={box[edge]} 未贴合含线宽的外弧 {ink}"


def test_docs_describe_the_narrow_thumbnail_orbit() -> None:
    ui = _source(ROOT / "docs" / "BOTHEART_UI.md")
    progress = _source(ROOT / "docs" / "PROGRESS.md")
    assert "缩略" in ui, "BOTHEART_UI.md 必须说明窄屏保留缩略轨道"
    assert "缩略" in progress, "PROGRESS.md 必须记录窄屏缩略轨道"
    assert "红蓝轨道适配大小界面" in progress, "PROGRESS.md 必须记录响应式轨道这一版"
    for name, text in (("BOTHEART_UI.md", ui), ("PROGRESS.md", progress)):
        for stale in ("窄屏整层省略", "<1100px 整个省略", "整段省略"):
            assert stale not in text, f"{name} 仍写着窄屏整体省略：{stale}"
        # 同一份旧口径不得以别的措辞留在另一份文档里：任何“窄屏…省略”都必须是
        # 否定（不再省略）、已标注被取代的历史条目，或另一层契约（边缘动作等）。
        stale_lines = [
            line for line in text.splitlines()
            if "省略" in line and ("窄屏" in line or "1100" in line)
            and not any(ok in line for ok in _OMISSION_OK)
        ]
        assert stale_lines == [], f"{name} 仍有未标注的窄屏省略口径：{stale_lines}"
