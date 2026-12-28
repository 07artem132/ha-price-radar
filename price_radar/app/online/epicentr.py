"""Публічна сторінка списку Епіцентру, окремо від магазину ZAKAZ."""

import json
import re
from collections import defaultdict

from ..clock import Clock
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
    _price_kop,
)

_ROOT = "https://epicentrk.ua/ua/shop/"
_CATEGORY = re.compile(rf"{_SLUG}(?:/fs/{_SLUG})?")
_PRODUCT_URL = re.compile(rf"{re.escape(_ROOT)}{_SLUG}\.html")
_LISTING_ID = re.compile(r"[1-9][0-9]*")
_STATE = "window.__NUXT__=(function("
_VAR = r"[A-Za-z_$][\w$]*"
_STRING = r'"(?:[^"\\]|\\.)*"'
_ARG = rf"(?:{_STRING}|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|null|true|false|void 0|\{{\}}|Array\(\d+\))"
_VALUE = rf"(?:{_ARG}|{_VAR})"
_ARG_SLOT = re.compile(rf"({_ARG})(?:,|$)")
_PRODUCTS = re.compile(
    rf"\bproducts:\{{page:{_VALUE},products:({_VAR}),(?:loadedProducts:\1(?=[,}}])|advertisementProduct:{_VALUE},advProducts:\{{\}},)"
)
_PICTURE = rf"\{{url:{_VALUE},bigImageUrl:{_VALUE},alt:{_VALUE}\}}"
_GALLERY = rf"\[(?:{_PICTURE}(?:,{_PICTURE})*)?\]"
_STATUS = rf"\{{code:{_VALUE},name:{_VALUE}\}}"
_HEAD = re.compile(
    rf"id:{_VALUE},productId:({_VALUE}),name:({_VALUE}),categoryId:({_VALUE}),seller:({_VALUE}),"
    rf"url:({_VALUE}),price:({_VALUE}),"
)
_IDENTITY = re.compile(
    rf",isParametrized:({_VALUE}),parameters:{_VALUE},img:(?:{_VALUE}|{_PICTURE}),colorHex:{_VALUE},"
    rf"images:(?:{_VALUE}|{_GALLERY}),availabilityStatus:(?:{_VALUE}|{_STATUS}),"
    rf"merchantId:({_VALUE}),modelsCount:({_VALUE}),modelColors:(?:{_VALUE}|\[\]),modelColorsCount:({_VALUE}),"
)
_AVAILABILITY = re.compile(rf"[,{{]available:({_VALUE}),avail:({_VALUE})(?=[,}}]|$)")
_UNPARSED = object()


def _variables(state: str) -> tuple[dict[str, str], str] | None:
    # Nuxt повторно використовує літерали через аргументи IIFE. Читаємо тільки
    # список параметрів і літеральних значень; жодного обчислення виразів.
    head, body_sep, rest = state[len(_STATE):].partition("){")
    body, args_sep, tail = rest.rpartition("}(")
    if not body_sep or not args_sep or not tail.endswith("));"):
        return None
    args = tail[:-3]
    names = head.split(",")
    values = {}
    pos = 0
    for name in names:
        slot = _ARG_SLOT.match(args, pos)
        if slot is None:
            return None
        values[name] = slot[1]
        pos = slot.end()
    return (values, body) if pos == len(args) else None


def _literal(token: str, variables: dict[str, str]):
    try:
        return json.loads(variables.get(token, token))
    except ValueError:
        return _UNPARSED


