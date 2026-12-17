"""Публічний каталог EVA та видача онлайн-замовлень у магазинах."""

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from aiohttp import ClientError

from ..clock import Clock
from ..http import HostPaused, HttpClient, HttpResponse
from ..normalize import normalize
from .base import Coordinates, Offer, ProviderError, Stock, Store

_SITE = "https://eva.ua"
_API = "https://api.eva.ua/v1/ua/api"
_SEARCH = "https://search.eva.ua/"
_HEADERS = {"Origin": _SITE, "Referer": f"{_SITE}/"}
_SEARCH_ID = "10779"
# Nuxt публікує ці параметри у window.__NUXT__.config.public.
_PROJECT = re.compile(rb'multisearch:\{baseUrl:"https://search\.eva\.ua/?"[^;]{0,1024}?\bprojectId:"([0-9]+)"')


@dataclass(frozen=True, slots=True)
class PickupTerms:
    fee: Decimal
    free_from: Decimal | None


def _mapping(value: object) -> dict:
    if not isinstance(value, dict):
        raise ProviderError("format_changed")
    return value


def _rows(value: object) -> list:
    if not isinstance(value, list):
        raise ProviderError("format_changed")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value.strip()


def _number(value: object) -> Decimal:
    number = Decimal(str(value).replace(",", "."))
    if not number.is_finite() or number < 0:
        raise ValueError
    return number


def _id(value: object) -> str:
    ref = str(value)
    if not ref.isascii() or not ref.isdecimal() or not ref.lstrip("0"):
        raise ValueError
    return ref


def _json(response: HttpResponse) -> dict:
    if not 200 <= response.status < 300:
        raise ProviderError("unavailable")
    try:
        payload = response.json()
    except ValueError as exc:
        raise ProviderError("format_changed") from exc
    return _mapping(payload)


def _data(response: HttpResponse):
    payload = _json(response)
    if payload.get("statusCode") != 200 or "data" not in payload:
        raise ProviderError("format_changed")
    return payload["data"]


def _store(city: str, row: dict) -> Store:
    lat, lon = float(row["latitude"]), float(row["longitude"])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError
    return Store("eva", _text(row["url_key"]), _text(row["name"]), _text(row["address"]),
                 lat, lon, city, "online_pickup")


def _size(row: dict) -> tuple[Decimal | None, str | None]:
    for spec in row.get("specifications") or ():
        if not isinstance(spec, dict) or spec.get("label") not in ("Об'єм", "Об’єм", "Вага"):
            continue
        values, unit = spec.get("value"), spec.get("unit")
        if not isinstance(values, list) or len(values) != 1 or not isinstance(unit, str):
            continue
        try:
            return _number(values[0]), unit.strip().lower()
        except (InvalidOperation, ValueError):
            continue
    return None, None


def _coupon(row: dict) -> str | None:
    coupon = row.get("coupon") or row.get("web_coupon")
    if not isinstance(coupon, dict) or not isinstance(coupon.get("coupon"), str) or not coupon["coupon"].strip():
        return None
    return f"Промокод {coupon['coupon'].strip()}" + (
        f" ({coupon['discount_sign'].strip()})" if isinstance(coupon.get("discount_sign"), str) else "")


def _offer(store: Store, row: dict, seen_at: datetime, ref: str) -> Offer:
    if _id(row["id"]) != ref:
        raise ValueError
    title = _text(row["name"])
    price = _number(row["final_price"])
    list_price = _number(row["price"])
    size, unit = _size(row)
    normalized = normalize(title, price, old_price=list_price if price < list_price else None,
                           size_value=size, size_unit=unit)
    stock_data = _mapping(row["stock"])
    quantity = _number(stock_data["qty"]) if stock_data.get("qty") is not None else None
    in_stock = stock_data["is_in_stock"]
    if not isinstance(in_stock, bool):
        raise ValueError
    stock: Stock = ("out_of_stock" if not in_stock or quantity == 0 else
                    "running_out" if quantity is not None and 0 < quantity <= 2 else "in_stock")
    image = row.get("image")
    return Offer(
        chain="eva", store_id=store.store_id, price_scope="chain", product_id=ref, title=title,
        price=normalized.price, old_price=normalized.old_price, stock=stock, stock_qty=quantity,
        seen_at=seen_at, brand=row.get("brand"), size_value=normalized.size_value, size_unit=normalized.size_unit,
        unit_price=normalized.unit_price, unit_price_unit=normalized.unit_price_unit,
        sale_kind=normalized.sale_kind, pack_count=normalized.pack_count, explicit_package=normalized.explicit_package,
        explicit_pack_count=normalized.explicit_pack_count,
        regular_price=price == list_price,
        url=f"{_SITE}/ua/pr{ref}/", image=f"https://pwa-api.eva.ua/img/300/300/resize{quote(image)}"
        if isinstance(image, str) and image.startswith("/") else None,
        category=str(row["main_category"]) if row.get("main_category") is not None else None,
        conditional_offer=_coupon(row), pickup_mode=store.pickup_mode,
    )


