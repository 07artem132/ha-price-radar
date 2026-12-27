"""Мінімальна проєкція публічного API Open Food Facts; ціни й пропозиції не читаємо."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from unicodedata import normalize

from aiohttp import ClientError

from ..http import HostBlocked, HostPaused, HttpClient, ResponseStream
from ..normalize import package_family_title, package_size
from ..package_history import checked_gtin

_ORIGIN = 'https://world.openfoodfacts.org'
_FIELDS = 'code,product_name_uk,brands,quantity,ingredients_text_uk,allergens_tags,image_front_small_url,last_modified_t'
_QUANTITY = re.compile(r'[0-9]+(?:[.,][0-9]+)?\s*(?:kg|g|ml|l|кг|г|мл|л)', re.I)
_ALLERGEN = re.compile(r'en:[a-z]+(?:-[a-z]+)*')
_MAX_BODY = 128 * 1024


class SourceUnavailable(Exception):
    pass


def _label(value: str) -> str:
    return ' '.join(normalize('NFKC', value).casefold().split()).strip(' ,;–-()')


def _text(value: object, maximum: int) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= maximum:
        text = ' '.join(value.split())
        if text.isprintable():
            return text
    return None


def exact_ean(value: str | None) -> str | None:
    # Не перетворюємо локальні артикули, UPC чи коди змінної ваги на зовнішні запити.
    if value and re.fullmatch(r'[0-9]{13}', value) and not value.startswith(('02', '2', '98', '99')) and int(value):
        return checked_gtin(value)
    return None


@dataclass(frozen=True, slots=True)
class Variant:
    ean: str
    title: str
    brand: str
    size: Decimal
    unit: str

    @classmethod
    def from_card(cls, card):
        ean = exact_ean(card['ean'])
        size, unit = card['size_value'], card['size_unit']
        if (ean is None or not card['brand'] or not card['explicit_package'] or card['weighted']
                or card['sale_kind'] != 'packaged' or card['pack_count'] not in (None, 1)
                or card['explicit_pack_count'] not in (None, 1) or not size or unit not in ('g', 'ml')):
            return None
        title = _label(package_family_title(card['title'], size, unit))
        brand = _label(card['brand'])
        return cls(ean, title, brand, size, unit) if title and brand else None

    def matches(self, data: dict) -> bool:
        if data.get('code') != self.ean:
            return False
        quantity = _text(data.get('quantity'), 48)
        name, brand = _text(data.get('product_name_uk'), 256), _text(data.get('brands'), 128)
        return bool(quantity and _QUANTITY.fullmatch(quantity) and package_size(quantity) == (self.size, self.unit)
                    and name and _label(package_family_title(name, self.size, self.unit)) == self.title
                    and brand and _label(brand) == self.brand)


@dataclass(frozen=True, slots=True)
class Facts:
    url: str
    updated_at: datetime | None
    values: dict


async def _read(response: ResponseStream) -> bytes:
    if response.status == 503:
        return await response.content.read(4096)  # Розпізнавання перевірки хоста у HttpClient.
    if response.status not in (200, 404):
        return b''
    if response.content_type != 'application/json' or response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
        raise SourceUnavailable
    body = bytearray()
    while chunk := await response.content.read(min(32 * 1024, _MAX_BODY + 1 - len(body))):
        body.extend(chunk)
        if len(body) > _MAX_BODY:
            raise SourceUnavailable
    return bytes(body)


class OpenFoodFacts:
    def __init__(self, http: HttpClient):
        self._http = http

    async def lookup(self, variant: Variant) -> Facts | None:
        ean = variant.ean
        try:
            response = await self._http.request('GET', f'{_ORIGIN}/api/v2/product/{ean}', params={'fields': _FIELDS},
                                                headers={'Accept-Encoding': 'identity'}, browser_fallback=False,
                                                single_attempt=True, read_body=_read)
        except (HostBlocked, HostPaused, ClientError, TimeoutError) as error:
            raise SourceUnavailable from error
        if response.status not in (200, 404):
            raise SourceUnavailable
        try:
            result = json.loads(response.body)
        except (ValueError, RecursionError) as error:
            raise SourceUnavailable from error
        if not isinstance(result, dict) or result.get('code') != ean:
            raise SourceUnavailable
        if result.get('status') == 0:
            return None
        if response.status != 200 or result.get('status') != 1 or not isinstance(data := result.get('product'), dict):
            raise SourceUnavailable
        if not variant.matches(data):
            return None
        facts = {}
        if ingredients := _text(data.get('ingredients_text_uk'), 4096):
            facts['ingredients'] = ingredients
        # Не виводимо відсутність алергенів із порожнього списку.
        allergens = data.get('allergens_tags')
        if (isinstance(allergens, list) and 0 < len(allergens) <= 32
                and all(isinstance(tag, str) and len(tag) <= 64 and _ALLERGEN.fullmatch(tag) for tag in allergens)):
            facts['allergens'] = sorted(set(allergens))
        image = data.get('image_front_small_url')
        path = f'{ean[:3]}/{ean[3:6]}/{ean[6:9]}/{ean[9:]}'
        if isinstance(image, str) and re.fullmatch(
            rf'https://images\.openfoodfacts\.org/images/products/{path}/front_[a-z]{{2,3}}\.[0-9]{{1,12}}\.(200|400)\.jpg', image,
        ):
            facts['photo_candidate'] = image
        stamp = data.get('last_modified_t')
        updated_at = datetime.fromtimestamp(stamp, UTC) if type(stamp) is int and 0 < stamp < 2**32 else None
        return Facts(f'{_ORIGIN}/product/{ean}', updated_at, facts)
