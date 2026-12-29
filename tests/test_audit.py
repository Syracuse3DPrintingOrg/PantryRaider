"""Tests for pantry audit mode (FoodAssistant-ugku).

Covers the pure session logic (start/record/status/stop, matching,
missing/unexpected), its state-file persistence across workers and restarts
(FoodAssistant-60hl), and the /audit endpoints via TestClient with Grocy stock
mocked, plus the scanner-mode "audit" dispatch in /pending/scan. Counting is
read only: no scan or status call ever writes to Grocy. The one opt-in write
is POST /audit/apply (FoodAssistant-d5s0), covered here with a truth table for
the pure corrections builder (including the unseen vs counted-zero
distinction), a faked GrocyClient for the endpoint, and the satellite forward.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1] / "service"
sys.path.insert(0, str(SERVICE))

from app.services import audit  # noqa: E402
from app.services import scanner_mode  # noqa: E402


@pytest.fixture(autouse=True)
def _reset(monkeypatch, tmp_path):
    # Point the state files at a per-test dir so persistence is exercised
    # without touching a real data_dir.
    from app.config import settings
    monkeypatch.setattr(settings, "data_dir", str(tmp_path), raising=False)
    audit.reset()
    scanner_mode.reset()
    yield
    audit.reset()
    scanner_mode.reset()


# Pure session logic --------------------------------------------------------

def test_no_session_by_default():
    assert audit.is_active() is False
    s = audit.status()
    assert s["active"] is False
    assert s["expected"] == [] and s["scanned"] == []


def test_record_scan_without_session_raises():
    with pytest.raises(RuntimeError):
        audit.record_scan("Milk")


def test_normalize_loose_match():
    assert audit.normalize("  Whole MILK! ") == "whole milk"
    assert audit.normalize("Ground-Beef") == "ground beef"


def test_is_all_areas_recognizes_the_whole_pantry_scope():
    assert audit.is_all_areas("")
    assert audit.is_all_areas("__all__")
    assert audit.is_all_areas("All areas")
    assert audit.is_all_areas("all")
    assert not audit.is_all_areas("Fridge")


def test_start_all_areas_stores_the_friendly_label():
    # A sentinel location is normalized to the display label, so every surface
    # shows "All areas" rather than "__all__" or an empty value.
    audit.start("__all__", [{"name": "Milk"}, {"name": "Rice"}])
    assert audit.get_location() == "All areas"
    assert audit.status()["counts"]["expected"] == 2


def test_start_snapshots_expected_and_status():
    audit.start("Fridge", [{"name": "Milk", "amount": 2}, {"name": "Eggs", "amount": 12}])
    assert audit.is_active() is True
    assert audit.get_location() == "Fridge"
    s = audit.status()
    assert s["counts"]["expected"] == 2
    assert s["counts"]["seen"] == 0
    assert set(s["missing"]) == {"Milk", "Eggs"}


def test_scan_matches_expected_item_case_insensitive():
    audit.start("Fridge", [{"name": "Whole Milk"}])
    res = audit.record_scan("whole milk")
    assert res["status"] == "matched"
    s = audit.status()
    assert s["counts"]["seen"] == 1
    assert s["missing"] == []
    seen = [e for e in s["expected"] if e["seen"]]
    assert seen[0]["scanned_count"] == 1


def test_repeat_scan_bumps_count():
    audit.start("Fridge", [{"name": "Milk"}])
    audit.record_scan("Milk")
    res = audit.record_scan("Milk")
    assert res["count"] == 2
    assert len(audit.status()["scanned"]) == 1


def test_unexpected_scan_flagged():
    audit.start("Fridge", [{"name": "Milk"}])
    res = audit.record_scan("Ketchup")
    assert res["status"] == "unexpected"
    s = audit.status()
    assert s["unexpected"] == ["Ketchup"]
    assert s["counts"]["unexpected"] == 1
    # Milk was never scanned, so it stays missing.
    assert s["missing"] == ["Milk"]


def test_stop_returns_final_then_clears():
    audit.start("Pantry", [{"name": "Rice"}])
    audit.record_scan("Rice")
    final = audit.stop()
    assert final["counts"]["seen"] == 1
    assert audit.is_active() is False


def test_start_replaces_previous_session():
    audit.start("Fridge", [{"name": "Milk"}])
    audit.record_scan("Milk")
    audit.start("Pantry", [{"name": "Rice"}])
    assert audit.get_location() == "Pantry"
    assert audit.status()["scanned"] == []


# Apply corrections: the pure builder (FoodAssistant-d5s0) --------------------
#
# build_corrections turns the status() "expected" list into the inventory
# corrections an Apply run would make. The truth table below pins the counted
# vs unseen semantics: "counted" means seen (scanned at least once in the
# current session shape), and an item never scanned is never written, and
# never zeroed, because unseen can mean "not scanned yet" as well as "gone".


def _exp(name="Milk", *, seen, scanned_count, amount, product_id=1):
    return {"name": name, "amount": amount, "product_id": product_id,
            "seen": seen, "scanned_count": scanned_count}


def test_build_corrections_counted_under_and_over():
    out = audit.build_corrections([
        _exp("Milk", seen=True, scanned_count=1, amount=2, product_id=1),
        _exp("Eggs", seen=True, scanned_count=3, amount=1, product_id=2),
    ])
    assert out == [
        {"product_id": 1, "name": "Milk", "counted": 1.0, "expected": 2.0,
         "set_to": 1.0, "location_id": None, "new_amount": 1.0, "expected_amount": None},
        {"product_id": 2, "name": "Eggs", "counted": 3.0, "expected": 1.0,
         "set_to": 3.0, "location_id": None, "new_amount": 3.0, "expected_amount": None},
    ]


def test_build_corrections_matching_count_is_not_corrected():
    out = audit.build_corrections([
        _exp(seen=True, scanned_count=2, amount=2),
        _exp("Rice", seen=True, scanned_count=1, amount=1.0, product_id=3),
    ])
    assert out == []


def test_build_corrections_never_zeroes_an_unseen_item():
    # The heart of the read-only promise: an expected item that was simply
    # never scanned is not a counted zero and must never be written.
    out = audit.build_corrections([
        _exp(seen=False, scanned_count=0, amount=2),
    ])
    assert out == []


def test_build_corrections_a_true_counted_zero_would_zero():
    # The other side of the distinction: an entry explicitly marked seen with
    # a zero count IS a counted zero and corrects the stock to zero. The
    # current session shape cannot produce this (a scan always records at
    # least one), but the builder's semantics are pinned here so a future
    # "mark as zero" affordance inherits the right behavior.
    out = audit.build_corrections([
        _exp(seen=True, scanned_count=0, amount=2),
    ])
    assert out == [{"product_id": 1, "name": "Milk", "counted": 0.0, "expected": 2.0,
                    "set_to": 0.0, "location_id": None, "new_amount": 0.0, "expected_amount": None}]


def test_build_corrections_skips_unknown_amount_and_missing_product_id():
    out = audit.build_corrections([
        # No expected amount: no discrepancy can be established.
        _exp(seen=True, scanned_count=1, amount=None),
        # No product id (a session started before the field existed): nothing
        # in Grocy to address.
        _exp("Eggs", seen=True, scanned_count=1, amount=2, product_id=None),
    ])
    assert out == []


def test_build_corrections_empty_and_missing_input():
    assert audit.build_corrections([]) == []
    assert audit.build_corrections(None) == []


def test_start_keeps_product_id_and_status_exposes_it():
    audit.start("Fridge", [{"name": "Milk", "amount": 2, "product_id": 7}])
    e = audit.status()["expected"][0]
    assert e["product_id"] == 7


def test_record_corrections_folds_applied_amounts_into_the_snapshot():
    audit.start("Fridge", [{"name": "Milk", "amount": 2, "product_id": 1},
                           {"name": "Eggs", "amount": 12, "product_id": 2}])
    audit.record_scan("Milk")
    audit.record_corrections([{"name": "Milk", "amount": 1.0}])
    s = audit.status()
    by_name = {e["name"]: e for e in s["expected"]}
    assert by_name["Milk"]["amount"] == 1.0     # updated to what was written
    assert by_name["Eggs"]["amount"] == 12      # untouched
    # The discrepancy is gone, so a re-run has nothing to apply.
    assert audit.build_corrections(s["expected"]) == []


def test_record_corrections_without_a_session_is_a_noop():
    audit.record_corrections([{"name": "Milk", "amount": 1.0}])
    assert audit.is_active() is False


# State-file persistence (FoodAssistant-60hl) --------------------------------

def _forget_in_memory_state():
    """Simulate a different worker process (or a restart): the module-level
    state is back at its import-time default, only the file remains."""
    audit._state.clear()
    audit._state["active"] = False
    audit._mtime = None


def test_session_is_shared_across_workers(tmp_path):
    audit.start("Fridge", [{"name": "Milk", "amount": 2}])
    audit.record_scan("Milk")
    assert (tmp_path / "audit_session.json").exists()
    _forget_in_memory_state()
    # A worker that never saw the start still sees the same session.
    assert audit.is_active() is True
    assert audit.get_location() == "Fridge"
    s = audit.status()
    assert s["counts"] == {"expected": 1, "seen": 1, "missing": 0, "unexpected": 0}


def test_scan_recorded_by_another_worker_lands_in_the_session(tmp_path):
    # Worker A starts the audit; worker B (fresh in-memory state) records a
    # scan; worker A's next status must include it.
    audit.start("Fridge", [{"name": "Milk"}, {"name": "Eggs"}])
    _forget_in_memory_state()
    assert audit.record_scan("Eggs")["status"] == "matched"
    _forget_in_memory_state()
    assert audit.status()["missing"] == ["Milk"]


def test_session_survives_module_reimport(tmp_path):
    audit.start("Pantry", [{"name": "Rice"}])
    audit.record_scan("Rice")
    # A fresh module load (a restarted app) re-reads the persisted session.
    importlib.reload(audit)
    assert audit.is_active() is True
    assert audit.get_location() == "Pantry"
    assert audit.status()["counts"]["seen"] == 1


def test_stop_clears_the_session_for_every_worker(tmp_path):
    audit.start("Fridge", [{"name": "Milk"}])
    audit.stop()
    _forget_in_memory_state()
    assert audit.is_active() is False


def test_corrupt_state_file_degrades_safely(tmp_path):
    audit.start("Fridge", [{"name": "Milk"}])
    (tmp_path / "audit_session.json").write_text("{not json")
    # A fresh worker facing only the corrupt file starts inactive, not dead.
    _forget_in_memory_state()
    assert audit.is_active() is False
    assert audit.status()["active"] is False


def test_corrupt_state_file_never_breaks_the_active_worker(tmp_path):
    audit.start("Fridge", [{"name": "Milk"}])
    (tmp_path / "audit_session.json").write_text("{not json")
    # A torn/corrupt file never breaks a call: the in-memory session carries
    # on, and the next successful write repairs the file for other workers.
    assert audit.is_active() is True
    assert audit.record_scan("Milk")["status"] == "matched"
    _forget_in_memory_state()
    assert audit.status()["counts"]["seen"] == 1


def test_wrong_shape_state_file_is_ignored(tmp_path):
    (tmp_path / "audit_session.json").write_text(json.dumps(["not", "a", "session"]))
    assert audit.is_active() is False


def test_unwritable_data_dir_degrades_to_in_memory(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "data_dir", "/nonexistent/nowhere", raising=False)
    audit._state.clear()
    audit._state["active"] = False
    audit._mtime = None
    # No file can be written or read, but the session still works process-locally.
    audit.start("Fridge", [{"name": "Milk"}])
    assert audit.record_scan("Milk")["status"] == "matched"
    assert audit.status()["counts"]["seen"] == 1


# Endpoints -----------------------------------------------------------------

_STOCK = [
    {"product_id": 1, "name": "Milk", "amount": 2, "product_amount": 2, "days_remaining": 5, "location_id": 10, "location_name": "Fridge", "storage_bucket": "fridge"},
    {"product_id": 2, "name": "Eggs", "amount": 12, "product_amount": 12, "days_remaining": 10, "location_id": 10, "location_name": "Fridge", "storage_bucket": "fridge"},
    {"product_id": 3, "name": "Rice", "amount": 1, "product_amount": 1, "days_remaining": 300, "location_id": 11, "location_name": "Pantry", "storage_bucket": "pantry"},
]


@pytest.fixture
def client(monkeypatch, tmp_path):
    cwd = os.getcwd()
    os.chdir(SERVICE)
    from app.config import settings
    monkeypatch.setattr(settings, "data_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(settings, "auth_password", "", raising=False)
    monkeypatch.setattr(settings, "auth_required", False, raising=False)
    monkeypatch.setattr(settings, "deployment_mode", "server", raising=False)
    monkeypatch.setattr(settings, "grocy_base_url", "http://grocy.test", raising=False)
    monkeypatch.setattr(settings, "grocy_api_key", "k", raising=False)
    monkeypatch.setattr(settings, "vision_provider", "gemini", raising=False)
    monkeypatch.setattr(settings, "gemini_api_key", "k", raising=False)

    from app.services.grocy import GrocyClient

    async def _stock(self):
        return list(_STOCK)

    async def _no_barcode(self, barcode):
        return None  # Grocy knows no barcode unless a test registers one

    monkeypatch.setattr(GrocyClient, "get_full_stock", _stock)
    monkeypatch.setattr(GrocyClient, "find_barcode", _no_barcode)

    from fastapi.testclient import TestClient
    from app.main import app
    try:
        yield TestClient(app)
    finally:
        os.chdir(cwd)


def test_locations_endpoint_lists_stocked_locations(client):
    data = client.get("/audit/locations").json()
    names = {l["name"]: l["item_count"] for l in data["locations"]}
    assert names == {"Fridge": 2, "Pantry": 1}


def test_start_status_scan_flow(client, monkeypatch):
    started = client.post("/audit/start", json={"location": "Fridge"}).json()
    assert started["location"] == "Fridge"
    assert started["counts"]["expected"] == 2

    # Scan by explicit name (matches Milk).
    r = client.post("/audit/scan", json={"name": "Milk"})
    assert r.json()["status"] == "matched"

    s = client.get("/audit/status").json()
    assert s["counts"]["seen"] == 1
    assert s["missing"] == ["Eggs"]


def test_scan_resolves_barcode_to_name(client, monkeypatch):
    client.post("/audit/start", json={"location": "Fridge"})
    from app.routers import audit as audit_router

    async def _lookup(barcode, db):
        from app.models.food import FoodItem
        return FoodItem(name="Eggs")

    monkeypatch.setattr(audit_router, "lookup_barcode", _lookup)
    r = client.post("/audit/scan", json={"barcode": "111"})
    assert r.json()["status"] == "matched"
    assert client.get("/audit/status").json()["missing"] == ["Milk"]


def test_scan_without_session_returns_status_not_error(client):
    r = client.post("/audit/scan", json={"name": "Milk"})
    assert r.status_code == 200
    assert r.json()["status"] == "no_session"


def test_stop_endpoint(client):
    client.post("/audit/start", json={"location": "Pantry"})
    client.post("/audit/scan", json={"name": "Rice"})
    final = client.post("/audit/stop").json()
    assert final["counts"]["seen"] == 1
    assert client.get("/audit/status").json()["active"] is False


def test_pending_scan_audit_mode_records_not_queues(client, monkeypatch):
    """In scanner-mode audit, /pending/scan records the scan against the audit
    session and never queues a pending row or writes to Grocy."""
    client.post("/audit/start", json={"location": "Fridge"})
    scanner_mode.set_mode("audit")

    from app.routers import pending as pending_router

    async def _lookup(barcode, db):
        from app.models.food import FoodItem
        return FoodItem(name="Milk")

    monkeypatch.setattr(pending_router, "lookup_barcode", _lookup)
    before = client.get("/pending/count").json()["count"]
    r = client.post("/pending/scan", json={"barcode": "222"})
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "audit"
    assert body["status"] == "matched"
    # No pending row was created (audit is read only).
    assert client.get("/pending/count").json()["count"] == before
    # And the audit session saw it.
    assert client.get("/audit/status").json()["counts"]["seen"] == 1


def test_pending_scan_audit_mode_auto_starts_all_areas(client, monkeypatch):
    """In audit mode with no session, a scan from Manage auto-starts a
    whole-pantry count (the full stock) and records the scan, instead of
    refusing it. This is what makes the Audit key work from the Manage page."""
    scanner_mode.set_mode("audit")
    from app.routers import pending as pending_router

    async def _lookup(barcode, db):
        from app.models.food import FoodItem
        return FoodItem(name="Milk")

    monkeypatch.setattr(pending_router, "lookup_barcode", _lookup)
    r = client.post("/pending/scan", json={"barcode": "333"})
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "audit"
    assert body["status"] == "matched"        # Milk is in the full stock
    s = client.get("/audit/status").json()
    assert s["active"] is True
    assert s["location"] == "All areas"
    assert s["counts"]["expected"] == 3       # every area, not one location
    assert s["counts"]["seen"] == 1


def test_start_all_areas_counts_full_stock(client):
    """No location (or the sentinel) audits the whole pantry: expected stock is
    every area, stored under the "All areas" label."""
    started = client.post("/audit/start", json={"location": "__all__"}).json()
    assert started["location"] == "All areas"
    assert started["counts"]["expected"] == 3
    client.post("/audit/stop")
    # An empty body means all areas too (the picker's default).
    started2 = client.post("/audit/start", json={}).json()
    assert started2["location"] == "All areas"
    assert started2["counts"]["expected"] == 3


# POST /audit/apply (FoodAssistant-d5s0) --------------------------------------


def _fake_inventory(monkeypatch, fail_ids=(), changed_ids=(), scopes=None):
    """Fake GrocyClient.correct_stock_amount: records calls, fails for
    fail_ids, and refuses changed_ids the way a row that moved is refused.
    ``scopes`` collects (product_id, location_id, expected_amount)."""
    from app.services.grocy import GrocyClient, GrocyError
    calls: list[tuple] = []

    async def _set(self, product_id, new_amount, location_id=None,
                   best_before_date=None, expected_amount=None):
        if product_id in fail_ids:
            raise GrocyError("Grocy said no")
        if product_id in changed_ids:
            raise GrocyError("This row changed", kind="changed")
        calls.append((product_id, new_amount))
        if scopes is not None:
            scopes.append((product_id, location_id, expected_amount))
        return {"ok": True}

    async def _never(self, *a, **k):
        raise AssertionError("an audit never sets a product-wide total")

    monkeypatch.setattr(GrocyClient, "correct_stock_amount", _set)
    monkeypatch.setattr(GrocyClient, "set_stock_amount", _never)
    return calls


def test_apply_writes_the_audited_place_and_what_it_held(client, monkeypatch):
    """A row read from one place is corrected in that place, against the
    amount the audit read there, so stock elsewhere is never rewritten."""
    scopes: list = []
    _fake_inventory(monkeypatch, scopes=scopes)
    client.post("/audit/start", json={"location": "Fridge"})
    client.post("/audit/scan", json={"name": "Milk"})
    client.post("/audit/apply")
    assert scopes == [(1, 10, 2.0)]


def test_apply_refuses_a_row_that_changed_during_the_count(client, monkeypatch):
    """Someone used a carton while the fridge was being counted: nothing is
    written, the row shows what Grocy holds now, and the scan is kept."""
    from app.services.grocy import GrocyClient
    calls = _fake_inventory(monkeypatch, changed_ids={1})
    client.post("/audit/start", json={"location": "Fridge"})
    client.post("/audit/scan", json={"name": "Milk"})

    async def _now(self):
        return [dict(_STOCK[0], amount=5, product_amount=5), *_STOCK[1:]]
    monkeypatch.setattr(GrocyClient, "get_full_stock", _now)

    body = client.post("/audit/apply").json()
    assert calls == [] and body["applied"] == []
    assert body["summary"] == "0 corrected, 1 failed"
    assert "it now holds 5, not 2" in body["failed"][0]["error"]
    milk = [e for e in client.get("/audit/status").json()["expected"]
            if e["name"] == "Milk"][0]
    assert milk["amount"] == 5 and milk["scanned_count"] == 1


def test_apply_corrects_only_counted_items(client, monkeypatch):
    """Milk was counted (1 seen vs 2 expected) so it is corrected; Eggs was
    never scanned so it is never touched, and never zeroed."""
    calls = _fake_inventory(monkeypatch)
    client.post("/audit/start", json={"location": "Fridge"})
    client.post("/audit/scan", json={"name": "Milk"})
    r = client.post("/audit/apply")
    assert r.status_code == 200
    body = r.json()
    assert body["summary"] == "1 corrected"
    assert body["failed"] == []
    assert body["applied"] == [{"name": "Milk", "amount": 1.0, "was": 2.0}]
    assert calls == [(1, 1.0)]  # only Milk; Eggs (pid 2) was never written


def test_apply_folds_result_back_so_a_rerun_is_a_noop(client, monkeypatch):
    calls = _fake_inventory(monkeypatch)
    client.post("/audit/start", json={"location": "Fridge"})
    client.post("/audit/scan", json={"name": "Milk"})
    client.post("/audit/apply")
    # The session snapshot now matches Grocy, so the page stops offering the
    # correction and a second Apply writes nothing.
    s = client.get("/audit/status").json()
    milk = [e for e in s["expected"] if e["name"] == "Milk"][0]
    assert milk["amount"] == 1.0
    r2 = client.post("/audit/apply")
    assert r2.json()["summary"] == "Nothing to correct."
    assert calls == [(1, 1.0)]


def test_apply_partial_failure_is_reported_not_fatal(client, monkeypatch):
    """One product failing does not stop the rest: the others still apply and
    the response says which succeeded and which failed."""
    calls = _fake_inventory(monkeypatch, fail_ids={2})
    client.post("/audit/start", json={"location": "Fridge"})
    client.post("/audit/scan", json={"name": "Milk"})   # 1 vs 2: correct to 1
    client.post("/audit/scan", json={"name": "Eggs"})   # 1 vs 12: fails
    r = client.post("/audit/apply")
    body = r.json()
    assert body["summary"] == "1 corrected, 1 failed"
    assert [a["name"] for a in body["applied"]] == ["Milk"]
    assert [f["name"] for f in body["failed"]] == ["Eggs"]
    assert "Grocy said no" in body["failed"][0]["error"]
    assert calls == [(1, 1.0)]
    # Only the applied item folds back; the failed one stays discrepant so a
    # retry offers exactly it again.
    s = client.get("/audit/status").json()
    by_name = {e["name"]: e for e in s["expected"]}
    assert by_name["Milk"]["amount"] == 1.0
    assert by_name["Eggs"]["amount"] == 12


def test_apply_without_a_session_is_a_400(client, monkeypatch):
    calls = _fake_inventory(monkeypatch)
    r = client.post("/audit/apply")
    assert r.status_code == 400
    assert calls == []


def test_apply_with_nothing_counted_writes_nothing(client, monkeypatch):
    """A session where every scan matches (and the rest is merely unseen) has
    nothing to correct: no write happens at all."""
    calls = _fake_inventory(monkeypatch)
    client.post("/audit/start", json={"location": "Fridge"})
    client.post("/audit/scan", json={"name": "Milk"})
    client.post("/audit/scan", json={"name": "Milk"})   # count 2 == expected 2
    r = client.post("/audit/apply")
    assert r.json() == {"applied": [], "failed": [], "summary": "Nothing to correct."}
    assert calls == []


# Satellite forwarding: /audit/apply must reach the main server ---------------


class _FwdRecorder:
    """Stands in for audit._fwd_client: records every forwarded request and
    answers like a main server that just applied two corrections."""

    def __init__(self):
        self.calls: list[dict] = []

    async def request(self, method, url, headers=None, params=None, content=None):
        import httpx
        self.calls.append({
            "method": method, "url": url,
            "api_key": (headers or {}).get("X-API-Key", ""),
        })
        return httpx.Response(200, json={"applied": [], "failed": [],
                                         "summary": "2 corrected",
                                         "from": "main-server"})


@pytest.fixture
def sat_client(monkeypatch, tmp_path):
    cwd = os.getcwd()
    os.chdir(SERVICE)
    from app.config import settings
    monkeypatch.setattr(settings, "data_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(settings, "auth_password", "", raising=False)
    monkeypatch.setattr(settings, "auth_required", False, raising=False)
    monkeypatch.setattr(settings, "deployment_mode", "pi_remote", raising=False)
    monkeypatch.setattr(settings, "remote_server_url", "http://main.server:9284", raising=False)
    monkeypatch.setattr(settings, "upstream_api_key", "sat-key", raising=False)
    from app.routers import audit as audit_router
    recorder = _FwdRecorder()
    monkeypatch.setattr(audit_router, "_fwd_client", recorder)
    from fastapi.testclient import TestClient
    from app.main import app
    try:
        # The caller here is the device's own screen, on the loopback address.
        # With no password set, forwarding is closed to anything else on the
        # network (see test_no_password_gate.py).
        yield TestClient(app, client=("127.0.0.1", 50000)), recorder
    finally:
        os.chdir(cwd)


def test_satellite_forwards_apply_to_the_main_server(sat_client):
    """On a pi_remote, Apply corrections must land on the main server (the
    inventory owner), exactly like every other /audit call: same URL shape,
    same upstream key, the server's answer returned verbatim."""
    client, recorder = sat_client
    r = client.post("/audit/apply")
    assert [c["url"] for c in recorder.calls] == ["http://main.server:9284/audit/apply"]
    assert recorder.calls[0]["method"] == "POST"
    assert recorder.calls[0]["api_key"] == "sat-key"
    assert r.status_code == 200
    assert r.json()["summary"] == "2 corrected"
    assert r.json()["from"] == "main-server"


