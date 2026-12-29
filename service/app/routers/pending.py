import asyncio
import json
import weakref
from datetime import date, timedelta
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, field_validator
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..models.db_models import PendingItem
from ..models.food import FoodItem, FoodCategory, StorageType
from ..services.barcode import (
    lookup_barcode, BarcodeNotFound, BarcodeServiceError, BarcodeStoreLocal,
    fetch_off_product, is_store_local_barcode, off_display_name,
)
from ..services.defaults import (apply_defaults, propose_review_best_by,
                                 resolve_rule_days)
from ..services.grocy import (GrocyClient, parse_grocycode, size_label,
                              stock_has_product, stock_sniff_candidates)
from ..services.label_render import prettify_date
from ..services.package_size import apply_package_size, not_a_size, parse_size, split_name
from ..services import (barcode_corrections, best_by_provenance, expiry_learning,
                        nutrition, scan_session, scanner_mode, shopping_source, upstream)
from ..storage_categories import classify_location

router = APIRouter(prefix="/pending", tags=["pending"])

# Forwarding client for the satellite -> main server case (see _forward).
_fwd_client = httpx.AsyncClient(timeout=20.0)
from ..services.ttl_cache import TTLCache
from ..plain_digits import is_plain_digits
_count_fwd_cache = TTLCache(5.0)


def _upstream() -> Optional[str]:
    """The main server's base URL if this device is a satellite, else None.

    Pending scans are the inventory owner's data, so they always live on the
    main server. A satellite keeps no pending rows of its own: it forwards every
    pending call to the server and shows what the server returns. That way a scan
    taken on a Pi Remote is immediately visible in the server UI and on every
    other satellite, and a single Pending list stays the source of truth.
    """
    if settings.is_satellite() and settings.upstream_linked():
        return settings.remote_server_url.rstrip("/")
    return None


async def _forward(request: Request, subpath: str) -> Response:
    """Proxy this pending request to the main server, preserving method/body.

    Authenticated with the satellite's upstream API key, the same key the Grocy/
    Mealie proxy uses. Returns the server's response verbatim so the browser sees
    exactly what it would talk to the server directly.
    """
    return await upstream.forward(
        _fwd_client, request, f"{_upstream()}/pending{subpath}")


async def _autocheck_shopping(item_name: str) -> None:
    """Check off any shopping-list items that token-match item_name.

    Routes through the shopping seam, so it ticks the Grocy list or the
    Mealie list, whichever this install shops from."""
    await shopping_source.autocheck(item_name)


# Longest barcode we will accept from a scanner. UPC-A is 12, EAN-13 is 13, and
# GS1 variable-weight / GS1-128 product codes run to roughly 22. Anything beyond
# this is concatenation from a scanner buffer that did not clear between scans,
# so it is refused rather than queued (FoodAssistant-doz6).
_MAX_BARCODE_LEN = 24


def gtin_check_digit_ok(code: str) -> bool:
    """True when an 8/12/13/14-digit numeric GTIN has a valid check digit.

    A misread or partial scan of a UPC-A/EAN-13 almost always fails the GS1
    check digit, so we can reject a corrupt full-length code instead of queueing
    nonsense (FoodAssistant-pmry). Non-GTIN lengths and any code with non-digits
    are NOT validated here (we cannot, so we let them through). Pure and
    unit-testable: it only does arithmetic."""
    if not is_plain_digits(code) or len(code) not in (8, 12, 13, 14):
        return True
    digits = [int(c) for c in code]
    body, check = digits[:-1], digits[-1]
    # GS1: from the rightmost body digit leftward, weights alternate 3, 1, 3, 1...
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - (total % 10)) % 10 == check


class ScanRequest(BaseModel):
    barcode: str
    quantity: float = 1.0
    source: str = "scanner"


# -- Grocycode label scans (FoodAssistant-28f3) ------------------------------
#
# A food label printed by this app carries the Grocy code of the exact stock
# entry it was stuck on ("grcy:p:{product_id}:{stock_id}"). Scanning that label
# uses up that entry specifically, so the right leftover container comes off
# stock with the right date, whatever the scanner mode happens to be. The one
# exception is audit mode, which is read-only by design: there the scan counts
# the item like any other audit scan and touches nothing.

_GROCYCODE_PREFIX = "grcy:"


def booking_best_by(booking) -> str:
    """The best-before date out of a Grocy consume booking, or "". Pure.

    Grocy answers a consume with the booking rows it wrote (a list, though a
    dict shape is tolerated); each row restates the consumed entry's
    best_before_date. Any malformed shape just yields "", never an error, so
    the scan reply degrades to a dateless message."""
    rows = booking if isinstance(booking, list) else [booking]
    for row in rows:
        if isinstance(row, dict) and row.get("best_before_date"):
            return str(row["best_before_date"])[:10]
    return ""


def grocycode_reply_message(name: str, best_by: str = "") -> str:
    """The user-facing line for a grocycode consume. Pure.

    Reads like the rest of the scan replies: what happened, then the date that
    was on the container when one is known ("Used up Chicken Stock, best by
    Jul 22, 2026.")."""
    name = (name or "").strip() or "this item"
    pretty = prettify_date((best_by or "").strip())
    if pretty:
        return f"Used up {name}, best by {pretty}."
    return f"Used up {name}."


async def _audit_scan(mode: str, barcode: str, name: str,
                      product_id: Optional[int], amount: Optional[float]):
    """Count one scan against the audit session, opening one when needed.

    No session open: begin a whole-pantry count so switching to Audit (from a
    NeoKey or the mode picker) and scanning just starts counting everything,
    rather than refusing the scan. A specific area is still chosen on the
    audit page. Fail-soft: an unreachable Grocy starts with an empty expected
    set instead of dropping the scan, and the audit page fills it in once
    Grocy answers. The check and the start share one lock with the audit
    page's own start, so two scans arriving together open one session, not
    two with the second wiping the first.
    """
    from ..services import audit
    async with audit.start_lock():
        if not audit.is_active():
            try:
                expected = await GrocyClient().get_full_stock()
            except Exception:  # noqa: BLE001
                expected = []
            await run_in_threadpool(audit.start, audit.ALL_AREAS_LABEL, expected)
    try:
        result = await run_in_threadpool(
            audit.record_scan, name, barcode, product_id, amount)
    except audit.NoAuditSession:
        # The audit was stopped between the check and the count. A 200
        # status object, like every other scan outcome.
        return JSONResponse(
            {"mode": mode, "status": "no_session", "barcode": barcode,
             "error": "The audit ended before this scan was counted. "
                      "Scan again to start a new count."},
            status_code=200,
        )
    return {"mode": mode, **result}


