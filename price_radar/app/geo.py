"""Місто дому й відстань до магазину, незалежні від провайдерів."""

from __future__ import annotations

import json
from functools import cache
from math import asin, cos, radians, sin, sqrt
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .providers.base import Coordinates


def distance_km(a: Coordinates, b: Coordinates) -> float:
    lat1, lat2 = radians(a[0]), radians(b[0])
    lon_delta = radians(b[1] - a[1])
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin(lon_delta / 2) ** 2
    return 12_742 * asin(sqrt(min(1, h)))


@cache
def _cities() -> list[tuple[str, Coordinates]]:
    path = Path(__file__).with_name("data") / "ua_cities.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    return [(name, (lat, lon)) for name, lat, lon in document["cities"]]


def home_city(home: Coordinates, city_override: str | None = None) -> str:
    return city_override or min(_cities(), key=lambda city: distance_km(home, city[1]))[0]
