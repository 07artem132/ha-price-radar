"""Публічний каталог мереж zakaz.ua."""

import json
import logging
import re
from collections.abc import Callable, Sequence
from datetime import date, datetime
from decimal import Decimal, DecimalException
from hashlib import blake2b
from math import isfinite
from urllib.parse import quote

from aiohttp import ClientError

from ..clock import Clock
from ..http import HostBlocked, HostPaused, HttpClient
from ..media import is_provider_cdn
from ..normalize import gtin13, normalize
from .base import Coordinates, Offer, ProviderError, Stock, Store
from .catalog import CatalogPage, CatalogSkip

LOGGER = logging.getLogger(__name__)
_NOT_FOUND = object()
STORES_URL = "https://stores-api.zakaz.ua/stores/"
_CATEGORY_ID = re.compile(r"[A-Za-z0-9_-]+")
_FINGERPRINT = re.compile(r"[0-9a-f]{32}")
ZAKAZ_CHAINS = {
    "alcohub": "АлкоХаб", "auchan": "Ашан", "biotus": "Біотус", "chudomarket": "Чудо Маркет",
    "cosmos": "Космос", "ekomarket": "ЕКО Маркет", "epicentr": "Епіцентр", "grono": "Гроно",
    "ideal": "Ідеал", "kharkiv": "Харків", "klass": "Клас", "masterzoo": "МастерЗоо",
    "megamarket": "Мегамаркет", "metro": "МЕТРО", "novus": "Новус", "okwine": "Оквайн",
    "onde": "ОнДе", "tavriav": "Таврія В", "torba": "Торба", "ultramarket": "Ультрамаркет",
    "vostorg": "Восторг", "winetime": "Вайнтайм", "zaraz": "За Раз",
}


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value


def _coordinate(value: object, maximum: int) -> float:
    result = float(value)
    if not isfinite(result) or not -maximum <= result <= maximum:
        raise ValueError
    return result


def _store(row: dict) -> Store | None:
    chain = _text(row["retail_chain"])
    if chain not in ZAKAZ_CHAINS or row.get("is_active") is False:
        return None
    address = row["address"]
    coords = address["coords"]
    street = address["street"]
    if coords is None or street == "":
        return None
    street = _text(street)
    building = address.get("building")
    return Store(
        chain=chain, store_id=_text(row["id"]), name=_text(row["name"]),
        address=f"{street}, {building}" if building else street,
        lat=_coordinate(coords["lat"], 90), lon=_coordinate(coords["lng"], 180),
        city=address.get("city"),
    )


def _money(value: object) -> Decimal:
    if type(value) is not int or value < 0:
        raise ValueError
    return Decimal(value).scaleb(-2)


def _stock(row: dict, *, catalog: bool = False) -> Stock:
    in_stock, available = row.get("in_stock"), row.get("available_for_cart")
    if in_stock is False or available is False:
        return "out_of_stock"
    label = row.get("verbose_stock")
    if label in ("running_out", "low_stock"):
        return "running_out"
    if catalog:
        if label == "not_in_stock":
            return "out_of_stock"
        if in_stock is not True and available is not True and label != "in_stock":
            return "unknown"
    return "in_stock"


def _image(row: dict) -> str | None:
    images = row.get("img")
    if not isinstance(images, dict):
        return None
    return next((source for key in ("s350x350", "s200x200", "s150x150", "s1350x1350")
                 if is_provider_cdn(source := images.get(key))), None)


def _due_date(value: object) -> date | None:
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _offer(store: Store, row: dict, seen_at: datetime, *, catalog: bool = False) -> Offer:
    ean = _text(row["ean"])
    price = _money(row["price"])
    discount = row.get("discount") or {}
    old_amount = discount.get("old_price") if discount.get("status") is True else None
    old_price = _money(old_amount) if old_amount is not None else None
    title = _text(row["title"])
    weight = row.get("weight")
    weighted = row.get("unit") == "kg"
    item = normalize(title, price, old_price=old_price, weighted=weighted,
                     size_value=weight if type(weight) in (int, float) else None, size_unit="g")
    return Offer(
        chain=store.chain, store_id=store.store_id, price_scope="store", product_id=ean,
        ean=gtin13(ean), title=title, price=item.price, old_price=item.old_price, brand=row.get("brand"),
        url=_text(row["web_url"]), image=_image(row), stock=_stock(row, catalog=catalog), seen_at=seen_at,
        size_value=item.size_value, size_unit=item.size_unit, unit_price=item.unit_price,
        unit_price_unit=item.unit_price_unit, category=_catalog_category(row) if catalog else row.get("category"),
        conditional_offer=row.get("conditional_offer"), weighted=weighted,
        sale_kind=item.sale_kind, pack_count=item.pack_count, explicit_package=item.explicit_package,
        explicit_pack_count=item.explicit_pack_count, regular_price=discount.get("status") is False,
        promo_until=_due_date(discount.get("due_date")) if item.old_price is not None else None,
    )


