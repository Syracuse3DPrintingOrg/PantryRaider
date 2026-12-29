"""Opened tracking on the Inventory page (FoodAssistant-oyef).

Covers the pure opened-amount merge map, the /inventory/open endpoint, the
dashboard rows carrying amount_opened, and the page markup (the one-tap
Opened action and the Opened badge logic living in the page script).
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

SERVICE = Path(__file__).resolve().parents[1] / "service"
sys.path.insert(0, str(SERVICE))

from app.config import settings  # noqa: E402
from app.services.grocy import GrocyClient, GrocyError, opened_amounts  # noqa: E402
from page_scripts import with_page_scripts  # noqa: E402


# --- Pure merge map -----------------------------------------------------------

def test_opened_amounts_maps_only_positive_opened_stock():
    stock = [
        {"product_id": 1, "amount": 3.0, "amount_opened": 1.0},
        {"product_id": 2, "amount": 2.0, "amount_opened": 0},
        {"product_id": 3, "amount": 1.0},                       # field absent
        {"product_id": 4, "amount": 2.0, "amount_opened": "2"},  # string shape
        {"product_id": None, "amount_opened": 5.0},              # no id: dropped
        {"product_id": 5, "amount_opened": "nonsense"},          # unreadable: dropped
    ]
    assert opened_amounts(stock) == {1: 1.0, 4: 2.0}


def test_opened_amounts_handles_empty_input():
    assert opened_amounts([]) == {}
    assert opened_amounts(None) == {}


# --- Endpoints ----------------------------------------------------------------

@pytest.fixture
def client(monkeypatch, tmp_path):
    cwd = os.getcwd()
    os.chdir(SERVICE)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(settings, "auth_required", False, raising=False)
    # An install with no inventory backend is "not set up", and the setup
    # redirect middleware answers every request with the wizard page, so the
    # endpoint under test never runs. Grocy itself is faked per test.
    monkeypatch.setattr(settings, "grocy_base_url", "http://grocy.test", raising=False)
    monkeypatch.setattr(settings, "grocy_api_key", "test-key", raising=False)
    from fastapi.testclient import TestClient
    from app.main import app
    try:
        yield TestClient(app)
    finally:
        os.chdir(cwd)


def test_open_endpoint_marks_one_unit_opened(client):
    seen = {}

    async def fake_open(self, product_id, amount=1.0):
        seen["args"] = (product_id, amount)
        return {"transaction_id": "abc"}

    with patch.object(GrocyClient, "open_stock", fake_open):
        r = client.post("/inventory/open/42")
    assert r.status_code == 200
    assert r.json() == {"transaction_id": "abc"}
    assert seen["args"] == (42, 1.0)


def test_open_endpoint_surfaces_grocy_errors(client):
    async def fake_open(self, product_id, amount=1.0):
        raise GrocyError("Grocy 400 on /stock/products/42/open: no stock", kind="http")

    with patch.object(GrocyClient, "open_stock", fake_open):
        r = client.post("/inventory/open/42")
    assert r.status_code == 400
    assert "no stock" in r.json()["detail"]


# --- The dashboard read (FoodAssistant-ydj2a) ---------------------------------

_STOCK_ROWS = [
    {"product_id": 1, "amount": 3.0, "amount_opened": 1.0,
     "product": {"name": "Milk"}},
    {"product_id": 2, "amount": 6.0, "product": {"name": "Eggs"}},
]


def _fake_grocy_reads():
    """Patches for the four reads get_full_stock makes, recording the paths it
    asked for and the highest number that were ever in flight at once."""
    calls: list[str] = []
    inflight = {"now": 0, "max": 0}

    async def _tracked(path, payload):
        calls.append(path)
        inflight["now"] += 1
        inflight["max"] = max(inflight["max"], inflight["now"])
        await asyncio.sleep(0)   # yield, so a sequential caller cannot overlap
        inflight["now"] -= 1
        return payload

    async def fake_get(self, path):
        return await _tracked(path, _STOCK_ROWS if path == "/stock" else [])

    async def fake_cached(self, path):
        return await _tracked(path, [])

    return calls, inflight, fake_get, fake_cached


def test_full_stock_merges_amount_opened_from_the_payload_it_already_read():
    calls, _, fake_get, fake_cached = _fake_grocy_reads()
    with patch.object(GrocyClient, "_get", fake_get), \
         patch.object(GrocyClient, "_cached_list", fake_cached):
        rows = asyncio.run(GrocyClient().get_full_stock())
    by_name = {r["name"]: r for r in rows}
    assert by_name["Milk"]["amount_opened"] == 1.0
    assert by_name["Eggs"]["amount_opened"] == 0.0
    # One /stock read, not two: the badge no longer costs a second fetch.
    assert calls.count("/stock") == 1


def test_full_stock_reads_run_concurrently():
    calls, inflight, fake_get, fake_cached = _fake_grocy_reads()
    with patch.object(GrocyClient, "_get", fake_get), \
         patch.object(GrocyClient, "_cached_list", fake_cached):
        asyncio.run(GrocyClient().get_full_stock())
    assert sorted(calls) == ["/objects/locations", "/objects/product_groups",
                             "/objects/quantity_unit_conversions",
                             "/objects/quantity_units", "/objects/stock", "/stock"]
    assert inflight["max"] == 6   # sequential awaits would never exceed 1


def test_full_stock_still_raises_the_grocy_error():
    """One failed read must reach the router, which renders the outage banner."""
    async def broken(self, path):
        raise GrocyError("Grocy is not reachable. Inventory will return when it is.")

    with patch.object(GrocyClient, "_get", broken), \
         patch.object(GrocyClient, "_cached_list", broken):
        with pytest.raises(GrocyError):
            asyncio.run(GrocyClient().get_full_stock())


def test_dashboard_rows_carry_amount_opened(client):
    async def fake_full_stock(self):
        return [
            {"product_id": 1, "name": "Milk", "amount": 3.0, "days_remaining": 2,
             "storage_bucket": "other", "amount_opened": 1.0},
            {"product_id": 2, "name": "Eggs", "amount": 6.0, "days_remaining": 5,
             "storage_bucket": "other", "amount_opened": 0.0},
        ]

    with patch.object(GrocyClient, "get_full_stock", fake_full_stock):
        r = client.get("/inventory/dashboard")
    assert r.status_code == 200
    rows = {i["name"]: i for i in r.json()["other"]}
    assert rows["Milk"]["amount_opened"] == 1.0
    assert rows["Eggs"]["amount_opened"] == 0.0


# --- The page -----------------------------------------------------------------

def test_inventory_page_ships_the_opened_action_and_badge(client):
    with patch.object(type(settings), "is_configured", lambda self: True):
        r = client.get("/ui/inventory")
    assert r.status_code == 200
    # The rows render client-side, so the page script must carry the one-tap
    # Opened action, the badge, and the zero-stock and nothing-open gates.
    page = with_page_scripts(r.text)
    assert "markOpened(" in page
    assert "badge-opened" in page
    assert "item.amount_opened > 0" in page
    assert "item.amount > 0" in page


# --- Stock split across locations (#73) --------------------------------------

def test_full_stock_splits_a_product_across_its_locations():
    """One product in two Grocy locations shows each location's own amount,
    not the product total under its default location."""
    stock = [{"product_id": 7, "amount": 7.0, "location_id": 1,
              "best_before_date": "2999-12-31",
              "product": {"name": "Cool Blue", "location_id": 1}}]
    rows = [
        {"product_id": 7, "amount": 4, "location_id": 1, "open": 0,
         "best_before_date": "2999-12-31"},
        {"product_id": 7, "amount": 3, "location_id": 2, "open": 1,
         "best_before_date": "2999-12-30"},
    ]
    locations = [{"id": 1, "name": "Basement Fridge"},
                 {"id": 2, "name": "Kitchen Fridge"}]

    async def fake_get(self, path):
        return {"/stock": stock, "/objects/stock": rows}.get(path, [])

    async def fake_cached(self, path):
        return locations if path == "/objects/locations" else []

    with patch.object(GrocyClient, "_get", fake_get), \
         patch.object(GrocyClient, "_cached_list", fake_cached):
        out = asyncio.run(GrocyClient().get_full_stock())
    by_loc = {r["location_name"]: r for r in out}
    assert by_loc["Basement Fridge"]["amount"] == 4.0
    assert by_loc["Kitchen Fridge"]["amount"] == 3.0
    assert by_loc["Kitchen Fridge"]["amount_opened"] == 3.0
    assert by_loc["Basement Fridge"]["amount_opened"] == 0.0
    assert by_loc["Kitchen Fridge"]["best_before_date"] == "2999-12-30"
    assert {r["product_amount"] for r in out} == {7.0}


def test_consume_sends_the_rows_location_to_grocy():
    sent = {}

    async def fake_post(self, path, body):
        sent[path] = body
        return {}

    with patch.object(GrocyClient, "_post", fake_post):
        asyncio.run(GrocyClient().consume_stock(7, 3, location_id=2))
        asyncio.run(GrocyClient().consume_stock(8, 1))
    assert sent["/stock/products/7/consume"]["location_id"] == 2
    assert "location_id" not in sent["/stock/products/8/consume"]
