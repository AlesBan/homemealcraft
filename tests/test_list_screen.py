"""Catalog section buttons must send the inline list on the same message.

Telegram rejects swapping a reply keyboard for an inline keyboard via
editReplyMarkup, which used to leave section screens without a list.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from aiogram.types import InlineKeyboardMarkup

from app.db.session import init_db
from app.domain.catalog import CatalogService
from app.domain.import_engine import ImportEngine
from app.domain.schemas import ImportPacket
from bot.handlers import _send_catalog_list, _send_product_shelves


class _State:
    def __init__(self) -> None:
        self.data: dict = {}

    async def update_data(self, **kwargs) -> None:
        self.data.update(kwargs)


class _Message:
    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []
        self.reply_markup_edits: list[object] = []

    async def answer(self, text: str, reply_markup=None):
        self.sent.append((text, reply_markup))
        return self

    async def edit_text(self, text: str, reply_markup=None):
        raise AssertionError("new list screens must not edit the menu message")

    async def edit_reply_markup(self, reply_markup=None):
        self.reply_markup_edits.append(reply_markup)
        raise AssertionError("inline list must be sent with the message")


async def run() -> None:
    db = ROOT / "data" / "test_list_screen.sqlite"
    if db.exists():
        db.unlink()
    factory = await init_db(str(db))
    engine = ImportEngine(factory)
    catalog = CatalogService(factory)
    packet = ImportPacket.model_validate(
        {
            "schema_version": "1.0",
            "idempotency_key": "test-list-screen",
            "source": "test",
            "actions": [
                {"op": "ingredient.upsert", "name": "Творог", "category": "dairy"},
            ],
        }
    )
    assert (await engine.apply_packet(packet)).status == "applied"

    message = _Message()
    await _send_catalog_list(message, catalog, "ing", state=_State())  # type: ignore[arg-type]

    assert len(message.sent) == 1
    assert not message.reply_markup_edits
    text, markup = message.sent[0]
    assert "Ингредиенты" in text
    assert isinstance(markup, InlineKeyboardMarkup)
    labels = [btn.text for row in markup.inline_keyboard for btn in row]
    assert "Творог" in labels
    assert any(btn.callback_data and btn.callback_data.startswith("ing:") for row in markup.inline_keyboard for btn in row)

    packed = await engine.apply_packet(
        ImportPacket.model_validate(
            {
                "schema_version": "1.0",
                "idempotency_key": "test-list-screen-products",
                "source": "test",
                "actions": [
                    {"op": "ingredient.upsert", "name": "Молоко", "category": "dairy"},
                    {
                        "op": "product.upsert",
                        "name": "Молоко Савушкин 1.5%",
                        "ingredient_name": "Молоко",
                        "barcode": "4810268023873",
                    },
                    {"op": "ingredient.upsert", "name": "Макароны", "category": "grocery"},
                    {
                        "op": "product.upsert",
                        "name": "Макароны Пастораль Пружинка 900 г",
                        "ingredient_name": "Макароны",
                        "barcode": "4810066002957",
                    },
                ],
            }
        )
    )
    assert packed.status == "applied"

    shelves = _Message()
    await _send_product_shelves(shelves, catalog, state=_State())  # type: ignore[arg-type]
    shelf_labels = [btn.text for row in shelves.sent[0][1].inline_keyboard for btn in row]  # type: ignore[attr-defined]
    assert any(label.startswith("Молочка ·") for label in shelf_labels)
    assert any(label.startswith("Бакалея ·") for label in shelf_labels)
    assert not any(label.startswith("Молоко Савушкин") for label in shelf_labels)

    dairy = _Message()
    await _send_catalog_list(
        dairy,  # type: ignore[arg-type]
        catalog,
        "prod",
        section="dairy",
        state=_State(),  # type: ignore[arg-type]
    )
    dairy_labels = [btn.text for row in dairy.sent[0][1].inline_keyboard for btn in row]  # type: ignore[attr-defined]
    assert any(label.startswith("Молоко Савушкин") for label in dairy_labels)
    assert not any("Пружинка" in label for label in dairy_labels)
    assert "Продукты · Молочка" in dairy.sent[0][0]
    assert any(btn.callback_data == "psec:menu" for row in dairy.sent[0][1].inline_keyboard for btn in row)  # type: ignore[attr-defined]
    print("test_list_screen OK")


if __name__ == "__main__":
    asyncio.run(run())
