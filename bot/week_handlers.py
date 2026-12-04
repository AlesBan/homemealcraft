"""Week screen: place one dish per meal, edit it, check ingredients, mark ready."""

from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.domain.catalog import PAGE_SIZE, CatalogService
from app.domain.taxonomy import DISH_MEAL_ORDER
from app.domain.week import (
    MEAL_CODE,
    MEAL_OF,
    MEAL_RU,
    WEEKDAY_RU,
    NeedLine,
    WeekPlan,
    _fmt_amount,
    format_day,
    format_week_span,
    local_today,
    week_dates,
    week_offset,
)
from bot.keyboards import BTN_WEEK

log = logging.getLogger("homemealcraft")
router = Router(name="week")

DISH_SECTION_RU = {
    "breakfast": "Завтраки",
    "soup": "Супы",
    "main": "Основные",
    "side": "Гарниры",
    "salad": "Салаты",
    "bakery": "Выпечка",
    "dessert": "Десерты",
    "quick": "Быстрые",
    "prep": "Заготовки",
}


def _html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _clip(text: str, limit: int = 56) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _markup(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show(target: Message, text: str, markup: InlineKeyboardMarkup, *, edit: bool) -> None:
    if edit:
        try:
            await target.edit_text(text, reply_markup=markup)
            return
        except Exception:  # noqa: BLE001
            log.debug("week edit failed, sending a new message", exc_info=True)
    await target.answer(text, reply_markup=markup)


def _parse_offset(raw: str) -> int | None:
    if raw not in ("0", "1"):
        return None
    return int(raw)


def _today(settings) -> object:
    return local_today(settings.timezone)


def _days(settings, offset: int):
    return week_dates(_today(settings), offset)


def _where(settings, offset: int, weekday: int, meal_code: str) -> str:
    day = _days(settings, offset)[weekday]
    meal = MEAL_RU[MEAL_CODE[meal_code]]
    return f"{format_day(day)}, {meal.lower()}"


async def _show_week(target: Message, week: WeekPlan, settings, offset: int, *, edit: bool) -> None:
    days = _days(settings, offset)
    placed = await week.slots(days)
    by_day: dict = {}
    ready: dict = {}
    for slot in placed:
        by_day[slot.day] = by_day.get(slot.day, 0) + 1
        if slot.is_ready:
            ready[slot.day] = ready.get(slot.day, 0) + 1
    rows: list[list[InlineKeyboardButton]] = []
    for index, day in enumerate(days):
        count = by_day.get(day, 0)
        label = f"{WEEKDAY_RU[index]} {day.day}"
        if count:
            label += f" · {count}"
        if ready.get(day):
            label += f" · готовы {ready[day]}"
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=f"wd:{offset}:{index}")]
        )
    rows.append(
        [InlineKeyboardButton(text="Нужные ингредиенты", callback_data=f"wn:{offset}")]
    )
    other = 1 - offset
    other_label = "Следующая неделя" if offset == 0 else "Эта неделя"
    rows.append(
        [InlineKeyboardButton(text=other_label, callback_data=f"wk:{other}")]
    )
    title = "Эта неделя" if offset == 0 else "Следующая неделя"
    text = (
        f"<b>{title}</b>\n{format_week_span(days)}\n"
        "Три приёма, в каждом одно блюдо."
    )
    await _show(target, text, _markup(rows), edit=edit)


