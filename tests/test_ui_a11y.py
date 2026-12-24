"""Accessibility and layout guards for the shared page chrome and the pages'
dialogs and form fields: the demo banner's measured offset, control labels,
named close buttons, keyboard focus, the overflowing top nav, contrast
tints, and the setup wizard's keyboard path.

Most of these are browser behaviours checked by eye in headless Chromium;
the tests here pin the markup and the script hooks those behaviours rely on
so a later edit cannot quietly drop them."""
from __future__ import annotations

import re
from pathlib import Path

_APP = Path(__file__).resolve().parents[1] / "service" / "app"
TEMPLATES = _APP / "templates"
STATIC = _APP / "static"


def _read(rel: str) -> str:
    return (_APP / rel).read_text(encoding="utf-8")


# ui1: demo banner height is measured, not hardcoded


def test_demo_banner_offset_is_measured_not_hardcoded():
    tpl = _read("templates/_demo_banner.html")
    assert "1.75rem" not in tpl
    assert "var(--pr-demo-banner-h" in tpl
    # kiosk.css pins the navbar top with !important, so the demo rule must too.
    assert re.search(r"body\.demo-banner-on \.navbar\.fixed-top \{\s*top: calc\("
                     r"var\(--kiosk-inset-top, 0px\) \+ var\(--pr-demo-banner-h, 0px\)\) !important;", tpl)
    assert "pr-demo-spacer" in tpl
    js = _read("static/js/demo-banner.js")
    assert "offsetHeight" in js
    assert "--pr-demo-banner-h" in js
    assert "addEventListener('resize'" in js
    assert "ResizeObserver" in js


# ui2: every visible field has a name


def _labels_missing_for(text: str) -> list[str]:
    """Labels that sit right before a control with an id but do not point at
    it with for=, so a screen reader announces the field without its name."""
    found = []
    for m in re.finditer(r"<label\b([^>]*)>(.*?)</label>", text, re.S):
        attrs, inner = m.group(1), m.group(2)
        if "for=" in attrs or re.search(r"<(input|select|textarea)\b", inner):
            continue
        if "toggle(" in inner:
            continue
        rest = text[m.end():m.end() + 600]
        nxt = rest.find("<label")
        if nxt >= 0:
            rest = rest[:nxt]
        ctl = re.search(r"<(input|select|textarea)\b[^>]*?\bid=\"([^\"{]+)\"|secret_input\('([^']+)'", rest)
        if ctl:
            found.append(ctl.group(2) or ctl.group(3))
    return found


def test_labels_point_at_their_fields():
    files = sorted(TEMPLATES.glob("*.html")) + sorted((TEMPLATES / "setup").glob("*.html"))
    missing = {f.name: _labels_missing_for(f.read_text(encoding="utf-8")) for f in files}
    assert {k: v for k, v in missing.items() if v} == {}


def test_secret_input_can_be_named_by_a_row_title():
    macros = _read("templates/setup/_macros.html")
    assert "macro secret_input(id, placeholder, label_id='')" in macros
    assert 'aria-labelledby="{{ label_id }}"' in macros
    assert "macro srow(name, hint='', tip='', name_id='')" in macros
    for rel in ("setup/_pane_scanning.html", "setup/_pane_inventory.html", "setup/_pane_security.html"):
        text = (TEMPLATES / rel).read_text(encoding="utf-8")
        for sid in re.findall(r"label_id='([^']+)'", text):
            assert f"name_id='{sid}'" in text, (rel, sid)
    # Every secret field outside a for= label is named through label_id.
    for f in (TEMPLATES / "setup").glob("*.html"):
        text = f.read_text(encoding="utf-8")
        for m in re.finditer(r"secret_input\('([^']+)'[^)]*\)", text):
            if "label_id=" in m.group(0):
                continue
            assert f'for="{m.group(1)}"' in text, (f.name, m.group(1))