def _parse_rows[T](
    value: object, parse: Callable[[dict], T | None], *, limit: int | None = None, strict: bool = False,
) -> list[T]:
    if not isinstance(value, list):
        raise ProviderError("format_changed")
    results = []
    invalid = 0
    for row in value:
        try:
            item = parse(row)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
            if strict:
                raise ProviderError("format_changed") from exc
            invalid += 1
            continue
        if item is not None:
            results.append(item)
            if len(results) == limit:
                break
    if invalid:
        LOGGER.warning("Пропущено записи zakaz.ua з невідомим форматом: %d", invalid)
    if value and invalid == len(value):
        raise ProviderError("format_changed")
    return results


def _category_id(value: object) -> bool:
    return isinstance(value, str) and _CATEGORY_ID.fullmatch(value) is not None


def _catalog_category(row: dict) -> str | None:
    category = row.get("category_id", row.get("category"))
    return category if _category_id(category) else None


def _catalog_roots(tree: object, excluded: frozenset[str]) -> list[str]:
    if not isinstance(tree, list) or not tree:
        raise ProviderError("format_changed")
    roots = [_tree_id(node, None) for node in tree]
    root_ids = set(roots)
    # В одній філії може не бути частини розділів мережі. Вкладений замість кореневого — зміна схеми.
    if len(roots) != len(root_ids):
        raise ProviderError("format_changed")

    # Дерево доводить, що корінь не є дочірнім вузлом іншої гілки.
    pending = [(node, frozenset({root})) for node, root in zip(tree, roots)]
    while pending:
        node, ancestors = pending.pop()
        for child in node["children"]:
            child_id = _tree_id(child, node["id"])
            if child_id in root_ids or child_id in ancestors or child_id in excluded:
                raise ProviderError("format_changed")
            pending.append((child, ancestors | {child_id}))

    allowed = [root for root in roots if root not in excluded]
    if not allowed:
        raise ProviderError("empty_scope")
    return allowed


def _tree_id(node: object, parent: str | None) -> str:
    if (not isinstance(node, dict) or not _category_id(node.get("id"))
            or node.get("parent_id", parent) != parent or not isinstance(node.get("children"), list)):
        raise ProviderError("format_changed")
    return node["id"]


def _read_catalog_cursor(cursor: str, scope: list) -> tuple[list[str], int, int | None, list[str]]:
    try:
        saved_scope, roots, page, count, fingerprints = json.loads(cursor)
    except (TypeError, ValueError) as exc:
        raise ProviderError("format_changed") from exc
    _, _, _, size, excluded = scope
    if (saved_scope != scope or not isinstance(roots, list) or not roots
            or not all(_category_id(root) for root in roots) or len(set(roots)) != len(roots)
            or not set(roots).isdisjoint(excluded)
            or type(page) is not int or page < 1 or not isinstance(fingerprints, list)
            or len(fingerprints) != page - 1
            or not all(isinstance(value, str) and _FINGERPRINT.fullmatch(value) for value in fingerprints)
            or (page == 1 and count is not None)
            or (page > 1 and (type(count) is not int or count <= (page - 1) * size))):
        raise ProviderError("format_changed")
    return roots, page, count, fingerprints


def _catalog_scope(data: dict, store: Store) -> bool:
    return (data.get("store_id", store.store_id) == store.store_id
            and data.get("retail_chain", store.chain) == store.chain)


def _catalog_rows(data: object, store: Store, root: str, page: int, size: int,
                  expected: int | None) -> tuple[int, list]:
    if not isinstance(data, dict) or not _catalog_scope(data, store):
        raise ProviderError("format_changed")
    count, categories, rows = data.get("count"), data.get("categories"), data.get("results")
    offset = (page - 1) * size
    if (type(count) is not int or count < offset or (page > 1 and count == offset)
            or (expected is not None and count != expected) or not isinstance(rows, list)
            or len(rows) != min(size, count - offset) or not isinstance(categories, list)):
        raise ProviderError("format_changed")
    if categories:
        if (len(categories) != 1 or not isinstance(categories[0], dict) or categories[0].get("id") != root
                or categories[0].get("count", count) != count):
            raise ProviderError("format_changed")
    elif count and data.get("count_available") != 0:
        # У ZAKAZ дерево у відповіді може бути порожнім навіть за ненульового count,
        # якщо жоден товар не доступний; ціни все одно прив'язані до URL магазину й кореня.
        raise ProviderError("format_changed")
    return count, rows


def _catalog_offer(store: Store, row: dict, sku: str, seen_at: datetime) -> Offer | CatalogSkip:
    category = _catalog_category(row)
    price = row.get("price")
    if price is None:
        return CatalogSkip(sku, category, "no_price")
    if type(price) is not int or price <= 0 or row.get("currency", "uah") != "uah":
        return CatalogSkip(sku, category, "invalid_price")
    try:
        return _offer(store, row, seen_at, catalog=True)
    except (AttributeError, DecimalException, KeyError, TypeError, ValueError, OverflowError):
        return CatalogSkip(sku, category, "invalid_row")


