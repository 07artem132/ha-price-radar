"""D11: перевірка окремих публічних фактів перед пакуванням і при читанні."""

from __future__ import annotations

from base64 import urlsafe_b64decode
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
import json
import re
from urllib.parse import parse_qsl, urlsplit

from .clock import KYIV
from .history.contract import DailyFacts, DailyPoint, DailyQuantityOffer, DailyQuantityTerm, QuantityTier, online_product_id
from .package_history import checked_gtin
from .reference.storage import ReferencePoint, Tombstone, VerifiedFact, normalize_key


# Найбільший ключ, який приймає спільний PostgreSQL-архів денних фактів.
_INDEX_TEXT_BYTES = 2500


class BootstrapError(ValueError):
    """Неприйнятний вхід або частина пакета; повідомлення без сирого вмісту."""


def fields(value, required: str, optional: str = "") -> dict:
    needed = set(required.split())
    if not isinstance(value, dict) or not needed <= value.keys():
        raise BootstrapError("missing_fields")
    if value.keys() - needed - set(optional.split()):
        raise BootstrapError("unapproved_fields")
    return value


def text(value, *, limit=2048) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise BootstrapError("invalid_text")
    return value


def code(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.:-]{0,127}", value, re.ASCII):
        raise BootstrapError("invalid_code")
    return value


def integer(value, *, minimum=1) -> int:
    if type(value) is not int or not minimum <= value <= (1 << 63) - 1:
        raise BootstrapError("invalid_integer")
    return value


def boolean(value) -> bool:
    if type(value) is not bool:
        raise BootstrapError("invalid_boolean")
    return value


def one_of(value, *choices):
    if value not in choices:
        raise BootstrapError("invalid_enum")
    return value


def digits(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value, re.ASCII):
        raise BootstrapError("invalid_identifier")
    return value