def _products(page: _Page) -> dict[str, set[tuple]]:
    rows = defaultdict(set)
    for state in page.states:
        if (parsed := _variables(state.strip())) is None:
            continue
        variables, body = parsed
        arrays = set(_PRODUCTS.findall(body))
        if len(arrays) != 1:
            continue
        array, = arrays
        # Зчитуємо об'єкти саме того масиву, на який посилається стан списку.
        row_pattern = re.compile(rf"(?<![\w$]){re.escape(array)}\[\d+\]=\{{((?:[^;\"]|{_STRING})*)\}};")
        for record in row_pattern.finditer(body):
            raw = record[1]
            if (match := _HEAD.match(raw)) is None:
                continue
            listing, title, category, channel, url, price = (_literal(token, variables) for token in match.groups())
            if not isinstance(url, str) or not _PRODUCT_URL.fullmatch(url):
                continue
            seller = None
            if (identity := _IDENTITY.search(raw, match.end() - 1)) is not None:
                varied, merchant, models, colors = (_literal(token, variables) for token in identity.groups())
                if varied is False and type(models) is int and models == 0 and type(colors) is int and colors == 0:
                    if channel == "epicentrk" and merchant is None:
                        seller = channel
                    elif channel == "mplc":
                        seller = _id(merchant)
            availability = "unknown"
            if (stock := _AVAILABILITY.search(raw, match.end() - 1)) is not None:
                label, code = (_literal(token, variables) for token in stock.groups())
                if label == "Готовий до відправки" and code == 100:
                    availability = "in_stock"
                elif label == "Немає в наявності":
                    availability = "out_of_stock"
            kopecks = _price_kop({"@type": "Offer", "priceCurrency": "UAH", "price": price})
            rows[url].add((_id(listing), seller, _id(category), title if isinstance(title, str) else None, kopecks, availability))
    return rows


class EpicentrOnlineSource:
    source = "epicentr_online"

    @staticmethod
    def supports(target: OnlineTarget) -> bool:
        if target.kind == "category":
            return target.category is None and _CATEGORY.fullmatch(target.key) is not None
        return (target.kind in ("product", "listing") and target.category is not None
                and _CATEGORY.fullmatch(target.category) is not None and _LISTING_ID.fullmatch(target.key) is not None)

    def __init__(self, http: OnlineHttp, clock: Clock) -> None:
        self._http = http
        self._clock = clock

    async def observe(self, target: OnlineTarget) -> OnlineSelection:
        result, = await self.observe_page((target,))
        return result

    async def observe_page(self, targets: tuple[OnlineTarget, ...]) -> tuple[OnlineSelection, ...]:
        batch = _ListRows(targets)
        key = targets[0].section
        if not all(self.supports(t) and t.section == key for t in targets):
            return batch.failure("unsupported")
        url = f"{_ROOT}{key}/"
        response = await _fetch(self._http, url)
        if response is None or response.status != 200:
            return batch.failure("unavailable")
        seen_at = self._clock.now()
        page = _Page(response.body, _STATE)
        lists = [doc.get("itemListElement") for doc in page.documents if doc.get("@type") == "ItemList"]
        if page.canonicals != {url} or len(lists) != 1 or not isinstance(lists[0], list):
            return batch.failure("format_changed")
        rows = _products(page)
        if not rows and lists[0]:
            return batch.failure("format_changed", len(lists[0]))

        for entry in lists[0]:
            item = _object(_object(entry).get("item"))
            item_url = item.get("url")
            matches = rows.get(item_url, ()) if isinstance(item_url, str) else ()
            keys = {row[0] for row in matches if row[0] is not None}
            if not batch.wants(keys):
                continue
            if len(matches) != 1 or item.get("@type") != "Product":
                batch.add(keys, None)
                continue
            (listing_id, seller, category, title, price, availability), = matches
            if not listing_id or not seller or not title or title != item.get("name") or price is None or (
                price != _price_kop(_object(item.get("offers")))
            ):
                batch.add(keys, None)
                continue
            images = item.get("image")
            image = _image(images[0], "cdn.27.ua") if isinstance(images, list) and images else None
            batch.add(keys, OnlineObservation(
                source=self.source, seller_id=seller, listing_id=listing_id, variant_id=None,
                category=category, title=title, url=item_url, price_kop=price, availability=availability,
                observed_at=seen_at, image=image,
            ))
        return batch.results()