class EvaProvider:
    def __init__(self, http: HttpClient, clock: Clock) -> None:
        self._http = http
        self._clock = clock
        self._search_id = _SEARCH_ID
        self._search_config_lock = asyncio.Lock()
        self._city_refs: dict[str, str] = {}
        self._shipping_day: date | None = None
        self._shipping: dict[tuple[str, str], PickupTerms | None] = {}

    async def _get(self, url: str, *, params=None) -> HttpResponse:
        try:
            return await self._http.request("GET", url, params=params, headers=_HEADERS, browser_fallback=False)
        except HostPaused as exc:
            raise ProviderError("paused", until=exc.until) from exc
        except (ClientError, OSError) as exc:
            raise ProviderError("unavailable") from exc

    async def _city_ref(self, city: str) -> str | None:
        if city in self._city_refs:
            return self._city_refs[city]
        rows = _rows(_data(await self._get(f"{_API}/checkout/settlements/{quote(city, safe='')}")))
        try:
            match = max((row for row in map(_mapping, rows) if row["type"] == "місто"),
                        key=lambda row: int(row["orders_count"]), default=None)
            if match is None:
                return None
            ref = _text(match["ref"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderError("format_changed") from exc
        self._city_refs[city] = ref
        return ref

    async def stores(self, home: Coordinates, city: str) -> list[Store]:
        # Оновлення каталогу перечитує й прив'язку назви міста до ref.
        self._city_refs.pop(city, None)
        ref = await self._city_ref(city)
        if ref is None:
            return []
        rows = _rows(_data(await self._get(f"{_API}/stockists/{quote(ref, safe='')}")))
        result = []
        for row in rows:
            try:
                result.append(_store(city, _mapping(row)))
            except (KeyError, TypeError, ValueError, ProviderError):
                continue
        if rows and not result:
            raise ProviderError("format_changed")
        return result

    async def _refresh_search_id(self, previous: str) -> None:
        async with self._search_config_lock:
            if self._search_id != previous:
                return
            response = await self._get(f"{_SITE}/ua/")
            if response.status != 200:
                raise ProviderError("unavailable")
            project = _PROJECT.search(response.body)
            if project is None:
                raise ProviderError("format_changed")
            current = project[1].decode("ascii")
            if current == previous:
                raise ProviderError("unavailable")
            self._search_id = current

    async def search(self, store: Store, query: str, limit: int) -> list[Offer]:
        if limit <= 0:
            return []
        params = dict(id=self._search_id, query=query, lang="uk", limit=min(limit, 20), fields="id", categories="0")
        response = await self._get(_SEARCH, params=params)
        if response.status in (401, 404):
            await self._refresh_search_id(params["id"])
            params["id"] = self._search_id
            response = await self._get(_SEARCH, params=params)
        rows = _rows(_mapping(_json(response).get("results")).get("items"))
        seen = set()
        offers = []
        for row in rows:
            try:
                ref = _id(_mapping(row).get("id"))
            except (ValueError, ProviderError):
                continue
            if ref in seen:
                continue
            seen.add(ref)
            offer = await self.fetch_offer(store, ref)
            if offer is not None:
                offers.append(offer)
            if len(seen) >= params["limit"]:
                break
        if rows and not seen:
            raise ProviderError("format_changed")
        return offers

    async def fetch_offer(self, store: Store, product_ref: str) -> Offer | None:
        try:
            ref = _id(product_ref)
        except ValueError:
            return None
        response = await self._get(f"{_API}/products/{ref}")
        if response.status == 404:
            return None
        product = _mapping(_mapping(_data(response)).get("product"))
        try:
            return _offer(store, product, self._clock.now(), ref)
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            raise ProviderError("format_changed") from exc

    async def availability(self, store: Store, offers: Sequence[Offer]) -> dict[str, Stock]:
        return {offer.product_key: offer.stock for offer in offers}

    def cached_pickup_terms(self, store: Store, product_ref: str) -> PickupTerms | None:
        city = self._city_refs.get(store.city) if store.city is not None else None
        if city is None or self._shipping_day != self._clock.today():
            return None
        return self._shipping.get((city, product_ref))

    async def pickup_terms(self, store: Store, product_ref: str) -> PickupTerms | None:
        if store.city is None:
            return None
        city = await self._city_ref(store.city)
        if city is None:
            return None
        try:
            ref = _id(product_ref)
        except ValueError:
            return None
        today = self._clock.today()
        if self._shipping_day != today:
            self._shipping.clear()
            self._shipping_day = today
        key = city, ref
        if key not in self._shipping:
            response = await self._get(f"{_API}/products/{ref}/shipping-info/{quote(city, safe='')}", params={"qty": 1})
            rows = _rows(_mapping(_data(response)).get("shipping_methods"))
            terms = None
            try:
                for row in map(_mapping, rows):
                    if row["code"] == "pickup_pickup":
                        threshold = row.get("min_shipping_price")
                        terms = PickupTerms(_number(row["min_price"]), _number(threshold) if threshold is not None else None)
                        break
            except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
                raise ProviderError("format_changed") from exc
            if self._shipping_day == today:
                self._shipping[key] = terms
            return terms
        return self._shipping[key]