def test_unlabeled_page_controls_have_names():
    pending = _read("static/js/pages/pending.js")
    for name in ("Name", "Quantity", "Unit", "Category", "Storage", "Best by"):
        assert f'aria-label="{name}"' in pending
    assert pending.count("d-md-none") >= 6
    inv = _read("templates/inventory.html")
    assert 'for="editCategory"' in inv and 'for="editBestBy"' in inv
    assert 'for="expiring-days"' in _read("templates/expiring.html")
    journal = _read("templates/journal.html")
    assert 'id="limit-select" style="width:auto" aria-label=' in journal
    assert 'id="filter-input" aria-label=' in journal
    assert 'for="cr-servings"' in _read("templates/current-recipe.html")
    assert 'for="vision_provider"' in _read("templates/setup/_wizard.html")
    defaults = _read("templates/defaults.html")
    for fid in ("filterCategory", "filterStorage", "filterSearch"):
        assert re.search(rf'id="{fid}" aria-label="', defaults)


# ui3: close buttons and dialogs have names


def _all_markup() -> list[tuple[str, str]]:
    files = list(TEMPLATES.rglob("*.html")) + [
        p for p in (STATIC / "js").rglob("*.js") if "vendor" not in p.parts]
    return [(str(p.relative_to(_APP)), p.read_text(encoding="utf-8")) for p in files]


def test_every_close_button_has_a_name():
    bad = []
    for rel, text in _all_markup():
        for m in re.finditer(r"<button\b[^>]*class=\"btn-close[^\"]*\"[^>]*>", text):
            if "aria-label=" not in m.group(0):
                bad.append(rel)
    assert bad == []


def test_every_modal_is_labelled_by_its_title():
    bad = []
    for rel, text in _all_markup():
        for m in re.finditer(r"<div class=\"modal fade\"[^>]*>", text):
            lab = re.search(r'aria-labelledby="([^"]+)"', m.group(0))
            if not lab or f'id="{lab.group(1)}"' not in text:
                bad.append((rel, m.group(0)[:60]))
    assert bad == []
    assert "modal.setAttribute('aria-labelledby', 'cam-preview-title')" in _read("static/js/setup/deck-editor.js")


# ui4: keyboard focus is visible and the page has a skip link


def test_focus_ring_and_skip_link():
    css = _read("static/css/base.css")
    assert ".subpill-btn:focus-visible" in css
    assert ".navbar .nav-link:focus-visible" in css
    assert re.search(r"outline: 2px solid var\(--pr-pink-soft", css)
    base = _read("templates/base.html")
    body = base.index("<body>")
    skip = base.index('class="visually-hidden-focusable pr-skip-link"')
    assert skip > body and skip < base.index("<nav class=\"navbar")
    assert '<main class="container-fluid px-4" id="pageContent" tabindex="-1"' in base
    assert "</main>" in base
    js = _read("static/js/base-page.js")
    assert "closest('.pr-skip-link')" in js and "main.focus()" in js


# ui5: tabs that do not fit the top row go to the More menu


def test_top_nav_overflow_is_measured():
    base = _read("templates/base.html")
    assert 'src="static/js/nav-overflow.js?v={{ app_version }}" defer' in base
    # The More menu still lists every page, so a hidden tab stays reachable.
    assert "{% for tab in nav_tabs() if tab.key not in ['about', 'defaults'] and not tab.heading" in base
    js = _read("static/js/nav-overflow.js")
    assert "scrollWidth > row.clientWidth" in js
    assert "addEventListener('resize'" in js
    assert "pr-nav-overflow" in js and "pr-more-has-tabs" in js
    css = _read("static/css/base.css")
    assert ".navbar .nav-primary .nav-item.pr-nav-overflow { display: none; }" in css
    # Number-key shortcuts keep counting a tab hidden for want of room.
    assert "closest('.pr-nav-overflow')" in _read("static/js/keyboard-nav.js")


# ui6: the brand theme's text colours pass WCAG AA


def _luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    chans = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in chans]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _ratio(a: str, b: str) -> float:
    la, lb = _luminance(a), _luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def test_theme_retints_pass_contrast():
    css = _read("static/vendor/themes/pantryraider.css")
    body, tertiary = "#1b1e22", "#282d33"
    assert "--bs-btn-color: #b4bcc4;" in css
    assert _ratio("#b4bcc4", body) >= 4.5 and _ratio("#b4bcc4", tertiary) >= 4.5
    assert re.search(r"\.btn-outline-success \{\s*--bs-btn-color: var\(--pr-green\);", css)
    assert _ratio("#37c98a", body) >= 4.5 and _ratio("#37c98a", tertiary) >= 4.5
    assert ".badge.bg-secondary { color: #16181c; }" in css
    assert _ratio("#16181c", "#949ca4") >= 4.5
    assert ".badge.bg-danger { color: #1c0606; }" in css
    assert _ratio("#1c0606", "#f26a6a") >= 4.5
    assert "--bs-link-color: #ff6aa8;" in css
    assert _ratio("#ff6aa8", tertiary) >= 4.5
    # The setup cards and wizard steps sit on the same tertiary surface.
    assert re.search(r"\.bg-body-tertiary,\s*\.section-card,\s*\.wiz-card,", css)
    assert ".alert .form-text { color: inherit; }" in css


