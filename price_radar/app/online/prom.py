"""Публічні точні оголошення Prom.ua та обмежена вибірка однієї вітрини."""

import json
import re
from collections.abc import Callable
from html.parser import HTMLParser

from ..catalog.scope import Decision
from ..clock import Clock
from ..history.contract import QuantityTier
from .sources import (
    Availability, OnlineHttp, OnlineObservation, OnlineSelection, OnlineTarget, SelectionStatus, _fetch, _image, _object,
    _piece_tiers, _price_kop,
)

_HOST = "https://prom.ua"
_STORE = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.prom\.ua"
_ID = r"[1-9][0-9]{0,19}"
_PATH = re.compile(rf"/ua/p(?P<id>{_ID})-[a-z0-9-]+\.html")
_LISTING = re.compile(rf"https://(?P<host>prom\.ua|{_STORE})(?P<path>{_PATH.pattern})")
_CATEGORY = re.compile(rf"https://(?P<host>{_STORE})/ua/g(?P<group>{_ID})-[a-z0-9-]+")
_STATE = re.compile(r"(?m)^\s*window\.ApolloCacheState = ")
_MAX_DETAILS = 3
_SCHEMA: dict[str, Availability] = {"InStock": "in_stock", "OutOfStock": "out_of_stock"}
_UNITS = ("C62", "NMP")  # Штука або ціла упаковка, не кількість вмісту упаковки.


def _number(value: object) -> str | None:
    return str(value) if type(value) in (int, str) and re.fullmatch(_ID, str(value)) else None


def _seller_group(seller: str, group: str | None) -> str | None:
    return f"{seller}:{group}" if group is not None else None


def _availability(offer: dict) -> Availability:
    value = offer.get("availability")
    for prefix in ("http://schema.org/", "https://schema.org/"):
        if isinstance(value, str) and value.startswith(prefix):
            return _SCHEMA.get(value[len(prefix):], "unknown")
    return "unknown"


