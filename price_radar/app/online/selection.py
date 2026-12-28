"""Вибір джерел: лише перевірені машиночитні маршрути, не універсальний URL-ввід."""

import json
import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Self

from ..catalog.scope import CollectionScope
from ..catalog.taxonomy import ROOT_COVERAGE
from ..settings import InvalidSettings
from .epicentr import EpicentrOnlineSource
from .maudau import MaudauSource
from .prom import PromOnlineSource
from .rozetka import RozetkaSource
from .sources import OnlineTarget

READERS = {cls.source: cls for cls in (EpicentrOnlineSource, MaudauSource, PromOnlineSource, RozetkaSource)}
_MAX_TARGETS = 100
_ZONE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_SOURCES = {
    "epicentr_online": ("Епіцентр онлайн", ("product", "listing", "category"), 1, None),
    "maudau": ("MAUDAU", ("product", "listing", "category"), 1, None),
    "prom": ("Prom", ("product", "listing", "category"), 4, None),
    "rozetka": ("Rozetka", ("product",), 2, None),
    "olx": ("OLX", (), 0, "partner_api_only_own_ads_and_public_collection_permission_unconfirmed"),
}


def known_source(source: str) -> bool:
    return source in _SOURCES


def source_status() -> list[dict]:
    return [
        {"source": source, "title": title, "supported": reason is None, "reason": reason,
         "modes": ["selection"] if reason is None else [], "full_supported": False,
         "full_reason": reason or "complete_coverage_not_confirmed",
         "kinds": kinds, "page_limit": int(reason is None), "max_requests_per_target": requests}
        for source, (title, kinds, requests, reason) in _SOURCES.items()
    ]


@dataclass(frozen=True, slots=True)
class Selection:
    source: str
    zone: str
    target: OnlineTarget

    @property
    def id(self) -> str:
        canonical = json.dumps((self.source, self.zone, self.target.kind, self.target.key, self.target.category),
                               ensure_ascii=True, separators=(",", ":"))
        return sha256(canonical.encode("ascii")).hexdigest()

    @property
    def page_key(self) -> tuple[str, str, str] | Self:
        section = self.target.section
        if section is not None:
            return self.source, self.zone, section
        # Окрема картка без списку.
        return self

    def scope_reason(self, scope: CollectionScope) -> str | None:
        """Причина не запитувати ціль. Допущений список ще не є дозволом на всі його товари."""
        if scope.empty:
            return "empty_scope"
        if not scope.restricted:
            return None
        if self.target.section is None:
            # Окрема картка без списку не доводить належність до категорії до запиту.
            return "missing_category"
        if self.source == RozetkaSource.source:
            # На плитках немає категорії позиції. Лише відомий дозволений розділ дає право читати картки.
            native = RozetkaSource.section_key(self.target.section)
            return None if scope.includes_native(self.source, native) else "outside_scope"
        return None if scope.request_part(self.section_groups()) else "outside_scope"

    def section_groups(self) -> tuple[str, ...]:
        native = self.target.section
        if native is None:
            return ()
        if self.source == MaudauSource.source:
            # Фільтр добирає підмножину того самого розділу.
            native = native.partition("/")[0]
        elif self.source == RozetkaSource.source:
            native = RozetkaSource.section_key(native)
        return ROOT_COVERAGE.get(self.source, {}).get(native, ())

    def payload(self) -> dict:
        data = {"source": self.source, "zone": self.zone, "kind": self.target.kind, "key": self.target.key}
        if self.target.category is not None:
            data["category"] = self.target.category
        return data


def selection_impact(targets: tuple[Selection, ...], scope: CollectionScope) -> list[dict]:
    """Лише лічильники: у перегляд обсягу не потрапляють URL, коди оголошень і зони."""
    sources = {}
    for target in targets:
        if target.source not in sources:
            sources[target.source] = {"source": target.source, "title": _SOURCES[target.source][0],
                                      "eligible": 0, "outside_scope": 0, "missing_category": 0, "empty_scope": 0}
        sources[target.source][target.scope_reason(scope) or "eligible"] += 1
    return sorted(sources.values(), key=lambda item: item["title"])


def _bounded_key(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 512 and value.isascii() and value.isprintable()


def parse_targets(values: object) -> tuple[Selection, ...]:
    if not isinstance(values, list):
        raise InvalidSettings("invalid_online_targets")
    if len(values) > _MAX_TARGETS:
        raise InvalidSettings("online_target_limit")
    selections = []
    seen = set()
    for item in values:
        if (not isinstance(item, dict) or not {"source", "zone", "kind", "key"} <= item.keys()
                or item.keys() - {"source", "zone", "kind", "key", "category"}):
            raise InvalidSettings("invalid_online_target")
        source, zone, kind, key, category = (item.get(name) for name in ("source", "zone", "kind", "key", "category"))
        if (not isinstance(source, str) or source not in _SOURCES or not isinstance(zone, str)
                or not _ZONE.fullmatch(zone) or kind not in ("product", "listing", "category")
                or not _bounded_key(key) or (category is not None and not _bounded_key(category))):
            raise InvalidSettings("invalid_online_target")
        if source not in READERS:
            raise InvalidSettings(_SOURCES[source][3])
        target = OnlineTarget(kind, key, category)
        if not READERS[source].supports(target):
            raise InvalidSettings("unsupported_online_target")
        selection = Selection(source, zone, target)
        if selection in seen:
            raise InvalidSettings("duplicate_online_target")
        seen.add(selection)
        selections.append(selection)
    return tuple(selections)
