"""Публічна проєкція власного архіву v1, незалежна від схеми PostgreSQL."""

import json
import re
from base64 import urlsafe_b64decode
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit, urlunsplit

from .history.contract import DailyFacts, DailyPoint, DailyQuantityOffer, DailyQuantityTerm, QuantityTier, online_product_id
from .media import is_provider_cdn
from .package_history import checked_gtin
from .quantity_offers import QuantityTerm

FORMAT = "price-radar-archive"
VERSION = 1
ROW_BYTES = 128 * 1024
# Запас до межі одиночного запису btree для складених ключів PostgreSQL (блок 8 КіБ).
_INDEX_TEXT_BYTES = 2500
_PACKAGE_UNITS = ("g", "ml", "pcs")
_PRICE_UNITS = ("kg", "l", "pcs")
_TIER_FIELDS = frozenset(("minimum", "maximum", "step", "unit", "pack_size", "price", "mode"))


class ArchiveInputError(ValueError):
    """Помилка контейнера: файл не можна застосовувати навіть частково."""


class ArchiveRowError(ValueError):
    """Помилка в рядку: повертаємо причину без вмісту файлу."""


class ArchivePackageError(ArchiveRowError):
    """Непридатне лише необов’язкове фасування; перевіряємо ціну без нього."""


def _object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ArchiveInputError("Повторене поле JSON у файлі архіву.")
    return result


def _invalid_constant(_: str):
    raise ArchiveInputError("Невалідне число JSON у файлі архіву.")


def read_row(raw: bytes) -> dict:
    if len(raw) > ROW_BYTES:
        raise ArchiveInputError("Завеликий рядок файлу архіву.")
    try:
        row = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_float=Decimal,
                         parse_constant=_invalid_constant)
    except ArchiveInputError:
        raise
    except (ValueError, InvalidOperation, RecursionError) as exc:
        raise ArchiveInputError("Пошкоджена структура JSON у файлі архіву.") from exc
    if not isinstance(row, dict):
        raise ArchiveInputError("Невалідна структура рядка файлу архіву.")
    return row


def _json_value(value: object) -> str:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(type(value).__name__)


