"""Set a row's amount from the Inventory page's Edit window (discussion #171).

A receipt can book a pack of eight chicken thighs as one, and 500 g of butter
can only go down a gram at a time with Use one. The Edit window's Amount box
sets what one row holds. The difference is booked as an inventory correction,
never as a consume, so the run-out forecast and the waste figures do not count
a fixed count as eaten, and only the row's own place and date are touched.
"""
from __future__ import annotations

import asyncio
import os
import re
import sys
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1] / "service"
sys.path.insert(0, str(SERVICE))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.config import settings  # noqa: E402
from app.services import grocy as grocy_svc  # noqa: E402
from app.services.grocy import (  # noqa: E402
    INVENTORY_CORRECTION, GrocyClient, GrocyError, stock_in_scope,
)
from test_grocy_best_by_groups import CELLAR, FakeGrocy471  # noqa: E402
from test_grocy_stock_edits import FREEZER, FRIDGE, _d  # noqa: E402
from page_scripts import with_page_scripts  # noqa: E402


class FakeGrocyCorrections(FakeGrocy471):
    """FakeGrocy471 plus Grocy's add, and the consume route's way of reading
    the transaction type: it checks that ``transaction_type`` is there but
    takes the value from ``transactiontype`` (StockApiController.php)."""

    def _answer(self, method, path, body):
        m = re.fullmatch(r"/stock/products/(\d+)/add", path)
        if m and method == "POST":
            row = self.add(body["amount"], body.get("best_before_date"),
                           body.get("location_id") or self.product["location_id"])
            kind = body.get("transaction_type") or "purchase"
            self._book("add", row, body["amount"], kind)
            return 200, [dict(r) for r in self.log if r["transaction_id"] == "add"]
        return super()._answer(method, path, body)

    def _book(self, tid, row, amount, kind, **changes):
        if kind == "consume" and self._consume_type:
            kind = self._consume_type
        super()._book(tid, row, amount, kind, **changes)

    def _consume(self, product_id, body):
        self._consume_type = (body.get("transactiontype")
                              if "transaction_type" in body else None)
        try:
            return super()._consume(product_id, body)
        finally:
            self._consume_type = None

    _consume_type = None


@pytest.fixture
def grocy(monkeypatch):
    fake = FakeGrocyCorrections()
    monkeypatch.setattr(settings, "deployment_mode", "server", raising=False)
    monkeypatch.setattr(settings, "grocy_base_url", "http://grocy.test", raising=False)
    monkeypatch.setattr(settings, "grocy_api_key", "test-key", raising=False)
    monkeypatch.setattr(grocy_svc, "_client", fake)
    return fake


def _run(coro):
    return asyncio.run(coro)


def _kinds(fake):
    return {r["transaction_type"] for r in fake.log}


# --- Which stock a row stands for -----------------------------------------------

def test_a_rows_scope_is_its_date_its_place_or_the_whole_product():
    entries = [
        {"id": 1, "amount": 2, "location_id": FRIDGE, "best_before_date": _d(3)},
        {"id": 2, "amount": 1, "location_id": FRIDGE, "best_before_date": None},
        {"id": 3, "amount": 4, "location_id": FREEZER, "best_before_date": _d(90)},
        {"id": 4, "amount": 1e-17, "location_id": FRIDGE, "best_before_date": _d(3)},
    ]
    ids = lambda rows: [r["id"] for r in rows]  # noqa: E731
    assert ids(stock_in_scope(entries, FRIDGE, _d(3))) == [1]
    assert ids(stock_in_scope(entries, FRIDGE, "none")) == [2]
    assert ids(stock_in_scope(entries, FRIDGE)) == [1, 2]
    assert ids(stock_in_scope(entries)) == [1, 2, 3]


# --- More than the row holds ----------------------------------------------------

def test_a_pack_of_eight_booked_as_one_becomes_eight(grocy):
    grocy.add(1, _d(4), FRIDGE)
    result = _run(GrocyClient().correct_stock_amount(1, 8, location_id=FRIDGE,
                                                     expected_amount=1))
    assert result == {"product_id": 1, "before": 1, "after": 8.0}
    [added] = grocy.sent("POST", "/add")
    assert added == {"amount": 7.0, "transaction_type": INVENTORY_CORRECTION,
                     "best_before_date": _d(4), "location_id": FRIDGE}
    assert grocy.total() == 8
    assert _kinds(grocy) == {INVENTORY_CORRECTION}


def test_more_lands_in_the_rows_own_place_on_the_rows_own_date(grocy):
    grocy.add(3, _d(10), FRIDGE)
    grocy.add(1, _d(40), CELLAR)
    _run(GrocyClient().correct_stock_amount(1, 2, location_id=CELLAR))
    assert grocy.at(CELLAR) == [(_d(40), 1), (_d(40), 1)]
    assert grocy.at(FRIDGE) == [(_d(10), 3)]


def test_more_on_undated_stock_leaves_the_date_to_grocy(grocy):
    # Grocy cannot add undated stock: an add without a date gets the
    # product's default best-by date, as a purchase does.
    grocy.add(1, None, CELLAR)
    _run(GrocyClient().correct_stock_amount(1, 2, location_id=CELLAR,
                                            best_before_date="none"))
    [added] = grocy.sent("POST", "/add")
    assert "best_before_date" not in added
    assert added["location_id"] == CELLAR


