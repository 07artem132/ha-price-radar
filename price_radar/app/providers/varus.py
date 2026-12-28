"""Публічний каталог самовивозу Varus."""

import asyncio
import json
import re
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from math import isfinite
from urllib.parse import quote

from aiohttp import ClientError

from ..catalog.varus_categories import VARUS_CATEGORIES
from ..clock import KYIV, Clock
from ..geo import distance_km
from ..http import HostBlocked, HostPaused, HttpClient, HttpResponse
from ..normalize import gtin13, normalize
from ..quantity_offers import PublicQuantityOffer, QuantityTerm
from .base import Coordinates, Offer, ProviderError, Stock, Store
from .catalog import CatalogPage, CatalogSkip

_SITE = "https://varus.ua/"
_CATALOG = _SITE + "api/catalog/vue_storefront_catalog_2/"
_MULTISEARCH = "https://api.multisearch.io/"
_CONFIG = re.compile(rb'"multisearch"\s*:\s*(\{[^{}]*\})')
_MAX_PRODUCTS = 40
_MAX_CATALOG_PAGE = 2500
_PRODUCT_FIELDS = (
    "id,sku,name,url_path,brand_data.name,barCode,fv_image_timestamp,"
    "category.category_id,category.level,category.is_product_category"
)
_FORMAT_ERRORS = (AttributeError, KeyError, TypeError, ValueError, InvalidOperation, OverflowError)


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value


def _id(value: object) -> str:
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal() and value[0] != "0":
        return value
    raise ValueError


def _category(row: dict) -> str | None:
    nodes = row.get("category")
    if not isinstance(nodes, list):
        return None

    # Фід дає рівні без батьківських ID. Два товарні вузли одного рівня
    # не дозволяють довести єдину гілку, навіть якщо глибший рівень лише один.
    by_level: dict[int, str] = {}
    for node in nodes:
        if not isinstance(node, dict):
            return None
        is_product = node.get("is_product_category")
        if is_product is False:
            continue
        level = node.get("level")
        if is_product is not True or type(level) is not int or level < 1:
            return None
        try:
            category = _id(node.get("category_id"))
        except ValueError:
            return None
        if by_level.setdefault(level, category) != category:
            return None

    category = by_level[max(by_level)] if by_level else None
    # Не підміняємо невідомий кінцевий вузол відомим предком.
    return category if category in VARUS_CATEGORIES else None


