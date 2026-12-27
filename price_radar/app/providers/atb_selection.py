"""Доведена частина нічної вітрини АТБ; план не відкриває повного каталогу."""

from dataclasses import dataclass
from typing import Literal

from ..catalog.atb_categories import ATB_SECTIONS
from ..catalog.scope import CollectionScope

# Підгрупа замінює широкий запит лише для підтвердженої пари батько/позначка.
_DIRECT = {(section.parent, native): path for path, section in ATB_SECTIONS.items()
           if section.parent for native in section.categories}


@dataclass(frozen=True, slots=True)
class AtbCatalogSelection:
    roots: frozenset[str]

    @property
    def direct(self) -> bool:
        return bool(self.roots) and all(ATB_SECTIONS[path].parent for path in self.roots)

    @property
    def reason(self) -> Literal['selected_showcase', 'unsupported']:
        return 'selected_showcase' if self.roots else 'unsupported'


def select_atb_catalog(scope: CollectionScope) -> AtbCatalogSelection:
    if not scope.selected_only:
        return AtbCatalogSelection(frozenset())
    groups = scope.mapped_groups('atb')
    roots = set()
    for root, section in ATB_SECTIONS.items():
        if section.parent in ATB_SECTIONS:
            continue  # Такі підгрупи плануємо разом з їхнім розділом.
        routes = {_DIRECT.get((root, native), root) for native, group in section.categories.items() if group in groups}
        # Спільний розділ потрібен для змішаного списку або всіх його підгруп
        # (корм і наповнювач). Додатково читати нащадків у такому разі не треба.
        if root in routes or len(routes) > 1 and len(routes) == len(section.categories):
            roots.add(root)
        else:
            roots.update(routes)
    return AtbCatalogSelection(frozenset(roots))
