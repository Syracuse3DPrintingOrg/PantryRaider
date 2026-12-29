"""Pantry audit endpoints (FoodAssistant-ugku).

A read-only, location-scoped stock count. The user locks audit mode to one
storage location and scans the items there; each scan is recorded as "seen"
against the active session and compared to the location's Grocy stock, and
counting never writes to Grocy. The kiosk page (/ui/audit) polls /audit/status
to show expected vs scanned so discrepancies (missing, unexpected) stand out.
The one opt-in write is POST /audit/apply (FoodAssistant-d5s0): an explicit,
confirm-first action at the end of an audit that sets each counted item's
Grocy stock to the counted amount. Nothing ever applies on its own.

On a satellite these forward to the main server (the inventory owner), the same
way the pending router does, so a scan taken on a Pi Remote audits the server's
stock and every surface sees the same session.
"""
from __future__ import annotations

from typing import Optional

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..config import settings
from ..database import SessionLocal
from ..services import audit, upstream
from ..services.barcode import lookup_barcode, BarcodeNotFound, BarcodeServiceError
from ..services.grocy import GrocyClient, GrocyError

router = APIRouter(prefix="/audit", tags=["audit"])

_fwd_client = httpx.AsyncClient(timeout=20.0)


def _upstream() -> Optional[str]:
    """The main server's base URL if this device is a satellite, else None."""
    if settings.is_satellite() and settings.upstream_linked():
        return settings.remote_server_url.rstrip("/")
    return None


async def _forward(request: Request, subpath: str) -> Response:
    return await upstream.forward(
        _fwd_client, request, f"{_upstream()}/audit{subpath}")


class StartRequest(BaseModel):
    # Empty (or the "__all__" sentinel) means count every area at once; a real
    # location name scopes the audit to that one area.
    location: str = ""


class AuditScanRequest(BaseModel):
    barcode: str = ""
    name: str = ""


_NO_SESSION = {"status": "no_session",
               "error": "Start an audit at a location first."}


async def grocy_scan_match(barcode: str) -> dict | None:
    """The Grocy product a scanned barcode is registered to, or None.

    The audit's expected rows are Grocy products under Grocy's names, so a
    barcode Grocy knows is counted as that product, whatever Open Food Facts
    would call it. ``amount`` is how many stock units one scan stands for:
    the barcode's own amount in Grocy, converted to the product's stock unit
    (a 6-pack barcode counts 6). Never raises: when Grocy does not know the
    barcode or cannot be reached, the caller falls back to the usual lookup.
    """
    try:
        match = await GrocyClient().find_barcode(barcode)
    except Exception:  # noqa: BLE001 - Grocy down: the name lookup still works
        return None
    if not match or not match.get("name"):
        return None
    try:
        amount = float(match.get("amount") or 1) * float(match.get("factor") or 1)
    except (TypeError, ValueError):
        amount = 1.0
    return {"name": match["name"], "product_id": match.get("product_id"),
            "amount": amount if amount > 0 else 1.0}


async def _stock_for_location(location: str) -> list[dict]:
    """The Grocy stock entries whose location (or storage bucket) matches.

    Matched against both the Grocy location name and the app's storage bucket so
    either label the user picked from the location list resolves to its items."""
    entries = await GrocyClient().get_full_stock()
    loc = (location or "").strip().casefold()
    return [
        e for e in entries
        if (e.get("location_name") or "").strip().casefold() == loc
        or (e.get("storage_bucket") or "").strip().casefold() == loc
    ]


@router.get("/locations")
async def audit_locations(request: Request):
    """The storage locations that currently hold stock, for the start picker."""
    if _upstream():
        return await _forward(request, "/locations")
    try:
        entries = await GrocyClient().get_full_stock()
    except GrocyError as e:
        raise HTTPException(502, str(e))
    seen: dict[str, int] = {}
    for e in entries:
        name = (e.get("location_name") or e.get("storage_bucket") or "").strip()
        if not name:
            continue
        seen[name] = seen.get(name, 0) + 1
    locations = [{"name": n, "item_count": c} for n, c in sorted(seen.items())]
    return {"locations": locations}


@router.post("/start")
async def audit_start(body: StartRequest, request: Request):
    """Begin an audit, snapshotting its expected stock.

    With no location (or the all-areas sentinel) the audit spans the whole
    pantry: the expected set is the full Grocy stock. A real location name
    scopes it to that one area, as before."""
    if _upstream():
        return await _forward(request, "/start")
    # The same lock a scan's own start takes, so a scan that opens a session
    # while this one reads the stock cannot be wiped by it, or wipe it.
    async with audit.start_lock():
        try:
            if audit.is_all_areas(body.location):
                expected = await GrocyClient().get_full_stock()
            else:
                expected = await _stock_for_location(body.location.strip())
        except GrocyError as e:
            raise HTTPException(502, str(e))
        return await run_in_threadpool(audit.start, body.location, expected)


