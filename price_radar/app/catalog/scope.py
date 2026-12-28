"""Єдине рішення D13 до запису ціни, збагачення чи автоматичного імпорту."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Generic, Literal, TypeVar

from .taxonomy import (
    CATEGORIES, CLASSIFICATION_VERSION, PROVIDER_GROUPS, ROOT_COVERAGE, Category, category_for,
    native_categories_for, native_codes_for, provider_category_keys,
)

Decision = Literal['accepted', 'excluded', 'unselected', 'unclassified']
T = TypeVar('T')


@dataclass(frozen=True, slots=True)
class SelectedRows(Generic[T]):
    items: tuple[T, ...]
    excluded: int
    unselected: int
    unclassified: int

    @property
    def received(self) -> int:
        return len(self.items) + self.excluded + self.unselected + self.unclassified


def taxonomy_version(parents: Mapping[str, str | None]) -> str:
    """Одна класифікація на незалежних HA незалежно від локальних номерів ревізій."""
    data = json.dumps(parents, sort_keys=True, separators=(',', ':')).encode()
    return f'{CLASSIFICATION_VERSION}.{sha256(data).hexdigest()}'


class CollectionScope:
    """Компілюється раз на ревізію політики і перевіреного дерева D8, не на кожний рядок."""

    def __init__(self, categories: Iterable[Category], *, mode: Literal['all', 'selected'],
                 included: Iterable[str], excluded: Iterable[str]):
        excluded = frozenset(excluded)
        self.selected_only = mode == 'selected'
        self.restricted = self.selected_only or bool(excluded)
        included = frozenset(included)
        parents = {category.key: category.parent for category in categories}
        self.taxonomy_version = taxonomy_version(parents)
        self._known = parents.keys()
        self._provider_keys = provider_category_keys(parents)
        allowed, blocked, possible, partial = set(), set(), set(), set()
        for key in parents:
            path = {key}
            parent = parents[key]
            while parent is not None:
                path.add(parent)
                parent = parents[parent]
            if not path.isdisjoint(excluded):
                blocked.add(key)
                partial.update(path)
            elif mode == 'all' or not path.isdisjoint(included):
                allowed.add(key)
        self._allowed = allowed - partial
        self._mapped: dict[str, frozenset[str]] = {}
        for key in self._allowed:
            while key is not None and key not in possible:
                possible.add(key)
                key = parents[key]
        self._blocked = blocked
        self._possible = possible
        self.empty = not self._allowed

    @classmethod
    def from_policy(cls, policy: Mapping, categories: Iterable[Category] = CATEGORIES) -> 'CollectionScope':
        values = policy['global']
        return cls(categories, mode=values['catalog_collection_mode']['value'],
                   included=values['catalog_included_categories']['value'],
                   excluded=values['catalog_excluded_categories']['value'])

    def provider_category(self, chain: str, native: str | None) -> str | None:
        key = category_for(chain, native)
        return key if key in self._provider_keys else None

    def decide(self, keys: Iterable[str | None]) -> Decision:
        """Лише предметні категорії товару. Порожня/неоднозначна класифікація не є дозволом."""
        if not self.restricted:
            return 'accepted'
        accepted = outside = False
        for key in keys:
            if key in self._blocked:
                return 'excluded'
            if key in self._allowed:
                accepted = True
            elif key in self._known and key not in self._possible:
                outside = True
        if accepted:
            return 'accepted'
        return 'unselected' if outside else 'unclassified'

    def includes_native(self, source: str, native: str | None) -> bool:
        return not self.restricted or self.provider_category(source, native) in self._allowed

    def mapped_groups(self, chain: str) -> frozenset[str]:
        """Підтверджені групи цієї мережі, які обсяг і поточне дерево дозволяють записати."""
        if chain not in self._mapped:
            groups = PROVIDER_GROUPS.get(chain, frozenset())
            self._mapped[chain] = groups.intersection(self._allowed, self._provider_keys)
        return self._mapped[chain]

    def selected_codes(self, chain: str) -> frozenset[str] | None:
        """None — обхід усіх невиключених коренів; порожня множина — жодного запиту."""
        return native_codes_for(chain, self.mapped_groups(chain)) if self.selected_only else None

    def native_categories(self) -> dict[str, list[str]] | None:
        return native_categories_for(self._allowed & self._provider_keys) if self.restricted else None

    def request_part(self, coverage: Iterable[str], *, compatible: bool = True) -> bool:
        """Пропускаємо цілу частину лише за повного доказу, що вона не перетинає вибір."""
        if self.empty:
            return False
        if not self.restricted or not compatible:
            return True
        known = False
        for key in coverage:
            if key not in self._provider_keys or key in self._possible:
                return True
            known = True
        return not known

    def excluded_roots(self, chain: str) -> frozenset[str]:
        return frozenset(root for root, keys in ROOT_COVERAGE.get(chain, {}).items() if not self.request_part(keys))

    def select(self, rows: Iterable[T], categories: Callable[[T], Iterable[str | None]]) -> SelectedRows[T]:
        if not self.restricted:
            return SelectedRows(tuple(rows), 0, 0, 0)
        items = []
        skipped = {'excluded': 0, 'unselected': 0, 'unclassified': 0}
        for row in rows:
            decision = self.decide(categories(row))
            if decision == 'accepted':
                items.append(row)
            else:
                skipped[decision] += 1
        return SelectedRows(tuple(items), **skipped)