def test_brand_wordmark_and_pink_badges_pass_contrast():
    css = _read("static/vendor/themes/pantryraider.css")
    bar = "#16181c"
    m = re.search(r"\.navbar-brand \{\s*color: (#[0-9a-fA-F]{6}) !important;", css)
    assert m, "the wordmark colour moved"
    assert _ratio(m.group(1), bar) >= 4.5
    assert ".badge.bg-primary { background-color: var(--pr-pink-deep) !important; }" in css


# The tablet and cook mode pages use literal colours (old web views have no
# custom properties), so they are measured here rather than by theme.
_TABLET_SHEETS = ("static/css/screen.css", "static/css/cook-mode.css")
_TABLET_PAGE, _TABLET_PANEL = "#14161a", "#2a2230"
_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_TEXT_COLOR = re.compile(r"(?<![-\w])color:\s*(#[0-9a-fA-F]{6})\b")
_FILL = re.compile(r"background(?:-color)?:\s*(#[0-9a-fA-F]{6})\b")


def test_tablet_pages_never_put_white_text_on_the_raw_brand_pink():
    """White on #F2006E is 4.2:1, under AA for anything but large text. A
    filled button or tab uses the deeper #d80062 (5.1:1); the raw pink stays
    for borders, dots and other marks that carry no text."""
    assert _ratio("#ffffff", "#F2006E") < 4.5 <= _ratio("#ffffff", "#d80062")
    marks = (".cm-dots span.on", ".sc-steps li.on:before")
    for sheet in _TABLET_SHEETS:
        for selector, body in _RULE.findall(_read(sheet)):
            fill = _FILL.search(body)
            if fill and fill.group(1).lower() == "#f2006e":
                assert selector.strip() in marks, f"{sheet}: {selector.strip()}"


def test_tablet_page_text_colours_pass_on_the_dark_page():
    """Every light text colour in the tablet sheets reads at 4.5:1 or better
    on the page and on the lightest dark panel it can sit on."""
    for sheet in _TABLET_SHEETS:
        for selector, body in _RULE.findall(_read(sheet)):
            text = _TEXT_COLOR.search(body)
            if not text or _luminance(text.group(1)) < 0.18:
                continue  # dark text on a light or coloured fill
            # An icon is a graphic, which AA asks 3:1 of; text needs 4.5:1.
            need = 3.0 if ".si-ic" in selector else 4.5
            for surface in (_TABLET_PAGE, _TABLET_PANEL):
                assert _ratio(text.group(1), surface) >= need, (
                    f"{sheet}: {selector.strip()} {text.group(1)} on {surface}")


def test_running_recipe_timer_button_uses_the_deeper_pink():
    css = _read("static/css/base.css")
    assert ".cr-tbtn.is-running { background: #d80062;" in css
    assert "opacity: 0.8" not in _block(css, ".cr-tbtn .cr-tbtn-sub")
    assert ('[data-bs-theme="light"] .timer-chip-expired' in css
            and _ratio("#c92a2a", "#f8f9fa") >= 4.5)


def _block(css: str, selector: str) -> str:
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert m, selector
    return m.group(1)