@router.post("/scan")
async def audit_scan(body: AuditScanRequest, request: Request):
    """Record a scan against the active audit session (read-only, no Grocy write).

    A barcode is resolved through Grocy first (the product it is registered
    to, and how many one scan stands for), then through the same lookup the
    pending queue uses; an unknown barcode is still recorded under its code so
    the scan is not lost. Returns a 200 status object even on a failure so a
    headless scan never hard-fails."""
    if _upstream():
        return await _forward(request, "/scan")
    if not audit.is_active():
        return JSONResponse(_NO_SESSION, status_code=200)
    name = (body.name or "").strip()
    barcode = (body.barcode or "").strip()
    product_id = amount = None
    if not name and barcode:
        known = await grocy_scan_match(barcode)
        if known:
            name, product_id, amount = known["name"], known["product_id"], known["amount"]
    if not name and barcode:
        # SessionLocal directly: lookup_barcode caches resolved products in the
        # local DB, but an audit never mutates Grocy, so a short-lived read
        # session is all we need here.
        db: Session = SessionLocal()
        try:
            item = await lookup_barcode(barcode, db)
            name = item.name
        except (BarcodeNotFound, BarcodeServiceError):
            name = f"Unknown ({barcode})"
        finally:
            db.close()
    if not name:
        raise HTTPException(400, "A barcode or name is required")
    try:
        return await run_in_threadpool(
            audit.record_scan, name, barcode or None, product_id, amount)
    except audit.NoAuditSession:
        # The audit was stopped while the barcode was being looked up.
        return JSONResponse(_NO_SESSION, status_code=200)


@router.get("/status")
async def audit_status(request: Request):
    """Current audit picture: expected vs scanned, with missing/unexpected."""
    if _upstream():
        return await _forward(request, "/status")
    return audit.status()


@router.post("/apply")
async def audit_apply(request: Request):
    """Apply the audit's counted amounts to Grocy as inventory corrections.

    Opt-in and explicit (FoodAssistant-d5s0): the audit itself stays read
    only, and this runs only when the user presses Apply corrections and
    confirms. "Counted" means the session actually scanned the item: the
    current session shape records a scan as a count of one or more, so a
    counted zero cannot occur, and an expected item that was simply never
    scanned is NEVER written (and never zeroed), because unseen can mean "not
    scanned yet" just as well as "gone". Each counted item whose amount
    differs from Grocy's is corrected through correct_stock_amount: in the
    audited place when the row was read from one place, product-wide
    otherwise, and only while the stock still matches what the audit read at
    the start. A row whose stock changed during the count (something was
    used or bought) is not written: it is reported, and its expected amount
    is read again so the count can be checked and applied once more.
    Per-product failures are collected, not fatal: the rest still apply, and the response
    lists what succeeded and what failed with a summary like
    "3 corrected, 1 failed". On a satellite this forwards to the main server,
    the inventory owner, like every other audit call.
    """
    if _upstream():
        return await _forward(request, "/apply")
    s = audit.status()
    if not s.get("active"):
        raise HTTPException(400, "There is no audit to apply. Start an audit first.")
    corrections = audit.build_corrections(s.get("expected") or [])
    if not corrections:
        return {"applied": [], "failed": [], "summary": "Nothing to correct."}
    client = GrocyClient()
    applied: list[dict] = []
    failed: list[dict] = []
    changed: list[dict] = []
    for c in corrections:
        try:
            await client.correct_stock_amount(
                c["product_id"], c["new_amount"], location_id=c["location_id"],
                expected_amount=c["expected_amount"])
            applied.append({"name": c["name"], "amount": c["counted"],
                            "was": c["expected"]})
        except GrocyError as e:
            if e.kind == "changed":
                changed.append(c)
            else:
                failed.append({"name": c["name"], "error": str(e)})
        except Exception as e:  # noqa: BLE001 - one bad product must not stop the rest
            failed.append({"name": c["name"], "error": str(e)})
    if changed:
        # Show what Grocy holds now, so the count can be checked against it.
        fresh: dict = {}
        try:
            stock = await GrocyClient().get_full_stock()
            fresh = await run_in_threadpool(
                audit.refresh_expected, [c["name"] for c in changed], stock)
        except GrocyError:
            pass
        for c in changed:
            now = fresh.get(c["name"])
            held = f"it now holds {now:g}, not {c['expected']:g}" if now is not None \
                else "its stock is not what the audit read at the start"
            failed.append({"name": c["name"], "error":
                           f"Stock changed during the count: {held}. Nothing was "
                           "changed. Check the count and apply again."})
    # Fold the applied amounts back into the session snapshot so the page
    # stops showing (and re-offering) a discrepancy that no longer exists.
    audit.record_corrections(applied)
    summary = f"{len(applied)} corrected"
    if failed:
        summary += f", {len(failed)} failed"
    return {"applied": applied, "failed": failed, "summary": summary}


@router.post("/stop")
async def audit_stop(request: Request):
    """End the audit session and return the final snapshot."""
    if _upstream():
        return await _forward(request, "/stop")
    return audit.stop()
