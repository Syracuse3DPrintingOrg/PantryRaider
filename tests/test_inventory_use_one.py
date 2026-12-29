"""Use one unit from the Inventory page.

The row's Use one button posts /inventory/consume/{id}?amount=1, next to the
Mark one opened button, so one item can leave stock without scanning it while
the ✓ button still consumes the whole amount.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

SERVICE = Path(__file__).resolve().parents[1] / "service"
sys.path.insert(0, str(SERVICE))

from app.config import settings  # noqa: E402
from app.services.grocy import GrocyClient, GrocyError  # noqa: E402
from page_scripts import with_page_scripts  # noqa: E402


@pytest.fixture
def client(monkeypatch, tmp_path):
    cwd = os.getcwd()
    os.chdir(SERVICE)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(settings, "auth_required", False, raising=False)
    # Without an inventory backend the setup redirect answers every request
    # with the wizard page. Grocy itself is faked per test.
    monkeypatch.setattr(settings, "grocy_base_url", "http://grocy.test", raising=False)
    monkeypatch.setattr(settings, "grocy_api_key", "test-key", raising=False)
    from fastapi.testclient import TestClient
    from app.main import app
    try:
        yield TestClient(app)
    finally:
        os.chdir(cwd)


def test_consume_endpoint_uses_exactly_one(client):
    seen = {}

    async def fake_consume(self, product_id, amount=1.0, **kwargs):
        seen["args"] = (product_id, amount, kwargs.get("location_id"))
        return [{"id": "1"}]

    with patch.object(GrocyClient, "consume_stock", fake_consume):
        r = client.post("/inventory/consume/42?amount=1")
        assert r.status_code == 200
        assert seen["args"] == (42, 1.0, None)
        # A row for one of several places takes the unit from that place.
        r = client.post("/inventory/consume/42?amount=1&location_id=3")
        assert r.status_code == 200
        assert seen["args"] == (42, 1.0, 3)


def test_consume_endpoint_surfaces_grocy_errors(client):
    async def fake_consume(self, product_id, amount=1.0, **kwargs):
        raise GrocyError("Grocy 400 on /stock/products/42/consume: no stock", kind="http")

    with patch.object(GrocyClient, "consume_stock", fake_consume):
        r = client.post("/inventory/consume/42?amount=1")
    assert r.status_code == 400
    assert "no stock" in r.json()["detail"]


def test_inventory_page_ships_use_one_next_to_opened(client):
    with patch.object(type(settings), "is_configured", lambda self: True):
        r = client.get("/ui/inventory")
    assert r.status_code == 200
    html = with_page_scripts(r.text)
    assert "useOne(" in html
    assert "inventory/consume/${productId}?amount=1" in html
    # Same zero-stock gate as Mark one opened, and placed right after it.
    assert html.index("markOpened(${item.product_id}") < html.index("useOne(${item.product_id}") \
        < html.index("consume(${item.product_id}, ${item.amount}")


# --- What a Grocy failure answers ----------------------------------------------

_WRITES = [
    ("consume_stock", "POST", "/inventory/consume/42?amount=1", None),
    ("open_stock", "POST", "/inventory/open/42", None),
    ("edit_product", "PATCH", "/inventory/edit/42", {"category": "Snacks"}),
    ("correct_stock_amount", "POST", "/inventory/amount/42", {"amount": 2}),
    ("move_product", "POST", "/inventory/move/42", {"bucket": "other"}),
]


@pytest.mark.parametrize("name, method, url, body", _WRITES)
@pytest.mark.parametrize("error, status", [
    # Grocy down is an outage, as /inventory/stock and the dashboard say it.
    (GrocyError("Grocy is not reachable right now.", kind="unreachable"), 502),
    (GrocyError("Something other than Grocy answered.", kind="bad_response"), 502),
    (GrocyError("Grocy's own setup is broken.", kind="config"), 502),
    # Grocy turned the request down itself.
    (GrocyError("Grocy 400 on /stock/products/42/consume: no stock", kind="http"), 400),
    (GrocyError("Grocy 404 on /stock/products/42: not found", kind="http"), 400),
    # Grocy's own fault, and anything nobody expected, stay a 500.
    (GrocyError("Grocy 500 on /stock/products/42/consume: boom", kind="http"), 500),
    (GrocyError("no idea"), 500),
    (RuntimeError("a bug"), 500),
])
def test_a_grocy_failure_answers_what_it_was(client, name, method, url, body, error, status):
    async def fail(self, *args, **kwargs):
        raise error

    with patch.object(GrocyClient, name, fail):
        r = client.request(method, url, json=body)
    assert r.status_code == status
    assert r.json() == {"detail": str(error)}


@pytest.mark.parametrize("amount", ["0", "-1", "nan", "inf"])
@pytest.mark.parametrize("scope", ["", "&location_id=3",
                                   "&location_id=3&best_before_date=none"])
def test_consume_refuses_an_amount_that_is_not_one(client, amount, scope):
    async def never(self, *args, **kwargs):
        raise AssertionError("nothing may be used up")

    with patch.object(GrocyClient, "consume_stock", never), \
         patch.object(GrocyClient, "consume_stock_group", never):
        r = client.post(f"/inventory/consume/42?amount={amount}{scope}")
    assert r.status_code == 422
    assert r.json() == {"detail": "amount must be more than 0"}
