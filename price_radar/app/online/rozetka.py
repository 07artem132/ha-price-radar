"""Rozetka: список підтверджує належність, ціну продавця дає лише вибрана картка."""

import asyncio
import re
from datetime import date, datetime, time, timedelta

from ..clock import KYIV, Clock
from ..media import is_online_photo
from ..package_history import checked_gtin
from .sources import (
    MAX_STOREFRONT_DETAILS, OnlineHttp, OnlineObservation, OnlineSelection, OnlineTarget, _fetch, _object, _Page, _price_kop,
)

_ROOT = r"https://rozetka\.com\.ua/ua/"
_SLUG = r"[a-z0-9]+(?:[-_][a-z0-9]+)*"
_ID = r"[1-9][0-9]{0,19}"
_CARD = re.compile(rf"{_ROOT}{_SLUG}/p({_ID})/")
_SECTION = re.compile(rf"{_ROOT}({_SLUG}/c{_ID})/(?:producer={_SLUG}/)?")
_SHOP = re.compile(rf"{_ROOT}seller/({_SLUG})/")
_LOGO = re.compile(r"https://content[12]?\.rozetka\.com\.ua/sellers/logo_svg/original/[1-9][0-9]*\.svg")
_STOCK = {"Є в наявності": "https://schema.org/InStock", "В наявності": "https://schema.org/InStock",
          "Немає в наявності": "https://schema.org/OutOfStock"}


class _Markup(_Page):
    """Не беремо продавця з відгуків, ціну з рекомендацій чи посилання поза плитками."""

    def __init__(self, body: bytes) -> None:
        self.tiles: set[str] = set()
        self._tile = self._marketplace = False
        self.sellers: list[str | None] = []
        self.fields: dict[str, str] = {}
        self._field = None
        self._text: list[str] = []
        super().__init__(body)

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == 'rz-product-tile':
            self._tile = True
        elif tag == 'rz-marketplace-link':
            self._marketplace = True
        elif tag == 'a' and (self._tile or self._marketplace):
            link = dict(attrs).get('href') or ''
            if self._marketplace:
                shop = _SHOP.fullmatch(link)
                self.sellers.append('shop:' + shop[1] if shop else None)
            elif _CARD.fullmatch(url := link.partition('#')[0]):
                self.tiles.add(url)
        elif tag == 'img' and self._marketplace:
            data = dict(attrs)
            if data.get('alt') == 'Rozetka' and _LOGO.fullmatch(data.get('src') or ''):
                self.sellers.append('rozetka')
        elif self._field is None and (tag in ('h1', 'rz-status-label')
              or tag == 'span' and dict(attrs).get('data-testid') == 'reviews-code'
              or tag == 'p' and 'product-price__big' in (dict(attrs).get('class') or '').split()):
            self._field = tag

    def handle_data(self, data):
        super().handle_data(data)
        if self._field is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        super().handle_endtag(tag)
        if tag == 'rz-product-tile':
            self._tile = False
        elif tag == 'rz-marketplace-link':
            self._marketplace = False
        elif self._field == tag:
            value = ' '.join(''.join(self._text).split())
            self.fields[tag] = value if tag not in self.fields else ''
            self._text.clear()
            self._field = None

    def document(self, *types: str) -> dict:
        matches = [doc for doc in self.documents if doc.get('@type') in types]
        return matches[0] if len(matches) == 1 else {}


def _product(page: _Markup, url: str, code: str) -> tuple[dict, str | None]:
    doc = page.document('ProductGroup', 'Product')
    if doc.get('@type') == 'Product' and 'hasVariant' not in doc and 'isVariantOf' not in doc:
        return doc, None
    variants = doc.get('hasVariant')
    if doc.get('@type') == 'ProductGroup' and isinstance(variants, list):
        matches = [row for row in variants if isinstance(row, dict)
                   and (row.get('url') == url or row.get('sku') == code)]
        if len(matches) == 1:
            return matches[0], code
    return {}, None


def _section(page: _Markup, title: str, selected: str | None) -> str | None:
    crumbs = page.document('BreadcrumbList').get('itemListElement')
    if not isinstance(crumbs, list) or len(crumbs) < 2:
        return None
    items = [_object(_object(row).get('item')) for row in crumbs[-3:]]
    if items[-1].get('name') != title:
        return None
    last = items[-2].get('@id')
    if not isinstance(last, str) or not (leaf := _SECTION.fullmatch(last)):
        return None
    base = last.partition('producer=')[0]
    if base != last and (len(items) < 3 or items[-3].get('@id') != base):
        return None
    return leaf[1] if selected in (None, last, base) else None