def test_light_and_plain_dark_themes_pass_contrast():
    """The plain Light and Dark themes are stock Bootstrap with no overlay, so
    base.css carries their fixes; every pinned colour clears 4.5:1."""
    css = _read("static/css/base.css")
    white = "#ffffff"
    for sel in (".urgency-expired", ".urgency-today", ".urgency-3d", ".urgency-ok",
                ".text-warning", ".text-info"):
        color = re.search(r"#[0-9a-fA-F]{6}", _block(css, f'[data-bs-theme="light"] {sel}')).group(0)
        assert _ratio(color, white) >= 4.5, (sel, color)
    badge = _block(css, '[data-bs-theme="light"] .badge.bg-secondary, '
                        '[data-bs-theme="light"] .badge.text-bg-secondary')
    assert _ratio("#ffffff", re.search(r"background-color: (#\w{6})", badge).group(1)) >= 4.5
    plain_dark = "#212529"
    for sel, var in ((".btn-outline-secondary", "--bs-btn-color"),
                     (".btn-outline-primary", "--bs-btn-color"),
                     (".btn-outline-success", "--bs-btn-color")):
        block = _block(css, f'[data-pr-theme="dark"] {sel}')
        color = re.search(re.escape(var) + r": (#\w{6})", block).group(1)
        assert _ratio(color, plain_dark) >= 4.5, (sel, color)
    for sel in (".text-secondary", ".text-success"):
        color = re.search(r"#\w{6}", _block(css, f'[data-pr-theme="dark"] {sel}')).group(0)
        assert _ratio(color, plain_dark) >= 4.5, (sel, color)
    # The hook those rules hang on.
    assert 'data-pr-theme="{{ ui_theme }}"' in _read("templates/base.html")
    assert 'data-pr-theme="{{ ui_theme }}"' in _read("templates/setup.html")


def test_inventory_actions_pass_names_as_json():
    """An item name goes into its row's data-on-click actions through
    PR.escAttrJs. Wrapped in quotes with PR.esc instead, a name such as
    "Trader Joe's Salsa" closed the string and the buttons did nothing."""
    js = _read("static/js/pages/inventory.js")
    assert "'${PR.esc(item.name)}'" not in js
    assert js.count("${PR.escAttrJs(item.name)}") >= 4


# ui7: the setup wizard works from the keyboard


def test_install_mode_cards_are_a_radio_group():
    wiz = _read("templates/setup/_wizard.html")
    assert 'role="radiogroup" aria-label=' in wiz and 'id="install-mode-group"' in wiz
    assert 'role="radio" aria-checked=' in wiz
    assert "tabindex=\"{{ '0' if _sel or (not _any_mode and loop.first) else '-1' }}\"" in wiz
    js = _read("static/js/setup/wizard.js")
    assert "c.setAttribute('aria-checked', on ? 'true' : 'false');" in js
    assert "initInstallModeKeys" in js and "'ArrowRight'" in js and "' '" in js
    # Each step change moves focus to the new step's heading.
    show = js[js.index("function _wizShowStep(n)"):]
    show = show[:show.index("\n}\n")]
    assert "' .wiz-card-title'" in show and "title.focus(" in show
    assert ".install-card:focus-visible" in _read("templates/setup.html")


# ui8: closing a dialog puts focus back on what opened it


def test_dialogs_return_focus_to_their_opener():
    js = _read("static/js/lib/dom.js")
    assert "doc.addEventListener('show.bs.modal'" in js
    assert "doc.addEventListener('hidden.bs.modal'" in js
    assert "ev.relatedTarget || doc.activeElement" in js
    # A list re-rendered behind the dialog: the same action takes focus.
    assert "getAttribute('data-on-click') === rec.action" in js
    # dom.js loads on base.html pages and the standalone setup page alike.
    for page in ("base.html", "setup.html"):
        assert "static/js/lib/dom.js" in (TEMPLATES / page).read_text(encoding="utf-8")


# ui9: the settings help icons have a name


def test_info_icon_has_a_name():
    macros = _read("templates/setup/_macros.html")
    icon = macros[macros.index("{% macro info(text)"):]
    icon = icon[:icon.index("endmacro")]
    assert 'role="button" tabindex="0" aria-label="More information"' in icon


# ui10: the "No password" notice stays out of the first-run wizard


