"""A kitchen display's timer bar takes its timers from the status the page
already fetches, and stops asking for /timers on its own."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser


def test_the_bar_draws_from_the_status_poll(new_page):
    page = new_page("/ui/inventory")
    page.evaluate("() => localStorage.setItem('kioskMode', 'true')")
    page.evaluate("""() => fetch('timers', { method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ label: 'Rice', seconds: 600 }) })""")
    asked = []
    page.on("request", lambda r: asked.append(r.url) if r.url.rstrip("/").endswith("/timers") else None)
    page.reload()
    if not page.locator("#timer-bar-config").count():
        pytest.skip("this install has a key pad, so no on-screen bar")
    page.wait_for_function("() => { var t = document.querySelector('.tb-text');"
                           " return t && t.textContent.indexOf('Rice') === 0; }", timeout=15000)
    first = len(asked)
    page.wait_for_timeout(12000)
    assert len(asked) == first, asked
    assert page.locator(".tb-text").text_content().startswith("Rice")
    page.evaluate("() => fetch('timers', { method: 'DELETE' })")
