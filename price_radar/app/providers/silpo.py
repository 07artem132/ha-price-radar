"""Публічний каталог і ціни вибраного магазину Сільпо."""

import json
import logging
import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal, DecimalException
from hashlib import blake2b
from math import isfinite
from urllib.parse import quote

from aiohttp import ClientError

from ..clock import KYIV, Clock
from ..http import HostBlocked, HostPaused, HttpClient
from ..normalize import gtin13, normalize
from ..quantity_offers import PublicQuantityOffer, QuantityTerm
from .base import Coordinates, Offer, ProviderError, ReviewAggregate, Stock, Store
from .catalog import CatalogPage, CatalogSkip

LOGGER = logging.getLogger(__name__)
_BRANCHES = "https://sf-ecom-api.silpo.ua/v1/uk/branches"
_DEFAULT_BRANCH = "00000000-0000-0000-0000-000000000000"
_CONTROL = "молоко"
_NOT_FOUND = object()
_IMAGE_FILE = re.compile(r"[A-Za-z0-9_-]+\.(?:png|jpe?g|webp|gif)", re.IGNORECASE)
# Власний список розділу може містити картки з іншим нативним sectionSlug.
# Не підміняємо його slug-ом запиту. Для інших розділів межі видачі не доведені.
_DIRECT_SECTIONS = {
    "med-4922": frozenset({"med-4922"}),
    "moloko-253": frozenset({
        "moloko-253", "bezlaktozna-molochna-produktsiia-5000", "proteinova-molochna-produktsiia-5656",
    }),
}


def _items(data: object) -> list:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ProviderError("format_changed")
    return data["items"]


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value


def _coordinate(value: object, maximum: int) -> float:
    coord = float(value)
    if not isfinite(coord) or not -maximum <= coord <= maximum:
        raise ValueError
    return coord


def _store(row: dict) -> Store | None:
    if row["hasPickup"] is not True:
        return None
    return Store(
        chain="silpo", store_id=_text(row["branchId"]), name="Сільпо", address=_text(row["addressFull"]),
        lat=_coordinate(row["latitude"], 90), lon=_coordinate(row["longitude"], 180), city=_text(row["cityFull"]),
    )


def _quantity(value: object) -> Decimal:
    if type(value) not in (int, float):
        raise ValueError
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError
    return number


def _conditional_offer(row: dict, seen_at: datetime, *, pieces_available: bool) -> PublicQuantityOffer | None:
    labels, terms = [], []
    for offer in row.get("specialPrices") or ():
        if offer.get("type") == "from":
            count = offer["count"]
            if type(count) is not int or count < 2:
                raise ValueError
            labels.append(f"від {count} шт — {_quantity(offer['price']):.2f} ₴")
            if pieces_available:
                terms.append(QuantityTerm("threshold", "piece", seen_at + timedelta(hours=24),
                                          threshold=Decimal(count)))
    return PublicQuantityOffer("; ".join(labels), tuple(terms)) if labels else None


def _image(row: dict) -> str | None:
    filename = row.get("icon")
    if not isinstance(filename, str) or not _IMAGE_FILE.fullmatch(filename):
        media = row.get("media")
        filename = next((name for name in media if isinstance(name, str) and _IMAGE_FILE.fullmatch(name)),
                        None) if isinstance(media, list) else None
    return f"https://images.silpo.ua/products/300x300/{filename}" if filename else None


def _review(row: dict) -> ReviewAggregate | None:
    mean, count = row.get("guestProductRating"), row.get("guestProductRatingCount")
    if type(mean) in (int, float) and 1 <= mean <= 5 and type(count) is int and count > 0:
        return ReviewAggregate(Decimal(str(mean)), count)
    return None


