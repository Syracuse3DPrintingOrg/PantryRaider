"""Pantry audit session (FoodAssistant-ugku).

A location-scoped, read-only stock count. The user locks audit mode to one
storage location, then scans the items physically there. Each scan is recorded
as "seen" against the active session; counting never writes to Grocy. A kiosk
page compares what has been scanned to the location's expected Grocy stock so
discrepancies (missing items that were not scanned, unexpected items that do not
belong here) are obvious. The one opt-in write is the explicit Apply
corrections action at the end of an audit (FoodAssistant-d5s0): the router
turns the session's counted amounts into Grocy inventory corrections using the
pure builder below; this module itself still never talks to Grocy.

The session is persisted to a small state file under data_dir, the same way the
scanner mode is (FoodAssistant-60hl), so a forwarded audit scan always lands in
the session the owner started. Reads check
the file's mtime and only re-parse when it changed, so the per-scan cost is one
stat call. A side effect worth keeping: the session now survives an app
restart, which is friendlier than losing a half-finished count. If data_dir is
not writable (tests, a read-only mount) the module quietly degrades to the old
process-local in-memory behavior.

The matching logic is kept pure and unit-testable (no network), and the
expected stock is passed in by the caller so this module never talks to Grocy
itself.
"""
from __future__ import annotations

import asyncio
import json
import re
import weakref
from datetime import datetime, timezone
from pathlib import Path

from .state_lock import state_write_lock
from .state_writer import StateWriter


# The "count everything" scope. A session whose location is this label spans
# every storage area at once (the caller snapshots the full Grocy stock as the
# expected set); the picker on the audit page defaults to it, and a scan taken
# in audit mode with no session open starts one, so a physical Audit key just
# begins counting the whole pantry instead of refusing the scan.
ALL_AREAS_LABEL = "All areas"
_ALL_AREAS_SENTINELS = {"", "__all__", "all areas", "all"}


class NoAuditSession(RuntimeError):
    """A scan arrived with no audit open (never started, or stopped while the
    scan's barcode was being looked up)."""


_start_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def start_lock() -> asyncio.Lock:
    """The lock every route holds while it opens a session: across reading
    the expected stock and the start itself.

    A scan in audit mode opens a whole-pantry session when none is open, and
    reading the stock for it takes a moment. Without the lock two scans (or a
    scan and a start pressed on the audit page) could both find no session
    and both start one, the second wiping the first one's scans. One per
    event loop (the app has one; each test client brings its own).
    """
    loop = asyncio.get_running_loop()
    lock = _start_locks.get(loop)
    if lock is None:
        lock = _start_locks[loop] = asyncio.Lock()
    return lock


def is_all_areas(location) -> bool:
    """Whether a location value means the whole-pantry scope rather than one
    storage area. Accepts an empty value, the internal sentinel, or the label
    itself, so the page, the API, and a resumed session all agree."""
    return str(location or "").strip().casefold() in _ALL_AREAS_SENTINELS


def normalize(name: str) -> str:
    """Lowercase, collapse whitespace, strip punctuation for loose name matching.

    A scanned barcode resolves to a product name (from the barcode lookup), and
    the Grocy stock list carries product names too, but the two can differ in
    case, brand prefix, or punctuation. Normalizing both sides lets a scan match
    an expected item without an exact string compare."""
    if not name:
        return ""
    n = name.casefold()
    n = re.sub(r"[^a-z0-9 ]+", " ", n)
    n = re.sub(r"\s+", " ", n).strip()
    return n


# A session holds: the locked location, the expected items (a snapshot of the
# location's Grocy stock taken at start), and the scans recorded so far. Each
# scanned entry keeps its raw name plus a normalized key and a count, so a
# repeated scan bumps the count rather than duplicating. _state is the
# in-process view of the shared state file; _mtime is the file mtime it
# corresponds to (None until the file has been seen) so a read can skip
# re-parsing an unchanged file.
_state: dict = {"active": False}
_mtime: int | None = None
# A scan recorded inside a request is written from a thread, so a slow disk
# never holds up the other requests (services/state_writer.py). Memory holds
# the change first.
_writer = StateWriter("audit")


def _state_file() -> Path:
    # Resolved per call (not at import) so tests that repoint data_dir work.
    from ..config import settings
    return Path(settings.data_dir) / "audit_session.json"