# --- Products kept in several locations (#73) --------------------------------

def test_all_areas_audit_merges_a_product_split_across_locations():
    audit.start(audit.ALL_AREAS_LABEL, [
        {"name": "Cool Blue", "amount": 4.0, "product_amount": 7.0, "product_id": 7},
        {"name": "Cool Blue", "amount": 3.0, "product_amount": 7.0, "product_id": 7},
    ])
    exp = audit.status()["expected"]
    assert len(exp) == 1 and exp[0]["amount"] == 7.0


def test_location_correction_keeps_stock_held_elsewhere():
    """Counting 2 in the basement (expected 4 of a 7 total) leaves the
    kitchen's 3 alone: the basement is set to 2, a product total of 5."""
    [c] = audit.build_corrections([
        {"name": "Cool Blue", "amount": 4.0, "product_amount": 7.0,
         "product_id": 7, "location_ids": [3], "seen": True, "scanned_count": 2},
    ])
    assert c["counted"] == 2.0 and c["set_to"] == 5.0
    assert (c["location_id"], c["new_amount"], c["expected_amount"]) == (3, 2.0, 4.0)


def test_correction_spanning_places_is_product_wide_and_checked():
    """A row merged from several places cannot be written to one of them:
    it is corrected product-wide against the product's total at the start."""
    [c] = audit.build_corrections([
        {"name": "Cool Blue", "amount": 7.0, "product_amount": 7.0,
         "product_id": 7, "location_ids": [3, 4], "seen": True, "scanned_count": 6},
    ])
    assert (c["location_id"], c["new_amount"], c["expected_amount"]) == (None, 6.0, 7.0)


