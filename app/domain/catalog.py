from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import and_, func, or_, select

from app.domain.taxonomy import DISH_MEAL_ORDER, load_meal_categories
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.db.models import (
    Delivery,
    Dish,
    DishVersion,
    DishVersionIngredient,
    Ingredient,
    PlanSlot,
    Product,
    ShoppingItem,
    StockItem,
)

PAGE_SIZE = 15


def _meal_member(section: str):
    """Card lists this meal place, via the JSON set or the legacy column."""
    legacy_only = or_(
        Dish.categories.is_(None), Dish.categories == "", Dish.categories == "[]"
    )
    return or_(
        Dish.categories.contains(f'"{section}"'),
        and_(legacy_only, Dish.category == section),
    )


def _has_meal_place():
    return or_(*[_meal_member(name) for name in DISH_MEAL_ORDER])


@dataclass
class PageResult:
    items: list
    total: int
    page: int
    page_size: int
    query: str | None = None

    @property
    def pages(self) -> int:
        if self.total <= 0:
            return 1
        return max(1, (self.total + self.page_size - 1) // self.page_size)


async def delete_dish_row(session: AsyncSession, dish: Dish) -> None:
    """Drop a dish, its versions and composition lines. Ingredients stay."""
    loaded = await session.scalar(
        select(Dish)
        .where(Dish.id == dish.id)
        .options(selectinload(Dish.versions).selectinload(DishVersion.ingredients))
    )
    if loaded is None:
        return
    for slot in await session.scalars(select(PlanSlot).where(PlanSlot.dish_id == loaded.id)):
        await session.delete(slot)
    await session.delete(loaded)


async def delete_ingredient_row(session: AsyncSession, ingredient: Ingredient) -> None:
    """Drop the type. Recipe lines lose this row; dishes, products, stock and shopping remain."""
    ingredient_id = ingredient.id
    links = list(
        await session.scalars(
            select(DishVersionIngredient).where(
                DishVersionIngredient.ingredient_id == ingredient_id
            )
        )
    )
    for link in links:
        await session.delete(link)
    for product in await session.scalars(
        select(Product).where(Product.ingredient_id == ingredient_id)
    ):
        product.ingredient_id = None
    for item in await session.scalars(
        select(ShoppingItem).where(ShoppingItem.ingredient_id == ingredient_id)
    ):
        item.ingredient_id = None
    for item in await session.scalars(
        select(StockItem).where(StockItem.ingredient_id == ingredient_id)
    ):
        item.ingredient_id = None
    await session.delete(ingredient)


async def delete_product_row(session: AsyncSession, product: Product) -> None:
    """Drop the package. Shopping rows, pantry rows and the ingredient type stay."""
    for item in await session.scalars(
        select(ShoppingItem).where(ShoppingItem.product_id == product.id)
    ):
        item.product_id = None
    for item in await session.scalars(
        select(StockItem).where(StockItem.product_id == product.id)
    ):
        item.product_id = None
    await session.delete(product)


class CatalogService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def list_ingredients(
        self,
        *,
        page: int = 0,
        page_size: int = PAGE_SIZE,
        q: str | None = None,
    ) -> PageResult:
        async with self._session_factory() as session:
            stmt = select(Ingredient)
            count_stmt = select(func.count()).select_from(Ingredient)
            if q:
                like = f"%{q.strip()}%"
                stmt = stmt.where(Ingredient.name.ilike(like))
                count_stmt = count_stmt.where(Ingredient.name.ilike(like))
            total = int(await session.scalar(count_stmt) or 0)
            rows = await session.scalars(
                stmt.order_by(Ingredient.name)
                .offset(page * page_size)
                .limit(page_size)
            )
            return PageResult(list(rows), total, page, page_size, q)

    async def list_products(
        self,
        *,
        page: int = 0,
        page_size: int = PAGE_SIZE,
        q: str | None = None,
        category: str | None = None,
        uncategorized: bool = False,
    ) -> PageResult:
        async with self._session_factory() as session:
            stmt = select(Product).options(selectinload(Product.ingredient))
            count_stmt = select(func.count()).select_from(Product)
            shelf = Product.ingredient_id == Ingredient.id
            if category:
                stmt = stmt.join(Ingredient, shelf).where(Ingredient.category == category)
                count_stmt = count_stmt.join(Ingredient, shelf).where(
                    Ingredient.category == category
                )
            elif uncategorized:
                missing = or_(
                    Product.ingredient_id.is_(None),
                    Ingredient.category.is_(None),
                    Ingredient.category == "",
                )
                stmt = stmt.outerjoin(Ingredient, shelf).where(missing)
                count_stmt = count_stmt.outerjoin(Ingredient, shelf).where(missing)
            if q:
                like = f"%{q.strip()}%"
                filt = or_(Product.name.ilike(like), Product.brand.ilike(like))
                stmt = stmt.where(filt)
                count_stmt = count_stmt.where(filt)
            total = int(await session.scalar(count_stmt) or 0)
            rows = await session.scalars(
                stmt.order_by(Product.name)
                .offset(page * page_size)
                .limit(page_size)
            )
            return PageResult(list(rows), total, page, page_size, q)

    async def product_shelf_counts(self) -> dict[str, int]:
        """How many packs sit on each ingredient shelf. ``all`` is the pack count."""
        async with self._session_factory() as session:
            rows = await session.execute(
                select(Ingredient.category, func.count(Product.id))
                .select_from(Product)
                .outerjoin(Ingredient, Product.ingredient_id == Ingredient.id)
                .group_by(Ingredient.category)
            )
        counts: dict[str, int] = {}
        none = 0
        total = 0
        for category, count in rows.all():
            count = int(count)
            total += count
            if not category:
                none += count
            else:
                counts[category] = counts.get(category, 0) + count
        counts["none"] = none
        counts["all"] = total
        return counts

    async def list_dishes(
        self,
        *,
        page: int = 0,
        page_size: int = PAGE_SIZE,
        q: str | None = None,
        category: str | None = None,
        exclude_category: str | None = None,
        prep: bool | None = None,
        uncategorized: bool = False,
    ) -> PageResult:
        async with self._session_factory() as session:
            stmt = select(Dish)
            count_stmt = select(func.count()).select_from(Dish)
            if category is not None:
                member = _meal_member(category)
                stmt = stmt.where(member)
                count_stmt = count_stmt.where(member)
            if uncategorized:
                missing = ~_has_meal_place()
                stmt = stmt.where(missing)
                count_stmt = count_stmt.where(missing)
            if exclude_category is not None:
                filt = (Dish.category.is_(None)) | (Dish.category != exclude_category)
                stmt = stmt.where(filt)
                count_stmt = count_stmt.where(filt)
            if prep is True:
                filt = or_(Dish.category == "prep", Dish.is_prep.is_(True))
                stmt = stmt.where(filt)
                count_stmt = count_stmt.where(filt)
            elif prep is False:
                filt = or_(Dish.category.is_(None), Dish.category != "prep")
                stmt = stmt.where(filt)
                count_stmt = count_stmt.where(filt)
            if q:
                like = f"%{q.strip()}%"
                stmt = stmt.where(Dish.name.ilike(like))
                count_stmt = count_stmt.where(Dish.name.ilike(like))
            total = int(await session.scalar(count_stmt) or 0)
            rows = await session.scalars(
                stmt.order_by(Dish.name)
                .offset(page * page_size)
                .limit(page_size)
            )
            return PageResult(list(rows), total, page, page_size, q)

    async def menu_dish_counts(self) -> dict[str, int]:
        """How many menu cards sit in each meal place. ``all`` is the card count."""
        async with self._session_factory() as session:
            rows = list(
                await session.scalars(
                    select(Dish).where(or_(Dish.category.is_(None), Dish.category != "prep"))
                )
            )
        counts = {name: 0 for name in DISH_MEAL_ORDER}
        uncategorized = 0
        for dish in rows:
            places = load_meal_categories(dish.categories, dish.category)
            if not places:
                uncategorized += 1
                continue
            for place in places:
                counts[place] = counts.get(place, 0) + 1
        counts["none"] = uncategorized
        counts["all"] = len(rows)
        return counts

    async def list_shopping(
        self,
        *,
        include_bought: bool = False,
        page: int = 0,
        page_size: int = PAGE_SIZE,
        q: str | None = None,
    ) -> PageResult:
        async with self._session_factory() as session:
            stmt = select(ShoppingItem).options(
                selectinload(ShoppingItem.product).selectinload(Product.ingredient)
            )
            count_stmt = select(func.count()).select_from(ShoppingItem)
            if not include_bought:
                stmt = stmt.where(ShoppingItem.is_bought.is_(False))
                count_stmt = count_stmt.where(ShoppingItem.is_bought.is_(False))
            if q:
                like = f"%{q.strip()}%"
                stmt = stmt.where(ShoppingItem.name.ilike(like))
                count_stmt = count_stmt.where(ShoppingItem.name.ilike(like))
            total = int(await session.scalar(count_stmt) or 0)
            rows = await session.scalars(
                stmt.order_by(ShoppingItem.created_at.desc())
                .offset(page * page_size)
                .limit(page_size)
            )
            return PageResult(list(rows), total, page, page_size, q)

    async def list_deliveries(
        self,
        *,
        page: int = 0,
        page_size: int = PAGE_SIZE,
        q: str | None = None,
    ) -> PageResult:
        async with self._session_factory() as session:
            stmt = select(Delivery)
            count_stmt = select(func.count()).select_from(Delivery)
            if q:
                like = f"%{q.strip()}%"
                stmt = stmt.where(Delivery.name.ilike(like))
                count_stmt = count_stmt.where(Delivery.name.ilike(like))
            total = int(await session.scalar(count_stmt) or 0)
            rows = await session.scalars(
                stmt.order_by(Delivery.name)
                .offset(page * page_size)
                .limit(page_size)
            )
            return PageResult(list(rows), total, page, page_size, q)

    async def get_ingredient(self, item_id: str) -> Ingredient | None:
        async with self._session_factory() as session:
            return await session.get(Ingredient, item_id)

    async def get_product(self, item_id: str) -> Product | None:
        async with self._session_factory() as session:
            return await session.scalar(
                select(Product)
                .where(Product.id == item_id)
                .options(selectinload(Product.ingredient))
            )

    async def get_dish(self, item_id: str) -> Dish | None:
        async with self._session_factory() as session:
            return await session.scalar(
                select(Dish)
                .where(Dish.id == item_id)
                .options(
                    selectinload(Dish.versions).selectinload(DishVersion.ingredients).selectinload(
                        DishVersionIngredient.ingredient
                    ),
                )
            )

    async def list_stock(
        self,
        *,
        page: int = 0,
        page_size: int = PAGE_SIZE,
        q: str | None = None,
    ) -> PageResult:
        async with self._session_factory() as session:
            stmt = select(StockItem).options(
                selectinload(StockItem.ingredient),
                selectinload(StockItem.product).selectinload(Product.ingredient),
            )
            count_stmt = select(func.count()).select_from(StockItem)
            if q:
                like = f"%{q.strip()}%"
                stmt = stmt.where(StockItem.name.ilike(like))
                count_stmt = count_stmt.where(StockItem.name.ilike(like))
            total = int(await session.scalar(count_stmt) or 0)
            rows = await session.scalars(
                stmt.order_by(StockItem.name)
                .offset(page * page_size)
                .limit(page_size)
            )
            return PageResult(list(rows), total, page, page_size, q)

    async def get_stock(self, item_id: str) -> StockItem | None:
        async with self._session_factory() as session:
            return await session.scalar(
                select(StockItem)
                .where(StockItem.id == item_id)
                .options(
                    selectinload(StockItem.ingredient),
                    selectinload(StockItem.product).selectinload(Product.ingredient),
                )
            )

    async def stock_ingredient_ids(self) -> set[str]:
        async with self._session_factory() as session:
            rows = await session.scalars(
                select(StockItem.ingredient_id).where(StockItem.ingredient_id.is_not(None))
            )
            return {r for r in rows if r}

    async def upsert_stock(
        self,
        *,
        name: str,
        ingredient_id: str | None = None,
        amount: float | None = None,
        unit: str | None = None,
        is_opened: bool | None = None,
        expires_on=None,
        add_amount: float | None = None,
    ) -> StockItem:
        async with self._session_factory() as session:
            entity: StockItem | None = None
            if ingredient_id:
                entity = await session.scalar(
                    select(StockItem).where(
                        StockItem.ingredient_id == ingredient_id,
                        StockItem.product_id.is_(None),
                    )
                )
            if entity is None:
                entity = await session.scalar(
                    select(StockItem).where(
                        StockItem.name.ilike(name.strip()),
                        StockItem.product_id.is_(None),
                    )
                )
            if entity is None:
                entity = StockItem(name=name.strip(), ingredient_id=ingredient_id)
                session.add(entity)
            else:
                entity.name = name.strip()
                if ingredient_id:
                    entity.ingredient_id = ingredient_id
            if add_amount is not None:
                entity.amount = (entity.amount or 0) + add_amount
            elif amount is not None:
                entity.amount = amount
            if unit is not None:
                entity.unit = unit
            if is_opened is not None:
                entity.is_opened = is_opened
            if expires_on is not None:
                entity.expires_on = expires_on
            await session.commit()
            await session.refresh(entity)
            return entity

    async def deduct_stock(
        self, *, ingredient_id: str | None, name: str, amount: float | None, unit: str | None
    ) -> str:
        """Returns status: depleted|deducted|missing.

        Several packs of one ingredient are drawn in order: opened first, then older.
        """
        async with self._session_factory() as session:
            rows: list[StockItem] = []
            if ingredient_id:
                rows = list(
                    await session.scalars(
                        select(StockItem)
                        .where(StockItem.ingredient_id == ingredient_id)
                        .order_by(StockItem.is_opened.desc(), StockItem.created_at.asc())
                    )
                )
            if not rows and name:
                named = await session.scalar(
                    select(StockItem).where(StockItem.name.ilike(name.strip()))
                )
                if named is not None:
                    rows = [named]
            if not rows:
                return "missing"
            if amount is None:
                for row in rows:
                    await session.delete(row)
                await session.commit()
                return "depleted"
            left = amount
            changed = False
            survived = False
            for row in rows:
                if row.amount is None:
                    continue
                changed = True
                row.amount = row.amount - left
                left = 0.0
                if row.amount < 0:
                    left = -row.amount
                    row.amount = 0.0
                if unit:
                    row.unit = unit
                if row.amount <= 0:
                    await session.delete(row)
                else:
                    survived = True
                if left <= 0:
                    break
            if not changed:
                for row in rows:
                    await session.delete(row)
                await session.commit()
                return "depleted"
            await session.commit()
            if survived and left <= 0:
                return "deducted"
            return "depleted"

    async def set_stock_opened(self, item_id: str, opened: bool) -> bool:
        async with self._session_factory() as session:
            item = await session.get(StockItem, item_id)
            if item is None:
                return False
            item.is_opened = opened
            await session.commit()
            return True

    async def remove_stock(self, item_id: str) -> bool:
        async with self._session_factory() as session:
            item = await session.get(StockItem, item_id)
            if item is None:
                return False
            await session.delete(item)
            await session.commit()
            return True

    async def remove_stock_by_ingredient(self, ingredient_id: str) -> bool:
        async with self._session_factory() as session:
            items = list(
                await session.scalars(
                    select(StockItem).where(StockItem.ingredient_id == ingredient_id)
                )
            )
            if not items:
                return False
            for item in items:
                await session.delete(item)
            await session.commit()
            return True

    async def get_dish_version(self, version_id: str) -> DishVersion | None:
        async with self._session_factory() as session:
            return await session.scalar(
                select(DishVersion)
                .where(DishVersion.id == version_id)
                .options(
                    selectinload(DishVersion.dish),
                    selectinload(DishVersion.ingredients).selectinload(
                        DishVersionIngredient.ingredient
                    ),
                )
            )

    async def delete_dish_version(self, version_id: str) -> tuple[bool, str | None]:
        async with self._session_factory() as session:
            version = await session.get(DishVersion, version_id)
            if version is None:
                return False, None
            dish_id = version.dish_id
            was_current = version.is_current
            await session.delete(version)
            await session.flush()
            dish = await session.get(Dish, dish_id)
            if dish and was_current:
                latest = await session.scalar(
                    select(DishVersion)
                    .where(DishVersion.dish_id == dish_id)
                    .order_by(DishVersion.created_at.desc())
                    .limit(1)
                )
                if latest:
                    latest.is_current = True
                    dish.current_version_id = latest.id
                else:
                    dish.current_version_id = None
            await session.commit()
            return True, dish_id

    async def delete_dish(self, dish_id: str) -> bool:
        """Remove the dish and its recipe versions only. Ingredients stay."""
        async with self._session_factory() as session:
            dish = await session.get(Dish, dish_id)
            if dish is None:
                return False
            await delete_dish_row(session, dish)
            await session.commit()
            return True

    async def delete_ingredient(self, ingredient_id: str) -> bool:
        """Remove the ingredient type only. Dishes, products, stock and shopping stay."""
        async with self._session_factory() as session:
            item = await session.get(Ingredient, ingredient_id)
            if item is None:
                return False
            await delete_ingredient_row(session, item)
            await session.commit()
            return True

    async def delete_product(self, product_id: str) -> bool:
        """Remove the packaged product only. The ingredient type stays."""
        async with self._session_factory() as session:
            item = await session.get(Product, product_id)
            if item is None:
                return False
            await delete_product_row(session, item)
            await session.commit()
            return True

    async def delete_delivery(self, delivery_id: str) -> bool:
        async with self._session_factory() as session:
            item = await session.get(Delivery, delivery_id)
            if item is None:
                return False
            await session.delete(item)
            await session.commit()
            return True

    async def get_shopping(self, item_id: str) -> ShoppingItem | None:
        async with self._session_factory() as session:
            return await session.scalar(
                select(ShoppingItem)
                .where(ShoppingItem.id == item_id)
                .options(
                    selectinload(ShoppingItem.product).selectinload(Product.ingredient),
                    selectinload(ShoppingItem.ingredient),
                )
            )

    async def get_delivery(self, item_id: str) -> Delivery | None:
        async with self._session_factory() as session:
            return await session.get(Delivery, item_id)

    async def add_shopping_by_name(
        self,
        name: str,
        *,
        category: str | None = None,
        ingredient_id: str | None = None,
        product_id: str | None = None,
    ) -> ShoppingItem:
        async with self._session_factory() as session:
            item = ShoppingItem(
                name=name.strip(),
                category=category,
                ingredient_id=ingredient_id,
                product_id=product_id,
                is_bought=False,
            )
            session.add(item)
            await session.commit()
            await session.refresh(item)
            return item

    async def mark_shopping_bought(self, item_id: str, *, to_stock: bool = True) -> bool:
        async with self._session_factory() as session:
            item = await session.scalar(
                select(ShoppingItem)
                .where(ShoppingItem.id == item_id)
                .options(
                    selectinload(ShoppingItem.product).selectinload(Product.ingredient),
                    selectinload(ShoppingItem.ingredient),
                )
            )
            if item is None:
                return False
            item.is_bought = True
            if to_stock:
                ing_id = item.ingredient_id
                name = item.name
                unit = None
                amount = None
                product_id = item.product_id
                if item.product:
                    product_id = item.product.id
                    if item.product.ingredient_id:
                        ing_id = item.product.ingredient_id
                    name = item.product.name
                    amount = item.product.weight_g
                    unit = "g" if amount is not None else None
                elif item.ingredient:
                    name = item.ingredient.name
                    ing_id = item.ingredient.id
                stock: StockItem | None = None
                if product_id:
                    stock = await session.scalar(
                        select(StockItem).where(StockItem.product_id == product_id)
                    )
                if stock is None and ing_id and not product_id:
                    stock = await session.scalar(
                        select(StockItem).where(
                            StockItem.ingredient_id == ing_id,
                            StockItem.product_id.is_(None),
                        )
                    )
                if stock is None and not product_id:
                    stock = await session.scalar(
                        select(StockItem).where(StockItem.name.ilike(name))
                    )
                if stock is None:
                    stock = StockItem(
                        name=name, ingredient_id=ing_id, product_id=product_id
                    )
                    session.add(stock)
                else:
                    stock.name = name
                    if product_id:
                        stock.product_id = product_id
                    if ing_id and (product_id or stock.product_id is None):
                        stock.ingredient_id = ing_id
                if amount is not None:
                    stock.amount = (stock.amount or 0) + amount
                    stock.unit = unit or stock.unit or "g"
            await session.commit()
            return True

    async def remove_shopping(self, item_id: str) -> bool:
        async with self._session_factory() as session:
            item = await session.get(ShoppingItem, item_id)
            if item is None:
                return False
            await session.delete(item)
            await session.commit()
            return True

    async def deduct_dish_from_stock(self, dish_id: str) -> dict[str, int]:
        """Deduct current version composition from pantry. Returns counters."""
        dish = await self.get_dish(dish_id)
        stats = {"deducted": 0, "depleted": 0, "missing": 0}
        if not dish:
            return stats
        version = None
        for v in dish.versions or []:
            if v.is_current:
                version = v
                break
        if version is None and dish.versions:
            version = dish.versions[0]
        if not version:
            return stats
        for link in version.ingredients or []:
            if not link.ingredient:
                continue
            status = await self.deduct_stock(
                ingredient_id=link.ingredient_id,
                name=link.ingredient.name,
                amount=link.amount,
                unit=link.unit,
            )
            stats[status] = stats.get(status, 0) + 1
        return stats
