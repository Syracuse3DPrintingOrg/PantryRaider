"""Settings search finds a setting by the name its row shows.

Most settings are named by their row caption, not by a <label>. Typing that
name has to leave its pane in the menu, open it, and outline the row
(FoodAssistant-ts2r6.10).
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser

_STATE = """() => ({
  panes: [...document.querySelectorAll('.side-menu [data-bs-toggle="pill"]')]
    .filter(p => !p.classList.contains('d-none')).map(p => p.getAttribute('data-bs-target')),
  rows: [...document.querySelectorAll('.set-row.search-hit .set-row-name')]
    .filter(r => r.offsetParent !== null).map(r => r.textContent.trim()),
})"""


def _search(page, text):
    page.fill("#settings-search", text)
    page.wait_for_timeout(250)
    return page.evaluate(_STATE)


def test_a_row_name_is_found_and_outlined(new_page):
    page = new_page("/setup")
    page.wait_for_selector("#settings-search", state="attached")
    page.wait_for_timeout(300)
    found = _search(page, "api key")
    assert "#pane-inventory" in found["panes"]
    assert any(name.startswith("API key") for name in found["rows"])


def test_words_match_in_any_order_and_clearing_restores_the_menu(new_page):
    page = new_page("/setup")
    page.wait_for_selector("#settings-search", state="attached")
    page.wait_for_timeout(300)
    everything = page.evaluate(_STATE)["panes"]
    found = _search(page, "key api")
    assert "#pane-inventory" in found["panes"] and len(found["panes"]) < len(everything)
    cleared = _search(page, "")
    assert cleared["panes"] == everything and cleared["rows"] == []