# A barcode Grocy knows counts as that product ------------------------------


def _grocy_barcodes(monkeypatch, table):
    """Register barcodes in the fake Grocy: code -> find_barcode's answer.
    A value that is an exception is raised, as an unreachable Grocy would."""
    from app.services.grocy import GrocyClient

    async def _find(self, barcode):
        hit = table.get(barcode)
        if isinstance(hit, Exception):
            raise hit
        return dict(hit) if hit else None

    monkeypatch.setattr(GrocyClient, "find_barcode", _find)


def _outside_lookup(monkeypatch, name=None):
    """The Open Food Facts side of both scan routes: answers ``name``, or
    fails the test when it must not be asked at all."""
    from app.routers import audit as audit_router
    from app.routers import pending as pending_router

    async def _lookup(barcode, db):
        if name is None:
            raise AssertionError("Grocy knew this barcode; nothing else is asked")
        from app.models.food import FoodItem
        return FoodItem(name=name)

    monkeypatch.setattr(audit_router, "lookup_barcode", _lookup)
    monkeypatch.setattr(pending_router, "lookup_barcode", _lookup)


def _scan(client, route, barcode):
    if route == "pending":
        scanner_mode.set_mode("audit")
        return client.post("/pending/scan", json={"barcode": barcode})
    return client.post("/audit/scan", json={"barcode": barcode})