def _load() -> None:
    """Refresh the in-process session from the state file if it changed on disk."""
    global _mtime
    if _writer.busy():
        return  # our own write is on its way; memory is newer than the file
    try:
        sf = _state_file()
        mtime = sf.stat().st_mtime_ns
    except OSError:
        return  # no file yet (fresh install, or unwritable data_dir)
    if mtime == _mtime:
        return
    try:
        data = json.loads(sf.read_text())
    except (OSError, ValueError):
        return  # a torn or corrupt file never breaks a scan; keep what we have
    _mtime = mtime
    if isinstance(data, dict) and "active" in data:
        _state.clear()
        _state.update(data)


def _save() -> None:
    """Write the current session to the state file (durable atomic replace,
    best effort). On the event loop the write itself runs in a thread; memory
    already holds the change."""
    try:
        sf = _state_file()
        _writer.write(sf, json.dumps(_state).encode("utf-8"), _written)
    except OSError:
        pass  # data_dir not writable: fall back to process-local behavior


def _written(mtime: int | None) -> None:
    # No lock here: an inline write can wait for a background one while the
    # caller holds the write lock.
    global _mtime
    if mtime is not None:
        _mtime = mtime


def is_active() -> bool:
    _load()
    return bool(_state.get("active"))


def get_location() -> str | None:
    return _state.get("location") if is_active() else None


def start(location: str, expected: list[dict] | None = None) -> dict:
    """Begin an audit session locked to a storage location.

    `expected` is the location's current Grocy stock (list of entries with at
    least a "name"); the caller fetches it so this stays network-free. Starting a
    new session replaces any session already in progress."""
    exp = []
    by_key: dict[str, dict] = {}
    for e in (expected or []):
        nm = (e.get("name") or "").strip()
        if not nm:
            continue
        key = normalize(nm)
        if key in by_key:
            # A product kept in several locations arrives as one row per
            # location (#73); an all-areas audit counts it once, in total.
            prev = by_key[key]
            if prev["amount"] is not None and e.get("amount") is not None:
                prev["amount"] = float(prev["amount"]) + float(e["amount"])
            d = e.get("days_remaining")
            if d is not None and (prev["days_remaining"] is None
                                  or d < prev["days_remaining"]):
                prev["days_remaining"] = d
            lid = e.get("location_id")
            if lid is not None and lid not in prev["location_ids"]:
                prev["location_ids"].append(lid)
            continue
        by_key[key] = {
            "name": nm,
            "key": key,
            "amount": e.get("amount"),
            # The product's stock across every location. A correction sets
            # Grocy's product-wide amount, so a one-location count must keep
            # what the other locations hold (#73).
            "product_amount": e.get("product_amount"),
            "days_remaining": e.get("days_remaining"),
            # Kept so an end-of-audit Apply corrections run can address the
            # exact Grocy product; sessions saved before this field existed
            # simply cannot be corrected (build_corrections skips them).
            "product_id": e.get("product_id"),
            # The Grocy places this row's amount was read from. A row read
            # from one place is corrected in that place alone, so nothing
            # that happened elsewhere during the count is undone.
            "location_ids": ([e["location_id"]]
                             if e.get("location_id") is not None else []),
        }
        exp.append(by_key[key])
    # The whole-pantry scope is stored under a stable label so every surface
    # shows "All areas" instead of an empty value or the raw sentinel.
    loc = ALL_AREAS_LABEL if is_all_areas(location) else str(location).strip()
    with state_write_lock(_state_file()):
        _state.clear()
        _state.update({
            "active": True,
            "location": loc,
            "expected": exp,
            "scanned": {},   # key -> {"name", "key", "count", "barcode"}
            "started_at": datetime.now(timezone.utc).isoformat(),
        })
        _save()
    return status()


def _whole(number: float):
    """A count as a plain int when it is one, so 2 scans still read "2"."""
    return int(number) if float(number).is_integer() else number


