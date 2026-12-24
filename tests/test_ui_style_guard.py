"""The interface keeps the look of a tool: small corners, no pills, no
gradients or glass outside the few places that are meant to have them.

Corner radius lives in static/css/radius.css (4px controls, 6px cards,
nothing above 8px), loaded after the theme by every page that loads one.
This test reads the app's own stylesheets, templates and scripts and fails
on a rounder corner, a pill, a gradient or a blur that is not on the short
list below.
"""
import re
from pathlib import Path

APP = Path(__file__).parent.parent / "service" / "app"
_OWN = [p for root, pattern in (("static/css", "*.css"), ("templates", "*.html"),
                                ("static/js", "*.js"))
        for p in (APP / root).rglob(pattern) if "vendor" not in p.parts]

# Glance keeps its own look (rounded tiles, a soft glow): Dan's design,
# confirmed 2026-12-02. Its wall-tablet tile shares it.
_GLANCE = ("templates/start.html",)

# Round by nature. Each entry is (file, text on the line).
_ROUND = (
    ("static/css/screen.css", "width: 36px; height: 36px"),       # a step's number, a circle
    ("static/css/screen.css", "border-radius: 18px; background"),  # the same rule's second line
    ("templates/setup.html", "border: 1px solid var(--bs-border-color); border-radius: 999px"),  # the on/off switch's track
    ("templates/setup/_pane_resources.html", "999px"),              # a progress bar and its fill
    ("static/js/setup/deck-editor.js", "0.75rem"),                  # a physical key's preview
)
_SCRIMS = ("static/css/camera-barcode-scanner.css",)                # a fade over live video

_RADIUS = re.compile(r"border-radius:\s*([^;}\"']+)")
_LENGTH = re.compile(r"(\d*\.?\d+)(px|rem|em)\b")


def _rel(path: Path) -> str:
    return path.relative_to(APP).as_posix()


def _px(value: str) -> float:
    return max((float(n) * (16 if unit != "px" else 1)
                for n, unit in _LENGTH.findall(value)), default=0.0)


def _lines():
    for path in _OWN:
        rel = _rel(path)
        if rel in _GLANCE:
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            yield rel, n, line


def _is_round(rel: str, line: str) -> bool:
    return any(rel == f and text in line for f, text in _ROUND)


def test_no_corner_is_rounder_than_eight_pixels():
    found = []
    for rel, n, line in _lines():
        for value in _RADIUS.findall(line):
            if "var(" in value or "' +" in value or '" +' in value:
                continue  # a token, or a size worked out in script
            if _px(value) > 8 and not _is_round(rel, line):
                found.append(f"{rel}:{n} border-radius: {value.strip()}")
    assert not found, "use 4px for a control or 6px for a panel:\n" + "\n".join(found)


def test_no_gradient_or_glass_outside_the_listed_places():
    found = []
    for rel, n, line in _lines():
        if rel in _SCRIMS:
            continue
        if "gradient(" in line or re.search(r"backdrop-filter\s*:\s*[a-z]", line.split("@supports")[0]):
            found.append(f"{rel}:{n} {line.strip()[:90]}")
    assert not found, "\n".join(found)


def test_every_themed_page_loads_the_radius_tokens_after_its_theme():
    tokens = (APP / "static/css/radius.css").read_text()
    for name, value in (("--bs-border-radius", "4px"), ("--bs-border-radius-lg", "6px"),
                        ("--bs-border-radius-pill", "4px"), ("--bs-card-border-radius", "6px")):
        assert f"{name}: {value};" in tokens
    for page in (APP / "templates").glob("*.html"):
        text = page.read_text()
        if "{{ theme_css }}" not in text or page.name == "start.html":
            continue  # Glance keeps its own corners
        assert "static/css/radius.css" in text, f"{page.name} does not load radius.css"
        assert text.index("{{ theme_overlay }}") < text.index("static/css/radius.css"), page.name
