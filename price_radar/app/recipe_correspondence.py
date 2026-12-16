"""Товарний запит рецепта і приватний ключ запам'ятовування."""

import re
from dataclasses import dataclass
from decimal import Decimal

from .needs import PRODUCT_REQUIREMENT, NeedQuery
from .normalize import package_size, without_package
from .recipe_measures import canonical_product

QUERY_LIMIT = 150
_PERCENT = re.compile(r"(?<![\d.,])([0-9]+(?:[.,][0-9]+)?)\s*%")
_ALTERNATIVE = re.compile(r"\b(?:або|чи)\b|(?<=[^\W\d_])\s*/\s*(?=[^\W\d_])")
_GROUPS = {"сир": ("сир кисломолочний", "сир твердий"), "перець": ("перець солодкий", "перець чорний")}
_UNIT = {"g": "г", "ml": "мл", "pcs": "шт"}


def _decimal(value: str | Decimal) -> str:
    whole, _, fraction = format(Decimal(str(value).replace(",", ".")), "f").partition(".")
    fraction = fraction.rstrip("0")
    return f"{whole},{fraction}" if fraction else whole


def _percentages(text: str) -> tuple[str, ...]:
    return tuple(sorted({_decimal(match[1]) for match in _PERCENT.finditer(text)}))


def _eligible(text: str) -> bool:
    name = canonical_product(PRODUCT_REQUIREMENT.sub(" ", without_package(_PERCENT.sub(" ", text))))
    return (0 < len(text) <= QUERY_LIMIT and not _ALTERNATIVE.search(text)
            and name not in _GROUPS and any(char.isalpha() for char in name) and NeedQuery(name).matches(name))


@dataclass(frozen=True, slots=True)
class IngredientQuery:
    automatic: str | None
    key: str | None
    choices: tuple[str, ...]
    percentages: tuple[str, ...] = ()
    package: tuple[Decimal | None, str | None] = (None, None)
    requirements: tuple[str, ...] = ()

    @classmethod
    def from_product(cls, product: str, clarification: str | None, note: str = "") -> "IngredientQuery":
        if clarification in ("unknown_measure", "missing_product") or not product or len(product) > QUERY_LIMIT:
            return cls(None, None, ())
        alternatives = _ALTERNATIVE.split(product)
        if len(alternatives) > 1:
            choices = tuple(dict.fromkeys(text for part in alternatives if _eligible(text := canonical_product(part))))
            if len(choices) != 1 or any(not part.strip() for part in alternatives):
                return cls(None, None, choices)
            if any(canonical_product(part) != choices[0] for part in alternatives):
                return cls(None, None, choices)
            product = choices[0]
        percentages = _percentages(product)
        package = package_size(product)
        from_notes = (" ".join(part.casefold().split())
                      for part in note.split("; ") if PRODUCT_REQUIREMENT.fullmatch(part))
        requirements = tuple(sorted(set(PRODUCT_REQUIREMENT.findall(product)).union(from_notes)))
        name = canonical_product(PRODUCT_REQUIREMENT.sub(" ", without_package(_PERCENT.sub(" ", product))))
        details = cls(None, None, (), percentages, package, requirements)
        if name in _GROUPS:
            return cls(None, None, tuple(details._with_constraints(choice) for choice in _GROUPS[name]),
                       percentages, package, requirements)
        automatic = details._with_constraints(name)
        if not _eligible(automatic):
            return details
        return cls(automatic, automatic, (), percentages, package, requirements)

    def _with_constraints(self, text: str) -> str:
        if self.requirements:
            existing = PRODUCT_REQUIREMENT.findall(text)
            if extra := " ".join(requirement for requirement in self.requirements if requirement not in existing):
                text = f"{text} {extra}".strip()
        if self.percentages and not _percentages(text):
            text = f"{text} {' '.join(value + '%' for value in self.percentages)}".strip()
        size, unit = self.package
        if size is not None and package_size(text)[0] is None:
            text = f"{text} {_decimal(size)} {_UNIT[unit]}".strip()
        return text

    def manual(self, query: object) -> str:
        invalid = "Укажіть один товарний запит до 150 символів"
        if (not isinstance(query, str) or len(query) > QUERY_LIMIT
                or any(not char.isprintable() for char in query)):
            raise ValueError(invalid)
        text = _PERCENT.sub(lambda match: _decimal(match[1]) + "%", canonical_product(query))
        percentages = _percentages(text)
        package = package_size(text)
        if (self.percentages and percentages and self.percentages != percentages
                or self.package[0] is not None and package[0] is not None and self.package != package):
            raise ValueError("Запит не може змінити вказані в складнику відсоток чи фасування")
        text = self._with_constraints(text)
        if not _eligible(text):
            raise ValueError(invalid)
        return text
