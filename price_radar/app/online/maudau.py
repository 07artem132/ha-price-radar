"""Точкова перевірка явно вибраних карток MAUDAU."""

import json
import re

from ..clock import Clock
from ..history.contract import online_product_id
from .sources import (
    OnlineHttp,
    _SLUG,
    OnlineObservation,
    OnlineSelection,
    OnlineTarget,
    _fetch,
    _id,
    _image,
    _object,
    _Page,
    _price_kop,
)

_ROOT = "https://maudau.com.ua/product/"
_STATE = "self.__next_f.push("
_PRODUCT_SLUG = re.compile(_SLUG)
_FLIGHT_ROW = re.compile(r"[0-9a-f]+:(\[.*\])")
_PACKAGE_COUNT = re.compile(r"([1-9][0-9]{0,5})\s+шт\.?")


def _product(page: _Page, slug: str) -> dict | None:
    result = None
    query_key = ["getProductBySlug", slug]
    for script in page.states:
        script = script.rstrip().removesuffix(";")
        if not script.endswith(")") or "getProductBySlug" not in script:
            continue
        try:
            frame = json.loads(script[len(_STATE):-1])
        except (ValueError, RecursionError):
            continue
        if not isinstance(frame, list) or len(frame) != 2 or frame[0] != 1 or not isinstance(frame[1], str):
            continue
        for line in frame[1].split("\n"):
            if "getProductBySlug" not in line or (match := _FLIGHT_ROW.fullmatch(line)) is None:
                continue
            try:
                node = json.loads(match[1])
            except (ValueError, RecursionError):
                continue
            if not isinstance(node, list) or len(node) != 4 or node[0] != "$":
                continue
            queries = _object(_object(node[3]).get("state")).get("queries")
            if not isinstance(queries, list):
                continue
            for query in queries:
                if _object(query).get("queryKey") != query_key:
                    continue
                data = _object(_object(query.get("state")).get("data"))
                if data.get("slug") != slug or (result is not None and result != data):
                    return None
                result = data
    return result


def _package(record: dict) -> int | None:
    specifications = record.get("specifications")
    if not isinstance(specifications, list):
        return None
    values = set()
    for item in specifications:
        if _object(_object(item).get("characteristic")).get("slug") != "kilkist_rulonivupakovok":
            continue
        value = _object(item.get("characteristic_value")).get("title")
        if not isinstance(value, str) or (count := _PACKAGE_COUNT.fullmatch(value)) is None:
            return None
        values.add(int(count[1]))
    return next(iter(values)) if len(values) == 1 else None


class MaudauSource:
    source = "maudau"

    @staticmethod
    def supports(target: OnlineTarget) -> bool:
        return (target.kind in ("product", "listing") and target.category is None
                and _PRODUCT_SLUG.fullmatch(target.key) is not None)

    def __init__(self, http: OnlineHttp, clock: Clock) -> None:
        self._http = http
        self._clock = clock

    async def observe(self, target: OnlineTarget) -> OnlineSelection:
        if not self.supports(target):
            return OnlineSelection(target, "unsupported")
        url = _ROOT + target.key
        response = await _fetch(self._http, url)
        if response is not None and response.status == 410:
            return OnlineSelection(target, "closed")
        if response is not None and response.status == 404:
            return OnlineSelection(target, "not_seen")
        if response is None or response.status != 200:
            return OnlineSelection(target, "unavailable")
        seen_at = self._clock.now()
        page = _Page(response.body, _STATE)
        documents = [doc for doc in page.documents if doc.get("@type") == "Product"]
        if page.canonicals != {url} or len(documents) != 1 or (record := _product(page, target.key)) is None:
            return OnlineSelection(target, "format_changed")
        document, = documents
        public_offer = _object(document.get("offers"))
        merchant_id = _id(record.get("merchant_id"))
        listing_id = _id(record.get("id"))
        title = document.get("name")
        price = _price_kop(public_offer)
        current_offer = _object(record.get("offer"))
        if (
            not merchant_id or merchant_id != _id(_object(record.get("merchant")).get("id")) or not listing_id
            or "variations" not in record or record["variations"] is not None or record.get("redirect_url")
            or not isinstance(title, str) or not title or title != record.get("title")
            or price is None or type(current_offer.get("price")) is not int or current_offer["price"] != price
        ):
            return OnlineSelection(target, "partial", inspected=1, unresolved=1)

        public_stock = public_offer.get("availability")
        available = current_offer.get("available")
        if public_stock == "https://schema.org/Discontinued" and available is False:
            key = f"{self.source}:{online_product_id(merchant_id, listing_id, None)}"
            return OnlineSelection(target, "closed", inspected=1, closed_key=key)
        if public_stock == "https://schema.org/InStock" and available is True:
            availability = "in_stock"
        elif public_stock in ("https://schema.org/OutOfStock", "https://schema.org/SoldOut") and available is False:
            availability = "out_of_stock"
        else:
            availability = "unknown"
        photos = record.get("photos")
        image = _image(photos[0], "image.maudau.com.ua") if isinstance(photos, list) and photos else None
        observation = OnlineObservation(
            source=self.source, seller_id=merchant_id, listing_id=listing_id, variant_id=None,
            title=title, url=url, price_kop=price, availability=availability, observed_at=seen_at,
            category=_id(record.get("main_category_slug")), package_count=_package(record), image=image,
        )
        return OnlineSelection(target, "unknown_availability" if availability == "unknown" else "observed", (observation,), 1)
