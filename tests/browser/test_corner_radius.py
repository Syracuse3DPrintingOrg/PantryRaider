"""Corners as the browser draws them: 4px on controls and 6px on cards, on
the main pages and under a theme that used to round everything."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser

_RADII = """() => {
  const px = el => el ? parseFloat(getComputedStyle(el).borderTopLeftRadius) : null;
  const all = sel => [...document.querySelectorAll(sel)].filter(e => e.offsetParent !== null);
  return {
    buttons: [...new Set(all('.btn').map(px))],
    cards: [...new Set(all('.card, .set-panel, .section-card').map(px))],
    inputs: [...new Set(all('.form-control, .form-select').map(px))],
    pills: [...new Set(all('.badge, .set-pill').map(px))],
  };
}"""


@pytest.mark.parametrize("path", ["/ui/inventory", "/ui/cook", "/setup", "/ui/timers"])
def test_controls_and_cards_keep_small_corners(new_page, path):
    page = new_page(path)
    page.wait_for_timeout(500)
    radii = page.evaluate(_RADII)
    assert all(r <= 4 for r in radii["buttons"]), radii
    assert all(r <= 4 for r in radii["inputs"]), radii
    assert all(r <= 4 for r in radii["pills"]), radii
    assert all(r <= 6 for r in radii["cards"]), radii