@pytest.mark.parametrize("route", ["audit", "pending"])
def test_a_barcode_grocy_knows_counts_as_the_grocy_product(client, monkeypatch, route):
    # Open Food Facts would call it something the expected list does not
    # hold, which used to leave Milk "not seen" and add an "unexpected" row.
    _grocy_barcodes(monkeypatch, {"111": {"product_id": 1, "name": "Milk",
                                          "amount": 1.0, "factor": 1.0}})
    _outside_lookup(monkeypatch, None)
    client.post("/audit/start", json={"location": "Fridge"})
    r = _scan(client, route, "111")
    assert r.status_code == 200 and r.json()["status"] == "matched", r.text
    s = client.get("/audit/status").json()
    assert s["missing"] == ["Eggs"] and s["unexpected"] == []


@pytest.mark.parametrize("route", ["audit", "pending"])
def test_a_product_renamed_during_the_audit_still_lands_on_its_row(client, monkeypatch, route):
    _grocy_barcodes(monkeypatch, {"111": {"product_id": 1, "name": "Whole Milk 1 gal",
                                          "amount": 1.0, "factor": 1.0}})
    _outside_lookup(monkeypatch, None)
    client.post("/audit/start", json={"location": "Fridge"})
    body = _scan(client, route, "111").json()
    assert body["status"] == "matched" and body["name"] == "Milk"
    s = client.get("/audit/status").json()
    assert s["missing"] == ["Eggs"] and s["unexpected"] == []