async def _consume_grocycode(barcode: str, quantity: float):
    """Act on a scanned grocycode: consume that exact stock entry.

    Runs before every other scan route, in any scanner mode, because the code
    on a printed label means one thing only: this container is being used up.
    Audit mode is the exception (a count must never change stock), so there the
    scan is recorded against the audit session instead. Errors come back as a
    200 status object, like every other scan outcome, so a scan never
    hard-fails."""
    mode = scanner_mode.get_mode()
    parsed = parse_grocycode(barcode)
    if parsed is None:
        # Starts like a grocycode but does not read as one (a smudged or
        # truncated label). Falling through to the barcode queue would file
        # nonsense, so answer plainly instead.
        return JSONResponse(
            {"status": "consume_failed", "barcode": barcode, "mode": mode,
             "error": "That label code could not be read. Print a fresh "
                      "label for the container and try again."},
            status_code=200,
        )
    product_id, stock_entry_id = parsed
    grocy = GrocyClient()

    # The product's name makes the reply human ("Used up Chicken Stock", not a
    # code). Best-effort: a lookup failure still consumes, with a plain name.
    name = ""
    try:
        for p in await grocy.get_products():
            if int(p.get("id") or 0) == product_id:
                name = str(p.get("name") or "")
                break
    except Exception:  # noqa: BLE001
        name = ""

    if mode == "audit":
        # Audit is a read-only count: record the scan, never consume. Mirrors
        # the barcode audit branch, including opening a whole-pantry session
        # when none is active yet.
        return await _audit_scan(
            mode, barcode, name or f"Product {product_id}", product_id, None)

    try:
        if stock_entry_id:
            booking = await grocy.consume_stock_entry(product_id, stock_entry_id,
                                                      quantity)
        else:
            # A product-level grocycode (no entry id) still consumes; Grocy
            # picks the entry by its own first-due-first-out rule.
            booking = await grocy.consume_stock(product_id, quantity)
    except Exception as e:  # noqa: BLE001 - entry gone / already used / outage
        from ..services.grocy import GrocyError
        if isinstance(e, GrocyError) and "not reachable" in str(e):
            error = str(e)
        else:
            shown = name or "this item"
            error = (f"Could not use up {shown}. It may already be used up "
                     f"or no longer in stock. ({e})")
        return JSONResponse(
            {"status": "consume_failed", "barcode": barcode, "mode": mode,
             "error": error},
            status_code=200,
        )
    best_by = booking_best_by(booking)
    return {
        "status": "consumed",
        "barcode": barcode,
        "mode": mode,
        "product_id": product_id,
        "stock_entry_id": stock_entry_id,
        "name": name,
        "best_by": best_by,
        "message": grocycode_reply_message(name, best_by),
    }


async def _consume_extras(barcode: str) -> dict:
    """Additive extras for a successful consume-mode scan reply: the product's
    display name and, when Open Food Facts has real calorie data for the
    barcode, a one-tap "Log as eaten" offer for the nutrition journal
    (FoodAssistant-4mi3).

    Best-effort and strictly additive: any failure or missing data returns {}
    so the consume ack is never blocked, and surfaces that only read the
    existing status/message keys (the Stream Deck, HA) are unaffected. No
    calorie data means no offer; a zero-calorie figure is never invented."""
    try:
        product = await fetch_off_product(barcode)
        if not product:
            return {}
        extras: dict = {}
        name = off_display_name(product)
        if name:
            extras["name"] = name
        offer = nutrition.calorie_offer(name, product)
        if offer:
            extras["log_offer"] = offer
        return extras
    except Exception:  # noqa: BLE001 - the offer must never break a consume
        return {}


class PendingUpdate(BaseModel):
    name: Optional[str] = None
    quantity: Optional[float] = None
    unit: Optional[str] = None
    category: Optional[str] = None
    storage_type: Optional[str] = None
    best_by_date: Optional[str] = None   # "" clears the date
    brand: Optional[str] = None
    notes: Optional[str] = None
    # What one package holds, as typed ("64 oz", "1.5 L"); "" clears it.
    size: Optional[str] = None

    @field_validator("best_by_date")
    @classmethod
    def _a_real_date(cls, value):
        """The date is stored as text and shown back on the review page, so
        only a calendar date (or "" to clear it) is taken."""
        if value is None or value == "":
            return value
        try:
            return date.fromisoformat(value.strip()).isoformat()
        except ValueError:
            raise ValueError("Enter the best-by date as YYYY-MM-DD.") from None


class CommitRequest(BaseModel):
    ids: Optional[list[int]] = None   # None = commit everything


def _row_dict(row: PendingItem, duplicate: bool = False,
              sniff: Optional[dict] = None) -> dict:
    return {
        "id": row.id,
        "barcode": row.barcode,
        "name": row.name,
        "quantity": row.quantity,
        "unit": row.unit,
        "package_size": row.package_size,
        "package_unit": row.package_unit,
        # The size as the review card shows it ("64 fl oz"), "" when unknown.
        "size": size_label(row.package_size, row.package_unit),
        "category": row.category,
        "storage_type": row.storage_type,
        # The Grocy location this row stocks into instead of the storage
        # area's own, set while a product Grocy already knew keeps it.
        "grocy_location": row.grocy_location if row.grocy_location_id else None,
        "best_by_date": row.best_by_date,
        "best_by_source": row.best_by_source,
        "brand": row.brand,
        "notes": row.notes,
        "lookup_failed": bool(row.lookup_failed),
        # True while the background name lookup is still running for a
        # fast-acked scan (FoodAssistant-x61t): the card shows "looking up..."
        # until it clears and the resolved name lands.
        "enriching": bool(row.enriching),
        # Derived from the barcode alone (no schema change needed): a
        # store-assigned/random-weight code can never be looked up, so the
        # pending card should prompt for a photo instead of the usual
        # "lookup failed, fix the name" hint.
        "store_local": bool(row.barcode) and is_store_local_barcode(row.barcode),
        # True when this product already has stock in Grocy. Informational only:
        # the item can still be committed, and a commit on a different day lands a
        # separate stock entry so each scan keeps its own expiration.
        "duplicate": bool(duplicate),
        # Present only when this product already has dated stock expiring
        # within the Expiring page's window: {product_id, best_before_date,
        # days_remaining, location_id, location_name, amount, unit_name} of
        # the soonest Expiring row. The review card shows the sniff test chips
        # and the toss (the same POST /expiring/extend and /expiring/toss the
        # Expiring page uses, scoped to that row) only then; a fresh scan with
        # no stock behind it gets null and no chips.
        "sniff": sniff,
        "source": row.source,
        "created_at": row.created_at,
    }


