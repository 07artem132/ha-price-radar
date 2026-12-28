"""Доведена частина нічної вітрини АТБ; план не відкриває повного каталогу."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from ..catalog.atb_categories import ATB_SECTIONS
from ..catalog.scope import CollectionScope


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
        root for root, section in ATB_SECTIONS.items()
        if any(scope.includes_native('atb', native) for native in section.categories)
    ))
