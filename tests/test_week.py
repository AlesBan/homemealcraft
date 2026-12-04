"""Week plan: one dish per meal, needs, shopping, and the ready mark."""

from __future__ import annotations

import asyncio
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.db.session import init_db
from app.domain.catalog import CatalogService
from app.domain.import_engine import ImportEngine
from app.domain.schemas import ImportPacket
from app.domain.week import WeekPlan, week_dates


async def _dish_id(catalog: CatalogService, name: str) -> str:
    page = await catalog.list_dishes(q=name, prep=False)
    assert page.items, name
    return page.items[0].id


async def run() -> None:
    db = ROOT / "data" / "test_week.sqlite"
    if db.exists():
        db.unlink()
    factory = await init_db(str(db))
    engine = ImportEngine(factory)
    catalog = CatalogService(factory)
    week = WeekPlan(factory)
    today = date(2026, 12, 4)
    days = week_dates(today, 0)
    assert days[0] == date(2026, 11, 30)
    assert days[0].weekday() == 0
    tuesday = days[1]
    thursday = days[3]

    seeded = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "week-seed",
                "source": "test",
                "actions": [
                    {
                        "op": "dish.upsert",
                        "name": "Сырники",
                        "category": "breakfast",
                        "ingredients": [
                            {"ingredient_name": "Мука", "amount": 200, "unit": "g"},
                            {"ingredient_name": "Творог", "amount": 400, "unit": "g"},
                            {"ingredient_name": "Яйца", "unit": "pcs"},
                        ],
                    },
                    {
                        "op": "dish.upsert",
                        "name": "Борщ",
                        "category": "soup",
                        "ingredients": [
                            {"ingredient_name": "Свёкла", "amount": 300, "unit": "g"},
                        ],
                    },
                    {"op": "stock.upsert", "ingredient_name": "Мука"},
                    {
                        "op": "stock.upsert",
                        "ingredient_name": "Творог",
                        "amount": 1000,
                        "unit": "g",
                    },
                ],
            }
        )
    )
    assert seeded.status == "applied", seeded.message
    syrniki = await _dish_id(catalog, "Сырники")
    borscht = await _dish_id(catalog, "Борщ")

    breakfast = await week.place(tuesday, "breakfast", syrniki)
    dinner = await week.place(thursday, "dinner", syrniki)
    assert breakfast.id != dinner.id

    lines = {line.name: line for line in await week.needs(days)}
    assert lines["Мука"].status == "unknown"
    assert lines["Творог"].status == "ok"
    assert lines["Яйца"].status == "buy"
    assert lines["Мука"].dishes == ["Сырники", "Сырники"]

    await week.set_ready(breakfast.id, True)
    replaced = await week.place(tuesday, "breakfast", borscht)
    assert replaced.id == breakfast.id
    assert replaced.is_ready is False
    tuesday_slots = [slot for slot in await week.slots(days) if slot.day == tuesday]
    assert len(tuesday_slots) == 1
    assert tuesday_slots[0].dish_id == borscht

    flour = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "week-flour",
                "source": "test",
                "actions": [
                    {
                        "op": "stock.upsert",
                        "ingredient_name": "Мука",
                        "amount": 100,
                        "unit": "g",
                    }
                ],
            }
        )
    )
    assert flour.status == "applied", flour.message
    # Breakfast is борщ now, dinner is still сырники: мука is one recipe, 200 − 100.
    lines = {line.name: line for line in await week.needs(days)}
    assert lines["Мука"].status == "buy"
    assert lines["Мука"].shortfall == 100
    assert lines["Свёкла"].status == "buy"
    assert lines["Свёкла"].shortfall == 300

    eggs = next(line for line in await week.needs(days) if line.name == "Яйца")
    added = await week.add_to_shopping([eggs.ingredient_id, eggs.ingredient_id])
    assert added == ["Яйца"]
    again = await week.add_to_shopping([eggs.ingredient_id])
    assert again == []
    shopping = await catalog.list_shopping()
    assert [item.name for item in shopping.items] == ["Яйца"]

    assert await catalog.delete_dish(syrniki)
    left = await week.slots(days)
    assert [slot.dish_id for slot in left] == [borscht]

    await factory.kw["bind"].dispose()
    db.unlink()
    print("test_week OK")


if __name__ == "__main__":
    asyncio.run(run())
