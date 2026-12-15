"""Добір порівнюваних товарів за назвою потреби."""

import json
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from pathlib import Path

from .providers.base import Offer

_WORDS = re.compile(r"[^\W_]+")
_TODO_AMOUNT = re.compile(r"(?<!\S)(?:[xх×]\s*\d+|\d+(?:[.,]\d+)?\s*(?:шт\.?|кг|г|мл|л))(?!\S)")
_APOSTROPHES = str.maketrans("", "", "'’‘ʼ`")
_STOP_WORDS = frozenset({"і", "й", "та", "з", "зі", "із", "в", "у", "для", "на"})
_DICTIONARY = json.loads((Path(__file__).with_name("data") / "stems.json").read_text(encoding="utf-8"))
_STEMS = {word: (entry["stem"], tuple(entry.get("exclude", ()))) for word, entry in _DICTIONARY.items()}
_LIMIT_PER_CHAIN = 5


def _words(text: str) -> list[str]:
    return _WORDS.findall(text.casefold().translate(_APOSTROPHES))


class NeedQuery:
    def __init__(self, text: str) -> None:
        self.title = " ".join(text.split())
        words = [word for word in _words(self.title) if word not in _STOP_WORDS]
        self.normalized = " ".join(words)
        self._needles = [_STEMS.get(word, (word, ())) for word in dict.fromkeys(words)]

    @classmethod
    def from_todo(cls, summary: str) -> "NeedQuery":
        return cls(_TODO_AMOUNT.sub(" ", summary.lower()))

    def matches(self, title: str) -> bool:
        words = _words(title)
        return bool(self._needles) and all(
            any(word.startswith(stem) and not word.startswith(excluded) for word in words)
            for stem, excluded in self._needles
        )

    def select(self, offers: Iterable[Offer], excluded: Collection[str], *,
               habitual: Callable[[str, str | None], bool] | None = None) -> tuple[str | None, list[Offer]]:
        eligible = {}
        for offer in offers:
            if (offer.unit_price is not None and offer.unit_price_unit is not None
                    and offer.product_key not in excluded and self.matches(offer.title)):
                eligible.setdefault(offer.product_key, offer)
        units = Counter(offer.unit_price_unit for offer in eligible.values())
        if not units:
            return None, []
        unit = min(units, key=lambda value: (-units[value], value))
        counts = Counter()
        selected = []
        for offer in sorted((offer for offer in eligible.values() if offer.unit_price_unit == unit),
                            key=lambda offer: (offer.unit_price, offer.product_key)):
            if counts[offer.chain] < _LIMIT_PER_CHAIN:
                selected.append(offer)
                counts[offer.chain] += 1
            elif habitual is not None and habitual(offer.title, offer.brand):
                selected.append(offer)
        return unit, selected