@pytest.mark.parametrize("route", ["audit", "pending"])
@pytest.mark.parametrize("grocy_says", [None, RuntimeError("Grocy is down")])
def test_a_barcode_grocy_does_not_know_falls_back_to_the_lookup(
        client, monkeypatch, route, grocy_says):
    _grocy_barcodes(monkeypatch, {"111": grocy_says})
    _outside_lookup(monkeypatch, "Eggs")
    client.post("/audit/start", json={"location": "Fridge"})
    assert _scan(client, route, "111").json()["status"] == "matched"
    assert client.get("/audit/status").json()["missing"] == ["Milk"]


@pytest.mark.parametrize("route", ["audit", "pending"])
@pytest.mark.parametrize("amount, factor", [(12.0, 1.0), (1.0, 12.0)])
def test_a_pack_barcode_counts_what_the_pack_holds(client, monkeypatch, route,
                                                    amount, factor):
    # A dozen-egg barcode: Grocy holds 12, one scan counts 12, nothing to fix.
    _grocy_barcodes(monkeypatch, {"777": {"product_id": 2, "name": "Eggs",
                                          "amount": amount, "factor": factor}})
    _outside_lookup(monkeypatch, None)
    calls = _fake_inventory(monkeypatch)
    client.post("/audit/start", json={"location": "Fridge"})
    assert _scan(client, route, "777").json()["count"] == 12
    eggs = next(e for e in client.get("/audit/status").json()["expected"]
                if e["name"] == "Eggs")
    assert eggs["scanned_count"] == 12
    assert client.post("/audit/apply").json()["summary"] == "Nothing to correct."
    assert calls == []
    # A second carton is a real difference: 24 counted against 12 held.
    _scan(client, route, "777")
    assert client.post("/audit/apply").json()["summary"] == "1 corrected"
    assert calls == [(2, 24.0)]


