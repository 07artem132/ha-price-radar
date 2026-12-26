"""Доведена частина нічної вітрини АТБ; план не відкриває повного каталогу."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from ..catalog.scope import CollectionScope
from .atb_catalog import DAIRY_ROOT, JAPANESE_ROOT

# Доказ — data-category карток у catalog-{first,last,single}.html, не назва товару
# чи заголовок кореня. Зокрема «Масло і маргарин» не доводить категорію butter.
_BRANCH_MEMBERS = {
    DAIRY_ROOT: ('milk', 'condensed_milk', 'cream', 'sour_cream', 'yogurt', 'fermented_dairy',
                 'glazed_curds', 'cottage_cheese', 'baby_dairy'),
    JAPANESE_ROOT: ('japanese_food',),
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
