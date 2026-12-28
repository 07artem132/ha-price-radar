"""Видимий зріз категорії або явно вибрана картка MAUDAU."""

import json
import re
from collections.abc import Iterator

from ..clock import Clock
from ..history.contract import QuantityTier, online_product_id
from .sources import (
    OnlineHttp,
    _SLUG,
    OnlineObservation,
    OnlineSelection,
    OnlineTarget,
    _fetch,
    _id,
    _image,
    _ListRows,
    _object,
    _Page,
    _piece_tiers,
    _price_kop,
)

_ROOT = "https://maudau.com.ua/product/"
_CATEGORY_ROOT = "https://maudau.com.ua/category/"
_STATE = "self.__next_f.push("
_PRODUCT_SLUG = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_SECTION = re.compile(rf"{_SLUG}(?:/[a-z0-9]+(?:_[a-z0-9]+)*={_SLUG})?")
_PACKAGE_COUNT = re.compile(r"([1-9][0-9]{0,5})\s+шт\.?")


def _frames(page: _Page, markers: tuple[str, ...]) -> Iterator[tuple[str, list]]:
    """Читаємо лише JSON-дані; код сторінки не виконуємо."""
    for script in page.states:
        script = script.rstrip().removesuffix(";")
        if not script.endswith(")") or not any(token in script for token in markers):
            continue
        try:
            frame = json.loads(script[len(_STATE):-1])
        except (ValueError, RecursionError):
            continue
        if not isinstance(frame, list) or len(frame) != 2 or frame[0] != 1 or not isinstance(frame[1], str):
            continue
        for line in frame[1].split("\n"):
            tag, _, payload = line.partition(":")
            if not payload.startswith("[") or not re.fullmatch("[0-9a-f]+", tag):
                continue
            try:
                node = json.loads(payload)
            except (ValueError, RecursionError):
                continue
            if _props(node):
                yield "$L" + tag, node


def _props(node: object) -> dict:
    if isinstance(node, list) and len(node) == 4 and node[0] == "$":
        return _object(node[3])
    return {}


def _product(page: _Page, slug: str) -> dict | None:
    result = None
    query_key = ["getProductBySlug", slug]
    for _, node in _frames(page, ("getProductBySlug",)):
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


class _SectionPage(_Page):
    """Зіставляємо рядок стану з видимим посиланням у тій самій позиції сітки."""

    def __init__(self, body: bytes) -> None:
        self.links: list[set[str]] = []
        self._grid = False
        self.grids = 0
        super().__init__(body, _STATE)

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "ul" and dict(attrs).get("data-testid") == "products":
            self._grid = True
            self.grids += 1
        elif self._grid and tag == "li":
            self.links.append(set())
        elif self._grid and tag == "a" and self.links and (href := dict(attrs).get("href")):
            if href.startswith("/product/"):
                href = "https://maudau.com.ua" + href
            if href.startswith(_ROOT):
                self.links[-1].add(href.split("#", 1)[0])

    def handle_endtag(self, tag):
        if tag == "ul":
            self._grid = False
        super().handle_endtag(tag)


def _grids(node: list, category: str) -> Iterator[list]:
    # Не підбираємо схожих товарів з рекомендацій, банерів чи стороннього пошуку.
    pending = [node]
    while pending:
        props = _props(pending.pop())
        child = props.get("children")
        if not isinstance(child, list):
            continue
        if _props(child):
            context = _object(props.get("value"))
            if (context.get("item_list") == category and context.get("location_id") == "catalogue"
                    and child[1] == "ul" and child[3].get("data-testid") == "products"):
                groups = child[3].get("children")
                if isinstance(groups, list) and groups and isinstance(groups[0], list):
                    yield groups[0]
            else:
                pending.append(child)
        else:
            pending.extend(n for n in child if _props(n))


def _section_records(page: _SectionPage, section: str) -> list | None:
    offers = [_object(doc.get("offers")) for doc in page.documents if doc.get("@type") == "Product"]
    if (page.grids != 1 or page.canonicals != {_CATEGORY_ROOT + section} or len(offers) != 1
            or offers[0].get("@type") != "AggregateOffer" or offers[0].get("priceCurrency") != "UAH"):
        return None
    # Сума категорії та загальна кількість не доводять ціни чи повноти конкретного зрізу.
    entries = None
    references = {}
    category = section.partition("/")[0]
    for tag, node in _frames(page, ("item_list", "main_category_slug")):
        if node[1] == "li":
            if tag in references:
                return None
            references[tag] = node
        else:
            for rows in _grids(node, category):
                if entries is not None:
                    return None
                entries = rows
    if entries is None or len(entries) != len(page.links):
        return None
    for index, row in enumerate(entries):
        if isinstance(row, str):
            entries[index] = references.get(row)
    return entries


