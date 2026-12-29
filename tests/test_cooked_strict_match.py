"""Marking a recipe cooked uses up what the Cook page said was matched.

POST /mealie/cooked used to take the first stock row sharing any one word
with an ingredient, so "chicken broth" used up the chicken breast. It now
decides with the same matching the Cook page counts its matched ingredients
with (services/recipe_match.py), and it counts the cook only once the stock
could be read, so a retry after an outage does not count the recipe twice.

GrocyClient methods are monkeypatched (no network); the app's real SQLite is
used for the native recipe.
"""
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_SERVICE_DIR = Path(__file__).parent.parent / "service"

_TAG = uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    cwd = os.getcwd()
    os.chdir(_SERVICE_DIR)
    try:
        from app.config import settings

        settings.data_dir = str(tmp_path_factory.mktemp("data"))

        from app.main import app

        settings.grocy_base_url = "http://grocy.test"
        settings.grocy_api_key = "test-grocy-key"
        settings.mealie_base_url = ""
        settings.mealie_api_key = ""
        settings.recipes_backend = ""
        settings.auth_required = False
        settings.auth_password = ""

        with TestClient(app) as c:
            yield c
    finally:
        os.chdir(cwd)


def _row(product_id, name, amount=2):
    return {"product_id": product_id, "name": name, "amount": amount,
            "product_amount": amount}


@pytest.fixture()
def grocy(monkeypatch):
    """A stock to read and a record of what was used up."""
    from app.services.grocy import GrocyClient

    state = {"stock": [], "used": [], "down": False}

    async def get_full_stock(self):
        if state["down"]:
            raise RuntimeError("Grocy is not reachable right now.")
        return [dict(r) for r in state["stock"]]

    async def consume_stock(self, product_id, amount=1.0, **kwargs):
        state["used"].append((product_id, amount))
        return []

    monkeypatch.setattr(GrocyClient, "get_full_stock", get_full_stock)
    monkeypatch.setattr(GrocyClient, "consume_stock", consume_stock)
    return state


@pytest.fixture()
def recipe(client):
    made = []

    def _make(ingredients):
        r = client.post("/mealie/recipes/create", json={
            "name": f"Cooked Match {_TAG} {len(made)} {uuid.uuid4().hex[:6]}",
            "ingredients": ingredients, "instructions": ["Cook."]})
        assert r.status_code == 200, r.text
        made.append(r.json()["slug"])
        return made[-1]

    yield _make
    for slug in made:
        client.delete(f"/recipes/{slug}")


def _cook_count(slug):
    from app.database import SessionLocal
    from app.services import cook_counts
    db = SessionLocal()
    try:
        key = cook_counts.cook_identity("mealie", slug=slug)
        return (cook_counts.counts_for(db, [key]).get(key) or {}).get("count", 0)
    finally:
        db.close()


def test_matching_stock_rows_is_the_cook_pages_own_match():
    from app.services import recipe_match
    stock = [_row(1, "Chicken Breast"), _row(2, "Chicken Stock"), _row(3, "Baking Soda")]
    ings = [{"note": "2 cups chicken broth"}, {"note": "baking powder"},
            {"note": "boiling water"}, {"note": "boneless chicken breast"}]
    rows = recipe_match.matching_stock_rows(ings, stock)
    assert [r["name"] for r in rows] == ["Chicken Stock", "Chicken Breast"]
    # The same ingredients the shopping split calls owned.
    assert recipe_match.partition_recipe_ingredients(
        [ings[0], ings[3]], stock)["owned"] == ["2 cups chicken broth",
                                                "boneless chicken breast"]


def test_cooked_uses_the_same_food_not_a_shared_word(client, grocy, recipe):
    grocy["stock"] = [_row(1, "Chicken Breast"), _row(2, "Chicken Stock", 0.5)]
    slug = recipe(["chicken broth", "boiling water"])
    r = client.post("/mealie/cooked", json={"slug": slug})
    assert r.status_code == 200, r.text
    # The broth is the stock, never the breast that merely shares "chicken".
    assert r.json()["consumed"] == ["Chicken Stock"]
    assert grocy["used"] == [(2, 0.5)]


def test_cooked_uses_nothing_on_a_mere_shared_word(client, grocy, recipe):
    grocy["stock"] = [_row(1, "Chicken Breast"), _row(3, "Baking Soda")]
    slug = recipe(["chicken broth", "baking powder"])
    r = client.post("/mealie/cooked", json={"slug": slug})
    assert r.status_code == 200, r.text
    assert r.json()["consumed"] == [] and grocy["used"] == []


def test_cooked_uses_a_product_once_for_two_ingredients(client, grocy, recipe):
    grocy["stock"] = [_row(1, "Chicken Breast", 4)]
    slug = recipe(["chicken breast", "diced chicken breast"])
    r = client.post("/mealie/cooked", json={"slug": slug})
    assert r.json()["consumed"] == ["Chicken Breast"]
    assert grocy["used"] == [(1, 1.0)]


def test_a_failed_stock_read_does_not_count_the_cook(client, grocy, recipe):
    grocy["stock"] = [_row(1, "Chicken Breast")]
    slug = recipe(["chicken breast"])
    grocy["down"] = True
    assert client.post("/mealie/cooked", json={"slug": slug}).status_code == 502
    assert client.post("/mealie/cooked", json={"slug": slug}).status_code == 502
    assert _cook_count(slug) == 0
    grocy["down"] = False
    assert client.post("/mealie/cooked", json={"slug": slug}).status_code == 200
    assert _cook_count(slug) == 1


@pytest.mark.anyio
async def test_the_kiosk_cooked_key_matches_the_same_way(client, grocy):
    """The recipe on the kitchen screen is marked cooked through its own
    route; it used to share the any-word matching."""
    from app.routers import current_recipe as cr

    grocy["stock"] = [_row(1, "Chicken Breast"), _row(2, "Olive Oil")]
    used = await cr._consume_active_recipe({"ingredients": [
        {"name": "chicken broth"}, {"name": "olive oil"}]})
    assert used == ["Olive Oil"]
    assert [pid for pid, *_ in grocy["used"]] == [2]