# --- Less than the row holds ----------------------------------------------------

def test_butter_goes_from_500_g_to_250_g_in_one_correction(grocy):
    grocy.add(500, _d(30), FRIDGE)
    result = _run(GrocyClient().correct_stock_amount(1, 250, expected_amount=500))
    assert result["after"] == 250
    [taken] = grocy.sent("POST", "/consume")
    assert taken["amount"] == 250
    # Grocy's consume route needs both spellings to book the type.
    assert taken["transaction_type"] == taken["transactiontype"] == INVENTORY_CORRECTION
    assert grocy.total() == 250
    assert _kinds(grocy) == {INVENTORY_CORRECTION}


def test_less_on_a_place_row_leaves_the_other_places_alone(grocy):
    grocy.add(2, _d(3), FREEZER)
    grocy.add(5, _d(20), FRIDGE)
    _run(GrocyClient().correct_stock_amount(1, 1, location_id=FRIDGE))
    assert grocy.at(FRIDGE) == [(_d(20), 1)]
    assert grocy.at(FREEZER) == [(_d(3), 2)]


def test_less_on_a_date_row_takes_only_that_dates_stock(grocy):
    grocy.add(2, _d(3), FRIDGE)
    grocy.add(4, _d(30), FRIDGE)
    result = _run(GrocyClient().correct_stock_amount(
        1, 1, location_id=FRIDGE, best_before_date=_d(30), expected_amount=4))
    assert result["after"] == 1 and result["complete"] is True
    assert grocy.at(FRIDGE) == [(_d(3), 2), (_d(30), 1)]
    assert _kinds(grocy) == {INVENTORY_CORRECTION}


def test_zero_takes_the_whole_row(grocy):
    grocy.add(3, _d(5), FRIDGE)
    _run(GrocyClient().correct_stock_amount(1, 0, location_id=FRIDGE))
    assert grocy.total() == 0


# --- Nothing is written ---------------------------------------------------------

def test_the_same_amount_writes_nothing(grocy):
    grocy.add(3, _d(5), FRIDGE)
    _run(GrocyClient().correct_stock_amount(1, 3, location_id=FRIDGE))
    assert grocy.writes() == []


def test_a_row_changed_since_the_page_loaded_writes_nothing(grocy):
    grocy.add(3, _d(5), FRIDGE)
    with pytest.raises(GrocyError) as caught:
        _run(GrocyClient().correct_stock_amount(1, 8, location_id=FRIDGE,
                                                expected_amount=1))
    assert caught.value.kind == "changed"
    assert "now holds 3" in str(caught.value)
    assert grocy.writes() == []


def test_a_product_weighed_with_its_container_is_refused(grocy):
    grocy.product["enable_tare_weight_handling"] = 1
    grocy.add(800, _d(5), FRIDGE)
    with pytest.raises(GrocyError) as caught:
        _run(GrocyClient().correct_stock_amount(1, 500))
    assert caught.value.kind == "group"
    assert grocy.writes() == []


def test_a_plain_consume_still_sends_no_type():
    assert grocy_svc._consume_type_fields("consume") == {}


# --- The route and the page -----------------------------------------------------

@pytest.fixture
def client(monkeypatch, tmp_path):
    cwd = os.getcwd()
    os.chdir(SERVICE)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(settings, "auth_required", False, raising=False)
    monkeypatch.setattr(settings, "grocy_base_url", "http://grocy.test", raising=False)
    monkeypatch.setattr(settings, "grocy_api_key", "test-key", raising=False)
    from fastapi.testclient import TestClient
    from app.main import app
    try:
        yield TestClient(app)
    finally:
        os.chdir(cwd)


def test_the_route_passes_the_row_and_maps_refusals(client, monkeypatch):
    seen = {}

    async def fake(self, product_id, new_amount, **kwargs):
        seen.update(kwargs, product_id=product_id, amount=new_amount)
        if new_amount == 99:
            raise GrocyError("This row changed", kind="changed")
        return {"product_id": product_id, "before": 1, "after": new_amount}

    monkeypatch.setattr(GrocyClient, "correct_stock_amount", fake)
    r = client.post("/inventory/amount/7", json={
        "amount": 8, "location_id": 2, "best_before_date": "none", "expected_amount": 1})
    assert r.status_code == 200
    assert seen == {"product_id": 7, "amount": 8, "location_id": 2,
                    "best_before_date": "none", "expected_amount": 1}
    assert client.post("/inventory/amount/7", json={"amount": 99}).status_code == 409
    assert client.post("/inventory/amount/7", json={"amount": -1}).status_code == 422
    # A date means nothing without the row's place.
    assert client.post("/inventory/amount/7", json={
        "amount": 1, "best_before_date": "2026-12-01"}).status_code == 422


def test_the_edit_window_offers_the_amount(client):
    from unittest.mock import patch
    with patch.object(type(settings), "is_configured", lambda self: True):
        r = client.get("/ui/inventory")
    assert r.status_code == 200
    html = with_page_scripts(r.text)
    assert 'id="editAmount"' in html
    assert "inventory/amount/${target.productId}" in html
    # The amount goes first, while the row still has its own place and date.
    assert html.index("inventory/amount/${target.productId}") \
        < html.index("inventory/edit/${target.productId}")