async def _duplicate_names(rows: list[PendingItem],
                           stock: Optional[list[dict]] = None) -> set[str]:
    """Lower-cased names among ``rows`` that already have stock in Grocy.

    One Grocy stock fetch covers the whole list; a caller that already holds
    the stock (the list view, which also feeds the sniff hints from it) passes
    it in. Never raises: if Grocy is unreachable or misconfigured the
    duplicate hint is simply omitted (the pending list must still load), so an
    empty set is returned on any error.
    """
    wanted = {(r.name or "").strip().lower() for r in rows if (r.name or "").strip()}
    if not wanted:
        return set()
    if stock is None:
        try:
            stock = await GrocyClient().get_stock()
        except Exception:
            return set()
    return {name for name in wanted if stock_has_product(name, stock)}


async def _is_duplicate(name: str) -> bool:
    """True when a single product ``name`` already has stock in Grocy.

    Never raises: a Grocy outage just drops the hint (returns False) so a scan
    is never blocked by an inventory lookup.
    """
    if not (name or "").strip():
        return False
    try:
        return await GrocyClient().has_in_stock(name)
    except Exception:
        return False


class ConsumeLinkRequest(BaseModel):
    barcode: str
    product_id: int
    quantity: float = 1.0


@router.post("/consume-link")
async def consume_link(body: ConsumeLinkRequest, request: Request):
    """Link a barcode to a product, then use up stock by it.

    The second half of a consume-mode scan whose barcode no product carried
    yet: the scan only suggested a product, and this runs once the user has
    confirmed that suggestion (FoodAssistant-um1zc). Linking happens before the
    consume so the next scan of the same item goes straight through.

    On a satellite this forwards to the main server, like every pending call.
    """
    if _upstream():
        return await _forward(request, "/consume-link")
    barcode = body.barcode.strip()
    if not barcode or len(barcode) > _MAX_BARCODE_LEN:
        raise HTTPException(400, "A valid barcode is required")
    grocy = GrocyClient()
    name = ""
    try:
        for p in await grocy.get_products():
            if int(p.get("id") or 0) == body.product_id:
                name = p.get("name") or ""
                break
    except Exception:  # noqa: BLE001 - the name is only for the reply
        pass
    try:
        await grocy.ensure_product_barcode(body.product_id, barcode)
        await grocy.consume_by_barcode(barcode, body.quantity)
    except Exception as e:  # noqa: BLE001 - report it like a scan would
        return JSONResponse(
            {"status": "consume_failed", "barcode": barcode, "mode": "consume",
             "name": name, "error": str(e)},
            status_code=200,
        )
    extras = await _consume_extras(barcode)
    if name:
        extras["name"] = name
    return {"status": "consumed", "barcode": barcode, "mode": "consume",
            "linked": name, **extras}