async def _show_day(
    target: Message,
    week: WeekPlan,
    settings,
    offset: int,
    weekday: int,
    *,
    edit: bool,
) -> None:
    days = _days(settings, offset)
    day = days[weekday]
    placed = {slot.meal: slot for slot in await week.slots([day])}
    rows: list[list[InlineKeyboardButton]] = []
    for meal in ("breakfast", "lunch", "dinner"):
        code = MEAL_OF[meal]
        slot = placed.get(meal)
        if slot is None or slot.dish is None:
            label = f"{MEAL_RU[meal]} · выбрать"
            data = f"wa:{offset}:{weekday}:{code}"
        else:
            label = f"{MEAL_RU[meal]} · {slot.dish.name}"
            if slot.is_ready:
                label += " · готовы"
            data = f"ws:{slot.id}"
        rows.append([InlineKeyboardButton(text=_clip(label), callback_data=data)])
    rows.append(
        [InlineKeyboardButton(text="← Неделя", callback_data=f"wk:{offset}")]
    )
    text = f"<b>{format_day(day)}</b>\nОдно блюдо на приём."
    await _show(target, text, _markup(rows), edit=edit)


async def _show_slot(
    target: Message,
    week: WeekPlan,
    settings,
    slot_id: str,
    *,
    edit: bool,
) -> bool:
    slot = await week.slot(slot_id)
    if slot is None or slot.dish is None:
        return False
    offset = week_offset(slot.day, _today(settings))
    if offset not in (0, 1):
        offset = 0
    weekday = slot.day.weekday()
    code = MEAL_OF[slot.meal]
    ready_label = "Ещё нет" if slot.is_ready else "Готовы"
    rows = [
        [InlineKeyboardButton(text=ready_label, callback_data=f"wg:{slot.id}")],
        [
            InlineKeyboardButton(
                text="Заменить", callback_data=f"wa:{offset}:{weekday}:{code}"
            )
        ],
        [InlineKeyboardButton(text="Убрать", callback_data=f"wx:{slot.id}")],
        [
            InlineKeyboardButton(
                text="← День", callback_data=f"wd:{offset}:{weekday}"
            )
        ],
    ]
    state = "Готовы к готовке." if slot.is_ready else "Ещё не отмечено."
    text = (
        f"<b>{format_day(slot.day)}</b>\n"
        f"{MEAL_RU[slot.meal]}\n"
        f"{_html(slot.dish.name)}\n\n"
        f"{state}"
    )
    await _show(target, text, _markup(rows), edit=edit)
    return True


def _need_text(line: NeedLine) -> str:
    name = _html(line.name)
    dishes = _html(line.dish_label())
    if line.status == "ok":
        body = f"{name} — есть"
    elif line.status == "unknown":
        body = f"{name} — в кладовой не сказано, сколько"
    elif line.shortfall is not None:
        body = f"{name} — не хватает {_fmt_amount(line.shortfall, line.unit)}"
    else:
        body = f"{name} — надо купить"
    return f"· {body} · {dishes}"


async def _show_needs(
    target: Message, week: WeekPlan, settings, offset: int, *, edit: bool
) -> None:
    days = _days(settings, offset)
    lines = await week.needs(days)
    rows: list[list[InlineKeyboardButton]] = []
    if not lines:
        text = (
            f"<b>Нужные ингредиенты</b>\n{format_week_span(days)}\n\n"
            "На неделе пока нет блюд."
        )
    else:
        blocks = [
            ("buy", "Надо купить"),
            ("unknown", "Количество не записано"),
            ("ok", "Есть"),
        ]
        parts = [f"<b>Нужные ингредиенты</b>", format_week_span(days)]
        buy_ids: list[str] = []
        seen: set[str] = set()
        for status, heading in blocks:
            group = [line for line in lines if line.status == status]
            if not group:
                continue
            parts.append("")
            parts.append(f"<b>{heading}</b>")
            for line in group:
                parts.append(_need_text(line))
                if status == "buy" and line.ingredient_id not in seen:
                    seen.add(line.ingredient_id)
                    buy_ids.append(line.ingredient_id)
                    rows.append(
                        [
                            InlineKeyboardButton(
                                text=_clip(f"В покупки · {line.name}"),
                                callback_data=f"wb:{offset}:{line.ingredient_id}",
                            )
                        ]
                    )
        if buy_ids:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="Всё недостающее в покупки",
                        callback_data=f"wba:{offset}",
                    )
                ]
            )
        text = "\n".join(parts)
    rows.append([InlineKeyboardButton(text="← Неделя", callback_data=f"wk:{offset}")])
    await _show(target, text, _markup(rows), edit=edit)