def _coordinates(row: dict) -> Coordinates:
    lat, lon = float(row["lat"]), float(row["long"])
    if not (isfinite(lat) and isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError
    return lat, lon


def _hits(response: HttpResponse, *, complete: bool) -> list[dict]:
    try:
        envelope = response.json()["hits"]
        hits = envelope["hits"]
        total = envelope.get("total")
        if not isinstance(hits, list):
            raise ValueError
        if complete and total is not None and (total["relation"] != "eq" or total["value"] != len(hits)):
            raise ValueError
        rows = [hit["_source"] for hit in hits]
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError
        return rows
    except _FORMAT_ERRORS as exc:
        raise ProviderError("format_changed") from exc


def _search_ids(response: HttpResponse) -> list[str]:
    try:
        groups = response.json()["results"]
        if not isinstance(groups, list):
            raise ValueError
        ids: dict[str, None] = {}
        for group in groups:
            items = group["items"]
            if not isinstance(items, list):
                raise ValueError
            for variants in items:
                # Пошук може згрупувати варіанти одного товару в підмасив.
                for item in variants if isinstance(variants, list) else (variants,):
                    product_id, _, _ = _text(item["id"]).partition("_")
                    ids[_id(product_id)] = None
                    if len(ids) == _MAX_PRODUCTS:
                        return list(ids)
        return list(ids)
    except _FORMAT_ERRORS as exc:
        raise ProviderError("format_changed") from exc


def _amount(value: object) -> Decimal:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError
    return amount


def _active_price(row: dict, kind: str, today: date) -> tuple[Decimal | None, date | None, date | None]:
    value = row.get(kind)
    if value is None or not (price := _amount(value)):
        return None, None, None
    start = date.fromisoformat(raw_start) if (raw_start := row.get(f"{kind}_from_date")) else None
    if start is not None and today < start:
        return None, None, None
    end = date.fromisoformat(raw_end) if (raw_end := row.get(f"{kind}_to_date")) else None
    if end is not None and today > end:
        return None, None, None
    return price, start, end


def _conditional(row: dict, today: date, now: datetime, weighted: bool, confirmed: bool) -> PublicQuantityOffer | None:
    labels, terms = [], []
    for kind in ("promo_price", "wholesale_price"):
        price, _, end = _active_price(row, kind, today)
        threshold = row.get(f"{kind}_threshold")
        if price is None or threshold is None or not (quantity := _amount(threshold)):
            continue
        unit = "кг" if weighted else "шт"
        label = f"від {quantity.normalize():f} {unit} — {price:.2f} ₴"
        if label not in labels:
            labels.append(label)
        if confirmed and (weighted or quantity == quantity.to_integral_value()):
            until = now + timedelta(hours=24)
            if end is not None:
                until = min(until, datetime.combine(end + timedelta(days=1), time.min, KYIV))
            terms.append(QuantityTerm("threshold", "kg" if weighted else "piece", until, threshold=quantity))
    return PublicQuantityOffer("; ".join(labels), tuple(terms)) if labels else None


def _image(row: dict) -> str | None:
    try:
        sku = _id(row.get("sku"))
    except ValueError:
        return None
    source = f"{_SITE}img/product/294/294/{sku}"
    try:
        stamp = _id(row.get("fv_image_timestamp"))
    except ValueError:
        # Штамп лише оновлює кеш; публічний шлях працює й без нього.
        return source
    return f"{source}?t={stamp}"


def _offer(
    store: Store, product_id: str, row: dict, local: dict, today: date, now: datetime, *,
    category: str | None, catalog: bool = False,
) -> Offer:
    regular = _amount(local["price"])
    special, promo_from, promo_until = _active_price(local, "special_price", today)
    qty = _amount(local["qty"]) if local.get("qty") is not None else None
    in_stock = local.get("in_stock")
    if in_stock is not None and type(in_stock) is not bool:
        raise ValueError
    if catalog and qty is None and in_stock is None:
        stock: Stock = "unknown"
    else:
        stock = "out_of_stock" if in_stock is False or qty == 0 else (
            "running_out" if qty is not None and 1 <= qty <= 2 else "in_stock"
        )
    title, path = _text(row["name"]), _text(row["url_path"])
    weighted = "вагов" in title.casefold()
    condition = _conditional(local, today, now, weighted, in_stock is True or qty is not None and qty > 0)
    # У каталозі нуль замість звичайної ціни не є перекресленою ціною.
    old_price = regular if special is not None and (regular or not catalog) else None
    item = normalize(title, special if special is not None else regular, old_price=old_price, weighted=weighted)
    return Offer(
        chain=store.chain, store_id=store.store_id, price_scope="store", product_id=product_id,
        title=title, url=_SITE + quote(path.lstrip("/")), image=_image(row),
        brand=(row.get("brand_data") or {}).get("name"),
        price=item.price, old_price=item.old_price, size_value=item.size_value, size_unit=item.size_unit,
        unit_price=item.unit_price, unit_price_unit=item.unit_price_unit, stock=stock, stock_qty=qty, category=category,
        ean=gtin13(row.get("barCode") or ""), conditional_offer=condition.text if condition else None, seen_at=now,
        public_quantity=condition,
        weighted=weighted, sale_kind=item.sale_kind, pack_count=item.pack_count,
        promo_from=promo_from if item.old_price is not None else None,
        promo_until=promo_until if item.old_price is not None else None,
    )


def _catalog_offer(
    store: Store, product_id: str, row: dict, local: dict, today: date, now: datetime,
    selected_categories: frozenset[str] | None,
) -> Offer | CatalogSkip:
    category = _category(row)
    # Фільтр фіда збігається і з предками. Рядок враховуємо в залишку,
    # але ціна поза вибраною кінцевою категорією не стає пропозицією.
    if selected_categories is not None and category not in selected_categories:
        return CatalogSkip(product_id, category, "invalid_row")
    regular = local.get("price")
    if regular is None:
        return CatalogSkip(product_id, category, "no_price")
    try:
        offer = _offer(store, product_id, row, local, today, now, category=category, catalog=True)
    except _FORMAT_ERRORS:
        # Якщо рядок не нормалізувався, відрізняємо нечислову ціну від пошкоджених метаданих.
        try:
            _amount(regular)
            if (special := local.get("special_price")) is not None:
                _amount(special)
        except (InvalidOperation, ValueError):
            return CatalogSkip(product_id, category, "invalid_price")
        return CatalogSkip(product_id, category, "invalid_row")
    if offer.price == 0:
        return CatalogSkip(product_id, category, "no_price")
    return offer


class VarusProvider:
    def __init__(self, http: HttpClient, clock: Clock) -> None:
        self._http = http
        self._clock = clock
        self._config_lock = asyncio.Lock()
        self._config: tuple[str, str] | None = None

    async def _get(self, url: str, *, params=None, catalog: bool = False) -> HttpResponse:
        try:
            return await self._http.request(
                "GET", url, params=params, browser_fallback=not catalog, single_attempt=catalog,
            )
        except HostBlocked as exc:
            raise ProviderError("blocked", until=exc.until) from exc
        except (ClientError, OSError) as exc:
            raise ProviderError("unavailable") from exc

    async def _catalog_response(self, index: str, *, catalog: bool = False, **params) -> HttpResponse:
        try:
            response = await self._get(f"{_CATALOG}{index}/_search", params=params, catalog=catalog)
        except HostPaused as exc:
            raise ProviderError("paused", until=exc.until) from exc
        if response.status != 200:
            raise ProviderError("unavailable")
        return response

    async def _catalog(self, index: str, *, complete: bool = False, **params) -> list[dict]:
        return _hits(await self._catalog_response(index, **params), complete=complete)

    async def catalog_page(
        self, store: Store, cursor: str | None, limit: int, *, selected_categories: frozenset[str] | None = None,
    ) -> CatalogPage:
        if selected_categories is not None and not selected_categories:
            raise ProviderError("empty_scope")
        try:
            store_id = _id(store.store_id)
            if store.chain != "varus" or limit <= 0:
                raise ValueError
            field = f"sqpp_data_{store_id}"
            query = f"_exists_:{field}"
            cursor_scope = store_id
            if selected_categories is not None:
                if not selected_categories.issubset(VARUS_CATEGORIES):
                    raise ValueError
                codes = sorted(selected_categories)
                group = codes[0] if len(codes) == 1 else f"({' OR '.join(codes)})"
                query += f" AND category.category_id:{group}"
                cursor_scope = f"selected:{store_id}:{','.join(codes)}"
            last_id = seen = 0
            expected_total = None
            if cursor is not None:
                scope, boundary, count, total = cursor.rsplit(":", 3)
                last_id, seen, expected_total = (int(_id(value)) for value in (boundary, count, total))
                if scope != cursor_scope or not seen < expected_total:
                    raise ValueError
        except _FORMAT_ERRORS as exc:
            raise ProviderError("format_changed") from exc

        if last_id:
            query += f" AND id:>{last_id}"
        limit = min(limit, _MAX_CATALOG_PAGE)
        response = await self._catalog_response(
            "product_v2", catalog=True, q=query, sort="id:asc", size=limit, track_total_hits="true",
            _source_include=f"{_PRODUCT_FIELDS},{field}",
        )
        offers: list[Offer] = []
        skipped: list[CatalogSkip] = []
        now = self._clock.now()
        today = now.astimezone(KYIV).date()
        try:
            data = response.json()
            hits = data["hits"]
            rows, total = hits["hits"], hits["total"]
            remaining = total["value"]
            # `hits.total` стосується поточного фільтра, отже після id-межі це залишок.
            if (data.get("timed_out", False) is not False or data.get("terminated_early", False) is not False
                    or data.get("_shards", {}).get("failed", 0) != 0
                    or total["relation"] != "eq" or type(remaining) is not int or remaining < 0
                    or (selected_categories is None and remaining == 0)
                    or (expected_total is not None and seen + remaining != expected_total)
                    or not isinstance(rows, list) or len(rows) != min(limit, remaining)):
                raise ValueError
            for hit in rows:
                row = hit["_source"]
                product_id = _id(row["id"])
                current_id = int(product_id)
                local = row[field]
                if current_id <= last_id or not isinstance(local, dict):
                    raise ValueError
                last_id = current_id
                result = _catalog_offer(store, product_id, row, local, today, now, selected_categories)
                if isinstance(result, CatalogSkip):
                    skipped.append(result)
                else:
                    offers.append(result)
        except _FORMAT_ERRORS as exc:
            raise ProviderError("format_changed") from exc

        total_rows = seen + remaining
        next_cursor = f"{cursor_scope}:{last_id}:{seen + len(rows)}:{total_rows}" if len(rows) < remaining else None
        return CatalogPage(store.chain, store_id, tuple(offers), tuple(skipped), total_rows, next_cursor)

    async def _search_config(self, rejected: tuple[str, str] | None = None) -> tuple[str, str]:
        async with self._config_lock:
            if self._config is not None and self._config is not rejected:
                return self._config
            self._config = None
            try:
                response = await self._get(_SITE)
            except HostPaused as exc:
                raise ProviderError("paused", until=exc.until) from exc
            if response.status != 200:
                raise ProviderError("unavailable")
            match = _CONFIG.search(response.body)
            if match is None:
                raise ProviderError("format_changed")
            try:
                config = json.loads(match[1])
                self._config = (_id(config["siteId"]), _text(config["apiKey"]))
            except _FORMAT_ERRORS as exc:
                raise ProviderError("format_changed") from exc
            return self._config

    async def _multisearch(self, query: str) -> list[str]:
        config = await self._search_config()
        refreshed = False
        while True:
            site, key = config
            try:
                response = await self._get(_MULTISEARCH, params={
                    "query": query, "id": site, "key": key, "fields": "id", "limit": _MAX_PRODUCTS,
                })
            except HostPaused as exc:
                if exc.status == 403:
                    # Оновлюємо ключ на іншому хості, не повторюючи запит під час паузи.
                    try:
                        await self._search_config(rejected=config)
                    except ProviderError:
                        pass  # Первинна помилка — пауза пошуку, а не стан головної сторінки.
                raise ProviderError("paused", until=exc.until) from exc
            if response.status == 401 and not refreshed:
                config = await self._search_config(rejected=config)
                refreshed = True
                continue
            if response.status == 200:
                return _search_ids(response)
            raise ProviderError("unavailable")

    async def stores(self, home: Coordinates, city: str) -> list[Store]:
        cities = await self._catalog("tms_city", complete=True, size=100, _source_include="id,name,lat,long")
        try:
            located = (row for row in cities if not (row["lat"] is None and row["long"] is None))
            city_match = city.casefold()
            chosen = min(located, key=lambda row: (
                _text(row["name"]).casefold() != city_match, distance_km(home, _coordinates(row)),
            ), default=None)
            if chosen is None:
                return []
            city_id, city_name = _id(chosen["id"]), _text(chosen["name"])
        except _FORMAT_ERRORS as exc:
            raise ProviderError("format_changed") from exc
        shops = await self._catalog(
            "tms_shop", complete=True, q=f"city_id:{city_id}", size=100,
            _source_include="id,city_id,lat,long,delivery_methods.key,is_darkhub,short_name,address",
        )
        stores = []
        try:
            for shop in shops:
                darkhub, methods = shop["is_darkhub"], shop.get("delivery_methods", [])
                if str(darkhub) not in ("0", "1") or not isinstance(methods, list):
                    raise ValueError
                if (_id(shop["city_id"]) != city_id or str(darkhub) != "0"
                        or not any(method["key"] == "PICKUP" for method in methods)):
                    continue
                lat, lon = _coordinates(shop)
                stores.append(Store("varus", _id(shop["id"]), _text(shop["short_name"]),
                                    _text(shop["address"]), lat, lon, city_name))
        except _FORMAT_ERRORS as exc:
            raise ProviderError("format_changed") from exc
        return stores

    async def _products(self, store: Store, ids: list[str]) -> dict[str, Offer]:
        field = f"sqpp_data_{_id(store.store_id)}"
        rows = await self._catalog(
            "product_v2", q=f"id:({' OR '.join(ids)})", size=len(ids),
            _source_include=f"{_PRODUCT_FIELDS},{field}",
        )
        offers = {}
        today, now = self._clock.today(), self._clock.now()
        try:
            for row in rows:
                product_id = _id(row["id"])
                if field in row:
                    offers[product_id] = _offer(store, product_id, row, row[field], today, now, category=_category(row))
        except _FORMAT_ERRORS as exc:
            raise ProviderError("format_changed") from exc
        return offers

    async def search(self, store: Store, query: str, limit: int) -> list[Offer]:
        if limit <= 0 or not (ids := await self._multisearch(query)):
            return []
        offers = await self._products(store, ids)
        return [offers[product_id] for product_id in ids if product_id in offers][:limit]

    async def fetch_offer(self, store: Store, product_ref: str) -> Offer | None:
        try:
            product_id = _id(product_ref)
        except ValueError:
            return None
        return (await self._products(store, [product_id])).get(product_id)

    async def availability(self, store: Store, offers: Sequence[Offer]) -> dict[str, Stock]:
        return {offer.product_key: offer.stock for offer in offers
                if offer.chain == store.chain and offer.store_id == store.store_id}
