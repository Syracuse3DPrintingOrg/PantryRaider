"""The Add page's review list: a storage change recalculates the date.

A photo scan estimates a best-by date for the storage it guessed. Switching
the item to another storage in the list used to keep that date, so chicken
moved to Frozen went into the freezer with a fridge date
(FoodAssistant-ts2r6.8). POST /analyze/best-by gives the date the new
area's rule sets, by the same rule the Review page follows.
"""
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SERVICE = Path(__file__).parent.parent / "service"
sys.path.insert(0, str(SERVICE))

from app.config import settings  # noqa: E402


@pytest.fixture
def client(monkeypatch, tmp_path):
    cwd = os.getcwd()
    os.chdir(SERVICE)
    for name, value in {"data_dir": str(tmp_path), "deployment_mode": "server",
                        "auth_password": "", "auth_required": False,
                        "grocy_base_url": "http://grocy.test", "grocy_api_key": "k"}.items():
        monkeypatch.setattr(settings, name, value, raising=False)
    from app.main import app
    try:
        with TestClient(app) as c:
            yield c
    finally:
        os.chdir(cwd)


def _ask(client, **body):
    r = client.post("/analyze/best-by", json=body)
    assert r.status_code == 200, r.text
    return r.json()["best_by_date"]


def test_fridge_to_freezer_pushes_an_estimated_date_out(client):
    fridge = (date.today() + timedelta(days=3)).isoformat()
    answer = _ask(client, name="Chicken breast", category="Poultry",
                  from_storage="refrigerated", to_storage="frozen", best_by_date=fridge)
    assert answer and date.fromisoformat(answer) > date.today() + timedelta(days=60)


def test_a_hand_typed_date_is_never_shortened(client):
    typed = (date.today() + timedelta(days=400)).isoformat()
    assert _ask(client, name="Chicken breast", category="Poultry",
                from_storage="frozen", to_storage="refrigerated",
                best_by_date=typed, hand_set=True) is None


def test_the_same_storage_or_a_bad_date_changes_nothing(client):
    assert _ask(client, name="Milk", category="Dairy", from_storage="frozen",
                to_storage="frozen", best_by_date="2026-12-10") is None
    assert _ask(client, name="Milk", category="Dairy", from_storage="refrigerated",
                to_storage="frozen", best_by_date="not a date") is not None


def test_the_review_list_asks_when_storage_changes():
    js = (SERVICE / "app" / "static" / "js" / "manage-pantry.js").read_text()
    assert "fetch('analyze/best-by'" in js
    assert 'id="queue-date-${i}"' in js
