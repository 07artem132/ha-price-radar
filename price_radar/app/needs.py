"""Добір порівнюваних товарів за назвою потреби."""

import json
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from decimal import Decimal
from pathlib import Path

from .normalize import package_size, without_package
from .providers.base import Offer

_WORDS = re.compile(r"[^\W_]+")
_PERCENT = re.compile(r"(?<![\d.,])([0-9]+(?:[.,][0-9]+)?)\s*%")
PRODUCT_REQUIREMENT = re.compile(r"\bбез\s+(?:алкоголю|глютену|лактози|солі|цукру)\b", re.I)
_TODO_AMOUNT = re.compile(r"(?<!\S)(?:[xх×]\s*\d+|\d+(?:[.,]\d+)?\s*(?:шт\.?|кг|г|мл|л))(?!\S)")
_APOSTROPHES = str.maketrans("", "", "'’‘ʼ`")
_STOP_WORDS = frozenset({"і", "й", "та", "з", "зі", "із", "в", "у", "для", "на"})
_DICTIONARY = json.loads((Path(__file__).with_name("data") / "stems.json").read_text(encoding="utf-8"))
_STEMS = {word: (entry["stem"], tuple(entry.get("exclude", ()))) for word, entry in _DICTIONARY.items()}
DEFAULT_NEED_CANDIDATE_LIMIT = 5


def _words(text: str) -> list[str]:
    return _WORDS.findall(text.casefold().translate(_APOSTROPHES))


def _percentages(text: str) -> Iterator[Decimal]:
    return (Decimal(match[1].replace(",", ".")) for match in _PERCENT.finditer(text))


class NeedQuery:
    def __init__(self, text: str) -> None:
        self.title = " ".join(text.split())
        words = [word for word in _words(self.title) if word not in _STOP_WORDS]
        self.normalized = " ".join(words)
        self._percentages = frozenset(_percentages(self.title))
        self._requirements = frozenset(PRODUCT_REQUIREMENT.findall(self.title.casefold()))
        self._package = package_size(self.title)
        text = _PERCENT.sub(" ", self.title) if self._percentages else self.title
        if self._package[0] is not None:
            text = without_package(text)
        self.search_query = " ".join(text.split()) or self.title
        if text != self.title:
            words = [word for word in _words(text) if word not in _STOP_WORDS]
        self._needles = [_STEMS.get(word, (word, ())) for word in dict.fromkeys(words)]

    @classmethod
    def from_todo(cls, summary: str) -> "NeedQuery":
        return cls(_TODO_AMOUNT.sub(" ", summary.lower()))

    def matches(self, title: str, *, package: tuple[Decimal | None, str | None] | None = None) -> bool:
        if self._percentages and not self._percentages.issubset(_percentages(title)):
            return False
        if self._requirements and not self._requirements.issubset(
            " ".join(phrase.split()) for phrase in PRODUCT_REQUIREMENT.findall(title.casefold())
        ):
            return False
        if self._package[0] is not None and self._package != (package_size(title) if package is None else package):
            return False
        words = _words(title)
        return bool(self._needles) and all(
            any(word.startswith(stem) and not word.startswith(excluded) for word in words)
            for stem, excluded in self._needles
        )

    def matches_offer(self, offer: Offer) -> bool:
        package = (None, None) if offer.weighted else (offer.size_value, offer.size_unit)
        return self.matches(offer.title, package=package)

    def select(self, offers: Iterable[Offer], excluded: Collection[str], *,
               habitual: Callable[[str, str | None], bool] | None = None,
               preferred_unit: str | None = None,
               limits: Mapping[str, int] | None = None) -> tuple[str | None, list[Offer]]:
        eligible = {}
        for offer in offers:
            if (offer.unit_price is not None and offer.unit_price_unit is not None
                    and offer.product_key not in excluded and self.matches_offer(offer)):
                eligible.setdefault(offer.product_key, offer)
        units = Counter(offer.unit_price_unit for offer in eligible.values())
        if not units:
            return None, []
        unit = preferred_unit or min(units, key=lambda value: (-units[value], value))
        counts = Counter()
        selected = []
        for offer in sorted((offer for offer in eligible.values() if offer.unit_price_unit == unit),
                            key=lambda offer: (offer.unit_price, offer.product_key)):
            limit = DEFAULT_NEED_CANDIDATE_LIMIT if limits is None else limits[offer.chain]
            if counts[offer.chain] < limit:
                selected.append(offer)
                counts[offer.chain] += 1
            elif habitual is not None and habitual(offer.title, offer.brand):
                selected.append(offer)
        return unit, selected