def _columns(items: list[tuple[str, str]]) -> list[list[InlineKeyboardButton]]:
    rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []
    for data, label in items:
        pair.append(InlineKeyboardButton(text=_clip(label), callback_data=data))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    return rows


async def _show_sections(
    target: Message,
    catalog: CatalogService,
    settings,
    state: FSMContext,
    *,
    edit: bool,
) -> None:
    data = await state.get_data()
    offset = data.get("plan_offset")
    weekday = data.get("plan_weekday")
    meal_code = data.get("plan_meal")
    if offset not in (0, 1) or weekday not in range(7) or meal_code not in MEAL_CODE:
        await target.answer("Откройте день в неделе ещё раз.")
        return
    counts = await catalog.menu_dish_counts()
    preps = await catalog.list_dishes(prep=True, page=0, page_size=1)
    items: list[tuple[str, str]] = []
    for key in DISH_MEAL_ORDER:
        count = counts.get(key, 0)
        if not count:
            continue
        items.append((f"wsec:{key}", f"{DISH_SECTION_RU.get(key, key)} · {count}"))
    rows = _columns(items)
    if counts.get("none"):
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"Без раздела · {counts['none']}",
                    callback_data="wsec:none",
                )
            ]
        )
    if preps.total:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"Заготовки · {preps.total}",
                    callback_data="wsec:prep",
                )
            ]
        )
    if counts.get("all"):
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"Все · {counts['all']}",
                    callback_data="wsec:all",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="← День",
                callback_data=f"wd:{offset}:{weekday}",
            )
        ]
    )
    text = f"<b>Куда</b>\n{_html(_where(settings, offset, weekday, meal_code))}\nВыберите раздел."
    await _show(target, text, _markup(rows), edit=edit)


