"""Ознаки для зіставлення продуктів, якщо джерело не дає штрихкодів."""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from .normalize import without_package
from .providers.base import Offer

_TOKENS = re.compile(r"\d+(?:[,.]\d+)?\s*%|[^\W_]+")
_APOSTROPHES = str.maketrans("", "", "'’ʼ`‘")
_STOP = frozenset({"тм", "уп", "упак", "г", "гр", "кг", "мл", "л", "шт", "g", "kg", "ml", "l", "pcs"})
_MIN_SCORE = Decimal("0.6")
_SIZE_TOLERANCE = Decimal("0.02")


def _words(value: str) -> tuple[str, ...]:
    text = unicodedata.normalize("NFKC", value).casefold().translate(_APOSTROPHES)
    return tuple(word.replace(",", ".").replace(" ", "") for word in _TOKENS.findall(text) if word not in _STOP)


def brand_dictionary(brands: Iterable[str]) -> tuple[tuple[str, ...], ...]:
    return tuple(sorted({_words(brand) for brand in brands} | {("галичина",)}, key=lambda words: (-len(words), words)))


@dataclass(frozen=True, slots=True)
class ProductIdentity:
    key: str
    ean: str | None
    title: str
    brand: str | None
    size_value: Decimal | None
    size_unit: str | None

    @classmethod
    def from_offer(cls, offer: Offer):
        return cls(offer.product_key, offer.ean, offer.title, offer.brand, offer.size_value, offer.size_unit)

    @property
    def chain(self) -> str:
        return self.key.partition(":")[0]

    def allows_fuzzy(self, target: str) -> bool:
        return (self.chain == "atb" or target == "atb") and self.size_value is not None and self.size_unit is not None

    def normalize(self, dictionary: tuple[tuple[str, ...], ...]):
        words = _words(without_package(self.title))
        brand = _words(self.brand) if self.brand else ()
        if not brand:
            for known in dictionary:
                if known and any(words[i:i + len(known)] == known for i in range(len(words) - len(known) + 1)):
                    brand = known
                    break
        if not brand or not (kind := next((word for word in words if word not in brand and not word[0].isdigit()), "")):
            return None
        return FuzzyName(brand, frozenset(words), " ".join((kind, *brand)))


@dataclass(frozen=True, slots=True)
class FuzzyName:
    brand: tuple[str, ...]
    tokens: frozenset[str]
    query: str


def fuzzy_score(source: ProductIdentity, name: FuzzyName, offer: Offer,
                dictionary: tuple[tuple[str, ...], ...]) -> Decimal | None:
    # Відомі різні штрихкоди не можна виправити евристикою.
    if source.ean is not None and offer.ean is not None:
        return None
    if offer.size_value is None or offer.size_unit != source.size_unit:
        return None
    if abs(source.size_value - offer.size_value) > source.size_value * _SIZE_TOLERANCE:
        return None
    candidate = ProductIdentity.from_offer(offer).normalize(dictionary)
    if candidate is None or candidate.brand != name.brand:
        return None
    score = Decimal(len(name.tokens & candidate.tokens)) / len(name.tokens | candidate.tokens)
    return score if score >= _MIN_SCORE else None