def _promotion_day(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(KYIV).date() if stamp.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _promotion_dates(details: object, price: Decimal) -> tuple[date | None, date | None]:
    if not isinstance(details, list):
        return None, None
    matched = None
    for campaign in details:
        if not isinstance(campaign, dict):
            continue
        raw_price = campaign.get("price")
        if type(raw_price) not in (int, float) or Decimal(str(raw_price)) != price:
            continue
        start = _promotion_day(campaign.get("startAt"))
        stop = _promotion_day(campaign.get("stopAt"))
        bounds = start, stop - timedelta(days=1) if stop and stop != date.min else None
        if matched is not None and matched != bounds:
            return None, None
        matched = bounds
    return matched if matched is not None else (None, None)


def _offer(store: Store, row: dict, seen_at: datetime) -> Offer:
    if row["branchId"] != store.store_id:
        raise ValueError
    product_id = row["externalProductId"]
    if type(product_id) is not int or product_id <= 0:
        raise ValueError
    title = _text(row["title"])
    slug = quote(_text(row["slug"]), safe="")
    price = _quantity(row["price"])
    old_price = _quantity(row["oldPrice"]) if row.get("oldPrice") is not None else None
    stock_qty = _quantity(stock) if (stock := row.get("stock")) is not None else None
    # Ціна вагового товару вже за кг; displayRatio описує показ ціни за 100 г.
    weighted = row.get("weighted") is True or row.get("ratio") == "кг"
    # «ratio: шт» стосується ціни і не відрізняє штуку від упаковки.
    ratio = row.get("displayRatio")
    label = ratio.replace("*", "×") if not weighted and isinstance(ratio, str) else ""
    item = normalize(title, price, old_price=old_price, weighted=weighted, pack_label=label)
    ean = next((code for barcode in row.get("barcodes") or ()
                if isinstance(barcode, str) and (code := gtin13(barcode)) is not None), None)
    condition = _conditional_offer(row, seen_at, pieces_available=not weighted and bool(stock_qty))
    promo_from, promo_until = (
        _promotion_dates(row.get("promotionsDetails"), price) if item.old_price is not None else (None, None)
    )
    return Offer(
        chain="silpo", store_id=store.store_id, price_scope="store", product_id=str(product_id), title=title,
        price=item.price, old_price=item.old_price, brand=row.get("brandTitle"), ean=ean,
        stock="unknown" if stock_qty is None else "in_stock" if stock_qty else "out_of_stock",
        stock_qty=stock_qty, seen_at=seen_at,
        size_value=item.size_value, size_unit=item.size_unit, unit_price=item.unit_price,
        weighted=weighted, sale_kind=item.sale_kind, pack_count=item.pack_count, explicit_package=item.explicit_package,
        explicit_pack_count=item.explicit_pack_count,
        regular_price="oldPrice" in row and row["oldPrice"] is None,
        unit_price_unit=item.unit_price_unit, category=row.get("sectionSlug"),
        conditional_offer=condition.text if condition else None, public_quantity=condition,
        review=_review(row), promo_from=promo_from, promo_until=promo_until,
        url=f"https://silpo.ua/product/{slug}",
        image=_image(row),
    )


def _products(store: Store) -> str:
    return f"{_BRANCHES}/{quote(store.store_id, safe='')}/products"


def _group_position(cursor: str, scope: str, groups: int) -> tuple[int, int, int | None, bool]:
    try:
        saved_scope, index, offset, total, confirmed = json.loads(cursor)
    except (ValueError, TypeError) as exc:
        raise ProviderError("format_changed") from exc
    if (saved_scope != scope or type(index) is not int or not 0 <= index < groups
            or type(offset) is not int or type(confirmed) is not bool):
        raise ProviderError("format_changed")
    if offset == 0 and index > 0 and total is None:
        return index, offset, total, confirmed
    if not confirmed or type(total) is not int or not 0 < offset < total:
        raise ProviderError("format_changed")
    return index, offset, total, confirmed


class SilpoProvider:
    def __init__(self, http: HttpClient, clock: Clock) -> None:
        self._http = http
        self._clock = clock

    async def _get(self, url: str, *, params=None, allow_not_found: bool = False, catalog: bool = False):
        try:
            response = await self._http.request(
                "GET", url, params=params, browser_fallback=not catalog, single_attempt=catalog,
            )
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
        rows = _items(await self._get(_BRANCHES))
        try:
            return [store for row in rows if (store := _store(row)) is not None]
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ProviderError("format_changed") from exc

    @staticmethod
    def catalog_selects(categories: frozenset[str]) -> bool:
        return bool(categories) and categories.issubset(_DIRECT_SECTIONS)

    async def catalog_page(
        self, store: Store, cursor: str | None, limit: int, *,
        selected_categories: frozenset[str] | None = None,
    ) -> CatalogPage:
        if selected_categories is not None and not selected_categories:
            raise ProviderError("empty_scope")
        if store.chain != "silpo" or not store.store_id or store.store_id == _DEFAULT_BRANCH or limit <= 0:
            raise ProviderError("format_changed")

        scope = store.store_id
        groups: list[str] = []
        if selected_categories is not None:
            codes = sorted(selected_categories)
            selection = blake2b("\0".join(codes).encode(), digest_size=16).hexdigest()
            scope = f"{scope}:selection:{selection}"
            if self.catalog_selects(selected_categories):
                groups = codes

        index = offset = 0
        expected_total = None
        confirmed = False
        if cursor is not None:
            if groups:
                index, offset, expected_total, confirmed = _group_position(cursor, scope, len(groups))
            else:
                try:
                    saved_scope, raw_offset, raw_total = cursor.rsplit(":", 2)
                    offset, expected_total = int(raw_offset), int(raw_total)
                except ValueError as exc:
                    raise ProviderError("format_changed") from exc
                if saved_scope != scope or not 0 < offset < expected_total:
                    raise ProviderError("format_changed")

        limit = min(limit, 100)
        params = {"mustHavePromotion": "false", "limit": limit, "offset": offset}
        root = groups[index] if groups else None
        if root is not None:
            params.update(category=root, includeChildCategories="false", sortBy="popularity", sortDirection="desc")
        data = await self._get(_products(store), params=params, catalog=True)
        rows = _items(data)
        received_limit, received_offset, total = data.get("limit"), data.get("offset"), data.get("total")
        if (type(received_limit) is not int or received_limit != limit
                or type(received_offset) is not int or received_offset != offset
                or type(total) is not int or total < offset
                or (expected_total is not None and total != expected_total)
                or len(rows) != min(limit, total - offset)):
            raise ProviderError("format_changed")
        # Філію доводять рядки, а не порожній список. Порожній розділ не зупиняє інші.
        if not rows and (root is None or not confirmed and index + 1 == len(groups)):
            raise ProviderError("format_changed")

        seen_at = self._clock.now()
        offers: list[Offer] = []
        skipped: list[CatalogSkip] = []
        ids: set[int] = set()
        for row in rows:
            if not isinstance(row, dict) or row.get("branchId") != store.store_id:
                raise ProviderError("format_changed")
            sku = row.get("externalProductId")
            if type(sku) is not int or sku <= 0 or sku in ids:
                raise ProviderError("format_changed")
            ids.add(sku)
            category = row.get("sectionSlug")
            if root is not None and (not isinstance(category, str) or category not in _DIRECT_SECTIONS[root]):
                raise ProviderError("format_changed")
            price = row.get("price")
            if price is None:
                skipped.append(CatalogSkip(str(sku), category if isinstance(category, str) else None, "no_price"))
            elif type(price) not in (int, float) or price <= 0 or (type(price) is float and not isfinite(price)):
                skipped.append(CatalogSkip(str(sku), category if isinstance(category, str) else None,
                                           "invalid_price"))
            else:
                try:
                    if category is not None and not isinstance(category, str):
                        raise ValueError
                    offers.append(_offer(store, row, seen_at))
                except (AttributeError, DecimalException, KeyError, TypeError, ValueError):
                    skipped.append(CatalogSkip(str(sku), category if isinstance(category, str) else None,
                                               "invalid_row"))

        next_offset = offset + len(rows)
        done = next_offset == total
        if root is None:
            next_cursor = None if done else f"{scope}:{next_offset}:{total}"
            return CatalogPage(store.chain, store.store_id, tuple(offers), tuple(skipped), total, next_cursor)

        next_cursor = None
        if not done:
            next_cursor = json.dumps([scope, index, next_offset, total, True], separators=(",", ":"))
        elif index + 1 < len(groups):
            next_cursor = json.dumps([scope, index + 1, 0, None, confirmed or bool(rows)], separators=(",", ":"))
        return CatalogPage(store.chain, store.store_id, tuple(offers), tuple(skipped), None, next_cursor,
                           root=root, root_total=total, root_done=done)

    async def catalog_ready(self, store: Store) -> bool:
        rows = _items(await self._get(_products(store), params={"search": _CONTROL, "limit": 1}))
        if not rows:
            return False
        row = rows[0]
        if not isinstance(row, dict) or row.get("branchId") != store.store_id:
            raise ProviderError("format_changed")
        return True

    async def _require_catalog(self, store: Store) -> None:
        if not await self.catalog_ready(store):
            raise ProviderError("unavailable")

    async def search(self, store: Store, query: str, limit: int) -> list[Offer]:
        if limit <= 0:
            return []
        rows = _items(await self._get(_products(store), params={"search": query, "limit": limit}))
        if not rows:
            if query == _CONTROL:
                raise ProviderError("unavailable")
            await self._require_catalog(store)
            return []
        seen_at = self._clock.now()
        results = []
        invalid = 0
        for row in rows:
            try:
                results.append(_offer(store, row, seen_at))
            except (AttributeError, KeyError, TypeError, ValueError):
                invalid += 1
            if len(results) == limit:
                break
        if invalid:
            LOGGER.warning("Пропущено записи Сільпо з невідомим форматом: %d", invalid)
        if not results:
            raise ProviderError("format_changed")
        return results

    async def fetch_offer(self, store: Store, product_ref: str) -> Offer | None:
        # API приймає і slug, і стабільний externalProductId.
        row = await self._get(f"{_products(store)}/{quote(product_ref, safe='')}", allow_not_found=True)
        if row is _NOT_FOUND or (isinstance(row, dict) and row.get("branchId") == _DEFAULT_BRANCH):
            # Ціну резервного каталогу не можна записувати як ціну магазину.
            await self._require_catalog(store)
            return None
        try:
            return _offer(store, row, self._clock.now())
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ProviderError("format_changed") from exc

    async def availability(self, store: Store, offers: Sequence[Offer]) -> dict[str, Stock]:
        return {offer.product_key: offer.stock for offer in offers
                if (offer.chain, offer.store_id) == (store.chain, store.store_id)}
