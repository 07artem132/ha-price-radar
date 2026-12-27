"""Ключі тотожності й порівняння. Не читає та не переносить ціни або досвід."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from typing import Literal

from ..normalize import unit_basis


@dataclass(frozen=True, slots=True)
class FoodIdentity:
    variant_key: str
    family_key: str
    category: str


@dataclass(frozen=True, slots=True)
class FoodRelationship:
    kind: Literal['exact', 'family', 'substitute', 'unrelated']
    basis: str
    version: int = 1


_REQUIRED_TRAITS = {
    'milk': frozenset(('milk_species', 'milk_processing', 'milk_fat_pct', 'milk_lactose')),
    'cheese': frozenset(('cheese_kind', 'cheese_milk', 'cheese_aging_days')),
    'sausage': frozenset(('sausage_kind', 'sausage_processing', 'sausage_meat', 'sausage_sliced', 'sausage_weighted')),
}


def individual_gtin(value: object) -> str | None:
    if (not isinstance(value, str) or not value.isascii() or not value.isdigit()
            or len(value) not in (8, 12, 13, 14) or len(set(value)) == 1):
        return None
    # Ненульовий індикатор GTIN-14 може означати групове пакування, а не SKU.
    if len(value) == 14 and not value.startswith('0'):
        return None
    prefix = value.zfill(13)[:2]
    if (len(value) == 8 and value.startswith('2')
            or len(value) != 8 and (prefix in ('02', '04') or '20' <= prefix <= '29')):
        return None
    checksum = sum(int(digit) * (3 if index % 2 else 1) for index, digit in enumerate(reversed(value)))
    return value.zfill(14) if checksum % 10 == 0 else None


def _key(prefix: str, values: tuple) -> str:
    return f'{prefix}:{sha256(repr(values).encode()).hexdigest()}'


def _stable_value(value):
    if isinstance(value, Decimal):
        whole, dot, fraction = format(value, 'f').partition('.')
        truncated = fraction.rstrip('0')
        return whole + (dot + truncated if truncated else '') if value else '0'
    if isinstance(value, (list, tuple)):
        return tuple(value)
    return value


def identity(card: Mapping, category: str, states: Mapping[str, Mapping], *, essential: Collection[str]) -> FoodIdentity:
    """Значення з назви видимі, але не дають ключа точного збігу чи родини."""
    standalone = _key('sku', (card['product_key'], card['card_hash']))
    lone = FoodIdentity(standalone, standalone, category)
    brand = ' '.join((card['brand'] or '').casefold().split())
    family_category = 'cheese' if category == 'cheese' or category.endswith('_cheese') else category
    required = _REQUIRED_TRAITS.get(family_category)
    if not required or not required.issubset(states) or not brand:
        return lone
    traits = []
    for key in sorted(required.union(essential)):
        found = states[key]
        if found['state'] != 'known' and not (key == 'cheese_aging_days' and found['state'] == 'not_applicable'):
            return lone
        traits.append((key, found['state'], _stable_value(found.get('value'))))
    if family_category == 'cheese':
        fields = ('cheese_fat_product_pct', 'cheese_fat_dry_pct')
        fat = tuple((field, _stable_value(states[field]['value'])) for field in fields
                    if states.get(field, {}).get('state') == 'known')
        if not fat or any(states.get(field, {}).get('state') == 'conflict' for field in (*fields, 'cheese_fat_unbased_pct')):
            return lone
        traits.extend(fat)
    sale_kind, unit, size = card['sale_kind'], card['size_unit'], card['size_value']
    unit = 'g' if sale_kind == 'weighted' and not unit else unit
    family = _key('food-family-v1', (family_category, brand, unit, tuple(traits)))
    gtin = individual_gtin(card['ean'])
    verified = states.get(f'{family_category}_gtin', {})
    # Єдиний GTIN без підтвердження одиничної етикетки чи джерела не є тотожністю.
    if (gtin is None or verified.get('state') != 'known' or individual_gtin(verified.get('value')) != gtin
            or sale_kind not in ('piece', 'packaged') or card['weighted'] or not card['explicit_package']
            or not card['explicit_pack_count'] or size is None or size <= 0 or unit not in ('g', 'ml', 'pcs')
            or card['pack_count'] not in (None, card['explicit_pack_count'])):
        return FoodIdentity(standalone, family, category)
    variant = _key('food-exact-v1', (gtin, family, sale_kind, _stable_value(size), card['explicit_pack_count']))
    return FoodIdentity(variant, family, category)


def relationship(left: FoodIdentity, right: FoodIdentity, *,
                 recipe_substitutes: Collection[tuple[str, str]] = ()) -> FoodRelationship:
    if left.variant_key == right.variant_key:
        basis = 'individual_gtin_and_compatible_label' if left.variant_key.startswith('food-exact-') else 'same_card'
        return FoodRelationship('exact', basis)
    if left.family_key == right.family_key:
        return FoodRelationship('family', 'brand_dimension_and_confirmed_traits')
    if (left.category, right.category) in recipe_substitutes:
        return FoodRelationship('substitute', 'explicit_recipe_rule')
    return FoodRelationship('unrelated', 'insufficient_or_incompatible_evidence')


def price_per_kg(price: Decimal, size: Decimal | None, unit: str | None, *,
                 weighted: bool, unit_price: Decimal | None = None, unit_price_unit: str | None = None) -> Decimal | None:
    if unit_price is not None and unit_price_unit == 'kg':
        return unit_price
    if weighted:  # Вагова закупівля не доводить, що передана ціна за 1 кг.
        return None
    if (basis := unit_basis(size, unit, weighted=False)) is not None and basis[0] == 'kg':
        _, factor, quantity = basis
        return price * factor / quantity
    return None
