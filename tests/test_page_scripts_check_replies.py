"""Page scripts look at the server's reply before they say something worked.

Each of these pages used to treat any reply as success, or left a shared
button in a state the next use could not recover from. The checks read the
scripts as text, the same way the other page-script tests do.
"""
from __future__ import annotations

import re
from pathlib import Path

_APP = Path(__file__).resolve().parents[1] / "service" / "app"
_JS = _APP / "static" / "js"
_PAGES = _JS / "pages"
_TEMPLATES = _APP / "templates"


def _function(src: str, name: str) -> str:
    start = re.search(rf"(async )?function {re.escape(name)}\(", src).start()
    nxt = re.search(r"\n(async )?function ", src[start + 1:])
    return src[start: start + 1 + nxt.start()] if nxt else src[start:]


# -- Cook: the quick view's shared buttons ---------------------------------

def test_cook_quick_view_cart_button_is_never_replaced():
    src = (_PAGES / "cook.js").read_text()
    body = _function(src, "cartFromPreview")
    # addMissing swaps its button for a span, which is right for a card but
    # removed the popup's only cart button for every later recipe.
    assert "addMissing(" not in body
    assert "outerHTML" not in body
    assert "mealie/suggest/add-missing" in body


def test_cook_quick_view_resets_print_each_time_it_opens():
    body = _function((_PAGES / "cook.js").read_text(), "openCookPreview")
    assert "getElementById('cpv-print')" in body
    assert "printBtn.disabled = false" in body
    assert "Print" in body


def test_recipes_preview_resets_print_in_every_opener():
    src = (_PAGES / "recipes.js").read_text()
    reset = _function(src, "resetPrintButton")
    assert "btn.disabled = false" in reset
    shows = src.count("new bootstrap.Modal(document.getElementById('previewModal')).show();")
    assert shows >= 3
    assert src.count("resetPrintButton();\n  new bootstrap.Modal(document.getElementById('previewModal')).show();") == shows


def test_ai_recipe_save_button_cannot_save_twice():
    src = (_PAGES / "cook.js").read_text()
    save = _function(src, "saveAiRecipe")
    assert ".onclick" not in save
    # The saved check comes before the request that creates the recipe.
    assert save.index("if (aiSavedRecipe)") < save.index("mealie/recipes/create")
    # No Mealie address means nothing to open, so the button is switched off.
    assert "res.mealie_url && res.slug" in save
    assert "btn.disabled = !url" in save
    # A new recipe starts unsaved.
    opened = _function(src, "openAiPreview")
    assert "aiSavedRecipe = null" in opened
    assert "saveBtn.className = 'btn btn-info'" in opened


# -- Audit ------------------------------------------------------------------

def test_audit_status_error_keeps_the_live_view():
    body = _function((_PAGES / "audit.js").read_text(), "fetchStatus")
    assert body.index("if (!r.ok) { return; }") < body.index("leaveActive()")


def test_audit_stop_leaves_only_when_the_stop_worked():
    src = (_PAGES / "audit.js").read_text()
    handler = src[src.index('stopBtn.addEventListener("click"'):src.index("function showStopError")]
    assert handler.index("if (!r.ok)") < handler.index("leaveActive()")
    assert "showStopError(" in handler
    assert 'id="stopResult"' in (_TEMPLATES / "audit.html").read_text()


# -- Manage pantry ----------------------------------------------------------

def test_import_all_checks_the_reply_and_runs_once_at_a_time():
    body = _function((_JS / "manage-pantry.js").read_text(), "importAll")
    assert body.index("if (!r.ok)") < body.index("result.results")
    assert "_importing) return" in body
    assert body.index("finally") < body.index("_importing = false")
    assert 'id="btn-import-all"' in (_TEMPLATES / "add.html").read_text()


def test_queue_quantity_never_becomes_nan():
    body = _function((_JS / "manage-pantry.js").read_text(), "setQueueField")
    assert "item.quantity = parseFloat(value)" not in body
    assert "!Number.isFinite(n) || n <= 0" in body
    assert "el.value = item.quantity" in body