def _tiers(offer: dict, base: int) -> tuple[QuantityTier, ...] | None:
    rows = offer.get("wholesale_prices", [])
    if not isinstance(rows, list):
        return None
    if not rows:
        return ()
    prices = {1: base}
    for row in rows:
        minimum = _object(row).get("min_order_quantity")
        price = _object(row).get("price")
        if (type(minimum) is not int or not 1 < minimum <= 10**9 or minimum in prices
                or type(price) is not int or not 0 < price < base):
            return None
        prices[minimum] = price
    return _piece_tiers(prices)


class MaudauSource:
    source = "maudau"

    @staticmethod
    def supports(target: OnlineTarget) -> bool:
        if target.kind == "category":
            return target.category is None and _SECTION.fullmatch(target.key) is not None
        return (target.kind in ("product", "listing") and _PRODUCT_SLUG.fullmatch(target.key) is not None
                and (target.category is None or _SECTION.fullmatch(target.category) is not None))

    def __init__(self, http: OnlineHttp, clock: Clock) -> None:
        self._http = http
        self._clock = clock

    async def observe_page(self, targets: tuple[OnlineTarget, ...]) -> tuple[OnlineSelection, ...]:
        batch = _ListRows(targets)
        section = targets[0].section
        if section is None or not all(self.supports(t) and t.section == section for t in targets):
            return batch.failure("unsupported")
        response = await _fetch(self._http, _CATEGORY_ROOT + section)
        if response is None or response.status != 200:
            return batch.failure("unavailable")
        seen_at = self._clock.now()
        page = _SectionPage(response.body)
        if (entries := _section_records(page, section)) is None:
            return batch.failure("format_changed")
        for node, links in zip(entries, page.links, strict=True):
            props = _props(_props(node).get("children"))
            product = _object(props.get("product"))
            slug = product.get("slug")
            if not isinstance(slug, str) or not _PRODUCT_SLUG.fullmatch(slug):
                batch.add(None, None)
                continue
            keys = {slug}
            if not batch.wants(keys):
                continue
            title = product.get("title")
            merchant = _object(product.get("merchant")).get("id")
            listing = product.get("id")
            url = _ROOT + slug
            offer = _object(product.get("offer"))
            price = offer.get("price")
            category = product.get("main_category_slug")
            if (node[1] != "li" or props.get("isSearchResult") is not False or links != {url}
                    or type(listing) is not int or listing <= 0 or node[2] != str(listing)
                    or type(merchant) is not int or merchant <= 0 or product.get("sub_domain")
                    or not isinstance(title, str) or not title or not isinstance(category, str) or not category
                    or product.get("variations", False) is not None or product.get("redirect_url", False) is not None
                    or product.get("max_quantity_per_order") is not None or type(price) is not int or price <= 0
                    or (terms := _tiers(offer, price)) is None):
                batch.add(keys, None)
                continue
            availability = "unknown"
            if offer.get("available") is True and offer.get("availability_status") == "available":
                availability = "in_stock"
            elif offer.get("available") is False and offer.get("availability_status") == "temporarily_unavailable":
                availability = "out_of_stock"
            photo = _object(product.get("main_photo_sized_urls")).get("md")
            batch.add(keys, OnlineObservation(
                source=self.source, seller_id=str(merchant), listing_id=str(listing), variant_id=None,
                title=title, url=url, price_kop=price, availability=availability, observed_at=seen_at,
                category=category, quantity_terms=terms, image=_image(photo, "image.maudau.com.ua"),
            ))
        return batch.results()

    async def observe(self, target: OnlineTarget) -> OnlineSelection:
        if target.section is not None:
            result, = await self.observe_page((target,))
            return result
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
            or record.get("max_quantity_per_order") is not None or (terms := _tiers(current_offer, price)) is None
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
            quantity_terms=terms,
        )
        return OnlineSelection(target, "unknown_availability" if availability == "unknown" else "observed", (observation,), 1)
