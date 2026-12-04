"""Broader than smoke: stock deduct, shopping→stock, category coerce, conflict."""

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
from app.domain.taxonomy import DISH_CATEGORY_SET, coerce_category, coerce_meal_categories


async def run() -> None:
    db = ROOT / "data" / "test_flow.sqlite"
    if db.exists():
        db.unlink()
    factory = await init_db(str(db))
    engine = ImportEngine(factory)
    catalog = CatalogService(factory)

    assert coerce_category("breakfast", DISH_CATEGORY_SET) == "breakfast"
    assert coerce_category("BREKFAST", DISH_CATEGORY_SET) == "other"
    assert coerce_meal_categories(["main", "breakfast", "prep", "nope"]) == [
        "breakfast",
        "main",
    ]

    packet = ImportPacket.model_validate(
        {
            "schema_version": "1.0",
            "idempotency_key": "test-flow-1",
            "source": "test",
            "actions": [
                {"op": "ingredient.upsert", "name": "Творог", "category": "dairy"},
                {"op": "ingredient.upsert", "name": "Мука", "category": "grocery"},
                {
                    "op": "dish.upsert",
                    "name": "Сырники",
                    "category": "breakfast",
                    "ingredients": [
                        {"ingredient_name": "Творог", "amount": 200, "unit": "g"},
                        {"ingredient_name": "Мука", "amount": 40, "unit": "g"},
                    ],
                },
                {
                    "op": "shopping.add",
                    "ingredient_name": "Творог",
                },
                {
                    "op": "stock.upsert",
                    "ingredient_name": "Мука",
                    "amount": 100,
                    "unit": "g",
                    "is_opened": True,
                    "expires_on": "2026-12-01",
                },
            ],
        }
    )
    report = await engine.apply_packet(packet)
    assert report.status == "applied"
    summary = report.summary_text()
    assert "Творог" in summary
    assert "Мука" in summary
    assert "Сырники" in summary
    assert "Добавлено" in summary
    assert "id:" not in summary
    assert "<code>" not in summary

    conflict = ImportPacket.model_validate(
        {
            "schema_version": "1.0",
            "idempotency_key": "test-flow-1",
            "source": "test",
            "actions": [{"op": "stock.upsert", "ingredient_name": "Мука", "amount": 1}],
        }
    )
    assert (await engine.apply_packet(conflict)).status == "conflict"

    shopping = await catalog.list_shopping()
    assert shopping.total >= 1
    item = shopping.items[0]
    assert item.ingredient_id is not None
    ok = await catalog.mark_shopping_bought(item.id, to_stock=True)
    assert ok
    stock_ids = await catalog.stock_ingredient_ids()
    assert item.ingredient_id in stock_ids

    dishes = await catalog.list_dishes(q="Сырники")
    dish = await catalog.get_dish(dishes.items[0].id)
    assert dish and dish.versions
    stats = await catalog.deduct_dish_from_stock(dish.id)
    assert stats["deducted"] + stats["depleted"] + stats["missing"] >= 1

    names_before = {i.name for i in (await catalog.list_ingredients()).items}
    assert "Творог" in names_before and "Мука" in names_before
    assert await catalog.delete_dish(dish.id) is True
    names_after = {i.name for i in (await catalog.list_ingredients()).items}
    assert names_before <= names_after

    removed = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-del-tvorog",
                "source": "test",
                "actions": [{"op": "ingredient.delete", "name": "Творог"}],
            }
        )
    )
    assert removed.status == "applied"
    assert "Удалено" in removed.summary_text()
    assert "Творог" in removed.summary_text()
    left = {i.name for i in (await catalog.list_ingredients()).items}
    assert "Творог" not in left
    assert "Мука" in left

    packed = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-product-del",
                "source": "test",
                "actions": [
                    {"op": "ingredient.upsert", "name": "Йогурт", "category": "dairy"},
                    {
                        "op": "product.upsert",
                        "name": "Йогурт Teos",
                        "brand": "Teos",
                        "ingredient_name": "Йогурт",
                    },
                    {
                        "op": "dish.upsert",
                        "name": "Миска йогурта",
                        "category": "breakfast",
                        "ingredients": [
                            {"ingredient_name": "Йогурт", "amount": 150, "unit": "g"},
                            {"ingredient_name": "Мука", "amount": 10, "unit": "g"},
                        ],
                    },
                ],
            }
        )
    )
    assert packed.status == "applied"
    gone_dish = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-del-dish",
                "source": "test",
                "actions": [{"op": "dish.delete", "name": "Миска йогурта"}],
            }
        )
    )
    assert gone_dish.status == "applied"
    dishes_left = await catalog.list_dishes(q="Миска йогурта")
    assert dishes_left.total == 0
    still = {i.name for i in (await catalog.list_ingredients()).items}
    assert "Йогурт" in still and "Мука" in still
    products = await catalog.list_products(q="Teos")
    assert products.total == 1
    assert await catalog.delete_product(products.items[0].id) is True
    assert (await catalog.list_products(q="Teos")).total == 0
    assert "Йогурт" in {i.name for i in (await catalog.list_ingredients()).items}

    names = {i.name for i in (await catalog.list_ingredients()).items}
    custom = await catalog.add_shopping_by_name("Губки")
    assert custom.ingredient_id is None and custom.product_id is None
    assert {i.name for i in (await catalog.list_ingredients()).items} == names
    assert (await catalog.list_products(q="Губки")).total == 0
    assert await catalog.mark_shopping_bought(custom.id, to_stock=False)
    assert (await catalog.list_stock(q="Губки")).total == 0
    both = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-both-1",
                "source": "test",
                "actions": [
                    {
                        "op": "dish.upsert",
                        "name": "Борщ",
                        "category": "soup",
                        "ingredients": [
                            {"ingredient_name": "Мука", "amount": 10, "unit": "g"},
                        ],
                    }
                ],
            }
        )
    )
    assert both.status == "applied"
    dish_names = {d.name for d in (await catalog.list_dishes(prep=False)).items}
    prep_names = {d.name for d in (await catalog.list_dishes(prep=True)).items}
    assert "Борщ" in dish_names and "Борщ" not in prep_names

    added = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-both-2",
                "source": "test",
                "actions": [{"op": "dish.upsert", "name": "Борщ", "is_prep": True}],
            }
        )
    )
    assert added.status == "applied"
    dish_names = {d.name for d in (await catalog.list_dishes(prep=False)).items}
    prep_names = {d.name for d in (await catalog.list_dishes(prep=True)).items}
    assert "Борщ" in dish_names and "Борщ" in prep_names
    borscht = next(d for d in (await catalog.list_dishes(q="Борщ")).items)
    assert borscht.category == "soup" and borscht.is_prep is True

    # category prep on a menu dish adds preps and keeps the meal section
    via_cat = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-both-3",
                "source": "test",
                "actions": [{"op": "dish.upsert", "name": "Борщ", "category": "prep"}],
            }
        )
    )
    assert via_cat.status == "applied"
    borscht = await catalog.get_dish(borscht.id)
    assert borscht and borscht.category == "soup" and borscht.is_prep is True

    only_prep = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-prep-only",
                "source": "test",
                "actions": [
                    {"op": "dish.upsert", "name": "Бульон", "category": "prep"},
                ],
            }
        )
    )
    assert only_prep.status == "applied"
    dish_names = {d.name for d in (await catalog.list_dishes(prep=False)).items}
    prep_names = {d.name for d in (await catalog.list_dishes(prep=True)).items}
    assert "Бульон" not in dish_names and "Бульон" in prep_names

    promoted = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-prep-to-both",
                "source": "test",
                "actions": [{"op": "dish.upsert", "name": "Бульон", "category": "soup"}],
            }
        )
    )
    assert promoted.status == "applied"
    dish_names = {d.name for d in (await catalog.list_dishes(prep=False)).items}
    prep_names = {d.name for d in (await catalog.list_dishes(prep=True)).items}
    assert "Бульон" in dish_names and "Бульон" in prep_names

    exclusive = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-placement-prep",
                "source": "test",
                "actions": [
                    {"op": "dish.upsert", "name": "Борщ", "placement": "prep"},
                ],
            }
        )
    )
    assert exclusive.status == "applied"
    borscht = await catalog.get_dish(borscht.id)
    assert borscht and borscht.category == "prep" and borscht.is_prep is True
    dish_names = {d.name for d in (await catalog.list_dishes(prep=False)).items}
    assert "Борщ" not in dish_names

    places = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-places",
                "source": "test",
                "actions": [
                    {
                        "op": "dish.upsert",
                        "name": "Манная каша на молоке",
                        "categories": ["main", "breakfast"],
                    },
                    {
                        "op": "dish.upsert",
                        "name": "Овсянка на воде",
                        "categories": ["side"],
                    },
                ],
            }
        )
    )
    assert places.status == "applied"
    milk = next(d for d in (await catalog.list_dishes(q="Манная")).items)
    water = next(d for d in (await catalog.list_dishes(q="Овсянка")).items)
    assert milk.category == "breakfast"
    assert milk.categories == '["breakfast","main"]'
    breakfast = {d.name for d in (await catalog.list_dishes(category="breakfast")).items}
    mains = {d.name for d in (await catalog.list_dishes(category="main")).items}
    sides = {d.name for d in (await catalog.list_dishes(category="side")).items}
    assert "Манная каша на молоке" in breakfast and "Манная каша на молоке" in mains
    assert "Манная каша на молоке" not in sides
    assert "Овсянка на воде" in sides and "Овсянка на воде" not in breakfast
    assert "Овсянка на воде" not in mains

    kept = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-places-prep",
                "source": "test",
                "actions": [
                    {"op": "dish.upsert", "name": "Манная каша на молоке", "is_prep": True}
                ],
            }
        )
    )
    assert kept.status == "applied"
    milk = await catalog.get_dish(milk.id)
    assert milk and milk.categories == '["breakfast","main"]' and milk.is_prep is True
    assert "Манная каша на молоке" in {
        d.name for d in (await catalog.list_dishes(category="main")).items
    }

    from bot.handlers import _send_catalog_list, _send_dish_sections

    class _State:
        def __init__(self) -> None:
            self.data: dict = {}

        async def update_data(self, **kwargs) -> None:
            self.data.update(kwargs)

        async def get_data(self) -> dict:
            return self.data

    class _Msg:
        def __init__(self) -> None:
            self.sent: list[tuple[str, object]] = []

        async def answer(self, text: str, reply_markup=None):
            self.sent.append((text, reply_markup))
            return self

        async def edit_text(self, text: str, reply_markup=None):
            self.sent.append((text, reply_markup))
            return self

    screen = _Msg()
    await _send_dish_sections(screen, catalog, state=_State())  # type: ignore[arg-type]
    labels = [btn.text for row in screen.sent[0][1].inline_keyboard for btn in row]  # type: ignore[attr-defined]
    assert any(label.startswith("Завтраки ·") for label in labels)
    assert any(label.startswith("Основные ·") for label in labels)
    assert any(label.startswith("Гарниры ·") for label in labels)

    breakfast_screen = _Msg()
    await _send_catalog_list(
        breakfast_screen,  # type: ignore[arg-type]
        catalog,
        "dish",
        section="breakfast",
        state=_State(),  # type: ignore[arg-type]
    )
    names = [btn.text for row in breakfast_screen.sent[0][1].inline_keyboard for btn in row]  # type: ignore[attr-defined]
    assert any(name.startswith("Манная каша на молоке") for name in names)
    assert not any(name.startswith("Овсянка") for name in names)

    receipt = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-receipt-1",
                "source": "test",
                "actions": [
                    {"op": "ingredient.upsert", "name": "Макароны", "category": "grocery"},
                    {
                        "op": "product.upsert",
                        "ingredient_name": "Макароны",
                        "name": "Макаронные изделия Пастораль Пружинка 900 г",
                        "brand": "Пастораль",
                        "barcode": "4810066002957",
                        "weight_g": 900,
                    },
                    {
                        "op": "stock.upsert",
                        "barcode": "4810066002957",
                        "amount": 900,
                        "unit": "g",
                        "add_amount": True,
                    },
                    {
                        "op": "product.upsert",
                        "ingredient_name": "Макароны",
                        "name": "Макаронные изделия Пастораль Рожки рифлёные 900 г",
                        "brand": "Пастораль",
                        "barcode": "4811281008595",
                        "weight_g": 900,
                    },
                    {
                        "op": "stock.upsert",
                        "barcode": "4811281008595",
                        "amount": 900,
                        "unit": "g",
                        "add_amount": True,
                    },
                    {"op": "ingredient.upsert", "name": "Банан", "category": "fruit"},
                    {
                        "op": "product.upsert",
                        "ingredient_name": "Банан",
                        "name": "Банан",
                        "barcode": "22384200000001",
                    },
                    {
                        "op": "stock.upsert",
                        "barcode": "22384200000001",
                        "amount": 920,
                        "unit": "g",
                        "add_amount": True,
                    },
                ],
            }
        )
    )
    assert receipt.status == "applied"
    stock_rows = (await catalog.list_stock()).items
    by_code = {
        row.product.barcode: row
        for row in stock_rows
        if row.product is not None and row.product.barcode
    }
    assert by_code["4810066002957"].amount == 900
    assert by_code["4811281008595"].amount == 900
    assert by_code["22384200000001"].amount == 920
    assert by_code["22384200000001"].product.weight_g is None
    assert (
        by_code["4810066002957"].ingredient_id
        == by_code["4811281008595"].ingredient_id
    )
    assert "Пружинка" in by_code["4810066002957"].name
    assert "Рожки" in by_code["4811281008595"].name

    again = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-receipt-2",
                "source": "test",
                "actions": [
                    {
                        "op": "stock.upsert",
                        "barcode": "4810066002957",
                        "amount": 900,
                        "unit": "g",
                        "add_amount": True,
                    }
                ],
            }
        )
    )
    assert again.status == "applied"
    stock_rows = (await catalog.list_stock()).items
    springs = next(row for row in stock_rows if row.product and row.product.barcode == "4810066002957")
    horns = next(row for row in stock_rows if row.product and row.product.barcode == "4811281008595")
    assert springs.amount == 1800
    assert horns.amount == 900

    pasta = await catalog.list_dishes(q="Макароны отварные")
    assert pasta.total == 0
    cooked = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-receipt-cook",
                "source": "test",
                "actions": [
                    {
                        "op": "dish.upsert",
                        "name": "Макароны отварные",
                        "category": "side",
                        "ingredients": [
                            {"ingredient_name": "Макароны", "amount": 200, "unit": "g"},
                        ],
                    }
                ],
            }
        )
    )
    assert cooked.status == "applied"
    dish = (await catalog.list_dishes(q="Макароны отварные")).items[0]
    stats = await catalog.deduct_dish_from_stock(dish.id)
    assert stats["deducted"] == 1
    stock_rows = (await catalog.list_stock()).items
    springs = next(row for row in stock_rows if row.product and row.product.barcode == "4810066002957")
    horns = next(row for row in stock_rows if row.product and row.product.barcode == "4811281008595")
    assert springs.amount == 1600
    assert horns.amount == 900

    voice = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-flour-set",
                "source": "test",
                "actions": [
                    {"op": "stock.upsert", "ingredient_name": "Мука", "amount": 80, "unit": "g"}
                ],
            }
        )
    )
    assert voice.status == "applied"
    flour = (await catalog.list_stock(q="Мука")).items
    assert len(flour) == 1 and flour[0].product_id is None and flour[0].amount == 80
    added_flour = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-flow-flour-add",
                "source": "test",
                "actions": [
                    {
                        "op": "stock.upsert",
                        "ingredient_name": "Мука",
                        "amount": 20,
                        "unit": "g",
                        "add_amount": True,
                    }
                ],
            }
        )
    )
    assert added_flour.status == "applied"
    flour = (await catalog.list_stock(q="Мука")).items
    assert len(flour) == 1 and flour[0].amount == 100

    from sqlalchemy import create_engine, text

    from app.db.session import _ensure_stock_per_product

    legacy_path = ROOT / "data" / "test_stock_migrate.sqlite"
    if legacy_path.exists():
        legacy_path.unlink()
    legacy = create_engine(f"sqlite:///{legacy_path.as_posix()}")
    with legacy.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE stock_items (
                    id VARCHAR(36) PRIMARY KEY,
                    ingredient_id VARCHAR(36) UNIQUE,
                    name VARCHAR(255) NOT NULL,
                    amount FLOAT,
                    unit VARCHAR(16),
                    is_opened BOOLEAN DEFAULT 0,
                    expires_on DATE,
                    comments TEXT,
                    created_at DATETIME,
                    updated_at DATETIME
                )
                """
            )
        )
        connection.execute(
            text(
                "INSERT INTO stock_items (id, ingredient_id, name, amount, unit) "
                "VALUES ('a', 'ing', 'Мука', 100, 'g')"
            )
        )
        _ensure_stock_per_product(connection)
        connection.execute(
            text(
                "INSERT INTO stock_items (id, ingredient_id, product_id, name, amount) "
                "VALUES ('b', 'ing', 'p-springs', 'Пружинка', 900)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO stock_items (id, ingredient_id, product_id, name, amount) "
                "VALUES ('c', 'ing', 'p-horns', 'Рожки', 900)"
            )
        )
        names = [
            row[0]
            for row in connection.execute(
                text("SELECT name FROM stock_items WHERE ingredient_id = 'ing' ORDER BY name")
            ).fetchall()
        ]
    assert names == ["Мука", "Пружинка", "Рожки"]

    print("test_flow OK")


if __name__ == "__main__":
    asyncio.run(run())