def digest(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise BootstrapError("invalid_sha256")
    return value


def day(value) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise BootstrapError("invalid_day")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise BootstrapError("invalid_day") from None


def month(value) -> str:
    day(f"{value}-01")
    return value


def instant(value) -> datetime:
    try:
        stamp = datetime.fromisoformat(text(value, limit=48))
        if stamp.utcoffset() is not None:
            return stamp.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise BootstrapError("invalid_timestamp")


def decimal(value, *, signed=False) -> Decimal:
    # Не приймати JSON float, експоненти, NaN, Unicode-цифри або неявну валюту.
    pattern = r"-?[0-9]{1,16}(?:[.,][0-9]{1,9})?" if signed else r"[0-9]{1,16}(?:[.,][0-9]{1,9})?"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise BootstrapError("invalid_decimal")
    amount = Decimal(value.replace(",", "."))
    if not signed and amount <= 0:
        raise BootstrapError("invalid_decimal")
    return amount


def money(value) -> Decimal:
    amount = decimal(value)
    if amount >= 100_000_000 or amount % Decimal("0.01"):
        raise BootstrapError("invalid_price")
    return amount


def numeric(amount: Decimal) -> str:
    fixed = format(amount, "f")
    return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed


def maybe(function, value):
    return None if value is None else function(value)


def barcode(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{12,14}", value) or not (result := checked_gtin(value)) or not int(result):
        raise BootstrapError("invalid_gtin")
    return result


def web_url(value, *, origin=None, query_keys=()) -> str:
    value = text(value)
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
                or url.fragment or url.port not in (None, 443) or "\\" in value or any(c.isspace() for c in value)
                or (origin is not None and url.netloc != origin)
                or any(key not in query_keys for key, _ in parse_qsl(url.query, keep_blank_values=True))):
            raise ValueError
    except ValueError:
        raise BootstrapError("invalid_public_url") from None
    return value


def product_key(raw) -> tuple[str, str]:
    chain, sep, product_id = text(raw, limit=_INDEX_TEXT_BYTES).partition(":")
    if not sep or len(raw.encode("utf-8")) > _INDEX_TEXT_BYTES:
        raise BootstrapError("invalid_product_key")
    code(chain)
    if product_id.startswith("v1."):
        encoded = product_id[3:]
        try:
            parts = json.loads(urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
            if not isinstance(parts, list) or online_product_id(*parts) != product_id:
                raise ValueError
            # Довільні роздільники всередині D14 ідентифікатора лишаються незмінними.
        except (ValueError, TypeError, UnicodeError):
            raise BootstrapError("invalid_online_id") from None
    else:
        digits(product_id)
    return chain, product_id


def scope_id(raw) -> str:
    return raw if raw == "*" else digits(raw)


def _size(value, unit) -> tuple[str | None, str | None]:
    if value is None and unit is None:
        return None, None
    amount = decimal(value)
    if amount >= 1_000_000_000 or amount % Decimal("0.001"):
        raise BootstrapError("invalid_package_size")
    return numeric(amount), one_of(unit, "g", "ml", "pcs")


def normalized_title(value: str) -> str:
    return " ".join(value.casefold().split())


def card_record(row: dict) -> dict:
    fields(row, "type product_key chain product_id title last_seen", "ean size_value size_unit category")
    chain, product_id = product_key(row["product_key"])
    if (chain, product_id) != (row["chain"], row["product_id"]):
        raise BootstrapError("product_key_mismatch")
    size, unit = _size(row.get("size_value"), row.get("size_unit"))
    title = text(row["title"])
    if len((chain + normalized_title(title)).encode("utf-8")) > _INDEX_TEXT_BYTES:
        raise BootstrapError("invalid_card_title")
    return dict(type="product", product_key=row["product_key"], chain=chain, product_id=product_id,
                ean=maybe(barcode, row.get("ean")), title=title, size_value=size, size_unit=unit,
                category=maybe(code, row.get("category")), last_seen=instant(row["last_seen"]).isoformat())


def _package(raw: dict, scope: str, from_mcp: bool) -> dict:
    fields(raw, "gtin size_value size_unit pack_count promotion source store_id")
    size, unit = _size(raw["size_value"], raw["size_unit"])
    count = maybe(integer, raw["pack_count"])
    if (size is None and count is not None) or scope_id(raw["store_id"]) != scope:
        raise BootstrapError("invalid_package")
    if raw["source"] != ("mcp" if from_mcp else "public"):
        raise BootstrapError("package_provenance_mismatch")
    return dict(gtin=maybe(barcode, raw["gtin"]), size_value=size, size_unit=unit, pack_count=count,
                promotion=one_of(raw["promotion"], "yes", "no", "unknown"), source=raw["source"], store_id=scope)


def _quantity(raw: dict) -> DailyQuantityOffer:
    fields(raw, "text terms")
    if not isinstance(raw["terms"], list):
        raise BootstrapError("invalid_quantity_terms")
    terms = []
    for row in raw["terms"]:
        fields(row, "kind unit threshold max_bundles")
        kind = one_of(row["kind"], "threshold", "two_plus_one")
        unit = one_of(row["unit"], "piece", "kg")
        threshold, bundles = maybe(decimal, row["threshold"]), maybe(integer, row["max_bundles"])
        if (kind == "threshold") != (threshold is not None) or (kind == "threshold" and bundles is not None):
            raise BootstrapError("invalid_quantity_term")
        terms.append(DailyQuantityTerm(kind, unit, threshold, bundles))
    return DailyQuantityOffer(text(raw["text"]), tuple(terms))


def _tiers(raw: list) -> tuple[QuantityTier, ...]:
    if not isinstance(raw, list):
        raise BootstrapError("invalid_quantity_tiers")
    tiers = []
    for row in raw:
        fields(row, "minimum maximum step unit pack_size price mode")
        tiers.append(QuantityTier(minimum=decimal(row["minimum"]), maximum=maybe(decimal, row["maximum"]),
                                  step=decimal(row["step"]), unit=one_of(row["unit"], "piece", "kg"),
                                  pack_size=decimal(row["pack_size"]), price=decimal(row["price"]),
                                  mode=one_of(row["mode"], "all", "incremental")))
    return tuple(tiers)


def daily_point(row: dict) -> DailyPoint:
    """Декодує v1 за контрактом 0.2; не обчислює час або ціну з метаданих збору."""
    fields(row, "type product_key scope_id day watch_seen catalog_seen price seen_at from_mcp winner_source",
           "old_price conditional_offer unit_price_unit package public_quantity quantity_terms")
    one_of(row["type"], "price")
    product_key(row["product_key"])
    scope = scope_id(row["scope_id"])
    if len(row["product_key"].encode("utf-8")) + len(scope) > _INDEX_TEXT_BYTES:
        raise BootstrapError("invalid_daily_key")
    # '*' — окремий точний ключ, не шаблон; публічний B допускає його
    # лише через явно дозволений scope джерела, а імпорт — через поточний вибір мережі.
    from_mcp = boolean(row["from_mcp"])
    package = row.get("package")
    point = DailyPoint(row["product_key"], scope, DailyFacts(
        price=money(row["price"]), old_price=maybe(money, row.get("old_price")), seen_at=instant(row["seen_at"]),
        from_mcp=from_mcp, winner_source=one_of(row["winner_source"], "watch", "catalog", "unknown"),
        conditional_offer=maybe(text, row.get("conditional_offer")),
        unit_price_unit=maybe(lambda unit: one_of(unit, "kg", "l", "pcs"), row.get("unit_price_unit")),
        package=_package(package, scope, from_mcp) if package is not None else None,
        public_quantity=maybe(_quantity, row.get("public_quantity")), quantity_terms=_tiers(row.get("quantity_terms", [])),
    ), boolean(row["watch_seen"]), boolean(row["catalog_seen"]))
    if point.day != day(row["day"]) or not (point.watch_seen or point.catalog_seen):
        raise BootstrapError("invalid_daily_key")
    return point


def daily_record(point: DailyPoint) -> dict:
    facts = point.facts
    offer = facts.public_quantity
    quantity = None if offer is None else dict(text=offer.text, terms=[
        dict(kind=term.kind, unit=term.unit, threshold=maybe(numeric, term.threshold), max_bundles=term.max_bundles)
        for term in offer.terms])
    return dict(type="price", product_key=point.product_key, scope_id=point.scope_id, day=point.day.isoformat(),
                watch_seen=point.watch_seen, catalog_seen=point.catalog_seen, price=numeric(facts.price),
                old_price=maybe(numeric, facts.old_price), seen_at=facts.seen_at.isoformat(), from_mcp=facts.from_mcp,
                winner_source=facts.winner_source, conditional_offer=facts.conditional_offer,
                unit_price_unit=facts.unit_price_unit, package=dict(facts.package) if facts.package is not None else None,
                public_quantity=quantity, quantity_terms=[dict(minimum=numeric(tier.minimum), maximum=maybe(numeric, tier.maximum),
                    step=numeric(tier.step), unit=tier.unit, pack_size=numeric(tier.pack_size), price=numeric(tier.price), mode=tier.mode)
                    for tier in facts.quantity_terms])


_REFERENCE_KEY = "source chain gtin source_scope price_kind day"


def reference_record(row: dict, *, origin: str, query_keys: tuple[str, ...]) -> dict:
    kind = one_of(row.get("type"), "reference", "comparison", "tombstone")
    key_fields = "type " + _REFERENCE_KEY
    if kind == "tombstone":
        fields(row, key_fields)
    else:
        fields(row, key_fields + " price source_url", "old_price promo promo_until region fetched_at source_updated_at category")
    key = (code(row["source"]), code(row["chain"]), barcode(row["gtin"]),
           code(row["source_scope"]), code(row["price_kind"]), day(row["day"]))
    if kind != "comparison":
        key = normalize_key(key)
    record = dict(zip(_REFERENCE_KEY.split(), (*key[:-1], key[-1].isoformat()), strict=True), type=kind)
    if kind == "tombstone":
        return record
    updated = maybe(instant, row.get("source_updated_at"))
    fetched = maybe(instant, row.get("fetched_at"))
    if updated is not None and (updated.astimezone(KYIV).date() != key[-1] or (fetched is not None and updated > fetched)):
        raise BootstrapError("invalid_source_update")
    return dict(record, price=numeric(money(row["price"])), old_price=maybe(numeric, maybe(money, row.get("old_price"))),
                promo=one_of(row.get("promo", "unknown"), "yes", "no", "unknown"),
                promo_until=maybe(date.isoformat, maybe(day, row.get("promo_until"))), region=maybe(text, row.get("region")),
                fetched_at=maybe(datetime.isoformat, fetched), source_updated_at=maybe(datetime.isoformat, updated),
                source_url=web_url(row["source_url"], origin=origin, query_keys=query_keys), category=maybe(code, row.get("category")))


def reference_entry(row, *, release_id: str) -> VerifiedFact | Tombstone:
    """Лише для рядків C із перевіреного, автентифікованого маніфесту (D11)."""
    record = row.record
    if row.level != "C" or row.source_revision is None:
        raise BootstrapError("not_reference_entry")
    key = (*[record[name] for name in _REFERENCE_KEY.split()[:-1]], day(record["day"]))
    if record["type"] == "tombstone":
        return Tombstone(key, row.source_revision, release_id)
    return VerifiedFact(ReferencePoint(
        *key, price=Decimal(record["price"]), old_price=maybe(Decimal, record["old_price"]), promo=record["promo"],
        promo_until=maybe(day, record["promo_until"]), region=record["region"], source_url=record["source_url"],
        fetched_at=maybe(instant, record["fetched_at"]), source_updated_at=maybe(instant, record["source_updated_at"]),
        input_sha256=row.input_sha256, row_id=row.row_id, rules_version=row.rules_version,
    ), row.source_revision, release_id)


def statistical_record(row: dict, *, origin: str, query_keys: tuple[str, ...]) -> dict:
    fields(row, "type source measure series_code territory_code unit granularity period value source_url", "scale fetched_at category")
    granularity = one_of(row["granularity"], "day", "month")
    period = day(row["period"]).isoformat() if granularity == "day" else month(row["period"])
    scale = row.get("scale", 0)
    if type(scale) is not int or not -9 <= scale <= 9:
        raise BootstrapError("invalid_scale")
    return dict(type="statistic", source=code(row["source"]), measure=digits(row["measure"]),
                series_code=digits(row["series_code"]), territory_code=digits(row["territory_code"]), unit=digits(row["unit"]),
                granularity=granularity, period=period, value=numeric(decimal(row["value"], signed=True)), scale=scale,
                source_url=web_url(row["source_url"], origin=origin, query_keys=query_keys),
                fetched_at=maybe(datetime.isoformat, maybe(instant, row.get("fetched_at"))), category=maybe(code, row.get("category")))
