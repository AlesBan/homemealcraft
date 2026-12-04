"""A revision list replaces the whole pantry and keeps only the given names."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.db.session import init_db
from app.domain.catalog import CatalogService
from app.domain.import_engine import ImportEngine
from app.domain.schemas import ImportPacket


async def run() -> None:
    db = ROOT / "data" / "test_stock_revision.sqlite"
    if db.exists():
        db.unlink()
    factory = await init_db(str(db))
    engine = ImportEngine(factory)
    catalog = CatalogService(factory)

    seeded = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "revision-seed",
                "source": "test",
                "actions": [
                    {"op": "ingredient.upsert", "name": "Мука", "category": "grocery"},
                    {"op": "ingredient.upsert", "name": "Макароны", "category": "grocery"},
                    {
                        "op": "product.upsert",
                        "ingredient_name": "Макароны",
                        "name": "Пружинка",
                        "barcode": "4810066002957",
                        "weight_g": 900,
                    },
                    {
                        "op": "stock.upsert",
                        "barcode": "4810066002957",
                        "amount": 900,
                        "unit": "g",
                    },
                    {
                        "op": "stock.upsert",
                        "ingredient_name": "Мука",
                        "amount": 1000,
                        "unit": "g",
                    },
                ],
            }
        )
    )
    assert seeded.status == "applied"
    assert (await catalog.list_stock()).total == 2

    refused = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "revision-barcode",
                "source": "test",
                "stock_revision": True,
                "actions": [
                    {"op": "stock.upsert", "name": "Яйца", "barcode": "4810000000001"},
                ],
            }
        )
    )
    assert refused.status == "error"
    assert (await catalog.list_stock()).total == 2

    revised = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "2026-12-07-revision",
                "source": "test",
                "stock_revision": True,
                "actions": [
                    {"op": "stock.upsert", "name": "Мука", "amount": 400, "unit": "g"},
                    {
                        "op": "stock.upsert",
                        "name": "Молоко",
                        "amount": 300,
                        "unit": "g",
                        "is_opened": True,
                    },
                    {"op": "stock.upsert", "name": "Молоко", "amount": 900, "unit": "g"},
                ],
            }
        )
    )
    assert revised.status == "applied"
    assert revised.cleared == 2
    text = revised.summary_text()
    assert "Кладовая записана заново" in text
    assert "Снято прежних строк: 2" in text

    page = await catalog.list_stock()
    assert page.total == 3
    names = [item.name for item in page.items]
    assert names.count("Молоко") == 2
    assert "Пружинка" not in names
    flour = next(item for item in page.items if item.name == "Мука")
    assert flour.amount == 400
    assert flour.ingredient is not None and flour.ingredient.name == "Мука"
    assert flour.product_id is None
    milks = [item for item in page.items if item.name == "Молоко"]
    assert sorted(item.amount for item in milks) == [300, 900]
    assert any(item.is_opened for item in milks)
    assert all(item.product_id is None and item.ingredient_id is None for item in milks)

    products = await catalog.list_products()
    assert any(item.barcode == "4810066002957" for item in products.items)

    again = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "2026-12-07-revision",
                "source": "test",
                "stock_revision": True,
                "actions": [
                    {"op": "stock.upsert", "name": "Мука", "amount": 400, "unit": "g"},
                    {
                        "op": "stock.upsert",
                        "name": "Молоко",
                        "amount": 300,
                        "unit": "g",
                        "is_opened": True,
                    },
                    {"op": "stock.upsert", "name": "Молоко", "amount": 900, "unit": "g"},
                ],
            }
        )
    )
    assert again.status == "already_applied"
    assert (await catalog.list_stock()).total == 3

    await factory.kw["bind"].dispose()
    db.unlink()
    print("test_stock_revision OK")


if __name__ == "__main__":
    asyncio.run(run())
