"""Маршрут публічної вітрини АТБ: меню, лічильник і незалежне підтвердження переходів."""

import re
from dataclasses import dataclass, field
from hashlib import sha256

from ..catalog.atb_categories import ATB_SECTIONS
from .base import ProviderError

PAGE_WIDTH = 36

_COLLECTIONS = {"economy", "novetly", "388-aktsiya-7-dniv"}
_ROOT = re.compile(r"/catalog/([a-z0-9]+(?:-[a-z0-9]+)*)")
_CURSOR = re.compile(r"atb2:([0-9]+):([0-9a-f]{64}):([0-9a-f]{64}):([0-9]+):([a-z0-9-]+):"
                     r"([1-9][0-9]{0,7}):([0-9]{1,9})")


def _digest(keys) -> str:
    return sha256("\0".join(keys).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class CategoryCursor:
    root: str
    menu: str
    shop: str = ""
    page: int = 1
    total: int = 0

    @property
    def path(self) -> str:
        return "catalog/" + self.root + (f"?page={self.page}" if self.page > 1 else "")

    def encode(self, store_id: str, selected: frozenset[str]) -> str:
        route = _digest(sorted(selected))
        return f"atb2:{store_id}:{route}:{self.menu}:{self.shop}:{self.root}:{self.page}:{self.total}"

    @classmethod
    def decode(cls, token: str, store_id: str, selected: frozenset[str]) -> 'CategoryCursor':
        match = _CURSOR.fullmatch(token)
        if not match:
            raise ProviderError("format_changed")
        store, route, menu, shop, root, page, total = match.groups()
        if store != store_id or route != _digest(sorted(selected)) or root not in selected:
            raise ProviderError("format_changed")
        state = cls(root, menu, shop, int(page), int(total))
        if (state.page == 1 and state.total != 0
                or state.page > 1 and (state.page - 1) * PAGE_WIDTH >= state.total):
            raise ProviderError("format_changed")
        return state


@dataclass(slots=True)
class CatalogNavigation:
    """Збирається тим самим HTMLParser, що й картки; довільні href не виконуємо."""

    roots: list[str] = field(default_factory=list)
    _filters: dict[str, tuple[str | None, str | None, str | None]] = field(default_factory=dict)
    _menu_depth: int = 0
    _parent: str | None = None
    _menus: int = 0
    _inside_nav: bool = False
    _navs: int = 0
    _item: str | None = None
    _items: set[str] = field(default_factory=set)
    _links: dict[str, str] = field(default_factory=dict)
    _counts: int = 0
    _counting: bool = False
    _count: list[str] = field(default_factory=list)
    _lists: int = 0

    def start(self, tag: str, attrs: dict, classes: list[str]) -> None:
        href = attrs.get("href") or ""
        if tag == "ul" and (self._menu_depth or "category-menu" in classes):
            if not self._menu_depth:
                self._menus += 1
            self._menu_depth += 1
        elif self._menu_depth == 1 and tag == "li":
            self._parent = "" if "category-menu__item" in classes else None
        elif self._menu_depth and tag == "a" and "category-menu__link-wrap" in classes:
            match = _ROOT.fullmatch(href)
            if not match or self._menu_depth != 1 or self._parent:
                raise ProviderError("format_changed")
            root = match[1]
            if root in ATB_SECTIONS and ATB_SECTIONS[root].parent:
                raise ProviderError("format_changed")
            if self._parent is not None:
                self._parent = root
            if root not in _COLLECTIONS:
                self.roots.append(root)
        elif self._menu_depth and tag == "a" and "submenu__link" in classes:
            match = _ROOT.fullmatch(href)
            section = ATB_SECTIONS.get(match[1]) if match else None
            if section and section.parent:
                if self._menu_depth != 3 or self._parent != section.parent:
                    raise ProviderError("format_changed")
                self.roots.append(match[1])
        elif tag == "form" and "catalog-filter" in classes:
            # АТБ віддає форми для двох макетів в одному HTML. Обидві мають доводити ту саму гілку.
            views = [name for name in classes if name in ("catalog-filter--mobile", "catalog-filter--desktop")]
            if len(views) != 1 or views[0] in self._filters:
                raise ProviderError("format_changed")
            self._filters[views[0]] = (attrs.get("action"), attrs.get("data-store"), attrs.get("data-cat"))
        elif tag == "div" and "catalog-list" in classes:
            self._lists += 1
        elif tag == "div" and "product-search-count-bottom" in classes:
            self._counts += 1
            self._counting = True
        elif tag == "nav" and "product-pagination__nav" in classes:
            self._navs += 1
            self._inside_nav = True
        elif self._inside_nav and tag == "li":
            if "active" in classes:
                if "next" in classes:
                    raise ProviderError("format_changed")
                self._item = "active"
            elif "next" in classes:
                self._item = "disabled" if "disabled" in classes else "next"
            if self._item is not None:
                if self._item in self._items:
                    raise ProviderError("format_changed")
                self._items.add(self._item)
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
            if self._menu_depth == 1:
                self._parent = None
            self._item = None

    def selected(self, selected: frozenset[str]) -> list[str]:
        if self._menus != 1 or self._menu_depth or len(self.roots) != len(set(self.roots)):
            raise ProviderError("format_changed")
        roots = [key for key in self.roots if key in selected]
        if len(roots) != len(selected):
            raise ProviderError("format_changed")
        return roots

    def first(self, selected: frozenset[str]) -> CategoryCursor:
        return CategoryCursor(self.selected(selected)[0], _digest(self.roots))

    def advance(self, state: CategoryCursor, store_id: str, shop: str, rows: int,
                selected: frozenset[str]) -> tuple[int, CategoryCursor | None]:
        roots = self.selected(selected)
        path = "/catalog/" + state.root
        if (state.root not in roots or state.menu != _digest(self.roots)
                or not self._filters
                or any(form != (path, store_id, ATB_SECTIONS[state.root].category_id) for form in self._filters.values())
                or self._lists != 1 or self._navs != 1 or self._inside_nav
                or self._counts != 1 or self._counting or self._items != self._links.keys()):
            raise ProviderError("format_changed")
        count = re.fullmatch(r"Показано ([0-9]{1,4}) з ([0-9]{1,9})", " ".join("".join(self._count).split()))
        if not count or int(count[1]) != rows:
            raise ProviderError("format_changed")
        total = int(count[2])
        offset = (state.page - 1) * PAGE_WIDTH
        if (not rows or rows != min(PAGE_WIDTH, total - offset) or (state.page > 1 and total != state.total)):
            raise ProviderError("format_changed")
        more = offset + rows < total
        if total > PAGE_WIDTH:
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
            return total, CategoryCursor(state.root, state.menu, shop, state.page + 1, total)
        next_index = roots.index(state.root) + 1
        following = CategoryCursor(roots[next_index], state.menu, shop) if next_index < len(roots) else None
        return total, following
