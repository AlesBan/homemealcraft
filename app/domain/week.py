"""Shared week: three meals a day, one dish in each, checked against the pantry."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.db.models import (
    Dish,
    DishVersion,
    DishVersionIngredient,
    Ingredient,
    PlanSlot,
    ShoppingItem,
    StockItem,
)

MEALS: tuple[str, ...] = ("breakfast", "lunch", "dinner")
MEAL_CODE = {"b": "breakfast", "l": "lunch", "d": "dinner"}
MEAL_OF = {meal: code for code, meal in MEAL_CODE.items()}
MEAL_RU = {"breakfast": "Завтрак", "lunch": "Обед", "dinner": "Ужин"}
WEEKDAY_RU = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
MONTH_RU = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
UNIT_RU = {"g": "г", "pcs": "шт"}


def week_dates(today: date, offset: int = 0) -> list[date]:
    """Monday-first week that contains ``today``, shifted by ``offset`` weeks."""
    monday = today - timedelta(days=today.weekday())
    start = monday + timedelta(days=7 * offset)
    return [start + timedelta(days=i) for i in range(7)]


def week_offset(day: date, today: date) -> int:
    """How many weeks ``day`` sits after the week that contains ``today``."""
    this_monday = week_dates(today, 0)[0]
    that_monday = day - timedelta(days=day.weekday())
    return (that_monday - this_monday).days // 7


def local_today(timezone: str) -> date:
    return datetime.now(ZoneInfo(timezone)).date()


def format_day(day: date) -> str:
    return f"{WEEKDAY_RU[day.weekday()]} {day.day} {MONTH_RU[day.month - 1]}"


def format_week_span(days: list[date]) -> str:
    start, end = days[0], days[-1]
    if start.month == end.month:
        return f"{start.day}–{end.day} {MONTH_RU[start.month - 1]}"
    return f"{start.day} {MONTH_RU[start.month - 1]} – {end.day} {MONTH_RU[end.month - 1]}"


def _fmt_amount(amount: float, unit: str) -> str:
    label = UNIT_RU.get(unit, unit)
    return f"{amount:g} {label}"


@dataclass
class NeedLine:
    ingredient_id: str
    name: str
    unit: str
    status: str  # buy | ok | unknown
    dishes: list[str] = field(default_factory=list)
    shortfall: float | None = None

    def dish_label(self) -> str:
        counts = Counter(self.dishes)
        parts = []
        for name, count in counts.items():
            parts.append(name if count == 1 else f"{name} ×{count}")
        return ", ".join(parts)


def _current_version(dish: Dish) -> DishVersion | None:
    versions = list(dish.versions or [])
    if not versions:
        return None
    for version in versions:
        if version.is_current:
            return version
    if dish.current_version_id:
        for version in versions:
            if version.id == dish.current_version_id:
                return version
    return versions[0]


class WeekPlan:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def slots(self, days: list[date]) -> list[PlanSlot]:
        if not days:
            return []
        async with self._session_factory() as session:
            rows = await session.scalars(
                select(PlanSlot)
                .where(PlanSlot.day >= days[0], PlanSlot.day <= days[-1])
                .options(
                    selectinload(PlanSlot.dish)
                    .selectinload(Dish.versions)
                    .selectinload(DishVersion.ingredients)
                    .selectinload(DishVersionIngredient.ingredient)
                )
            )
            return list(rows)

    async def slot(self, slot_id: str) -> PlanSlot | None:
        async with self._session_factory() as session:
            return await session.scalar(
                select(PlanSlot)
                .where(PlanSlot.id == slot_id)
                .options(selectinload(PlanSlot.dish))
            )

    async def place(self, day: date, meal: str, dish_id: str) -> PlanSlot:
        """Put one dish into this meal. A dish already there is replaced."""
        if meal not in MEALS:
            raise ValueError("unknown meal")
        async with self._session_factory() as session:
            dish = await session.get(Dish, dish_id)
            if dish is None:
                raise ValueError("dish not found")
            row = await session.scalar(
                select(PlanSlot).where(PlanSlot.day == day, PlanSlot.meal == meal)
            )
            if row is None:
                row = PlanSlot(day=day, meal=meal, dish_id=dish_id, is_ready=False)
                session.add(row)
            else:
                row.dish_id = dish_id
                row.is_ready = False
            await session.commit()
            await session.refresh(row)
            return row

    async def clear(self, slot_id: str) -> bool:
        async with self._session_factory() as session:
            row = await session.get(PlanSlot, slot_id)
            if row is None:
                return False
            await session.delete(row)
            await session.commit()
            return True

    async def set_ready(self, slot_id: str, ready: bool) -> bool:
        async with self._session_factory() as session:
            row = await session.get(PlanSlot, slot_id)
            if row is None:
                return False
            row.is_ready = ready
            await session.commit()
            return True

    async def needs(self, days: list[date]) -> list[NeedLine]:
        """Sum every placed meal. The same dish on two meals counts twice."""
        placed = await self.slots(days)
        needed: dict[tuple[str, str], dict] = {}
        for slot in placed:
            dish = slot.dish
            version = _current_version(dish) if dish is not None else None
            if dish is None or version is None:
                continue
            for link in version.ingredients or []:
                if link.ingredient is None:
                    continue
                unit = (link.unit or "g").strip() or "g"
                key = (link.ingredient_id, unit)
                bucket = needed.setdefault(
                    key,
                    {
                        "name": link.ingredient.name,
                        "amount": 0.0,
                        "known": True,
                        "dishes": [],
                    },
                )
                bucket["dishes"].append(dish.name)
                if link.amount is None:
                    bucket["known"] = False
                else:
                    bucket["amount"] += link.amount

        if not needed:
            return []

        stock_rows = await self._stock_rows()
        lines: list[NeedLine] = []
        for (ingredient_id, unit), bucket in needed.items():
            have, have_number, have_null, matched = _cover(
                stock_rows, ingredient_id, bucket["name"], unit
            )
            amount = bucket["amount"] if bucket["known"] else None
            status, shortfall = _need_status(amount, have, have_number, have_null, matched)
            lines.append(
                NeedLine(
                    ingredient_id=ingredient_id,
                    name=bucket["name"],
                    unit=unit,
                    status=status,
                    dishes=list(bucket["dishes"]),
                    shortfall=shortfall,
                )
            )
        order = {"buy": 0, "unknown": 1, "ok": 2}
        lines.sort(key=lambda line: (order.get(line.status, 9), line.name.casefold()))
        return lines

    async def add_to_shopping(self, ingredient_ids: list[str]) -> list[str]:
        """Add each ingredient once. Names already on the open list are skipped."""
        if not ingredient_ids:
            return []
        unique: list[str] = []
        seen: set[str] = set()
        for ingredient_id in ingredient_ids:
            if ingredient_id in seen:
                continue
            seen.add(ingredient_id)
            unique.append(ingredient_id)
        async with self._session_factory() as session:
            open_rows = list(
                await session.scalars(
                    select(ShoppingItem).where(ShoppingItem.is_bought.is_(False))
                )
            )
            open_ids = {row.ingredient_id for row in open_rows if row.ingredient_id}
            open_names = {row.name.casefold() for row in open_rows}
            added: list[str] = []
            for ingredient_id in unique:
                ingredient = await session.get(Ingredient, ingredient_id)
                if ingredient is None:
                    continue
                if ingredient_id in open_ids or ingredient.name.casefold() in open_names:
                    continue
                session.add(
                    ShoppingItem(
                        name=ingredient.name,
                        category=ingredient.category,
                        ingredient_id=ingredient.id,
                        is_bought=False,
                    )
                )
                open_ids.add(ingredient_id)
                open_names.add(ingredient.name.casefold())
                added.append(ingredient.name)
            await session.commit()
            return added

    async def _stock_rows(self) -> list[StockItem]:
        async with self._session_factory() as session:
            rows = await session.scalars(
                select(StockItem).options(
                    selectinload(StockItem.ingredient),
                    selectinload(StockItem.product),
                )
            )
            return list(rows)


def _cover(
    rows: list[StockItem], ingredient_id: str, name: str, unit: str
) -> tuple[float, bool, bool, bool]:
    """Return summed amount, whether any number matched, whether a blank row matched, any hit."""
    have = 0.0
    have_number = False
    have_null = False
    matched = False
    name_key = name.casefold()
    for row in rows:
        linked = row.ingredient_id == ingredient_id
        by_name = row.ingredient_id is None and row.name.strip().casefold() == name_key
        if not linked and not by_name:
            continue
        matched = True
        row_unit = (row.unit or unit).strip() or unit
        if row_unit != unit:
            continue
        if row.amount is None:
            have_null = True
            continue
        have += row.amount
        have_number = True
    return have, have_number, have_null, matched


def _need_status(
    needed: float | None,
    have: float,
    have_number: bool,
    have_null: bool,
    matched: bool,
) -> tuple[str, float | None]:
    if not matched:
        return "buy", needed
    if needed is None:
        return "unknown", None
    if have_number:
        if have + 1e-6 >= needed:
            return "ok", None
        return "buy", needed - have
    if have_null:
        return "unknown", None
    return "unknown", None