def dump_row(row: dict) -> str:
    return json.dumps(row, default=_json_value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def header(schema_version: int, now: datetime) -> dict:
    return {"format": FORMAT, "version": VERSION, "schema_version": schema_version, "exported_at": now.astimezone(UTC)}


def check_header(row: dict, schema_version: int) -> None:
    if row.get("format") != FORMAT or type(row.get("version")) is not int or row["version"] != VERSION:
        raise ArchiveInputError("Невідомий формат або версія архіву.")
    version = row.get("schema_version")
    if type(version) is not int or not 1 <= version <= schema_version:
        raise ArchiveInputError("Непідтримувана версія схеми архіву.")
    try:
        _moment(row.get("exported_at"))
    except ArchiveRowError as exc:
        raise ArchiveInputError("Невалідний час створення архіву.") from exc


def _text(value: object, *, optional: bool = False) -> str | None:
    if optional and value is None:
        return None
    if not isinstance(value, str) or (not optional and not value) or "\x00" in value:
        raise ArchiveRowError("invalid_text")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise ArchiveRowError("invalid_text") from exc
    return value


def _moment(value: object) -> datetime:
    try:
        moment = datetime.fromisoformat(_text(value))
        if moment.tzinfo is None:
            raise ValueError
        return moment.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise ArchiveRowError("invalid_timestamp") from exc


def _day(value: object) -> date:
    try:
        day = date.fromisoformat(_text(value))
        if day.isoformat() == value:
            return day
    except ValueError:
        pass
    raise ArchiveRowError("invalid_day")


def _choice(value: object, options: tuple, *, optional: bool = False):
    if value in options or optional and value is None:
        return value
    raise ArchiveRowError("invalid_value")


def _boolean(value: object) -> bool:
    if type(value) is bool:
        return value
    raise ArchiveRowError("invalid_boolean")


def _positive_int(value: object) -> int | None:
    if value is None or type(value) is int and value > 0:
        return value
    raise ArchiveRowError("invalid_integer")


def _decimal(value: object, *, optional: bool = False, scale: int | None = None) -> Decimal | None:
    if optional and value is None:
        return None
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise ArchiveRowError("invalid_number")
    try:
        number = Decimal(value)
        if number.is_finite() and number > 0 and -1000 <= number.adjusted() <= 1000:
            if scale is None:
                return number
            limit = 8 if scale == 2 else 9   # numeric(10,2) цін; numeric(12,3) картки.
            if number.adjusted() < limit and number == number.quantize(Decimal(1).scaleb(-scale)):
                return number
    except InvalidOperation:
        pass
    raise ArchiveRowError("invalid_number")


def _key(value: object) -> str:
    key = _text(value)
    source, sep, sku = key.partition(":")
    if not (source and sep and sku):
        raise ArchiveRowError("invalid_product_key")
    if sku.startswith("v1."):
        try:
            token = sku[3:]
            parts = json.loads(urlsafe_b64decode(token + "=" * (-len(token) % 4)))
            if not isinstance(parts, list) or online_product_id(*parts) != sku:
                raise ValueError
        except (TypeError, ValueError, RecursionError) as exc:
            raise ArchiveRowError("invalid_online_product_key") from exc
    return key


def _url(value: str | None) -> str | None:
    if not value:
        return None
    try:
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
            return None
        # Параметри сеансу, трекери та фрагменти не належать публічній картці.
        return urlunsplit((url.scheme, url.netloc, url.path, "", ""))
    except ValueError:
        return None


def export_card(row) -> dict:
    url = _url(row["url"])
    image = row["image"]
    return {"type": "product", "product_key": row["product_key"], "chain": row["chain"],
            "product_id": row["product_id"], "title": row["title"], "brand": row["brand"], "ean": row["ean"],
            "size_value": row["size_value"], "size_unit": row["size_unit"], "url": url,
            "image": _url(image) if is_provider_cdn(image) else None, "category": row["category"],
            "last_seen": row["last_seen"]}


def read_card(row: dict) -> dict:
    key = _key(row.get("product_key"))
    chain, product_id = _text(row.get("chain")), _text(row.get("product_id"))
    if ":" in chain or f"{chain}:{product_id}" != key or len(key.encode("utf-8")) > _INDEX_TEXT_BYTES:
        raise ArchiveRowError("invalid_product_key")
    size = _decimal(row.get("size_value"), optional=True, scale=3)
    unit = _choice(row.get("size_unit"), _PACKAGE_UNITS, optional=True)
    title = _text(row.get("title"))
    title_norm = " ".join(title.casefold().split())
    ean = _text(row.get("ean"), optional=True)
    if len((chain + title_norm).encode("utf-8")) > _INDEX_TEXT_BYTES or (
        ean is not None and len(ean.encode("utf-8")) > _INDEX_TEXT_BYTES
    ):
        raise ArchiveRowError("invalid_card")
    return {"product_key": key, "chain": chain, "product_id": product_id, "title": title,
            "title_norm": title_norm, "brand": _text(row.get("brand"), optional=True),
            "ean": ean, "size_value": size, "size_unit": unit,
            "url": _url(_text(row.get("url"), optional=True)) or "",
            "image": _url(row["image"]) if is_provider_cdn(row.get("image")) else None,
            "category": _text(row.get("category"), optional=True), "last_seen": _moment(row.get("last_seen"))}


def _export_package(package) -> dict | None:
    if package is None:
        return None
    public = {name: package[name] for name in ("gtin", "size_value", "size_unit", "pack_count", "promotion",
              "source", "store_id", "title", "family", "available") if name in package}
    if "url" in package:
        public["url"] = _url(package["url"])
    return public


def _read_package(value: object) -> dict | None:
    if value is None:
        return None
    try:
        if not isinstance(value, dict):
            raise ArchiveRowError("invalid_package")
        package = _export_package(value)
        package["promotion"] = _choice(value.get("promotion"), ("yes", "no", "unknown"))
        package["source"] = _choice(value.get("source"), ("public", "mcp", "unknown"))
        gtin = _text(value.get("gtin"), optional=True)
        if gtin is not None and checked_gtin(gtin) != gtin:
            raise ArchiveRowError("invalid_package_gtin")
        size = _decimal(value.get("size_value"), optional=True)
        unit = _choice(value.get("size_unit"), _PACKAGE_UNITS, optional=True)
        count = _positive_int(value.get("pack_count"))
        if (size is None) != (unit is None) or size is None and count is not None:
            raise ArchiveRowError("invalid_package_size")
        if size is not None and not -14 <= size.adjusted() <= 14:
            raise ArchiveRowError("invalid_package_size")
        package["size_value"] = str(size) if size is not None else None
        if "url" in value:
            package["url"] = _url(_text(value["url"], optional=True))
        for field in ("store_id", "title", "family"):
            if field in package:
                _text(package[field], optional=True)
        if (family := package.get("family")) is not None:
            parts = json.loads(family)
            if (not isinstance(parts, list) or len(parts) != 3 or
                    not all(isinstance(part, str) and part for part in parts) or
                    size is None or gtin is None or "available" not in package):
                raise ArchiveRowError("invalid_package_family")
        if "available" in package:
            _boolean(package["available"])
        return package
    except (TypeError, AttributeError, ValueError, RecursionError) as exc:
        raise ArchivePackageError("invalid_package") from exc


def _read_quantity(value: object, seen: datetime) -> DailyQuantityOffer | None:
    if value is None:
        return None
    try:
        if not isinstance(value, dict) or not isinstance(value.get("terms"), list):
            raise ArchiveRowError("invalid_public_quantity")
        terms = []
        for term in value["terms"]:
            if not isinstance(term, dict):
                raise ArchiveRowError("invalid_public_quantity")
            # Використовуємо ті ж правила порогів, але не переносимо умови часу в минулі ціни.
            checked = QuantityTerm(term.get("kind"), term.get("unit"), seen,
                                   _decimal(term.get("threshold"), optional=True), _positive_int(term.get("max_bundles")))
            terms.append(DailyQuantityTerm(checked.kind, checked.unit, checked.threshold, checked.max_bundles))
        return DailyQuantityOffer(_text(value.get("text")), tuple(terms))
    except ValueError as exc:
        raise ArchiveRowError("invalid_public_quantity") from exc


def _read_tiers(values: object) -> tuple[QuantityTier, ...]:
    if not isinstance(values, list):
        raise ArchiveRowError("invalid_quantity_terms")
    try:
        tiers = []
        for value in values:
            if not isinstance(value, dict) or set(value) != _TIER_FIELDS:
                raise ArchiveRowError("invalid_quantity_terms")
            tiers.append(QuantityTier(minimum=_decimal(value["minimum"]), maximum=_decimal(value["maximum"], optional=True),
                                      step=_decimal(value["step"]), unit=value["unit"], pack_size=_decimal(value["pack_size"]),
                                      price=_decimal(value["price"], scale=2), mode=value["mode"]))
        return tuple(tiers)
    except ValueError as exc:
        raise ArchiveRowError("invalid_quantity_terms") from exc


def read_price(row: dict) -> DailyPoint:
    seen = _moment(row.get("seen_at"))
    watch = _boolean(row.get("watch_seen", True))
    catalog = _boolean(row["catalog_seen"]) if "catalog_seen" in row else not watch
    if not (watch or catalog):
        raise ArchiveRowError("missing_membership")
    try:
        facts = DailyFacts(
            price=_decimal(row.get("price"), scale=2), old_price=_decimal(row.get("old_price"), optional=True, scale=2),
            seen_at=seen, from_mcp=_boolean(row.get("from_mcp", True)),
            winner_source=_choice(row.get("winner_source", "unknown"), ("watch", "catalog", "unknown")),
            conditional_offer=_text(row.get("conditional_offer"), optional=True),
            unit_price_unit=_choice(row.get("unit_price_unit"), _PRICE_UNITS, optional=True),
            package=_read_package(row.get("package")), public_quantity=_read_quantity(row.get("public_quantity"), seen),
            quantity_terms=_read_tiers(row.get("quantity_terms", [])),
        )
    except ArchiveRowError:
        raise
    except ValueError as exc:
        raise ArchiveRowError("invalid_quantity_terms") from exc
    key = _key(row.get("product_key"))
    scope = _text(row.get("scope_id"))
    if len(key.encode("utf-8")) + len(scope.encode("utf-8")) > _INDEX_TEXT_BYTES:
        raise ArchiveRowError("daily_key_too_long")
    source = row.get("archive_source")
    if source is not None and (
        not isinstance(source, str) or re.fullmatch(r"[a-z0-9][a-z0-9_.:-]{0,127}", source, re.ASCII) is None
        or facts.from_mcp or facts.winner_source == "unknown"
    ):
        raise ArchiveRowError("invalid_archive_source")
    point = DailyPoint(key, scope, facts, watch, catalog, archive_source=source)
    if _day(row.get("day")) != point.day:
        raise ArchiveRowError("day_timestamp_mismatch")
    return point


def export_price(point: DailyPoint) -> dict:
    facts = point.facts
    quantity = facts.public_quantity
    row = {"type": "price", "product_key": point.product_key, "scope_id": point.scope_id, "day": point.day,
            "watch_seen": point.watch_seen, "catalog_seen": point.catalog_seen, "price": facts.price,
            "old_price": facts.old_price, "seen_at": facts.seen_at, "from_mcp": facts.from_mcp,
            "winner_source": facts.winner_source, "conditional_offer": facts.conditional_offer,
            "unit_price_unit": facts.unit_price_unit, "package": _export_package(facts.package),
            "public_quantity": None if quantity is None else {"text": quantity.text, "terms": [
                {"kind": term.kind, "unit": term.unit, "threshold": term.threshold, "max_bundles": term.max_bundles}
                for term in quantity.terms]},
            "quantity_terms": [{"minimum": tier.minimum, "maximum": tier.maximum, "step": tier.step,
                                "unit": tier.unit, "pack_size": tier.pack_size, "price": tier.price, "mode": tier.mode}
                               for tier in facts.quantity_terms]}
    if point.archive_source is not None:
        row["archive_source"] = point.archive_source
    return row
