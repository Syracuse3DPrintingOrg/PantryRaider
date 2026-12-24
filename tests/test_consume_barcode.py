"""Consume-by-barcode: barcode registration at import and legacy self-heal."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "service"))

from app.models.food import FoodItem  # noqa: E402
from app.services.grocy import GrocyClient  # noqa: E402


def _client(monkeypatch, *, products=None, barcodes=None, posts=None):
    posts = posts if posts is not None else []
    products = products or []
    barcodes = barcodes if barcodes is not None else []

    async def fake_get(self, path):
        if path.startswith("/objects/product_barcodes"):
            return barcodes
        if path == "/objects/products":
            return products
        return []

    async def fake_post(self, path, payload):
        posts.append((path, payload))
        return {"created_object_id": 99}

    monkeypatch.setattr(GrocyClient, "_get", fake_get)
    monkeypatch.setattr(GrocyClient, "_post", fake_post)
    monkeypatch.setattr(GrocyClient, "get_products",
                        lambda self: fake_get(self, "/objects/products"))
    return GrocyClient(), posts


def test_ensure_product_barcode_registers_new(monkeypatch):
    c, posts = _client(monkeypatch)
    created = asyncio.run(c.ensure_product_barcode(7, "078000035483"))
    assert created is True
    assert posts == [("/objects/product_barcodes",
                      {"product_id": 7, "barcode": "078000035483"})]


def test_ensure_product_barcode_skips_known(monkeypatch):
    c, posts = _client(monkeypatch, barcodes=[{"id": 1, "barcode": "x"}])
    assert asyncio.run(c.ensure_product_barcode(7, "x")) is False
    assert posts == []


def test_ensure_product_barcode_ignores_blank(monkeypatch):
    c, posts = _client(monkeypatch)
    assert asyncio.run(c.ensure_product_barcode(7, "  ")) is False
    assert posts == []


def test_import_item_links_the_scanned_barcode(monkeypatch):
    c, posts = _client(monkeypatch)

    async def fake_ensure_location(self, name):
        return 1

    async def fake_ensure_group(self, name):
        return 2

    async def fake_ensure_product(self, item, lid, gid):
        return 42

    async def fake_add_stock(self, pid, item, location_id=None):
        return {}

    monkeypatch.setattr(GrocyClient, "ensure_location", fake_ensure_location)
    monkeypatch.setattr(GrocyClient, "ensure_product_group", fake_ensure_group)
    monkeypatch.setattr(GrocyClient, "ensure_product", fake_ensure_product)
    monkeypatch.setattr(GrocyClient, "add_stock", fake_add_stock)

    item = FoodItem(name="Jiffy Corn Muffin Mix", barcode="078000035483")
    result = asyncio.run(c.import_item(item))
    assert result["product_id"] == 42
    assert ("/objects/product_barcodes",
            {"product_id": 42, "barcode": "078000035483"}) in posts


def test_import_item_without_barcode_registers_nothing(monkeypatch):
    c, posts = _client(monkeypatch)
    for name in ("ensure_location", "ensure_product_group"):
        async def fake(self, *a, _n=name):
            return 1
        monkeypatch.setattr(GrocyClient, name, fake)

    async def fake_ensure_product(self, item, lid, gid):
        return 42

    async def fake_add_stock(self, pid, item, location_id=None):
        return {}

    monkeypatch.setattr(GrocyClient, "ensure_product", fake_ensure_product)
    monkeypatch.setattr(GrocyClient, "add_stock", fake_add_stock)
    asyncio.run(c.import_item(FoodItem(name="Loose Apples")))
    assert not any(p[0] == "/objects/product_barcodes" for p in posts)


def test_product_id_by_name_case_insensitive(monkeypatch):
    c, _ = _client(monkeypatch,
                   products=[{"id": 5, "name": "Jiffy Corn Muffin Mix"}])
    assert asyncio.run(c.product_id_by_name("jiffy corn muffin mix")) == 5
    assert asyncio.run(c.product_id_by_name("Nope")) is None


def test_a_scanned_code_stays_one_path_segment(monkeypatch):
    """A code is arbitrary text from a scanner or a request, so it is quoted
    wherever it becomes part of a Grocy path or query."""
    paths = []

    async def fake_get(self, path):
        paths.append(path)
        return []

    async def fake_post(self, path, payload):
        paths.append(path)
        return {}

    monkeypatch.setattr(GrocyClient, "_get", fake_get)
    monkeypatch.setattr(GrocyClient, "_post", fake_post)
    c = GrocyClient()
    asyncio.run(c.consume_by_barcode("../7"))
    asyncio.run(c.consume_by_barcode("AB#1?x=1"))
    asyncio.run(c.ensure_product_barcode(7, "0123&limit=0"))
    assert paths[0] == "/stock/products/by-barcode/..%2F7/consume"
    assert paths[1] == "/stock/products/by-barcode/AB%231%3Fx%3D1/consume"
    assert paths[2].endswith("barcode%3D0123%26limit%3D0")


def test_clearing_checked_items_leaves_unchecked_text_zeroes(monkeypatch):
    """A Grocy that answers numbers as text sends done "0" for an unchecked
    row, which must not count as checked."""
    deleted = []

    async def fake_items(self, list_id):
        return [{"id": "1", "done": "0"}, {"id": "2", "done": "1"},
                {"id": 3, "done": 0}, {"id": 4, "done": 1}, {"id": 5}]

    async def fake_delete(self, item_id):
        deleted.append(item_id)

    monkeypatch.setattr(GrocyClient, "get_shopping_items", fake_items)
    monkeypatch.setattr(GrocyClient, "delete_shopping_item", fake_delete)
    assert asyncio.run(GrocyClient().clear_done_shopping_items(1)) == 2
    assert deleted == [2, 4]
