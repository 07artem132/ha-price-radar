"""Маршрут публічної вітрини АТБ: меню, лічильник і незалежне підтвердження переходів."""

import re
from dataclasses import dataclass, field
from hashlib import sha256

from .base import ProviderError

# Рекламні добірки дублюють товарні гілки й мають власну ширину сторінки.
_COLLECTIONS = {"economy", "novetly", "388-aktsiya-7-dniv"}
_ROOT = re.compile(r"/catalog/([a-z0-9]+(?:-[a-z0-9]+)*)")
_CURSOR = re.compile(r"atb1:([0-9]+):([0-9a-f]{64}):([0-9a-f]{64}):([0-9]+):([a-z0-9-]+):"
                     r"([1-9][0-9]{0,7}):([0-9]{1,4}):([0-9]{1,9})")


def _digest(keys) -> str:
    return sha256("\0".join(keys).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class CategoryCursor:
    root: str
    menu: str
    shop: str = ""
    page: int = 1
    width: int = 0
    total: int = 0

    @property
    def path(self) -> str:
        return "catalog/" + self.root + (f"?page={self.page}" if self.page > 1 else "")

    def encode(self, store_id: str, excluded: frozenset[str]) -> str:
        policy = _digest(sorted(excluded))
        return (f"atb1:{store_id}:{policy}:{self.menu}:{self.shop}:{self.root}:"
                f"{self.page}:{self.width}:{self.total}")

    @classmethod
    def decode(cls, token: str, store_id: str, excluded: frozenset[str]) -> 'CategoryCursor':
        match = _CURSOR.fullmatch(token)
        if not match:
            raise ProviderError("format_changed")
        store, policy, menu, shop, root, page, width, total = match.groups()
        if store != store_id or policy != _digest(sorted(excluded)) or root in excluded or root in _COLLECTIONS:
            raise ProviderError("format_changed")
        state = cls(root, menu, shop, int(page), int(width), int(total))
        if state.page == 1:
            if state.width or state.total:
                raise ProviderError("format_changed")
        elif not state.width or (state.page - 1) * state.width >= state.total:
            raise ProviderError("format_changed")
        return state


@dataclass(slots=True)
class CatalogNavigation:
    """Збирається тим самим HTMLParser, що й картки; довільні href не виконуємо."""

    roots: list[str] = field(default_factory=list)
    filters: set[tuple[str, str]] = field(default_factory=set)
    _menu_depth: int = 0
    _menus: int = 0
    _inside_nav: bool = False
    _navs: int = 0
    _item: str | None = None
    _links: dict[str, str] = field(default_factory=dict)
    _counting: bool = False
    _count: list[str] = field(default_factory=list)
    _lists: int = 0

    def start(self, tag: str, attrs: dict, classes: list[str]) -> None:
        href = attrs.get("href") or ""
        if tag == "ul" and (self._menu_depth or "category-menu" in classes):
            if not self._menu_depth:
                self._menus += 1
            self._menu_depth += 1
        elif self._menu_depth and tag == "a" and "category-menu__link-wrap" in classes:
            match = _ROOT.fullmatch(href)
            if not match:
                raise ProviderError("format_changed")
            if match[1] not in _COLLECTIONS:
                self.roots.append(match[1])
        elif tag == "form" and "catalog-filter" in classes:
            self.filters.add((attrs.get("action"), attrs.get("data-store")))
        elif tag == "div" and "catalog-list" in classes:
            self._lists += 1
        elif tag == "div" and "product-search-count-bottom" in classes:
            self._counting = True
        elif tag == "nav" and "product-pagination__nav" in classes:
            self._navs += 1
            self._inside_nav = True
        elif self._inside_nav and tag == "li":
            if "active" in classes:
                self._item = "active"
            elif "next" in classes:
                self._item = "disabled" if "disabled" in classes else "next"
        elif self._inside_nav and self._item and tag == "a":
            if self._item in self._links:
                raise ProviderError("format_changed")
            self._links[self._item] = href

    def text(self, data: str) -> None:
        if self._counting:
            self._count.append(data)

    def end(self, tag: str) -> None:
        if tag == "ul" and self._menu_depth:
            self._menu_depth -= 1
        elif tag == "div":
            self._counting = False
        elif tag == "nav":
            self._inside_nav = False
        elif tag == "li":
            self._item = None

    def selected(self, excluded: frozenset[str]) -> list[str]:
        if self._menus != 1 or self._menu_depth or not self.roots or len(self.roots) != len(set(self.roots)):
            raise ProviderError("format_changed")
        roots = [key for key in self.roots if key not in excluded]
        if not roots:
            raise ProviderError("format_changed")
        return roots

    def first(self, excluded: frozenset[str]) -> CategoryCursor:
        return CategoryCursor(self.selected(excluded)[0], _digest(self.roots))

    def advance(self, state: CategoryCursor, store_id: str, shop: str, rows: int,
                excluded: frozenset[str]) -> tuple[int, CategoryCursor | None]:
        roots = self.selected(excluded)
        path = "/catalog/" + state.root
        if (state.root not in roots or state.menu != _digest(self.roots) or self.filters != {(path, store_id)}
                or self._lists != 1 or self._navs != 1 or self._inside_nav or self._counting):
            raise ProviderError("format_changed")
        count = re.fullmatch(r"Показано ([0-9]{1,4}) з ([0-9]{1,9})", " ".join("".join(self._count).split()))
        if not count or int(count[1]) != rows:
            raise ProviderError("format_changed")
        total = int(count[2])
        width = state.width or rows
        offset = (state.page - 1) * width
        if (not rows or rows != min(width, total - offset) or (state.page > 1 and total != state.total)):
            raise ProviderError("format_changed")
        more = offset + rows < total
        if total > width:
            active = "/" + state.path
            step = "next" if more else "disabled"
            if self._links.get("active") == path + "?" and state.page == 1:
                active += "?"
            expected = {"active": active, step: f"{path}?page={state.page + 1}"}
            if self._links != expected:
                raise ProviderError("format_changed")
        elif self._links:
            raise ProviderError("format_changed")
        if more:
            return total, CategoryCursor(state.root, state.menu, shop, state.page + 1, width, total)
        next_index = roots.index(state.root) + 1
        following = CategoryCursor(roots[next_index], state.menu, shop) if next_index < len(roots) else None
        return total, following