def test_a_scan_without_a_barcode_amount_still_counts_one():
    audit.start("Fridge", [{"name": "Milk", "amount": 2, "product_id": 1}])
    assert audit.record_scan("Milk", "111")["count"] == 1
    assert audit.record_scan("Milk", "111", 1, None)["count"] == 2
    assert audit.record_scan("Milk", "111", 1, 0)["count"] == 3
    assert audit.record_scan("Milk", "111", 1, 6.0)["count"] == 9
    assert audit.status()["expected"][0]["scanned_count"] == 9


# Races ---------------------------------------------------------------------


@pytest.mark.parametrize("route", ["audit", "pending"])
def test_a_stop_before_the_scan_is_counted_is_answered_not_a_500(client, monkeypatch, route):
    real_record = audit.record_scan

    def _stopped_first(*args, **kwargs):
        audit.stop()  # the audit ends after the route saw it open
        return real_record(*args, **kwargs)

    _outside_lookup(monkeypatch, "Milk")
    client.post("/audit/start", json={"location": "Fridge"})
    monkeypatch.setattr(audit, "record_scan", _stopped_first)
    r = _scan(client, route, "111")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "no_session"
    assert r.json()["error"]


def _slow_stock(monkeypatch, starts):
    """A stock read that gives way to other requests, and a count of how
    many sessions were started."""
    import asyncio
    from app.services.grocy import GrocyClient

    async def _stock(self):
        await asyncio.sleep(0.05)
        return list(_STOCK)

    real_start = audit.start

    def _start(location, expected=None):
        starts.append(location)
        return real_start(location, expected)

    monkeypatch.setattr(GrocyClient, "get_full_stock", _stock)
    monkeypatch.setattr(audit, "start", _start)