def test_scanner_mode_switches_back_when_the_server_refuses():
    body = _function((_JS / "manage-pantry.js").read_text(), "selectMode")
    assert "const previous = currentMode" in body
    assert "applyMode(previous)" in body
    assert "prErrText(r)" in body


def test_failed_scan_puts_the_code_back_in_its_box():
    src = (_JS / "manage-pantry.js").read_text()
    body = _function(src, "scanFromBox")
    assert "await submitScan(code)" in body
    assert "input.value = code" in body
    scan = _function(src, "submitScan")
    assert scan.count("return false;") == 2
    for box in ("barcodeInput", "consumeInput", "shoppingBarcodeInput", "auditInput"):
        assert f"scanFromBox('{box}')" in src


# -- Inventory edit ---------------------------------------------------------

def test_inventory_edit_does_not_claim_a_cleared_date_was_saved():
    body = _function((_PAGES / "inventory.js").read_text(), "saveEdit")
    cleared = body.index("dateInput.value === '' && target.shownBestBy !== ''")
    assert cleared < body.index("inventory/edit/")
    assert cleared < body.index("Item updated")
    assert "cannot be removed here, only changed" in body


def test_inventory_edit_reloads_after_a_failure_that_follows_an_amount_write():
    body = _function((_PAGES / "inventory.js").read_text(), "saveEdit")
    assert "amountWritten = true" in body
    tail = body[body.index("catch(e)"):]
    assert "else if (amountWritten)" in tail
    assert tail.count("await loadDashboard()") == 2


# -- Pending ----------------------------------------------------------------

def test_pending_timed_refresh_waits_while_a_field_is_being_typed_in():
    src = (_PAGES / "pending.js").read_text()
    assert "el.closest('#pending-list')" in _function(src, "editingPending")
    # The timer and the tab coming back both hold off while a field is in use.
    tail = src[src.index("const pendingTick"):]
    assert "if (!document.hidden && !editingPending()) pendingTick(); }, 15000)" in tail
    assert tail.count("pendingTick()") == tail.count("!editingPending()") == 2
    # A reply that lands after typing began is dropped before the redraw.
    load = _function(src, "loadPending")
    assert load.index("if (signal && editingPending()) return;") < load.index(".innerHTML")


def test_pending_quantity_must_be_a_number_above_zero():
    body = _function((_PAGES / "pending.js").read_text(), "patchItem")
    guard = body.index("field === 'quantity' && !(Number.isFinite(value) && value > 0)")
    assert guard < body.index("fetch(")
    assert "el.value = el.defaultValue" in body


def test_inbox_actions_check_the_reply():
    src = (_PAGES / "pending.js").read_text()
    act = _function(src, "actionItemAct")
    assert "encodeURIComponent(id)" in act
    assert "if (!r.ok)" in act and "data.ok === false" in act
    load = _function(src, "loadActionItems")
    assert load.index("if (!r.ok) return;") < load.index("list.innerHTML = ''")


# -- Meal plan, shopping ----------------------------------------------------

def test_mealplan_remove_and_save_report_failures():
    src = (_PAGES / "mealplan.js").read_text()
    remove = _function(src, "removeEntry")
    assert "if (!r.ok)" in remove and "catch (e)" in remove
    save = _function(src, "saveEntry")
    assert "catch (e)" in save and "prReason(e)" in save


def test_default_dates_use_the_local_calendar_day():
    for name in ("mealplan.js", "cook.js"):
        src = (_PAGES / name).read_text()
        code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("//"))
        assert "toISOString().slice(0, 10)" not in code, name
        assert "getFullYear()" in code, name


def test_receipt_dismiss_keeps_the_card_when_it_fails():
    body = _function((_PAGES / "shopping.js").read_text(), "dismissReceipt")
    assert body.index("if (!r.ok)") < body.index("closeReceiptCard()")
    assert "shoppingMsg('Could not dismiss the receipt. '" in body