def record_scan(name: str, barcode: str | None = None,
                product_id: int | None = None, amount: float | None = None) -> dict:
    """Record one scanned item against the active session, by resolved name.

    Returns a small result describing the match: "matched" when the name lines up
    with an expected item, "unexpected" when it does not belong at this location.
    A repeat scan of the same item bumps its count. Raises NoAuditSession if no
    session is active so the caller can surface that the user must start audit
    mode first.

    ``product_id`` is the Grocy product the barcode is registered to, when
    Grocy knew it: the scan then lands on that product's expected row even if
    the two names differ. ``amount`` is how many stock units one scan of this
    barcode stands for (a 6-pack barcode counts 6); without one a scan counts
    1, as before."""
    nm = (name or "").strip()
    key = normalize(nm)
    try:
        step = float(amount) if amount is not None else 1.0
    except (TypeError, ValueError):
        step = 1.0
    if not step > 0 or step == float("inf"):
        step = 1.0
    # Hold the shared file lock across the whole read-modify-write
    # (FoodAssistant-k7cw) so two workers recording scans at once both land
    # (a count bump can no longer be lost to a concurrent write).
    with state_write_lock(_state_file()):
        if not is_active():
            raise NoAuditSession("no audit session is active")
        if product_id is not None:
            row = next((e for e in _state["expected"]
                        if e.get("product_id") is not None
                        and str(e["product_id"]) == str(product_id)), None)
            if row is not None:
                # Count it on the product's own row, under the name the
                # audit already shows for it.
                nm, key = row["name"], row["key"]
        if not key:
            return {"status": "ignored", "reason": "empty name"}
        scanned = _state["scanned"]
        entry = scanned.get(key)
        if entry:
            entry["count"] = _whole(entry["count"] + step)
            if barcode and not entry.get("barcode"):
                entry["barcode"] = barcode
        else:
            entry = {"name": nm, "key": key, "count": _whole(step), "barcode": barcode}
            scanned[key] = entry
        _save()
        expected_keys = {e["key"] for e in _state["expected"]}
        match = "matched" if key in expected_keys else "unexpected"
        return {"status": match, "name": nm, "count": entry["count"],
                "location": _state["location"]}


def status() -> dict:
    """The current audit picture: expected vs scanned, with derived lists.

    - expected: the location's stock snapshot, each flagged seen/not seen
    - scanned: what has been scanned, each flagged expected/unexpected
    - missing: expected items not yet scanned (likely gone, or moved)
    - unexpected: scanned items that do not belong at this location
    """
    # Read under the write lock: a scan is recorded from a worker thread, and
    # walking the scans while one is being added would fail mid-read.
    with state_write_lock(_state_file()):
        return _status()


def _status() -> dict:
    if not is_active():
        return {"active": False, "location": None, "expected": [], "scanned": [],
                "missing": [], "unexpected": []}
    expected = _state["expected"]
    scanned = _state["scanned"]
    scanned_keys = set(scanned.keys())
    expected_keys = {e["key"] for e in expected}

    expected_out = [{
        "name": e["name"],
        "amount": e.get("amount"),
        "days_remaining": e.get("days_remaining"),
        "product_id": e.get("product_id"),
        "product_amount": e.get("product_amount"),
        "location_ids": list(e.get("location_ids") or []),
        "seen": e["key"] in scanned_keys,
        "scanned_count": scanned.get(e["key"], {}).get("count", 0),
    } for e in expected]

    scanned_out = [{
        "name": s["name"],
        "count": s["count"],
        "expected": s["key"] in expected_keys,
    } for s in scanned.values()]

    missing = [e["name"] for e in expected if e["key"] not in scanned_keys]
    unexpected = [s["name"] for s in scanned.values() if s["key"] not in expected_keys]

    return {
        "active": True,
        "location": _state["location"],
        "started_at": _state.get("started_at"),
        "expected": expected_out,
        "scanned": scanned_out,
        "missing": missing,
        "unexpected": unexpected,
        "counts": {
            "expected": len(expected),
            "seen": len([e for e in expected_out if e["seen"]]),
            "missing": len(missing),
            "unexpected": len(unexpected),
        },
    }