def test_two_scans_arriving_together_open_one_session(monkeypatch):
    import asyncio
    from app.routers import pending as pending_router
    starts: list = []
    _slow_stock(monkeypatch, starts)

    async def _both():
        return await asyncio.gather(
            pending_router._audit_scan("audit", "1", "Milk", None, None),
            pending_router._audit_scan("audit", "2", "Eggs", None, None))

    asyncio.run(_both())
    assert starts == ["All areas"]
    # Neither scan was wiped by a second start.
    assert audit.status()["counts"]["seen"] == 2


def test_a_scan_during_a_start_from_the_page_joins_that_session(monkeypatch):
    import asyncio
    from app.routers import audit as audit_router
    from app.routers import pending as pending_router
    starts: list = []
    _slow_stock(monkeypatch, starts)

    async def _both():
        started = asyncio.ensure_future(audit_router.audit_start(
            audit_router.StartRequest(location="Fridge"), None))
        await asyncio.sleep(0)  # the start is reading the stock now
        scanned = await pending_router._audit_scan("audit", "1", "Milk", None, None)
        await started
        return scanned

    scanned = asyncio.run(_both())
    assert starts == ["Fridge"]
    assert scanned["status"] == "matched" and scanned["location"] == "Fridge"
    assert audit.status()["counts"]["seen"] == 1


def test_status_waits_for_a_scan_being_recorded():
    import threading
    from app.services.state_lock import state_write_lock
    audit.start("Fridge", [{"name": "Milk", "amount": 2}])
    out: list = []
    reader = threading.Thread(target=lambda: out.append(audit.status()))
    with state_write_lock(audit._state_file()):
        reader.start()
        reader.join(0.2)
        assert reader.is_alive() and not out  # held off while a write is on
    reader.join(5)
    assert out and out[0]["active"] is True
