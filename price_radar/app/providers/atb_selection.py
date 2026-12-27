"""Доведена частина нічної вітрини АТБ; план не відкриває повного каталогу."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from ..catalog.scope import CollectionScope
from .atb_catalog import CHEESE_ROOT, DAIRY_ROOT, JAPANESE_ROOT, MEAT_ROOT, PETS_ROOT

# Лише data-category з карток вітрини, не назва товару чи заголовок розділу.
# «Корм» не розрізняє котів і собак; «Масло і маргарин» не доводить категорію butter.
_BRANCH_MEMBERS = {
    DAIRY_ROOT: ('milk', 'condensed_milk', 'cream', 'sour_cream', 'yogurt', 'fermented_dairy',
                 'glazed_curds', 'cottage_cheese', 'baby_dairy'),
    JAPANESE_ROOT: ('japanese_food',),
    CHEESE_ROOT: ('soft_cheese', 'processed_cheese', 'hard_cheese'),
    MEAT_ROOT: ('sausage', 'frankfurters', 'meat'),
    PETS_ROOT: ('pet_food', 'pet_supplies'),
}


@dataclass(frozen=True, slots=True)
class AtbCatalogSelection:
    roots: frozenset[str]

    @property
    def reason(self) -> Literal['selected_showcase', 'unsupported']:
        return 'selected_showcase' if self.roots else 'unsupported'


def select_atb_catalog(policy: Mapping, *, scope: CollectionScope | None = None) -> AtbCatalogSelection:
    if policy['global']['catalog_collection_mode']['value'] != 'selected':
        return AtbCatalogSelection(frozenset())
    if scope is None:
        scope = CollectionScope.from_policy(policy)
    return AtbCatalogSelection(frozenset(
        root for root, members in _BRANCH_MEMBERS.items() if any(scope.decide((key,)) == 'accepted' for key in members)
    ))