@router.post("/scan")
async def scan_barcode(body: ScanRequest, request: Request, db: Session = Depends(get_db)):
    """Headless scanner entry point: look up the barcode and queue it as pending.

    Unknown barcodes are still queued (lookup_failed=true) so a scan never
    silently disappears: the name can be fixed on the Pending page.

    On a satellite this forwards to the main server, which owns the pending list.
    """
    if _upstream():
        return await _forward(request, "/scan")

    barcode = body.barcode.strip()
    if not barcode:
        raise HTTPException(400, "Barcode is required")
    # A grocycode from one of our own printed labels routes before everything
    # else, the length guard included (an entry code is longer than any product
    # barcode): scanning the label on a container uses up that exact stock
    # entry, whatever the scanner mode, except the read-only audit count
    # (FoodAssistant-28f3).
    if barcode.lower().startswith(_GROCYCODE_PREFIX):
        return await _consume_grocycode(barcode, body.quantity)
    # Reject an implausibly long code rather than queueing nonsense. A real
    # product barcode (UPC-A 12, EAN-13 13, GS1 variable-weight up to ~22) never
    # runs this long; a much longer string is concatenation from a scanner buffer
    # that did not clear between scans (an HA-side input_text.barcode_buffer that
    # never reset), so we refuse it instead of polluting the pending list. The
    # scanner UI ignores the body, so this returns a readable 200 status rather
    # than a hard error (FoodAssistant-doz6).
    if len(barcode) > _MAX_BARCODE_LEN:
        return JSONResponse(
            {"status": "rejected", "reason": "barcode too long",
             "barcode": barcode[:_MAX_BARCODE_LEN] + "…", "length": len(barcode)},
            status_code=200,
        )
    # NOTE: we deliberately do NOT reject a code whose GTIN check digit fails.
    # The headless scanner UI just POSTs and navigates, so a rejection is silent,
    # which makes scanning look completely broken when a scanner produces an
    # occasional misread. A code that fails lookup still queues as "Unknown" for
    # the user to fix on the Pending page, which is far better than a scan
    # disappearing. gtin_check_digit_ok() is kept for callers that can surface
    # the result to the user (FoodAssistant-pmry).

    # Scanner mode routes the same physical scan to a different action
    # (FoodAssistant-8jbk). "inventory" (the default) falls through to the
    # pending-queue behavior below, unchanged; the others act immediately and
    # return a short status the scanner UI / deck can show. Errors come back as
    # a 200 status object rather than an exception so a scan never hard-fails.
    mode = scanner_mode.get_mode()
    if mode == "audit":
        # Read-only stock count: record the scan against the active audit session
        # (FoodAssistant-ugku). Nothing is queued or written to Grocy. Resolve the
        # barcode to a product name so it can match the location's expected stock;
        # an unknown code is still recorded under its code so the scan is not lost.
        # Grocy is asked first, like the inventory scan does: the expected rows
        # are Grocy products, so a barcode Grocy knows counts as that product
        # (and as many as the barcode stands for), whatever name the outside
        # lookup would give it.
        from .audit import grocy_scan_match
        known = await grocy_scan_match(barcode)
        if known:
            return await _audit_scan(mode, barcode, known["name"],
                                     known["product_id"], known["amount"])
        name = f"Unknown ({barcode})"
        try:
            item = await lookup_barcode(barcode, db)
            name = item.name
        except (BarcodeNotFound, BarcodeServiceError):
            pass
        return await _audit_scan(mode, barcode, name, None, None)
    if mode == "consume":
        grocy = GrocyClient()
        try:
            await grocy.consume_by_barcode(barcode, body.quantity)
            return {"status": "consumed", "barcode": barcode, "mode": mode,
                    **await _consume_extras(barcode)}
        except Exception as e:  # noqa: BLE001 - unknown barcode / no stock
            # An unreachable Grocy is an outage, not an unlinked barcode: say
            # the honest reason instead of blaming the scan
            # (FoodAssistant-2cmm).
            from ..services.grocy import GrocyError
            if isinstance(e, GrocyError) and "not reachable" in str(e):
                return JSONResponse(
                    {"status": "consume_failed", "barcode": barcode,
                     "mode": mode, "error": str(e)},
                    status_code=200,
                )
            # Legacy stock: items imported before barcodes were registered in
            # Grocy have nothing for the by-barcode endpoint to match. Resolve
            # the code through the same lookup that named the product when it
            # was added. A name match is only a guess (Open Food Facts or the
            # LLM can name two products alike), so nothing is linked or used
            # up here: the reply names the suggested product and the user
            # confirms through POST /pending/consume-link (FoodAssistant-um1zc).
            suggestion = None
            try:
                item = await lookup_barcode(barcode, db)
                pid = await grocy.product_id_by_name(item.name)
                if pid is not None:
                    suggestion = {"product_id": pid, "name": item.name}
            except Exception:  # noqa: BLE001 - fall through to the report
                pass
            if suggestion:
                return JSONResponse(
                    {"status": "consume_failed", "barcode": barcode,
                     "mode": mode, "name": suggestion["name"],
                     "suggestion": suggestion,
                     "confirm": {"url": "pending/consume-link",
                                 "barcode": barcode,
                                 "product_id": suggestion["product_id"],
                                 "quantity": body.quantity},
                     "error": ("This barcode is not linked to a product yet. "
                               f"It looks like {suggestion['name']}.")},
                    status_code=200,
                )
            error = ("No stocked product is linked to this barcode. "
                     "Add the item once through Manage Pantry and the "
                     "barcode links automatically. (" + str(e) + ")")
            return JSONResponse(
                {"status": "consume_failed", "barcode": barcode, "mode": mode,
                 "error": error},
                status_code=200,
            )
    if mode == "shopping":
        name = f"Unknown ({barcode})"
        try:
            item = await lookup_barcode(barcode, db)
            name = item.name
        except (BarcodeNotFound, BarcodeServiceError):
            pass
        try:
            await shopping_source.quick_add(name)
            return {"status": "shopping_added", "name": name, "mode": mode}
        except Exception as e:  # noqa: BLE001
            return JSONResponse(
                {"status": "shopping_failed", "name": name, "mode": mode, "error": str(e)},
                status_code=200,
            )

    # Same barcode already pending → bump quantity instead of duplicating
    def _merge() -> Optional[dict]:
        existing = (
            db.query(PendingItem)
            .filter(PendingItem.barcode == barcode)
            .first()
        )
        if not existing:
            return None
        # A barcode Grocy registers with an amount (a 6-pack barcode in
        # bottles, say) adds that amount per scan.
        existing.quantity = ((existing.quantity or 1.0)
                             + body.quantity * (existing.scan_amount or 1.0))
        db.commit()
        return _row_dict(existing)

    merged = await run_in_threadpool(_merge)
    if merged is not None:
        merged["duplicate"] = await _is_duplicate(merged["name"])
        return {"status": "merged", "item": merged}

    # Fast-ack (FoodAssistant-x61t): a continuous UART/keyboard-wedge scan must
    # not wait on Open Food Facts and the LLM before the user gets a response.
    # Queue the scan instantly as a placeholder with the category-rule defaults,
    # flag it enriching, and hand the name lookup to a background task that
    # updates the row when it lands. The response says "Saved, looking up..."
    # so the on-screen list can show the row immediately and fill in the name.
    def _queue() -> tuple[int, dict]:
        placeholder = apply_defaults(FoodItem(name=f"Unknown ({barcode})"), db)
        row = PendingItem(
            barcode=barcode,
            name=placeholder.name,
            quantity=body.quantity,
            unit=placeholder.unit,
            category=placeholder.category.value,
            storage_type=placeholder.storage_type.value,
            best_by_date=placeholder.best_by_date.isoformat() if placeholder.best_by_date else None,
            best_by_source=placeholder.best_by_source,
            brand=placeholder.brand,
            lookup_failed=0,
            enriching=1,
            source=body.source,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id, _row_dict(row, False)

    row_id, row_data = await run_in_threadpool(_queue)
    # The duplicate hint needs a resolved name, so it is deferred: it is filled
    # in when the Pending list next loads (GET / runs one Grocy fetch for the
    # whole list). Skipping it here keeps the ack instant and Grocy-free.
    _spawn_enrichment(row_id, barcode)
    return {
        "status": "queued",
        "enriching": True,
        "message": "Saved, looking up...",
        "item": row_data,
    }


async def grocy_barcode_item(barcode: str, db: Session) -> Optional[tuple[FoodItem, dict]]:
    """The scanned item as Grocy already knows it, or None (issue #65).

    A barcode registered in Grocy names a product the user set up by hand,
    often with its own units (a case barcode in Packs, converted to the
    Bottles it is stocked in), so it beats anything Open Food Facts could
    guess. The name and unit come from Grocy; category and storage come from
    the product's group and default location when those map onto ours; the
    best-by is the product's own default days, else the usual rule estimate.
    Never raises: an unreachable Grocy just falls back to the normal lookup.
    """
    try:
        match = await GrocyClient().find_barcode(barcode)
    except Exception:  # noqa: BLE001 - Grocy down: Open Food Facts still works
        return None
    if not match:
        return None
    item = FoodItem(name=match["name"], unit=match["unit"], barcode=barcode)
    group = (match.get("product_group") or "").strip().lower()
    for cat in FoodCategory:
        if cat.value.lower() == group:
            item.category = cat
    # The storage area only drives the shelf-life estimate here; the stock
    # itself goes to the product's own location (see _fill_from_grocy).
    bucket = classify_location(match.get("location") or "")
    bucket = "dry" if bucket == "pantry" else bucket
    if bucket in StorageType._value2member_map_:
        item.storage_type = StorageType(bucket)
    days = match.get("default_best_before_days") or 0
    if days > 0:
        item.best_by_date = date.today() + timedelta(days=days)
        item.best_by_source = "default"
    return await run_in_threadpool(apply_defaults, item, db), match


async def enrich_pending_item(item_id: int, barcode: str) -> None:
    """Background: resolve ``barcode`` to a product and fill in the pending row.

    Grocy is asked first: a barcode it already has is filled in from that
    product (issue #65). Open Food Facts (and the LLM) only run otherwise.

    Runs after the scan was already acked (FoodAssistant-x61t). Uses its OWN
    database session (never the request session, which is closed by the time
    this runs) and never raises: any failure just leaves the row as the
    "Unknown (...)" placeholder, marked lookup_failed for the user to fix on
    the Pending page, and always clears the enriching flag.
    """
    from ..database import SessionLocal
    db = SessionLocal()
    try:
        row = await run_in_threadpool(
            lambda: db.query(PendingItem).filter(PendingItem.id == item_id).first())
        if row is None:
            return  # deleted before enrichment finished; nothing to do
        known = await grocy_barcode_item(barcode, db)
        if known is not None:
            item, match = known

            def _fill_from_grocy() -> None:
                # Re-read the row: scans of the same barcode may have merged
                # into it while Grocy answered, and each counts as one
                # barcode amount.
                db.refresh(row)
                scans = row.quantity or 1.0
                row.quantity = scans * match["amount"]
                row.scan_amount = match["amount"]
                row.grocy_product_id = match["product_id"]
                row.grocy_location_id = match.get("location_id")
                row.grocy_location = match.get("location") or None
                row.name = item.name
                row.unit = item.unit
                row.category = item.category.value
                row.storage_type = item.storage_type.value
                row.best_by_date = (item.best_by_date.isoformat()
                                    if item.best_by_date else None)
                row.best_by_source = item.best_by_source
                row.lookup_failed = 0
                row.enriching = 0
                db.commit()

            await run_in_threadpool(_fill_from_grocy)
            return
        try:
            item = await lookup_barcode(barcode, db)
            row.name = item.name
            row.unit = item.unit
            row.package_size = item.package_size
            row.package_unit = item.package_unit
            row.category = item.category.value
            row.storage_type = item.storage_type.value
            row.best_by_date = (item.best_by_date.isoformat()
                                if item.best_by_date else None)
            # Where the date came from ("llm"/"default"), kept so the commit can
            # record provenance and the label badges honestly (FoodAssistant-vb60).
            row.best_by_source = item.best_by_source
            row.brand = item.brand
            row.lookup_name = item.name
            row.lookup_brand = item.brand
            row.lookup_category = item.category.value
            row.lookup_failed = 0
        except BarcodeStoreLocal:
            # A store-assigned/random-weight code can never be resolved: label
            # it plainly and prompt for a photo instead of guessing a product.
            row.name = f"Store barcode ({barcode}) - take a photo instead"
            row.lookup_failed = 1
        except (BarcodeNotFound, BarcodeServiceError):
            # Keep the "Unknown (barcode)" placeholder name; the user fixes it.
            row.lookup_failed = 1
        except Exception:  # noqa: BLE001 - a lookup crash must never poison the row
            row.lookup_failed = 1
        row.enriching = 0
        await run_in_threadpool(db.commit)
    except Exception:  # noqa: BLE001 - the background task must never crash the app
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        db.close()


def _spawn_enrichment(item_id: int, barcode: str) -> None:
    """Schedule the background name lookup for a fast-acked scan.

    Uses the running event loop's task machinery so the scan response returns
    immediately. When there is no running loop (a rare fully-synchronous call
    path) the row simply stays a placeholder until a later scan or a manual
    fix, which is better than blocking the ack. Overridable in tests."""
    import asyncio
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    asyncio.create_task(enrich_pending_item(item_id, barcode))


class PendingItemsRequest(BaseModel):
    items: list[FoodItem]
    source: str = "photo"


@router.post("/items")
async def add_pending_items(body: PendingItemsRequest, request: Request, db: Session = Depends(get_db)):
    """Queue already-parsed items (from a photo or receipt) into the pending list.

    A receipt scan can read a dozen items at once. Persisting them here means
    they land in Pending the moment they are parsed and survive leaving the page,
    so they are reviewed, edited, and imported from the Pending list exactly like
    a barcode scan (FoodAssistant-dq4j). Items with a blank name are skipped.

    On a satellite this forwards to the main server, which owns the pending list.
    """
    if _upstream():
        return await _forward(request, "/items")

    def _add() -> list[PendingItem]:
        created: list[PendingItem] = []
        for raw in body.items:
            if not (raw.name or "").strip():
                continue
            item = apply_defaults(apply_package_size(raw), db)
            row = PendingItem(
                barcode=item.barcode,
                name=item.name,
                quantity=item.quantity or 1.0,
                unit=item.unit or "item",
                package_size=item.package_size,
                package_unit=item.package_unit,
                category=item.category.value,
                storage_type=item.storage_type.value,
                # A place of the user's own the product already lives in: the
                # Storage menu shows it until another area is picked.
                grocy_location_id=item.home_location_id,
                grocy_location=item.home_location if item.home_location_id else None,
                best_by_date=item.best_by_date.isoformat() if item.best_by_date else None,
                best_by_source=item.best_by_source,
                brand=item.brand,
                notes=item.notes,
                lookup_failed=0,
                source=body.source,
            )
            db.add(row)
            created.append(row)
        db.commit()
        for row in created:
            db.refresh(row)
        return created

    # The rows come back refreshed, so reading them below issues no SQL.
    created = await run_in_threadpool(_add)
    dupes = await _duplicate_names(created)
    return {
        "added": len(created),
        "items": [_row_dict(r, (r.name or "").strip().lower() in dupes) for r in created],
    }


class ScannerModePayload(BaseModel):
    mode: str = ""
    # Which surface set the mode (FoodAssistant-kh1m). A physical control
    # (source "neokey") has no screen of its own, so the app puts a toast up
    # to say what the press did. The kiosk and the Stream Deck leave this
    # empty: they already show the mode, and a toast would be noise.
    source: str = ""


@router.get("/scanner-mode")
async def scanner_mode_get(request: Request):
    """Current scanner mode. Lives on the inventory owner (the main server)."""
    if _upstream():
        return await _forward(request, "/scanner-mode")
    return scanner_mode.get_state()


@router.post("/scanner-mode")
async def scanner_mode_set(body: ScannerModePayload, request: Request):
    return await apply_scanner_mode(body.mode, body.source)


async def apply_scanner_mode(mode: str, source: str = ""):
    """Set the scanner mode with the right locality, from any caller.

    This is the whole POST /pending/scanner-mode behavior, factored out so a
    key press routed through /gadgets/key-action lands on the identical path.
    On a satellite the mode is the main server's authoritative state, so it
    forwards there. But a physical control's on-screen feedback (the jump to
    the scan screen) is LOCAL: whoever pressed the NeoKey is standing at THIS
    device's kiosk, not the server's. So we announce here and forward the mode
    alone, without the source, so the server updates state without also
    flashing its own screens."""
    if _upstream():
        state = _state_for(mode)
        _announce_mode(state, source)
        resp = await _forward_scanner_mode(mode)
        if 200 <= resp.status_code < 300:
            # The LED snapshot reads the fleet mode through a short cache, so
            # without this the key stayed lit on the old mode until that cache
            # expired, even though this device is the one that just set it.
            try:
                from ..services import stemma
                stemma.note_mode_change(state)
            except Exception:  # noqa: BLE001 - lights must never fail a mode set
                pass
        return resp
    state = await run_in_threadpool(scanner_mode.set_mode, mode)
    _announce_mode(state, source)
    return state


async def _forward_scanner_mode(mode: str) -> Response:
    """Forward just the mode to the main server (no source, so the server does
    not also announce a satellite's physical press on its own screens). Uses
    the same request() path the other pending forwards use."""
    return await upstream.send(
        _fwd_client, "POST", f"{_upstream()}/pending/scanner-mode",
        content_type="application/json",
        content=json.dumps({"mode": mode}).encode())


# Physical controls that deserve on-screen feedback when they change the mode:
# they have no display of their own, so without this a press is invisible to
# anyone standing at the kiosk.
_PHYSICAL_MODE_SOURCES = ("neokey",)

# Where each mode's scan happens, so a physical mode change lands the kiosk on
# the screen the next scan flows through. Every mode, Audit included, scans
# from Manage: a physical key switches the mode in place without sending the
# person off to a different page (the dedicated /ui/audit page is still there
# for picking an area, but a key press stays put).
_MODE_SCREENS = {
    "inventory": "ui/add",
    "consume": "ui/add",
    "shopping": "ui/add",
    "audit": "ui/add",
}


def _state_for(mode: str) -> dict:
    """A {mode, label} view for a mode name, without touching stored state (a
    satellite never stores the mode locally; the server owns it)."""
    mode = str(mode or "").strip().lower()
    return {"mode": mode,
            "label": scanner_mode.MODE_LABELS.get(mode, mode.title())}


def _announce_mode(state: dict, source: str) -> None:
    """When a physical control selected the mode, jump the kiosk to that mode's
    scan screen so it lands where the next scan goes.

    No toast: the Manage screen's mode tiles (which bounce on the change) show
    which mode is now active, and a pill over those tiles just fought the thing
    it was announcing (Dan, 2026-07). Best-effort: a mode change must never fail
    because the feedback channel is unhappy, and an unknown source stays quiet
    rather than guessing."""
    if str(source or "").strip().lower() not in _PHYSICAL_MODE_SOURCES:
        return
    try:
        from ..services import ha_events
        screen = _MODE_SCREENS.get(str(state.get("mode") or ""))
        if screen:
            # always=True: a physical press is local feedback, so the kiosk
            # follows it even where on-screen HA events are turned off.
            ha_events.add_navigate(screen, always=True)
    except Exception:  # noqa: BLE001
        pass


@router.post("/scanner-mode/cycle")
async def scanner_mode_cycle(request: Request):
    """Advance to the next scanner mode (the Stream Deck key calls this)."""
    if _upstream():
        return await _forward(request, "/scanner-mode/cycle")
    return await run_in_threadpool(scanner_mode.cycle_mode)


@router.post("/scan-session/ping")
def scan_session_ping():
    """Heartbeat from an open scan page (FoodAssistant-x61t).

    The Manage Pantry / scan page calls this on mount and every ~10s while it
    is open. It keeps the scan session "active" for a short TTL, which is what
    the host UART reader watches (GET /gadgets/config -> scanner_uart.scan_active)
    to know when to open the serial port and read continuously. When the page
    is closed the pings stop and the session expires on its own.

    Deliberately NOT forwarded on a satellite: a UART scanner is wired to one
    device, so whether a scan page is open here is this device's own state
    (unlike the scanner MODE, which is fleet-wide and does forward)."""
    return scan_session.ping()


@router.get("/scan-session")
def scan_session_state():
    """The current scan session: {active, expires_in}. Local to this device."""
    return scan_session.state()


@router.get("/")
async def list_pending(request: Request, db: Session = Depends(get_db)):
    if _upstream():
        return await _forward(request, "/")
    def _rows():
        out = db.query(PendingItem).order_by(PendingItem.created_at.desc()).all()
        # Hand the connection back before the Grocy call below, which can take
        # seconds; the rows keep the columns already loaded.
        db.close()
        return out

    rows = await run_in_threadpool(_rows)
    # One stock fetch feeds both hints: the duplicate badge and the sniff test
    # chips for rows whose product is already in stock and expiring. Never
    # raises: a Grocy outage just drops the hints, the list must still load.
    stock: list[dict] = []
    expiring: list[dict] = []
    if rows:
        grocy = GrocyClient()
        try:
            stock = await grocy.get_stock()
        except Exception:
            stock = []
        if stock:
            # The sniff hint is the soonest Expiring row of the product: its
            # amount, place and best-by date, so the card names exactly the
            # stock its chips and toss act on, never good stock with a later
            # date or the same item kept in the freezer.
            try:
                expiring = await grocy.get_expiring_by_date(7, stock=stock)
            except Exception:
                expiring = []
    dupes = await _duplicate_names(rows, stock)
    sniff = stock_sniff_candidates(expiring)
    return {"items": [
        _row_dict(r, (r.name or "").strip().lower() in dupes,
                  sniff.get((r.name or "").strip().lower()))
        for r in rows
    ]}


@router.get("/count")
async def pending_count(request: Request, db: Session = Depends(get_db)):
    if _upstream():
        # Forwarded-count micro-cache (FoodAssistant-7dt9): the nav badge, the
        # Glance pill, and the page poller can all ask within the same seconds;
        # 5s of staleness is invisible for an inbox count and collapses the
        # burst into one upstream request.
        hit = _count_fwd_cache.get()
        if hit is not None:
            return hit
        resp = await _forward(request, "/count")
        if getattr(resp, "status_code", 500) == 200:
            _count_fwd_cache.set(resp)
        return resp
    return {"count": await run_in_threadpool(lambda: db.query(PendingItem).count())}


@router.patch("/{item_id}")
async def update_pending(item_id: int, body: PendingUpdate, request: Request, db: Session = Depends(get_db)):
    if _upstream():
        return await _forward(request, f"/{item_id}")

    def _update() -> dict:
        row = db.query(PendingItem).filter(PendingItem.id == item_id).first()
        if not row:
            raise HTTPException(404, "Pending item not found")
        data = body.model_dump(exclude_none=True)
        typed_size = data.pop("size", None)
        if typed_size is not None:
            size = parse_size(typed_size) if typed_size.strip() else None
            if typed_size.strip() and size is None:
                raise HTTPException(422, not_a_size(typed_size))
            row.package_size, row.package_unit = size or (None, None)
        if "best_by_date" in data and data["best_by_date"] == "":
            data["best_by_date"] = None
        if "best_by_date" in data and row.suggested_source is None:
            # First time the user touches the date on this row: stash what the app
            # had suggested, so the commit can compare the user's final choice
            # against it (community shelf-life learning, FoodAssistant-ezkh).
            # "none" marks a row that had no suggested date to begin with.
            row.suggested_best_by = row.best_by_date
            row.suggested_source = (row.best_by_source or "none") if row.best_by_date else "none"
        old_storage = row.storage_type
        if data.get("storage_type") == "grocy":
            # Picked the product's own Grocy location: the row already stocks
            # there, so nothing about it changes.
            data.pop("storage_type")
        elif "storage_type" in data:
            # Any storage area picked on review replaces the product's own
            # location, even one that sorts into the same area.
            row.grocy_location_id = None
        old_best_by = row.best_by_date
        old_name = row.name
        # A hand-typed date has no recorded source (the best_by_date branch below
        # clears it on every manual date edit).
        hand_set = bool(old_best_by) and row.best_by_source is None
        for field, value in data.items():
            setattr(row, field, value)
        if "best_by_date" in data:
            # The user set (or cleared) the date on the review screen: it is now a
            # manual date, so any earlier "default"/"llm" origin no longer applies
            # and must not be recorded or badged (FoodAssistant-vb60).
            row.best_by_source = None
        elif "storage_type" in data and row.storage_type != old_storage:
            # The storage area changed on the review screen, so the date follows
            # the new area's shelf-life rule (FoodAssistant-8kvp), mirroring the
            # stock-move transfer hook. The pure proposal recomputes an estimated
            # date outright and only ever extends a hand-typed one.
            try:
                old_date = date.fromisoformat(old_best_by) if old_best_by else None
            except ValueError:
                old_date = None
            dest_days = resolve_rule_days(db, row.name, row.category,
                                          row.storage_type)
            proposal = propose_review_best_by(old_date, hand_set, old_storage,
                                              row.storage_type, dest_days)
            if proposal is not None:
                row.best_by_date = proposal.isoformat()
                # The date is now the new area's rule estimate, so it badges and
                # records as one (FoodAssistant-vb60).
                row.best_by_source = "default"
        if body.name and typed_size is None and row.package_size is None:
            # A size typed into the name ("Whole milk 64 oz") fills the size.
            name, from_name = split_name(row.name)
            if from_name:
                row.name = name
                row.package_size, row.package_unit = from_name
        if body.name:
            row.lookup_failed = 0
            if row.grocy_product_id and data["name"] != old_name:
                # Renamed on the review screen: the user no longer means the
                # Grocy product the barcode pointed at, so import it by name.
                row.grocy_product_id = None
        db.commit()
        return _row_dict(row)

    return await run_in_threadpool(_update)


@router.delete("/{item_id}")
async def delete_pending(item_id: int, request: Request, db: Session = Depends(get_db)):
    if _upstream():
        return await _forward(request, f"/{item_id}")

    def _delete() -> None:
        row = db.query(PendingItem).filter(PendingItem.id == item_id).first()
        if not row:
            raise HTTPException(404, "Pending item not found")
        db.delete(row)
        db.commit()

    await run_in_threadpool(_delete)
    return {"status": "deleted"}


def _capture_learning(row: PendingItem) -> bool:
    """Queue one anonymous shelf-life data point from a committed row.

    Only rows where the user actually set or corrected the date qualify: the
    PATCH handler stashed the app's original suggestion in suggested_source /
    suggested_best_by, and best_by_source is still None (a manual date).
    Gated on the share_expiry_learning opt-in inside expiry_learning.record,
    which captures nothing when sharing is off. Never raises."""
    if (row.suggested_source is None or not row.best_by_date
            or row.best_by_source is not None):
        return False
    try:
        chosen = date.fromisoformat(row.best_by_date)
    except (TypeError, ValueError):
        return False
    suggested = None
    if row.suggested_best_by:
        try:
            suggested = date.fromisoformat(row.suggested_best_by)
        except (TypeError, ValueError):
            suggested = None
    # Day the item entered the pantry, so the shared value is a true
    # shelf-life-in-days even when the item waited in the review queue.
    base = date.today()
    if row.created_at:
        try:
            base = date.fromisoformat(str(row.created_at)[:10])
        except ValueError:
            pass
    return expiry_learning.record(row.name, row.barcode, row.storage_type,
                                  chosen, suggested, row.suggested_source, base)


def _capture_barcode_fix(row: PendingItem) -> bool:
    """Queue the user's fix to a scanned product for the community
    (FoodAssistant-mypf0). A product the barcode already named in Grocy is
    the user's own setup, not a fix to the public catalog, so it is never
    sent, even after a rename on review drops the product link (scan_amount
    is set only by that Grocy fill and survives the rename).
    barcode_corrections drops a row the user left as the lookup had it and
    captures nothing while sharing is off. Never raises."""
    if row.grocy_product_id or row.scan_amount is not None:
        return False
    return barcode_corrections.record(
        row.barcode, row.name, row.brand, row.category,
        row.lookup_name, row.lookup_brand, row.lookup_category)


def _linkable_barcode(code: Optional[str]) -> Optional[str]:
    """The scanned code to register on the Grocy product, or None.

    A store-local code (a deli or scale label) is printed per package, so tying
    it to one product would make the next package scan as the wrong thing. A
    Grocy label code already names its product and is not a barcode either.
    """
    code = (code or "").strip()
    if not code or is_store_local_barcode(code) or parse_grocycode(code):
        return None
    return code


@router.post("/commit")
async def commit_pending(body: CommitRequest, request: Request, db: Session = Depends(get_db)):
    """Import pending items into Grocy; successfully imported rows are removed.

    On a satellite this forwards to the main server, which holds the pending rows
    and imports them into its own Grocy directly (no double proxy hop).
    """
    if _upstream():
        return await _forward(request, "/commit")
    # One commit at a time. A second one (a Stream Deck key pressed again
    # while the first was still running, a double tap on the button) waits,
    # then finds the rows the first one imported already gone, so nothing is
    # added to stock twice.
    async with _commit_lock():
        return await _commit_rows(body, db)


_commit_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _commit_lock() -> asyncio.Lock:
    """The commit lock of the running event loop (the app has one; each
    test client brings its own)."""
    loop = asyncio.get_running_loop()
    lock = _commit_locks.get(loop)
    if lock is None:
        lock = _commit_locks[loop] = asyncio.Lock()
    return lock


async def _commit_rows(body: CommitRequest, db: Session) -> dict:
    """Import the pending rows named in ``body`` (all of them when it names
    none). Rows are read here, under the commit lock, never before it."""

    def _load() -> list[tuple[int, PendingItem]]:
        q = db.query(PendingItem)
        if body.ids:
            q = q.filter(PendingItem.id.in_(body.ids))
        return [(row.id, row) for row in q.all()]

    def _prepare(row: PendingItem) -> tuple[FoodItem, Optional[int], Optional[int]]:
        item = FoodItem(
            name=row.name,
            quantity=row.quantity or 1.0,
            unit=row.unit or "item",
            package_size=row.package_size,
            package_unit=row.package_unit,
            category=FoodCategory(row.category) if row.category in FoodCategory._value2member_map_ else FoodCategory.other,
            storage_type=StorageType(row.storage_type) if row.storage_type in StorageType._value2member_map_ else StorageType.refrigerated,
            best_by_date=date.fromisoformat(row.best_by_date) if row.best_by_date else None,
            brand=row.brand,
            notes=row.notes,
            best_by_source=row.best_by_source,
            barcode=_linkable_barcode(row.barcode),
            home_location_id=row.grocy_location_id,
        )
        # Read here with the rest of the row: a commit expires loaded rows,
        # and reloading one belongs in the threadpool, not on the event loop.
        return (apply_defaults(item, db, grocy_product_id=row.grocy_product_id),
                row.grocy_product_id, row.grocy_location_id)

    def _finish(row: PendingItem) -> bool:
        # Community shelf-life learning (FoodAssistant-ezkh): a committed
        # row whose date the user set or corrected is one anonymous data
        # point, queued only when the sharing opt-in is on. Read before
        # the row is deleted; never blocks a commit.
        learned = _capture_learning(row)
        _capture_barcode_fix(row)
        db.delete(row)
        db.commit()
        return learned

    # Each commit expires every loaded row, so anything that reads a row
    # (and may reload it) runs in the threadpool along with the writes.
    rows = await run_in_threadpool(_load)
    if not rows:
        return {"imported": 0, "results": []}

    grocy = GrocyClient()
    results = []
    captured = 0
    for row_id, row in rows:
        try:
            item, known_product, known_location = await run_in_threadpool(_prepare, row)
            if known_product:
                # Grocy already knew the scanned barcode: stock that product,
                # in its units, rather than one found or made by name.
                result = await grocy.add_to_product(known_product, item,
                                                    known_location)
            else:
                result = await grocy.import_item(item)
            if await run_in_threadpool(_finish, row):
                captured += 1
            results.append({"id": row_id, "status": "ok", **result})
            # Record how the best-by date was worked out, now that the item
            # has a Grocy product id, exactly like /inventory/import does
            # (FoodAssistant-vb60). best_by_provenance quietly no-ops for
            # "manual" (or unset), the no-badge default anyway.
            if item.best_by_date is not None:
                await run_in_threadpool(
                    best_by_provenance.record,
                    result.get("product_id"), item.name,
                    item.best_by_source or "manual",
                    item.best_by_date.isoformat(),
                )
            if settings.barcode_autocheck_shopping and shopping_source.shopping_available():
                try:
                    await _autocheck_shopping(item.name)
                except Exception:
                    pass  # never block a commit over a shopping-list failure
        except Exception as e:
            await run_in_threadpool(db.rollback)
            results.append({"id": row_id, "status": "error", "error": str(e)})

    if barcode_corrections.sharing_on() and barcode_corrections.queued():
        try:
            asyncio.create_task(barcode_corrections.flush())
        except RuntimeError:
            pass  # no running loop: the periodic pass sends it
    if captured:
        # Fire-and-forget upload of the freshly queued points. Failures leave
        # the queue intact for the periodic pass; the commit never waits.
        try:
            asyncio.create_task(expiry_learning.flush())
        except RuntimeError:
            pass  # no running loop (sync test harness): the periodic pass sends it

    return {
        "imported": len([r for r in results if r["status"] == "ok"]),
        "results": results,
    }
