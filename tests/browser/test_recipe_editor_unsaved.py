"""The recipe editor asks before it throws away what was typed.

A tap outside the window or Escape used to close it and lose the recipe
(FoodAssistant-ts2r6.9). An editor nothing was typed into still closes at
once.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser

_OPEN = "() => document.getElementById('editorModal').classList.contains('show')"


def _open_editor(new_page):
    page = new_page("/ui/recipes")
    page.wait_for_timeout(500)
    page.evaluate("() => openEditor()")
    page.wait_for_function(_OPEN)
    page.wait_for_timeout(400)
    return page


def test_an_untouched_editor_closes_on_escape(new_page):
    page = _open_editor(new_page)
    page.keyboard.press("Escape")
    page.wait_for_function("() => !document.getElementById('editorModal').classList.contains('show')")


def test_typed_work_is_kept_until_discard_is_chosen(new_page):
    page = _open_editor(new_page)
    page.fill("#ed-name", "Grandma's stew")
    page.keyboard.press("Escape")
    page.wait_for_timeout(500)
    assert page.evaluate(_OPEN), "the editor closed and lost the recipe"
    assert page.get_by_text("Close without saving?").is_visible()
    # Keep editing: the question goes, the recipe stays.
    page.locator(".pr-dialog-wrap").get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert page.evaluate(_OPEN)
    assert page.input_value("#ed-name") == "Grandma's stew"
    # A tap outside asks again; Discard closes it. (The answered question
    # keeps catching taps for a moment, so wait for it to go.)
    page.wait_for_selector(".pr-dialog-wrap", state="detached")
    page.mouse.click(5, 300)
    page.wait_for_timeout(500)
    assert page.evaluate(_OPEN)
    page.locator(".pr-dialog-wrap").get_by_role("button", name="Discard changes").click()
    page.wait_for_function("() => !document.getElementById('editorModal').classList.contains('show')")


def test_settings_keeps_its_warning_for_a_section_that_was_not_saved(new_page):
    """Saving one section must not silence the warning for another that is
    still unsaved, and a pending edit holds the kiosk's return-to-home."""
    page = new_page("/setup")
    page.wait_for_timeout(900)
    unsaved = "() => (window.PRUnsaved || []).some(f => f())"
    assert not page.evaluate(unsaved)
    page.evaluate("""() => {
      const panels = [...document.querySelectorAll('#settings-root .set-panel')]
        .filter(p => p.querySelector('input, select, textarea'));
      window.__a = panels[0]; window.__b = panels[1];
      for (const p of [window.__a, window.__b]) {
        p.querySelector('input, select, textarea')
          .dispatchEvent(new Event('change', { bubbles: true }));
      }
    }""")
    assert page.evaluate(unsaved)
    # A save pressed in the first section clears that one only.
    page.evaluate("""async () => {
      window.__a.dispatchEvent(new MouseEvent('click', { bubbles: true }));
      await fetch('setup/save', { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: '{}' });
      await new Promise(r => setTimeout(r, 100));
    }""")
    assert page.evaluate(unsaved), "saving one section cleared the other"
    page.evaluate("""async () => {
      window.__b.dispatchEvent(new MouseEvent('click', { bubbles: true }));
      await fetch('setup/save', { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: '{}' });
      await new Promise(r => setTimeout(r, 100));
    }""")
    assert not page.evaluate(unsaved)
