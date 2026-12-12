import re
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "botheart" / "web" / "static"


def test_navigation_and_story_have_no_blocking_over_1s_transitions():
    nav_js = (STATIC_DIR / "navigation.js").read_text(encoding="utf-8")
    story_js = (STATIC_DIR / "story.js").read_text(encoding="utf-8")

    nav_match = re.search(r"DURATION_CROSS_GROUP\s*=\s*(\d+)", nav_js)
    story_match = re.search(r"WORLD_MOVE_MS\s*=\s*(\d+)", story_js)
    assert nav_match and story_match
    nav_ms = int(nav_match.group(1))
    story_ms = int(story_match.group(1))
    assert nav_ms <= 500
    assert nav_ms == story_ms


def test_style_css_retires_perpetual_decorative_animations():
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    for banned in ("bandDrift", "@keyframes twinkle", "@keyframes sweep", "@keyframes trace"):
        assert banned not in css
    assert "animation: spin 60s" not in css
    assert "animation: spin 120s" not in css
    assert "animation: spin 14s" not in css


def test_panel_extensions_and_index_cover_missing_management_views():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    ext_js = (STATIC_DIR / "panel-extensions.js").read_text(encoding="utf-8")

    assert "panel-extensions.js" in html
    for dom_id in ("extEvolutionCard", "extDevicesCard", "extOpsCard", "extPersonaRevCard"):
        assert f'id="{dom_id}"' in html

    for endpoint in (
        "/api/evolution",
        "/api/evolution/milestones",
        "/api/companion/devices",
        "/api/persona/revisions",
        "/api/backup",
        "/api/export/sqlite",
    ):
        assert endpoint in ext_js

    # Semantic UI redline: zero native confirm/prompt/alert
    assert not re.search(r"\b(?:window\.)?(?:confirm|alert|prompt)\s*\(", ext_js)