class _Page(HTMLParser):
    def __init__(self, body: bytes, *, storefront: bool) -> None:
        super().__init__()
        self.canonicals: set[str] = set()
        self.photo_pages: set[str] = set()
        self.photos: set[str] = set()
        self.products: list[dict] = []
        self.states: list[dict] = []
        self.rows: dict[str, set[tuple[str, str]]] = {}
        self.store_sellers: set[str] = set()
        self._storefront = storefront
        self._script: str | None = None
        self.feed(body.decode("utf-8", errors="replace"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag not in ("script", "link", "meta") and (not self._storefront or tag not in ("div", "li", "button")):
            return
        attrs = dict(attrs)
        if tag == "script":
            self._script = attrs.get("type", "")
        elif tag == "link" and attrs.get("rel") == "canonical" and (href := attrs.get("href")):
            self.canonicals.add(href)
        elif tag == "meta" and not self._storefront and (content := attrs.get("content")):
            if attrs.get("property") == "og:url":
                self.photo_pages.add(content)
            elif attrs.get("property") == "og:image":
                self.photos.add(content)
        elif tag == "div" and attrs.get("data-bazooka") == "CompanyOnlineEdit":
            if seller := _number(attrs.get("data-edit-company-id")):
                self.store_sellers.add(seller)
        elif self._storefront and (listing := _number(attrs.get("data-product-id"))):
            if tag == "li" and attrs.get("data-qaid") == "product-block":
                self.rows.setdefault(listing, set())
            elif tag == "button" and attrs.get("data-qaid") == "buy-button" and listing in self.rows:
                seller = _number(attrs.get("data-company-id"))
                path = attrs.get("data-product-url") or ""
                match = _PATH.fullmatch(path)
                if seller and match and match["id"] == listing:
                    self.rows[listing].add((seller, path))

    def handle_endtag(self, tag):
        if tag == "script":
            self._script = None

    def handle_data(self, data):
        try:
            if self._script == "application/ld+json":
                document = json.loads(data)
                self.products.extend(obj for obj in (document if isinstance(document, list) else (document,))
                                     if isinstance(obj, dict) and obj.get("@type") == "Product")
            elif not self._storefront and self._script in ("", "text/javascript") and (marker := _STATE.search(data)):
                document, end = json.JSONDecoder().raw_decode(data, marker.end())
                if isinstance(document, dict) and data[end:].lstrip().startswith(";"):
                    self.states.append(document)
        except (ValueError, RecursionError):
            return


def _tiers(product: dict, state: dict, offers: list[dict], base: int) -> tuple[QuantityTier, ...] | None:
    selling = _object(product.get("sellingType"))
    if len(selling) != 1:
        return None
    kind = next(iter(selling))
    if kind not in ("retail", "universal", "wholesale"):
        return None
    minimum = product.get("minimumOrderQuantity")
    minimum = "1" if minimum == "" and kind != "wholesale" else _number(minimum)
    unit = product.get("measureUnitCommonCode")
    refs = product.get("wholesalePrices")
    if (minimum is None or unit not in _UNITS or not isinstance(refs, list)
            or (kind == "retail" and (refs or minimum != "1")) or (kind == "universal" and not refs)):
        return None

    minimum = int(minimum)
    expected = {minimum: base}
    for entry in refs:
        ref = _object(entry).get("__ref")
        row = _object(state.get(ref)) if isinstance(ref, str) and ref.startswith("WholesalePrice:") else {}
        threshold = _number(row.get("minimumOrderQuantity"))
        price = _price_kop({"@type": "Offer", "priceCurrency": "UAH", "price": row.get("price")})
        if (row.get("__typename") != "WholesalePrice" or row.get("measureUnitCommonCode") != unit
                or row.get("priceCurrencyLocalized") != "₴" or threshold is None or price is None):
            return None
        quantity = int(threshold)
        if quantity <= minimum or quantity in expected:
            return None
        expected[quantity] = price

    # JSON-LD Prom для базової ціни може вказати 1 навіть у суто оптовому оголошенні.
    # Мінімум тоді береться з точного запису Product; оптові сходинки звіряються обома джерелами.
    public = set()
    for offer in offers:
        eligible = _object(offer.get("eligibleQuantity"))
        quantity = _number(eligible.get("value"))
        price = _price_kop(offer)
        if (eligible.get("@type") != "QuantitativeValue" or eligible.get("unitCode") != unit
                or quantity is None or price is None):
            return None
        quantity = int(quantity)
        public.add((minimum if kind == "wholesale" and quantity == 1 and price == base else quantity, price))
    if public != set(expected.items()):
        return None

    return _piece_tiers(expected)


def _detail(
    page: _Page, match: re.Match[str], seller: str | None, group: str | None, clock: Clock,
) -> tuple[SelectionStatus, OnlineObservation | None]:
    url = _HOST + match["path"]
    if page.canonicals != {url} or len(page.states) != 1 or len(page.products) != 1:
        return "format_changed", None
    state, = page.states
    doc, = page.products
    listing = match["id"]
    product = _object(_object(state.get("ROOT_QUERY")).get(f'product({{"id":{listing},"skipEtag":""}})'))
    if product.get("__typename") != "Product":
        return "format_changed", None

    company = _object(product.get("company"))
    company_id = _number(product.get("company_id"))
    group_id = _number(product.get("groupId"))
    title = product.get("nameForCatalog")
    base = _price_kop({"@type": "Offer", "priceCurrency": product.get("priceCurrency"),
                       "price": product.get("discountedPrice")})
    if (_number(product.get("id")) != listing or product.get("urlForCanonical") != url
            or company.get("__typename") != "Company" or company_id is None or _number(company.get("id")) != company_id
            or (seller is not None and company_id != seller)
            or (group is not None and group_id != group)
            or (match["host"] != "prom.ua" and company.get("webSiteUrl") != f'https://{match["host"]}/ua/')
            or product.get("isService") is not False or product.get("isStatusOnDisplay") is not True
            or product.get("canShowPrice") is not True or product.get("priceFrom") is not False
            or "hasVariant" in doc
            or not isinstance(title, str) or not title.strip() or doc.get("name") != title or base is None):
        return "partial", None

    # Модель m-… є спільною карткою, а не варіантом оголошення продавця. Вона
    # може бути лише посиланням у JSON-LD, прив'язаним до цього точного p<ID>.
    model = product.get("newModelId")
    slug = product.get("urlText")
    doc_url = doc.get("url")
    if doc_url != url and not (isinstance(model, str) and re.fullmatch(rf"-?{_ID}", model)
                               and isinstance(slug, str) and doc_url == f"{_HOST}/ua/m{model}-{slug}.html"):
        return "partial", None
    offers = doc.get("offers")
    offers = [offers] if isinstance(offers, dict) else offers
    if not isinstance(offers, list) or not offers or any(
        not isinstance(offer, dict) or offer.get("url") != doc_url
        or _object(offer.get("seller")).get("@type") != "Organization" for offer in offers
    ):
        return "partial", None
    tiers = _tiers(product, state, offers, base)
    if tiers is None:
        return "partial", None
    presence = _object(product.get("presence"))
    stock: Availability = (
        "in_stock" if presence.get("isAvailable") is True and presence.get("isPresenceSure") is True else
        "out_of_stock" if presence.get("presence") == "not_avail" and presence.get("isAvailable") is False else "unknown"
    )
    if any(_availability(offer) != stock for offer in offers):
        stock = "unknown"
    return ("unknown_availability" if stock == "unknown" else "observed"), OnlineObservation(
        source=PromOnlineSource.source, seller_id=company_id, listing_id=listing, variant_id=None,
        title=title, url=url, price_kop=base, availability=stock, observed_at=clock.now(), quantity_terms=tiers,
        category=_seller_group(company_id, group_id),
        image=_image(next(iter(page.photos)), "images.prom.ua")
        if page.photo_pages == {url} and len(page.photos) == 1 else None,
    )


class PromOnlineSource:
    source = "prom"

    def __init__(self, http: OnlineHttp, clock: Clock, *,
                 classify_detail: Callable[[str | None], Decision] | None = None) -> None:
        self._http = http
        self._clock = clock
        self._classify_detail = classify_detail

    async def _card(
        self, match: re.Match[str], seller: str | None = None, group: str | None = None,
    ) -> tuple[SelectionStatus, OnlineObservation | None]:
        response = await _fetch(self._http, _HOST + match["path"])
        if response is None:
            return "unavailable", None
        if response.status != 200:
            return ("not_seen" if response.status == 404 else "closed" if response.status == 410 else "unavailable"), None
        return _detail(_Page(response.body, storefront=False), match, seller, group, self._clock)

    @staticmethod
    def supports(target: OnlineTarget) -> bool:
        if target.kind == "category":
            return target.category is None and _CATEGORY.fullmatch(target.key) is not None
        if target.kind not in ("listing", "product"):
            return False
        exact = _LISTING.fullmatch(target.key)
        if target.category is None:
            return exact is not None
        scope = _CATEGORY.fullmatch(target.category)
        return scope is not None and (
            exact["host"] in ("prom.ua", scope["host"]) if exact else _number(target.key) is not None
        )

    async def observe(self, target: OnlineTarget) -> OnlineSelection:
        if not self.supports(target):
            return OnlineSelection(target, "unsupported")
        all_rows = target.kind == "category"
        exact = None if all_rows else _LISTING.fullmatch(target.key)
        category = target.key if all_rows else target.category
        if category is None:
            if self._classify_detail is not None and (decision := self._classify_detail(None)) != "accepted":
                return OnlineSelection(target, "partial", skipped=(decision,))
            status, offer = await self._card(exact)
            inspected = int(status in ("observed", "unknown_availability", "partial", "format_changed"))
            return OnlineSelection(target, status, (offer,) if offer else (), inspected, inspected - bool(offer))

        scope = _CATEGORY.fullmatch(category)
        listing = None if all_rows else (exact["id"] if exact else _number(target.key))
        response = await _fetch(self._http, category)
        if response is None or response.status != 200:
            return OnlineSelection(target, "unavailable")
        page = _Page(response.body, storefront=True)
        if page.canonicals != {category} or not page.rows or not page.products or len(page.store_sellers) != 1:
            return OnlineSelection(target, "format_changed")
        store_seller, = page.store_sellers
        storefront = f'https://{scope["host"]}'
        visible = set()
        for doc in page.products:
            url = _object(doc.get("offers")).get("url")
            if isinstance(url, str):
                visible.add(url.removeprefix(storefront))
        rows = page.rows.items() if all_rows else ((listing, page.rows[listing]),) if listing in page.rows else ()
        observations = []
        skipped = []
        inspected = attempts = 0
        exact_status: SelectionStatus = "not_seen"
        for row_id, choices in rows:
            inspected += 1
            if len(choices) != 1 or attempts == _MAX_DETAILS:
                continue
            (seller, path), = choices
            if seller != store_seller or path not in visible or (exact and exact["path"] != path):
                continue
            match = _LISTING.fullmatch(storefront + path)
            if match is None or match["id"] != row_id:
                continue
            if self._classify_detail is not None:
                decision = self._classify_detail(_seller_group(seller, scope["group"]))
                if decision != "accepted":
                    skipped.append(decision)
                    continue
            attempts += 1
            exact_status, offer = await self._card(match, seller, scope["group"])
            if offer is not None:
                observations.append(offer)
        unresolved = inspected - len(observations) - len(skipped)
        if not all_rows and attempts:
            status = exact_status
        elif unresolved:
            status = "partial"
        elif not observations:
            status = "not_seen"
        elif any(offer.availability == "unknown" for offer in observations):
            status = "unknown_availability"
        else:
            status = "observed"
        return OnlineSelection(target, status, tuple(observations), inspected, unresolved, skipped=tuple(skipped))