class ZakazProvider:
    def __init__(self, http: HttpClient, clock: Clock) -> None:
        self._http = http
        self._clock = clock

    async def _get(self, url: str, *, params=None, allow_not_found=False, catalog=False):
        try:
            response = await self._http.request("GET", url, params=params, browser_fallback=not catalog,
                                                single_attempt=catalog)
        except HostPaused as exc:
            raise ProviderError("paused", until=exc.until) from exc
        except HostBlocked as exc:
            raise ProviderError("blocked", until=exc.until) from exc
        except (ClientError, OSError) as exc:
            raise ProviderError("unavailable") from exc
        if response.status == 404 and allow_not_found:
            return _NOT_FOUND
        if not 200 <= response.status < 300:
            raise ProviderError("unavailable")
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderError("format_changed") from exc

    async def stores(self, home: Coordinates, city: str) -> list[Store]:
        # Один глобальний каталог для всіх мереж zakaz.ua, без передавання дому.
        return _parse_rows(await self._get(STORES_URL), _store, strict=True)

    async def catalog_page(
        self, store: Store, cursor: str | None, limit: int, *, excluded_roots: frozenset[str] = frozenset(),
    ) -> CatalogPage:
        if (store.chain not in ZAKAZ_CHAINS or not _category_id(store.store_id)
                or type(limit) is not int or limit < 1
                or not all(_category_id(root) for root in excluded_roots)):
            raise ProviderError("format_changed")
        size = min(limit, 100)
        scope = [1, store.chain, store.store_id, size, sorted(excluded_roots)]
        url = f"{STORES_URL}{quote(store.store_id, safe='')}/categories/"
        if cursor is None:
            roots = _catalog_roots(await self._get(url, catalog=True), excluded_roots)
            page, expected, fingerprints = 1, None, []
        else:
            roots, page, expected, fingerprints = _read_catalog_cursor(cursor, scope)
        root = roots[0]
        data = await self._get(f"{url}{root}/products/", params={"page": page, "per_page": size}, catalog=True)
        count, rows = _catalog_rows(data, store, root, page, size, expected)

        seen_at = self._clock.now()
        skus: set[str] = set()
        offers, skipped = [], []
        for row in rows:
            sku = row.get("ean") if isinstance(row, dict) else None
            if not isinstance(sku, str) or not sku.strip() or sku in skus or not _catalog_scope(row, store):
                raise ProviderError("format_changed")
            skus.add(sku)
            item = _catalog_offer(store, row, sku, seen_at)
            if isinstance(item, Offer):
                offers.append(item)
            else:
                skipped.append(item)

        done = (page - 1) * size + len(rows) == count
        next_cursor = None
        if fingerprints or not done:
            # Повтор тих самих SKU є циклом, навіть якщо API змінив порядок чи ціну.
            stamp = blake2b(json.dumps(sorted(skus)).encode(), digest_size=16).hexdigest()
            if stamp in fingerprints:
                raise ProviderError("format_changed")
            if not done:
                fingerprints.append(stamp)
                next_cursor = json.dumps([scope, roots, page + 1, count, fingerprints], separators=(",", ":"))
        if done and len(roots) > 1:
            next_cursor = json.dumps([scope, roots[1:], 1, None, []], separators=(",", ":"))
        # Джерело рахує входження в кожному корені, а не унікальні SKU всього маршруту.
        # Повтор між коренями повертаємо для членства; денна точка об'єднується за сирим EAN.
        return CatalogPage(store.chain, store.store_id, tuple(offers), tuple(skipped), None, next_cursor,
                           root=root, root_total=count, root_done=done)

    async def search(self, store: Store, query: str, limit: int) -> list[Offer]:
        if limit <= 0:
            return []
        url = f"{STORES_URL}{quote(store.store_id, safe='')}/products/search/"
        data = await self._get(url, params={"q": query})
        seen_at = self._clock.now()
        return _parse_rows(data.get("results") if isinstance(data, dict) else None,
                           lambda row: _offer(store, row, seen_at), limit=limit)

    async def fetch_offer(self, store: Store, product_ref: str) -> Offer | None:
        url = f"{STORES_URL}{quote(store.store_id, safe='')}/products/{quote(product_ref, safe='')}/"
        data = await self._get(url, allow_not_found=True)
        if data is _NOT_FOUND:
            return None
        row = data.get("product") if isinstance(data, dict) else None
        return _parse_rows([row], lambda value: _offer(store, value, self._clock.now()))[0]

    async def availability(self, store: Store, offers: Sequence[Offer]) -> dict[str, Stock]:
        # Zakaz повертає наявність разом із ціною у вибраному магазині.
        return {offer.product_key: offer.stock for offer in offers
                if (offer.chain, offer.store_id) == (store.chain, store.store_id)}
