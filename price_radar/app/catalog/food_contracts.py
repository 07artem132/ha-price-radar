"""Предметні ознаки. Заголовок дає припущення, але ніколи не доказ категорії D13."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from ..providers.base import Offer


@dataclass(frozen=True, slots=True)
class FoodEvidence:
    field: str
    value: object
    raw: str
    source: Literal['structured', 'label', 'title']
    locator: str
    not_applicable: bool = False


PARSER_VERSION = 1
_CHEESE_TYPES = {
    'hard_cheese': 'hard', 'brined_cheese': 'brined', 'cream_cheese': 'cream',
    'cottage_cheese': 'cottage', 'processed_cheese': 'processed',
}
_FAT = re.compile(r'(?<![\d.,−-])([0-9]{1,3}(?:[.,][0-9]+)?)\s*%')
_FAT_DRY = re.compile(r'\b(?:у|в) сух(?:ій|iй) речовині\b')
_FAT_PRODUCT = re.compile(r'\b(?:у|в) (?:готовому )?продукті\b')
_AGE = re.compile(r'(?<!\w)([0-9]{1,5})\s*(?:днів|дні|день|діб)\b')
_SPECIES = {
    'cow': r'\bкоров[\'’ʼ]?яч\w*', 'goat': r'\bкозяч\w*', 'sheep': r'\bовеч\w*',
    'buffalo': r'\bбуйвол\w*',
}
_MILK_RULES = {
    'milk_species': _SPECIES,
    'milk_processing': {'raw': r'\bсир(?:е|ого)\b|\bнепастериз\w*',
                        'pasteurized': r'\bпастериз\w*', 'uht': r'\bультрапастериз\w*|\buht\b',
                        'sterilized': r'\bстериліз\w*', 'baked': r'\bпряжен\w*'},
    'milk_lactose': {'free': r'\bбезлактозн\w*|\bбез лактози\b',
                     'contains': r'\bз лактозою\b|\bмістить лактозу\b',
                     'reduced': r'\bнизьколактозн\w*'},
}
_SAUSAGE_RULES = {
    'sausage_kind': {'sausage': r'\bковбас[аиу]\b', 'salami': r'\bсалямі\b',
                     'frankfurter': r'\bсосиск\w*', 'small_sausage': r'\bсардельк\w*'},
    'sausage_processing': {'cooked': r'\bварен(?!о[- ]копчен)\w*', 'cooked_smoked': r'\bварено[- ]копчен\w*',
                           'semi_smoked': r'\bнапівкопчен\w*', 'raw_smoked': r'\bсирокопчен\w*',
                           'dry_cured': r'\bсиров[\'’ʼ]?ялен\w*'},
}
_MEAT = {'pork': r'\bсвин\w*', 'beef': r'\bялович\w*', 'chicken': r'\bкур(?:ятин|яч)\w*',
         'turkey': r'\bіндич\w*', 'duck': r'\bкач(?:ин|ат)\w*', 'lamb': r'\b(?:ягня|баран)\w*'}
_CHEESE_RULES = {
    'cheese_kind': {'hard': r'\bтверд\w*', 'brined': r'\bрозсільн\w*', 'cream': r'\bкрем[- ]сир\b',
                    'cottage': r'\bкисломолочн\w*', 'processed': r'\bплавлен\w*',
                    'soft': r'\bм[\'’ʼ]?як\w*', 'semi_hard': r'\bнапівтверд\w*'},
}


def _words(text: str, rules: dict[str, str]) -> list[tuple[str, str]]:
    return [(value, match[0]) for value, rule in rules.items() if (match := re.search(rule, text))]


def offer_evidence(offer: 'Offer', category: str) -> Iterator[FoodEvidence]:
    """Явні докази адаптера окремі від консервативного розбору назви."""
    yield from offer.food_evidence
    title = offer.title.casefold()
    if category == 'milk':
        rules = _MILK_RULES
        fat_key = 'milk_fat_pct'
    elif category == 'sausage':
        rules = _SAUSAGE_RULES
        fat_key = None
        if (meats := _words(title, _MEAT)):
            yield FoodEvidence('sausage_meat', [key for key, _ in meats], offer.title, 'title', 'title')
        if re.search(r'\bнаріз\w*', title):
            yield FoodEvidence('sausage_sliced', True, offer.title, 'title', 'title')
        if offer.weighted or (offer.explicit_package and offer.sale_kind in ('packaged', 'piece')):
            yield FoodEvidence('sausage_weighted', offer.weighted, str(offer.weighted), 'structured', 'sale_kind')
    elif category == 'cheese' or category in _CHEESE_TYPES:
        rules = _CHEESE_RULES
        dry, product = bool(_FAT_DRY.search(title)), bool(_FAT_PRODUCT.search(title))
        fat_key = ('cheese_fat_dry_pct' if dry else 'cheese_fat_product_pct') if dry != product else 'cheese_fat_unbased_pct'
        if category in _CHEESE_TYPES:
            yield FoodEvidence('cheese_kind', _CHEESE_TYPES[category], offer.category or '', 'structured', 'category')
        if (species := _words(title, _SPECIES)):
            yield FoodEvidence('cheese_milk', [key for key, _ in species], offer.title, 'title', 'title')
        for match in _AGE.finditer(title):
            yield FoodEvidence('cheese_aging_days', int(match[1]), match[0], 'title', 'title')
    else:
        return
    for field, options in rules.items():
        matches = _words(title, options)
        if field == 'sausage_kind' and len(matches) > 1:
            matches = [item for item in matches if item[0] != 'sausage']
        for value, raw in matches:
            yield FoodEvidence(field, value, raw, 'title', 'title')
    if fat_key:
        for match in _FAT.finditer(title):
            yield FoodEvidence(fat_key, Decimal(match[1].replace(',', '.')), match[0], 'title', 'title')