async def _show_picker(
    target: Message,
    catalog: CatalogService,
    settings,
    state: FSMContext,
    section: str,
    page: int,
    *,
    edit: bool,
) -> None:
    data = await state.get_data()
    offset = data.get("plan_offset")
    weekday = data.get("plan_weekday")
    meal_code = data.get("plan_meal")
    if offset not in (0, 1) or weekday not in range(7) or meal_code not in MEAL_CODE:
        await target.answer("Сначала выберите приём в неделе.")
        return
    await state.update_data(plan_section=section)
    if section == "prep":
        result = await catalog.list_dishes(page=page, page_size=PAGE_SIZE, prep=True)
        title = "Заготовки"
    elif section == "none":
        result = await catalog.list_dishes(
            page=page, page_size=PAGE_SIZE, prep=False, uncategorized=True
        )
        title = "Без раздела"
    elif section == "all":
        result = await catalog.list_dishes(page=page, page_size=PAGE_SIZE, prep=False)
        title = "Все блюда"
    elif section in DISH_MEAL_ORDER:
        result = await catalog.list_dishes(
            page=page, page_size=PAGE_SIZE, prep=False, category=section
        )
        title = DISH_SECTION_RU.get(section, section)
    else:
        await _show_sections(target, catalog, settings, state, edit=edit)
        return
    rows: list[list[InlineKeyboardButton]] = []
    for dish in result.items:
        rows.append(
            [
                InlineKeyboardButton(
                    text=_clip(dish.name),
                    callback_data=f"wp:{dish.id}",
                )
            ]
        )
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="←", callback_data=f"wpage:{page - 1}"))
    if result.pages > 1:
        nav.append(
            InlineKeyboardButton(text=f"{page + 1}/{result.pages}", callback_data="noop")
        )
    if page + 1 < result.pages:
        nav.append(InlineKeyboardButton(text="→", callback_data=f"wpage:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="← Разделы", callback_data="wsec:menu")])
    text = (
        f"<b>{_html(title)}</b>\n"
        f"{_html(_where(settings, offset, weekday, meal_code))}"
    )
    if not result.items:
        text += "\nВ этом разделе пока нет карточек."
    await _show(target, text, _markup(rows), edit=edit)


@router.message(Command("week"), StateFilter("*"))
@router.message(F.text == BTN_WEEK, StateFilter("*"))
async def on_week_button(message: Message, week: WeekPlan, settings, state: FSMContext) -> None:
    await state.clear()
    await _show_week(message, week, settings, 0, edit=False)


@router.callback_query(F.data.startswith("wk:"))
async def on_week_screen(
    callback: CallbackQuery, week: WeekPlan, settings, state: FSMContext
) -> None:
    offset = _parse_offset((callback.data or "")[3:])
    if offset is None or not isinstance(callback.message, Message):
        await callback.answer()
        return
    await state.clear()
    await callback.answer()
    await _show_week(callback.message, week, settings, offset, edit=True)


@router.callback_query(F.data.startswith("wd:"))
async def on_week_day(
    callback: CallbackQuery, week: WeekPlan, settings, state: FSMContext
) -> None:
    parts = (callback.data or "").split(":")
    if len(parts) != 3 or not isinstance(callback.message, Message):
        await callback.answer()
        return
    offset = _parse_offset(parts[1])
    if offset is None or not parts[2].isdigit() or int(parts[2]) not in range(7):
        await callback.answer()
        return
    await state.clear()
    await callback.answer()
    await _show_day(callback.message, week, settings, offset, int(parts[2]), edit=True)


@router.callback_query(F.data.startswith("wa:"))
async def on_week_add(
    callback: CallbackQuery, catalog: CatalogService, settings, state: FSMContext
) -> None:
    parts = (callback.data or "").split(":")
    if len(parts) != 4 or not isinstance(callback.message, Message):
        await callback.answer()
        return
    offset = _parse_offset(parts[1])
    if (
        offset is None
        or not parts[2].isdigit()
        or int(parts[2]) not in range(7)
        or parts[3] not in MEAL_CODE
    ):
        await callback.answer()
        return
    await callback.answer()
    await state.update_data(
        plan_offset=offset,
        plan_weekday=int(parts[2]),
        plan_meal=parts[3],
        plan_section="",
    )
    await _show_sections(callback.message, catalog, settings, state, edit=True)


@router.callback_query(F.data.startswith("wsec:"))
async def on_week_section(
    callback: CallbackQuery, catalog: CatalogService, settings, state: FSMContext
) -> None:
    section = (callback.data or "").split(":", 1)[1]
    if not isinstance(callback.message, Message):
        await callback.answer()
        return
    await callback.answer()
    if section in ("", "menu"):
        await _show_sections(callback.message, catalog, settings, state, edit=True)
        return
    await _show_picker(
        callback.message, catalog, settings, state, section, 0, edit=True
    )


@router.callback_query(F.data.startswith("wpage:"))
async def on_week_page(
    callback: CallbackQuery, catalog: CatalogService, settings, state: FSMContext
) -> None:
    raw = (callback.data or "").split(":", 1)[1]
    if not raw.isdigit() or not isinstance(callback.message, Message):
        await callback.answer()
        return
    data = await state.get_data()
    section = data.get("plan_section") or "all"
    await callback.answer()
    await _show_picker(
        callback.message, catalog, settings, state, section, int(raw), edit=True
    )


@router.callback_query(F.data.startswith("wp:"))
async def on_week_place(
    callback: CallbackQuery, week: WeekPlan, settings, state: FSMContext
) -> None:
    dish_id = (callback.data or "")[3:]
    if not isinstance(callback.message, Message):
        await callback.answer()
        return
    data = await state.get_data()
    offset = data.get("plan_offset")
    weekday = data.get("plan_weekday")
    meal_code = data.get("plan_meal")
    if offset not in (0, 1) or weekday not in range(7) or meal_code not in MEAL_CODE:
        await callback.answer("Сначала выберите приём", show_alert=True)
        return
    day = _days(settings, offset)[weekday]
    try:
        await week.place(day, MEAL_CODE[meal_code], dish_id)
    except ValueError:
        await callback.answer("Блюдо не найдено", show_alert=True)
        return
    await state.clear()
    await callback.answer("Поставлено")
    await _show_day(callback.message, week, settings, offset, weekday, edit=True)


@router.callback_query(F.data.startswith("ws:"))
async def on_week_slot(callback: CallbackQuery, week: WeekPlan, settings) -> None:
    slot_id = (callback.data or "")[3:]
    if not isinstance(callback.message, Message):
        await callback.answer()
        return
    shown = await _show_slot(callback.message, week, settings, slot_id, edit=True)
    if not shown:
        await callback.answer("Уже нет", show_alert=True)
        return
    await callback.answer()


@router.callback_query(F.data.startswith("wg:"))
async def on_week_ready(callback: CallbackQuery, week: WeekPlan, settings) -> None:
    slot_id = (callback.data or "")[3:]
    slot = await week.slot(slot_id)
    if slot is None or not isinstance(callback.message, Message):
        await callback.answer("Уже нет", show_alert=True)
        return
    ready = not slot.is_ready
    await week.set_ready(slot_id, ready)
    await callback.answer("Готовы" if ready else "Отметка снята")
    await _show_slot(callback.message, week, settings, slot_id, edit=True)


@router.callback_query(F.data.startswith("wx:"))
async def on_week_clear(callback: CallbackQuery, week: WeekPlan, settings) -> None:
    slot_id = (callback.data or "")[3:]
    slot = await week.slot(slot_id)
    if slot is None or not isinstance(callback.message, Message):
        await callback.answer("Уже нет", show_alert=True)
        return
    offset = week_offset(slot.day, _today(settings))
    if offset not in (0, 1):
        offset = 0
    weekday = slot.day.weekday()
    await week.clear(slot_id)
    await callback.answer("Убрано")
    await _show_day(callback.message, week, settings, offset, weekday, edit=True)


@router.callback_query(F.data.startswith("wn:"))
async def on_week_needs(callback: CallbackQuery, week: WeekPlan, settings) -> None:
    offset = _parse_offset((callback.data or "")[3:])
    if offset is None or not isinstance(callback.message, Message):
        await callback.answer()
        return
    await callback.answer()
    await _show_needs(callback.message, week, settings, offset, edit=True)


@router.callback_query(F.data.startswith("wb:"))
async def on_week_buy_one(callback: CallbackQuery, week: WeekPlan, settings) -> None:
    parts = (callback.data or "").split(":", 2)
    if len(parts) != 3 or not isinstance(callback.message, Message):
        await callback.answer()
        return
    offset = _parse_offset(parts[1])
    if offset is None:
        await callback.answer()
        return
    added = await week.add_to_shopping([parts[2]])
    await callback.answer("В покупки" if added else "Уже в покупках")
    await _show_needs(callback.message, week, settings, offset, edit=True)


@router.callback_query(F.data.startswith("wba:"))
async def on_week_buy_all(callback: CallbackQuery, week: WeekPlan, settings) -> None:
    offset = _parse_offset((callback.data or "")[4:])
    if offset is None or not isinstance(callback.message, Message):
        await callback.answer()
        return
    lines = await week.needs(_days(settings, offset))
    ids = [line.ingredient_id for line in lines if line.status == "buy"]
    added = await week.add_to_shopping(ids)
    if not added:
        await callback.answer("Уже в покупках")
    elif len(added) > 3:
        await callback.answer(f"В покупки: {len(added)}")
    else:
        await callback.answer("В покупки: " + ", ".join(added))
    await _show_needs(callback.message, week, settings, offset, edit=True)
