"""Перегляд із перевіреної сторінки та локальне підтвердження бібліотеки."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import defaultdict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from .clock import Clock
from .db import Database
from .http import HostPaused, RecipeConnectionError
from .recipe_correspondence import IngredientQuery
from .recipe_ingredients import Ingredient
from .recipe_markup import ParsedRecipe, parse_recipe_page
from .recipe_measures import QuantityRange, normalize_ingredient_text
from .recipe_network import PAGE_BYTES, RecipeNetwork, RecipeResourceError, RobotsRules, recipe_body_reader
from .recipe_urls import RecipeURL, RecipeURLPolicy, RecipeURLRejected, RecipeURLSource, canonical_recipe_link, validate_recipe_url

if TYPE_CHECKING:
    from .recipe_search import RecipeSearchSettings, RecipeSiteProfile

_READER = recipe_body_reader(frozenset({"text/html", "application/xhtml+xml"}), PAGE_BYTES)
_PHOTO = RecipeURLPolicy(re.compile(r"/.+\.(?:avif|gif|jpe?g|png|webp)", re.I))
_PREVIEW_LIMIT = 16
_PREVIEW_DISH_LIMIT = 100
_PREVIEW_TTL = timedelta(minutes=15)
_EXPIRED = "Попередній перегляд більше не чинний. Відкрийте його знову"
_ISSUES = {
    "invalid_encoding": "Не вдалося прочитати кодування сторінки",
    "name_too_long": "Назва рецепта перевищує 200 символів",
    "ingredient_too_long": "Рядок складника перевищує 500 символів",
    "too_many_ingredients": "У рецепті понад 100 рядків складників",
    "page_too_large": "Сторінка рецепта перевищує 2 МіБ",
}


class RecipeLibraryError(ValueError):
    def __init__(self, status: int, message: str, **details):
        super().__init__(message)
        self.status = status
        self.details = details


@dataclass(frozen=True, slots=True)
class _Dish:
    data: dict
    signature: str


@dataclass(frozen=True, slots=True)
class _Preview:
    profile: "RecipeSiteProfile"
    page_key: str
    source_url: str
    dishes: dict[str, _Dish]
    expires: datetime


@dataclass(slots=True)
class _Operation:
    profile: "RecipeSiteProfile"
    reason: RecipeLibraryError | None = None


def _photo(value: str, profile: "RecipeSiteProfile", *, base: RecipeURL | None = None) -> str | None:
    try:
        host = urlsplit(value).hostname
        if host is None:
            source = profile.source
        elif host in (profile.source.host, *profile.source.aliases, *profile.photo_hosts):
            # На відміну від GET сторінки, зберігаємо точний перевірений хост фото.
            source = RecipeURLSource(host)
        else:
            return None
        return str(validate_recipe_url(value, source, _PHOTO, base=base).url)
    except (ValueError, UnicodeError):
        return None


def _quantity(value: Fraction | QuantityRange | None) -> str | dict | None:
    if isinstance(value, QuantityRange):
        return {"minimum": str(value.minimum), "maximum": str(value.maximum)}
    return str(value) if value is not None else None


def _ingredient(row: Ingredient) -> dict:
    return {"raw": row.raw, "quantity": _quantity(row.quantity), "unit": row.unit, "product": row.product,
            "note": row.note, "clarification": row.clarification}


def _dish(parsed: ParsedRecipe, profile: "RecipeSiteProfile", target: RecipeURL) -> _Dish:
    data = {
        "dish_key": parsed.dish_key, "title": parsed.name,
        "servings": str(parsed.servings) if parsed.servings is not None else None,
        "times": [{"kind": time.kind, "seconds": str(time.seconds)} for time in parsed.times],
        "ingredients": [_ingredient(row) for row in parsed.ingredients],
        "photo_url": next((url for value in parsed.image_candidates if (url := _photo(value, profile, base=target))), None),
    }
    fingerprint = {**data, "ingredients": sorted(normalize_ingredient_text(row.raw) for row in parsed.ingredients)}
    return _Dish(data, hashlib.sha256(json.dumps(fingerprint, sort_keys=True).encode()).hexdigest())


def _ingredient_ids(rows: list[dict], previous: list[dict] | tuple = ()) -> list[dict]:
    by_raw = defaultdict(deque)
    for row in previous:
        by_raw[normalize_ingredient_text(row["raw"])].append(row)
    result = []
    for row in rows:
        matches = by_raw[normalize_ingredient_text(row["raw"])]
        if matches:
            old = matches.popleft()
            kept = {**row, "id": old["id"]}
            if "query_override" in old:
                kept["query_override"] = old["query_override"]
            result.append(kept)
        else:
            result.append({"id": str(uuid4()), **row})
    return result


def _uuid(value: object) -> UUID:
    if isinstance(value, str) and len(value) == 36:
        try:
            return UUID(value)
        except ValueError:
            pass
    raise RecipeLibraryError(400, "Некоректний ідентифікатор рецепта")


def _revision(value: object) -> int:
    if type(value) is not int or not 1 <= value < 2**63:
        raise RecipeLibraryError(400, "Потрібна актуальна ревізія рецепта")
    return value


class RecipeLibrary:
    def __init__(self, network: RecipeNetwork, settings: Callable[[], "RecipeSearchSettings"], clock: Clock,
                 database: Database):
        self._network, self._settings, self._clock, self._database = network, settings, clock, database
        self._previews: dict[UUID, _Preview] = {}
        self._running: dict[asyncio.Task, _Operation] = {}
        self._watcher: asyncio.Task | None = None

    def _enabled(self) -> "RecipeSearchSettings":
        settings = self._settings()
        if not settings.enabled:
            raise RecipeLibraryError(403, "Рецепти вимкнено")
        return settings

    @staticmethod
    def _active(settings: "RecipeSearchSettings", profile: "RecipeSiteProfile") -> bool:
        return any(candidate.enabled and candidate == profile for candidate in settings.profiles)

    def _guard(self, profile: "RecipeSiteProfile") -> None:
        if not self._active(self._enabled(), profile):
            raise RecipeLibraryError(409, "Налаштування джерела змінилися. Відкрийте новий перегляд")

    def settings_changed(self) -> None:
        settings = self._settings()
        now = self._clock.now()
        for token, preview in tuple(self._previews.items()):
            if not settings.enabled or preview.expires <= now or not self._active(settings, preview.profile):
                del self._previews[token]
        for task, operation in self._running.items():
            if operation.reason is not None:
                continue
            if not settings.enabled:
                operation.reason = RecipeLibraryError(403, "Рецепти вимкнено")
            elif not self._active(settings, operation.profile):
                operation.reason = RecipeLibraryError(409, "Налаштування джерела змінилися. Відкрийте новий перегляд")
            else:
                continue
            task.cancel()

    async def close(self) -> None:
        tasks = tuple(self._running)
        if (watcher := self._watcher) is not None:
            self._watcher = None
            tasks += (watcher,)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._previews.clear()

    async def _watch_settings(self) -> None:
        while True:
            await self._clock.sleep(0.25)
            self.settings_changed()

    async def _run(self, profile: "RecipeSiteProfile", action, *args):
        if len(self._running) >= _PREVIEW_LIMIT:
            raise RecipeLibraryError(429, "Забагато одночасних дій з рецептами")
        operation = _Operation(profile)
        task = asyncio.create_task(action(*args))
        self._running[task] = operation
        if self._watcher is None:
            self._watcher = asyncio.create_task(self._watch_settings())
        try:
            return await task
        except asyncio.CancelledError:
            if operation.reason is not None:
                raise operation.reason from None
            raise
        finally:
            del self._running[task]
            if not self._running and (watcher := self._watcher) is not None:
                self._watcher = None
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

    async def preview(self, payload: dict) -> dict:
        settings = self._enabled()
        if payload.keys() != {"url"} or not isinstance(url := payload["url"], str):
            raise RecipeLibraryError(400, "Уведіть HTTPS-адресу рецепта")
        self.settings_changed()
        try:
            if len(url) > 2048:
                raise ValueError
            host = urlsplit(url).hostname
        except ValueError:
            raise RecipeLibraryError(400, "Некоректна адреса рецепта") from None
        profile = next((site for site in settings.profiles if site.enabled
                        and host in (site.source.host, *site.source.aliases)), None)
        if profile is None:
            raise RecipeLibraryError(400, "Адреса не належить до ввімкненого сайту рецептів")
        try:
            target = validate_recipe_url(url, profile.source, profile.recipe_policy)
        except RecipeURLRejected as exc:
            raise RecipeLibraryError(400, str(exc)) from None
        return await self._run(profile, self._preview, profile, target, settings.robots_ttl)

    async def _preview(self, profile: "RecipeSiteProfile", target: RecipeURL, ttl: timedelta) -> dict:
        host_hint = None

        def before_start(rules: RobotsRules) -> None:
            nonlocal host_hint
            self._guard(profile)
            host_hint = rules.host_hint

        try:
            response = await self._network.request("GET", target, profile.source, read_body=_READER,
                                                   ttl=ttl, revision=profile.revision, before_start=before_start)
        except HostPaused as exc:
            raise RecipeLibraryError(429, "Сайт тимчасово призупинено", until=exc.until.isoformat()) from None
        except (RecipeConnectionError, RecipeResourceError) as exc:
            raise RecipeLibraryError(502, str(exc)) from None
        page = parse_recipe_page(response.body)
        self._guard(profile)
        issues = [_ISSUES[issue] for issue in page.issues]
        if not page.recipes:
            raise RecipeLibraryError(422, issues[0] if issues else "Не знайдено структурованого рецепта")
        if len(page.recipes) > _PREVIEW_DISH_LIMIT:
            raise RecipeLibraryError(422, f"На одній сторінці понад {_PREVIEW_DISH_LIMIT} страв")
        source_url = canonical_recipe_link(target, profile.source, profile.recipe_policy,
                                           robots_host=host_hint, canonical=page.canonical)
        normalized = target.url.with_path(target.url.raw_path.rstrip("/") or "/", encoded=True, keep_query=True)
        token = uuid4()
        dishes = {recipe.dish_key: _dish(recipe, profile, target) for recipe in page.recipes}
        if len(self._previews) >= _PREVIEW_LIMIT:
            del self._previews[next(iter(self._previews))]
        self._previews[token] = _Preview(profile, str(normalized), source_url, dishes, self._clock.now() + _PREVIEW_TTL)
        return {"preview_id": str(token), "source": profile.source.host, "source_url": source_url,
                "site_name": profile.name, "dishes": [dish.data for dish in dishes.values()], "issues": issues}

    def _selected(self, token: object, key: object) -> tuple[_Preview, _Dish]:
        self._enabled()
        self.settings_changed()
        if (preview := self._previews.get(_uuid(token))) is None:
            raise RecipeLibraryError(409, _EXPIRED)
        if not isinstance(key, str) or (dish := preview.dishes.get(key)) is None:
            raise RecipeLibraryError(400, "Виберіть страву з попереднього перегляду")
        return preview, dish

    def preview_photo(self, token: object, key: object) -> str | None:
        _, dish = self._selected(token, key)
        return dish.data["photo_url"]

    async def confirm(self, payload: dict) -> tuple[int, dict]:
        self._enabled()
        mode = payload.get("mode", "save")
        keys = {"preview_id", "dish_key"} | ({"mode"} if "mode" in payload else set())
        if mode == "update":
            keys |= {"id", "revision"}
        if mode not in ("save", "update", "separate") or payload.keys() != keys:
            raise RecipeLibraryError(400, "Підтвердьте лише рецепт із попереднього перегляду")
        preview, dish = self._selected(payload["preview_id"], payload["dish_key"])
        target = (_uuid(payload["id"]), _revision(payload["revision"])) if mode == "update" else None
        return await self._run(preview.profile, self._write, preview, dish, mode, target)

    def _guard_preview(self, preview: _Preview) -> None:
        self._guard(preview.profile)
        if preview.expires <= self._clock.now():
            raise RecipeLibraryError(409, _EXPIRED)

    async def _write(self, preview: _Preview, dish: _Dish, mode: str, target: tuple[UUID, int] | None) -> tuple[int, dict]:
        host, page = preview.profile.source.host, preview.page_key
        data = dish.data
        key = data["dish_key"]
        async with self._database.acquire() as conn, conn.transaction():
            # Серіалізуємо нові імпорти сторінки: без цього два підтвердження обійшли б неоднозначний збіг.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", page)
            rows = await conn.fetch("""
                SELECT * FROM recipes
                WHERE source_key = $1 AND page_key = $2 AND (
                    dish_key = $3 OR current_dish_key = $3
                    OR ($3 LIKE 'sha256:%' AND dish_key LIKE 'sha256:%' AND lower(title) = lower($4))
                ) ORDER BY id FOR UPDATE
            """, host, page, key, data["title"])
            exact = next((row for row in rows if row["current_dish_key"] == key), None)
            original = next((row for row in rows if row["dish_key"] == key), None)
            self._guard_preview(preview)
            if target is not None:
                previous = next((row for row in rows if row["id"] == target[0]), None)
                if previous is None or (exact or original) is not None and (exact or original)["id"] != target[0]:
                    raise self._choices(rows)
                if previous["revision"] != target[1]:
                    raise RecipeLibraryError(409, "Рецепт вже змінився", current=self._payload(previous))
            elif exact is not None and exact["import_signature"] == dish.signature:
                return 200, self._payload(exact)
            elif exact is not None or original is not None or (rows and mode != "separate"):
                raise self._choices([exact or original] if exact or original else rows,
                                    separate=exact is None and original is None)
            else:
                previous = None
            ingredients = _ingredient_ids(data["ingredients"], previous["ingredients"] if previous is not None else ())
            servings = Decimal(data["servings"]) if data["servings"] is not None else None
            seconds = kind = None
            if data["times"]:
                time = data["times"][0]
                duration = Decimal(time["seconds"])
                if 0 <= duration < 2**31 and duration == duration.to_integral_value():
                    seconds, kind = int(duration), time["kind"]
            values = (data["title"], servings, seconds, kind, data["times"], ingredients, data["photo_url"], key,
                      dish.signature)
            if previous is not None:
                row = await conn.fetchrow("""
                    UPDATE recipes SET title=$1, servings=$2, time_seconds=$3, time_kind=$4, times=$5,
                        ingredients=$6, photo_url=$7, current_dish_key=$8, import_signature=$9, revision=revision+1
                    WHERE id=$10 RETURNING *
                """, *values, previous["id"])
            else:
                row = await conn.fetchrow("""
                    INSERT INTO recipes (title, servings, time_seconds, time_kind, times, ingredients, photo_url,
                        current_dish_key, import_signature, source_key, page_key, site_name, source_url, dish_key)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$8) RETURNING *
                """, *values, host, page, preview.profile.name, preview.source_url)
            self._guard_preview(preview)
        return (200 if previous is not None else 201), self._payload(row)

    def _choices(self, rows, *, separate=True) -> RecipeLibraryError:
        return RecipeLibraryError(409, "Склад або дані страви змінилися. Виберіть, як її зберегти",
                                  candidates=[self._payload(row) for row in rows], separate=separate)

    def _payload(self, row, *, summary=False, settings: "RecipeSearchSettings | None" = None) -> dict:
        result = {key: row[key] for key in ("revision", "title", "site_name", "source_url", "source_key", "times")}
        result["id"] = str(row["id"])
        result["servings"] = str(row["servings"]) if row["servings"] is not None else None
        result["photo_url"] = None
        if row["photo_url"]:
            profile = next((site for site in (settings or self._settings()).profiles if site.enabled
                            and site.source.host == row["source_key"]), None)
            if profile is not None:
                try:
                    validate_recipe_url(row["source_url"], profile.source, profile.recipe_policy)
                except RecipeURLRejected:
                    pass
                else:
                    result["photo_url"] = _photo(row["photo_url"], profile)
        if not summary:
            result["ingredients"] = [
                {key: value for key, value in ingredient.items() if key != "query_override"}
                if "query_override" in ingredient else ingredient
                for ingredient in row["ingredients"]
            ]
        return result

    async def list(self) -> list[dict]:
        self._enabled()
        async with self._database.acquire() as conn:
            rows = await conn.fetch("""
                SELECT id, revision, title, site_name, source_url, source_key, times, servings, photo_url
                FROM recipes ORDER BY lower(title), id
            """)
        settings = self._enabled()
        return [self._payload(row, summary=True, settings=settings) for row in rows]

    @staticmethod
    def _queries(row) -> list[IngredientQuery]:
        return [IngredientQuery.from_product(item["product"], item["clarification"], item["note"])
                for item in row["ingredients"]]

    @staticmethod
    async def _memory(conn, keys: set[str]) -> dict:
        if not keys:
            return {}
        entries = await conn.fetch("""
            SELECT product_key, query, revision FROM recipe_query_memory WHERE product_key = ANY($1::text[])
        """, tuple(keys))
        return {entry["product_key"]: entry for entry in entries}

    def _details(self, row, queries: list[IngredientQuery], remembered: dict,
                 settings: "RecipeSearchSettings") -> dict:
        result = self._payload(row, settings=settings)
        for index, (stored, query) in enumerate(zip(row["ingredients"], queries, strict=True)):
            entry = remembered.get(query.key)
            if override := stored.get("query_override"):
                text, source = override, "row"
            elif entry and (text := entry["query"]):
                source = "memory"
            elif text := query.automatic:
                source = "automatic"
            else:
                text, source = None, "unresolved"
            result["ingredients"][index] = {**result["ingredients"][index], "correspondence": {
                "query": text, "source": source, "choices": query.choices, "can_remember": query.key is not None,
                "memory_revision": str(entry["revision"]) if entry else None,
            }}
        return result

    async def get_many(self, values: Sequence[str]) -> list[dict]:
        self._enabled()
        ids = tuple(map(_uuid, values))
        if not ids:
            return []
        async with self._database.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            rows = {row["id"]: row for row in await conn.fetch("SELECT * FROM recipes WHERE id=ANY($1::uuid[])", ids)}
            if len(rows) != len(set(ids)):
                raise RecipeLibraryError(404, "Рецепт не знайдено")
            queries = {key: self._queries(row) for key, row in rows.items()}
            memory = await self._memory(conn, {query.key for batch in queries.values() for query in batch if query.key})
        settings = self._enabled()
        return [self._details(rows[key], queries[key], memory, settings) for key in ids]

    async def get(self, value: str) -> dict:
        rows = await self.get_many((value,))
        return rows[0]

    async def ingredient_query(self, value: str, row_id: str, payload: dict) -> str | None:
        if payload.keys() != {"revision", "memory_revision"}:
            raise RecipeLibraryError(400, "Потрібні актуальні ревізії рецепта та запиту")
        revision, ingredient_id = _revision(payload["revision"]), str(_uuid(row_id))
        memory = None if payload["memory_revision"] is None else str(_uuid(payload["memory_revision"]))
        recipe = await self.get(value)
        ingredient = next((item for item in recipe["ingredients"] if item["id"] == ingredient_id), None)
        if recipe["revision"] != revision or (
            ingredient is not None and ingredient["correspondence"]["memory_revision"] != memory
        ):
            raise RecipeLibraryError(409, "Рецепт або запам'ятований запит змінився", current=recipe)
        if ingredient is None:
            raise RecipeLibraryError(404, "Складник не знайдено")
        return ingredient["correspondence"]["query"]

    async def change_query(self, value: str, row_id: str, payload: dict) -> dict:
        self._enabled()
        action = payload.get("action")
        fields = {"revision", "memory_revision", "action"}
        if action not in ("correct", "remember", "reset") or payload.keys() != (
            fields if action == "reset" else fields | {"query"}
        ):
            raise RecipeLibraryError(400, "Виберіть виправлення, запам'ятовування або скидання")
        recipe_id, ingredient_id = _uuid(value), str(_uuid(row_id))
        revision = _revision(payload["revision"])
        memory_revision = None if payload["memory_revision"] is None else _uuid(payload["memory_revision"])
        async with self._database.acquire() as conn, conn.transaction():
            row = await conn.fetchrow("SELECT * FROM recipes WHERE id=$1 FOR UPDATE", recipe_id)
            self._enabled()
            if row is None:
                raise RecipeLibraryError(404, "Рецепт не знайдено")
            ingredients = row["ingredients"]
            index = next((i for i, item in enumerate(ingredients) if item["id"] == ingredient_id), None)
            queries = self._queries(row)
            keys = {query.key for query in queries if query.key}
            if index is not None and (key := queries[index].key) is not None:
                await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 1))", key)
            memory = await self._memory(conn, keys)
            settings = self._enabled()
            if row["revision"] != revision:
                raise RecipeLibraryError(409, "Рецепт вже змінився", current=self._details(row, queries, memory, settings))
            if index is None:
                raise RecipeLibraryError(404, "Складник не знайдено")
            query, item = queries[index], ingredients[index]
            entry = memory.get(query.key)
            if memory_revision != (entry["revision"] if entry else None):
                raise RecipeLibraryError(409, "Запам'ятований запит змінився",
                                         current=self._details(row, queries, memory, settings))
            if action == "remember" and query.key is None:
                raise RecipeLibraryError(400, "Неоднозначний складник можна виправити лише в цьому рядку")
            text = None
            if action != "reset":
                try:
                    text = query.manual(payload["query"])
                except ValueError as exc:
                    raise RecipeLibraryError(400, str(exc)) from None
            changed = False
            if action == "remember" and (entry is None or entry["query"] != text) or (
                action == "reset" and entry is not None and entry["query"] is not None
            ):
                memory[query.key] = await conn.fetchrow("""
                    INSERT INTO recipe_query_memory (product_key, query, revision) VALUES ($1,$2,$3)
                    ON CONFLICT (product_key) DO UPDATE SET query=excluded.query, revision=excluded.revision
                    RETURNING query, revision
                """, query.key, text, uuid4())
                changed = True
            override = text if action == "correct" else None
            if item.get("query_override") != override:
                if override is None:
                    del item["query_override"]
                else:
                    item["query_override"] = override
                changed = True
            if changed:
                row = await conn.fetchrow("""
                    UPDATE recipes SET ingredients=$1, revision=revision+1 WHERE id=$2 RETURNING *
                """, ingredients, recipe_id)
            settings = self._enabled()
            return self._details(row, queries, memory, settings)

    async def delete(self, value: object, payload: dict) -> None:
        self._enabled()
        if payload.keys() != {"confirm", "revision"} or payload["confirm"] is not True:
            raise RecipeLibraryError(400, "Підтвердьте видалення рецепта")
        key, revision = _uuid(value), _revision(payload["revision"])
        async with self._database.acquire() as conn, conn.transaction():
            row = await conn.fetchrow("SELECT * FROM recipes WHERE id=$1 FOR UPDATE", key)
            self._enabled()
            if row is None:
                raise RecipeLibraryError(404, "Рецепт не знайдено")
            if row["revision"] != revision:
                raise RecipeLibraryError(409, "Рецепт вже змінився", current=self._payload(row))
            await conn.execute("DELETE FROM recipes WHERE id=$1", key)
            self._enabled()