def build_corrections(expected: list[dict]) -> list[dict]:
    """The inventory corrections an Apply corrections run would make, from the
    status() "expected" list. Pure: no session access, no network.

    "Counted" means the session actually saw the item: its ``seen`` flag is
    set, and ``scanned_count`` is what was counted: one per scan, or the
    barcode's own Grocy amount per scan when it has one (a 6-pack barcode
    counts 6, see record_scan). In the current session
    shape a scan always records at least one, so ``seen`` implies a count of
    one or more and a counted zero cannot occur; an expected item that was
    simply never scanned has ``seen`` False and is NEVER corrected (and never
    zeroed), because "not scanned" can just as well mean "not scanned yet" as
    "gone". If a future session shape ever marks an item seen with a zero
    count, that IS a counted zero and corrects the stock to zero.

    An item is skipped when it was not counted, when it carries no Grocy
    ``product_id`` to address (an old session snapshot), when its expected
    ``amount`` is unknown (no discrepancy can be established), or when the
    counted amount already matches. Each correction carries the product_id,
    the name, the counted amount, the expected amount it replaces, and the
    row to write: ``location_id`` with ``new_amount`` and ``expected_amount``.

    A row read from one Grocy place is corrected in that place: the new
    amount is the count and the expected amount is what the place held when
    the audit began. A row that spans places (an all-areas audit, or a
    storage type covering several places) is corrected product-wide, with
    ``location_id`` None: the new amount is the count plus what the product
    holds outside the audit, and the expected amount is the product's total
    at the start. Either way the write is refused when the stock no longer
    matches the expected amount, so a purchase or a use booked during the
    count is never overwritten. ``set_to`` is the product-wide total after
    the correction.
    """
    out = []
    for e in expected or []:
        if not e.get("seen"):
            continue  # never scanned: not counted, never zeroed
        pid = e.get("product_id")
        if not pid:
            continue  # nothing in Grocy to address
        amount = e.get("amount")
        if amount is None:
            continue  # unknown expected amount: no discrepancy to correct
        counted = float(e.get("scanned_count") or 0)
        if float(amount) == counted:
            continue  # count matches Grocy: nothing to do
        total = e.get("product_amount")
        others = max(float(total) - float(amount), 0.0) if total is not None else 0.0
        places = e.get("location_ids") or []
        if len(places) == 1 and total is not None:
            location_id, new_amount, was = int(places[0]), counted, float(amount)
        else:
            location_id, new_amount = None, others + counted
            was = float(total) if total is not None else None
        out.append({
            "product_id": int(pid),
            "name": e.get("name") or "",
            "counted": counted,
            "expected": float(amount),
            "set_to": others + counted,
            "location_id": location_id,
            "new_amount": new_amount,
            "expected_amount": was,
        })
    return out


def refresh_expected(names: list[str], stock: list[dict]) -> dict[str, float]:
    """Read fresh amounts into the snapshot for the named rows.

    Called when a correction was refused because the stock changed during
    the count: the row then shows what Grocy holds now, so the person can
    check the count against it and apply again. ``stock`` is the current
    full stock; each row is summed over the places it was first read from
    (every place, for a row that spans them). Scans are kept. Returns the
    new amount by name.
    """
    keys = {normalize(n or "") for n in (names or [])}
    fresh: dict[str, float] = {}
    if not keys:
        return fresh
    with state_write_lock(_state_file()):
        if not is_active():
            return fresh
        for e in _state["expected"]:
            if e["key"] not in keys:
                continue
            places = set(e.get("location_ids") or [])
            rows = [r for r in (stock or [])
                    if normalize((r.get("name") or "").strip()) == e["key"]]
            mine = [r for r in rows
                    if not places or r.get("location_id") in places]
            e["amount"] = sum(float(r.get("amount") or 0) for r in mine)
            totals = [r.get("product_amount") for r in rows
                      if r.get("product_amount") is not None]
            if totals:
                e["product_amount"] = float(totals[0])
            elif not rows:
                e["product_amount"] = 0.0
            fresh[e["name"]] = e["amount"]
        if fresh:
            _save()
    return fresh


def record_corrections(applied: list[dict]) -> None:
    """Fold successfully applied corrections back into the session snapshot.

    After an Apply corrections run, Grocy's stock for each corrected product
    equals the counted amount, so the session's expected amounts are updated
    to match (by normalized name). Without this the page would keep showing,
    and re-offering, a discrepancy that no longer exists. Each entry in
    ``applied`` carries a "name" and the "amount" that was set."""
    by_key = {normalize(a.get("name") or ""): a.get("amount")
              for a in (applied or [])}
    if not by_key:
        return
    with state_write_lock(_state_file()):
        if not is_active():
            return
        changed = False
        for e in _state["expected"]:
            if e["key"] in by_key:
                if e.get("product_amount") is not None and e.get("amount") is not None:
                    e["product_amount"] = (float(e["product_amount"])
                                           + float(by_key[e["key"]]) - float(e["amount"]))
                e["amount"] = by_key[e["key"]]
                changed = True
        if changed:
            _save()


def stop() -> dict:
    """End the audit session. Returns a final status snapshot, then clears."""
    with state_write_lock(_state_file()):
        final = status()
        _state.clear()
        _state["active"] = False
        _save()
    return final


def reset() -> None:
    """Clear any session and drop the state file (used by tests)."""
    global _mtime
    _writer.wait_idle()
    _state.clear()
    _state["active"] = False
    _mtime = None
    try:
        _state_file().unlink(missing_ok=True)
    except OSError:
        pass