def _observation(page: _Markup, target: OnlineTarget, code: str, now: datetime, listed: dict | None
                 ) -> OnlineObservation | None:
    if len(page.sellers) != 1 or not page.sellers[0] or page.fields.get('span') != f'Код: {code}':
        return None
    product, variant = _product(page, target.key, code)
    title = page.fields.get('h1')
    if (not title or product.get('@type') != 'Product' or product.get('url') != target.key
            or product.get('sku') != code or product.get('name') != title):
        return None
    native = _section(page, title, target.category)
    if not native:
        return None
    offers = product.get('offers')
    # Поряд з основною ціною картка може містити дешевші пропозиції інших продавців.
    matches = [offer for offer in (offers if isinstance(offers, list) else [offers])
               if isinstance(offer, dict) and offer.get('url') == target.key]
    if len(matches) != 1:
        return None
    offer, = matches
    price = _price_kop(offer)
    visible = page.fields.get('p', '').replace(' ', '').replace(',', '.')
    if (price is None or not visible.endswith('₴') or offer.get('itemCondition') != 'https://schema.org/NewCondition'
            or _price_kop({'@type': 'Offer', 'priceCurrency': 'UAH', 'price': visible[:-1]}) != price):
        return None
    stock = offer.get('availability')
    availability = 'unknown'
    if stock and _STOCK.get(page.fields.get('rz-status-label')) == stock:
        availability = 'in_stock' if stock == 'https://schema.org/InStock' else 'out_of_stock'
    if listed is not None:
        quote = listed['offers']
        if (listed.get('name') != title or price != _price_kop(quote) or quote.get('availability') != stock
                or availability == 'unknown'):
            return None
    expiry = None
    for row in (offer, listed['offers']) if listed is not None else (offer,):
        if 'priceValidUntil' in row:
            try:
                end = datetime.combine(date.fromisoformat(row['priceValidUntil']) + timedelta(days=1), time(), KYIV)
            except (ValueError, TypeError, OverflowError):
                return None
            if end <= now:
                return None
            expiry = min(expiry, end) if expiry else end
    images = product.get('image')
    image = next((url for url in images if is_online_photo('rozetka', url)), None) if isinstance(images, list) else None
    gtin = product.get('gtin')
    return OnlineObservation(source='rozetka', seller_id=page.sellers[0], listing_id=code, variant_id=variant,
                             title=title, url=target.key, category=native, observed_at=now, valid_until=expiry,
                             price_kop=price, availability=availability, condition='new', image=image,
                             gtin=checked_gtin(gtin) if isinstance(gtin, str) and gtin.strip('0') else None)


class RozetkaSource:
    source = 'rozetka'

    def __init__(self, http: OnlineHttp, clock: Clock) -> None:
        self._http = http
        self._clock = clock

    @staticmethod
    def listing_id(target: OnlineTarget) -> str | None:
        match = _CARD.fullmatch(target.key)
        return match[1] if match else None

    @staticmethod
    def section_key(url: str) -> str | None:
        match = _SECTION.fullmatch(url)
        return match[1] if match else None

    @staticmethod
    def supports(target: OnlineTarget) -> bool:
        return (target.kind == 'product' and _CARD.fullmatch(target.key) is not None
                and (target.category is None or _SECTION.fullmatch(target.category) is not None))

    async def observe(self, target: OnlineTarget) -> OnlineSelection:
        if not self.supports(target):
            return OnlineSelection(target, 'unsupported')
        if target.category is None:
            return await self._detail(target, None)
        return (await self.observe_page((target,)))[0]

    async def _detail(self, target: OnlineTarget, listed: dict | None) -> OnlineSelection:
        url = target.key
        response = await _fetch(self._http, url)
        if response is None or response.status != 200:
            status = {404: 'not_seen', 410: 'closed'}.get(response.status if response else None, 'unavailable')
            return OnlineSelection(target, status, detail_url=url)
        page = await asyncio.to_thread(_Markup, response.body)
        if page.canonicals != {url}:
            return OnlineSelection(target, 'format_changed', detail_url=url)
        item = _observation(page, target, self.listing_id(target), self._clock.now(), listed)
        if item is None:
            return OnlineSelection(target, 'partial', inspected=1, unresolved=1, detail_url=url)
        status = 'unknown_availability' if item.availability == 'unknown' else 'observed'
        return OnlineSelection(target, status, (item,), inspected=1, detail_url=url)

    async def observe_page(self, targets: tuple[OnlineTarget, ...]) -> tuple[OnlineSelection, ...]:
        section = targets[0].category
        if not section or not all(t.category == section and self.supports(t) for t in targets):
            return tuple(OnlineSelection(t, 'unsupported') for t in targets)
        response = await _fetch(self._http, section)
        if response is None or response.status != 200:
            return tuple(OnlineSelection(t, 'unavailable') for t in targets)
        page = await asyncio.to_thread(_Markup, response.body)
        doc = page.document('ItemList')
        rows = doc.get('itemListElement')
        if page.canonicals != {section} or doc.get('url') != section or not isinstance(rows, list):
            return tuple(OnlineSelection(t, 'format_changed') for t in targets)
        wanted = {target.key for target in targets}
        products = {}
        for row in rows:
            row = _object(row)
            product = _object(row.get('item'))
            url = product.get('url')
            if isinstance(url, str) and url in wanted:
                valid = (row.get('@type') == 'ListItem' and product.get('@type') == 'Product'
                         and _price_kop(_object(product.get('offers'))) and url in page.tiles)
                products[url] = product if valid and url not in products else None
        results = []
        details = {}
        for target in targets:
            url = target.key
            if url not in products and url not in page.tiles:
                result = OnlineSelection(target, 'not_seen')
            elif url in details:
                result = details[url]
            elif (product := products.get(url)) and len(details) < MAX_STOREFRONT_DETAILS:
                details[url] = result = await self._detail(target, product)
            else:
                result = OnlineSelection(target, 'partial', inspected=1, unresolved=1)
            results.append(result)
        return tuple(results)