def _setup_page(monkeypatch, tmp_path, *, configured: bool, **banner) -> str:
    import os
    import sys

    service = _APP.parent
    sys.path.insert(0, str(service))
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app
    from app.services import access

    monkeypatch.setattr(settings, "data_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "auth_password", "")
    monkeypatch.setattr(settings, "demo_mode", False)
    monkeypatch.setattr(settings, "grocy_base_url", "http://g" if configured else "")
    monkeypatch.setattr(settings, "grocy_api_key", "k" if configured else "")
    ctx = {"open_notice": False, "grace_until": None, "grace_address": "",
           "grace_kind": None, "gateway_peer": False}
    ctx.update(banner)
    monkeypatch.setattr(access, "banner_context", lambda request: dict(ctx))
    cwd = os.getcwd()
    os.chdir(service)
    try:
        r = TestClient(app, client=("192.168.1.20", 50000)).get("/setup")
    finally:
        os.chdir(cwd)
    assert r.status_code == 200
    return r.text


def test_open_notice_hidden_in_the_wizard(monkeypatch, tmp_path):
    page = _setup_page(monkeypatch, tmp_path, configured=False, open_notice=True)
    assert 'id="wiz-step-1"' in page
    assert 'id="pr-open-notice"' not in page
    assert 'id="pr-access-banner"' not in page


def test_grace_banner_still_shows_in_the_wizard(monkeypatch, tmp_path):
    page = _setup_page(monkeypatch, tmp_path, configured=False, open_notice=True,
                       grace_until="2026-10-14T00:00:00+00:00", grace_kind="proxied",
                       grace_address="pantry.example.com")
    assert 'id="pr-grace-banner"' in page
    assert 'id="pr-open-notice"' not in page


def test_open_notice_still_shows_in_settings(monkeypatch, tmp_path):
    page = _setup_page(monkeypatch, tmp_path, configured=True, open_notice=True)
    assert 'id="settings-root"' in page
    assert 'id="pr-open-notice"' in page


# ui11: every localStorage call in the app's scripts survives blocked storage
#
# A browser that blocks site data throws on any localStorage access, and an
# uncaught throw stops the rest of that script (the inventory page's panels
# stopped opening and closing). Each call must sit inside a try block.


def _strip_js_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), src, flags=re.S)
    return re.sub(r"(?m)(^|\s)//.*$", r"\1", src)


def _inside_try(src: str, pos: int) -> bool:
    depth = 0
    i = pos
    while i > 0:
        i -= 1
        ch = src[i]
        if ch == "}":
            depth += 1
        elif ch == "{":
            if depth == 0:
                if re.search(r"\btry\s*$", src[:i]):
                    return True
            else:
                depth -= 1
    return False


def test_local_storage_calls_are_guarded():
    unguarded = []
    for path in sorted((STATIC / "js").rglob("*.js")):
        if "vendor" in path.parts:
            continue
        src = _strip_js_comments(path.read_text(encoding="utf-8"))
        for m in re.finditer(r"localStorage\s*\.\s*(getItem|setItem|removeItem|clear)\b", src):
            if not _inside_try(src, m.start()):
                line = src.count("\n", 0, m.start()) + 1
                unguarded.append(f"{path.relative_to(STATIC)}:{line}")
    assert not unguarded, unguarded


# ui12: landmarks and headings (axe "region", "page-has-heading-one",
# "heading-order")


def test_floating_chrome_sits_in_landmarks():
    base = _read("templates/base.html")
    assert '<nav class="subpill-bar" id="subPillBar" aria-label="' in base
    assert '<nav id="floatNav" class="float-nav d-none" aria-label="Quick navigation"' in base
    assert '<aside id="timerChips" class="timer-chips d-none" aria-label="Running timers"' in base
    assert 'fixed-top" aria-label="Main">' in base


def test_standalone_pages_have_a_main_landmark():
    for tpl in ("templates/setup.html", "templates/start.html"):
        src = _read(tpl)
        assert src.count("<main ") == 1 and src.count("</main>") == 1, tpl


def test_manage_headings_do_not_skip_levels():
    src = _read("templates/add.html")
    levels = [int(n) for n in re.findall(r"<h([1-6])\b", src)]
    assert levels[0] == 1
    for prev, cur in zip(levels, levels[1:]):
        assert cur <= prev + 1, levels


# ui13: shopping errors read as plain sentences


def test_shopping_errors_keep_backend_detail_in_the_console():
    js = _read("static/js/pages/shopping.js")
    assert "console.error('Shopping list:'" in js
    # Every failure message goes through the filter, none prints e.message.
    assert "e.message" not in js
    assert "prReason(e))" not in js
