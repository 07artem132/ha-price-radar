"""Публічний каталог мереж zakaz.ua."""

import logging
from collections.abc import Callable, Sequence
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from urllib.parse import quote

from aiohttp import ClientError

from ..clock import Clock
from ..http import HostBlocked, HostPaused, HttpClient
from ..media import is_provider_cdn
from ..normalize import gtin13, normalize
from .base import Coordinates, Offer, ProviderError, Stock, Store

LOGGER = logging.getLogger(__name__)
_NOT_FOUND = object()
STORES_URL = "https://stores-api.zakaz.ua/stores/"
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


def _stock(row: dict) -> Stock:
    if row.get("in_stock") is False or row.get("available_for_cart") is False:
        return "out_of_stock"
    if row.get("verbose_stock") in ("running_out", "low_stock"):
        return "running_out"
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


def _offer(store: Store, row: dict, seen_at: datetime) -> Offer:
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
        url=_text(row["web_url"]), image=_image(row), stock=_stock(row), seen_at=seen_at,
        size_value=item.size_value, size_unit=item.size_unit, unit_price=item.unit_price,
        unit_price_unit=item.unit_price_unit, category=row.get("category"),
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


class ZakazProvider:
    def __init__(self, http: HttpClient, clock: Clock) -> None:
        self._http = http
        self._clock = clock

    async def _get(self, url: str, *, params=None, allow_not_found=False):
        try:
            response = await self._http.request("GET", url, params=params)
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
