"""Фактичні рухи локальної комори; знімки й попередній перегляд не пишуть у БД."""

import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date
from fractions import Fraction
from hashlib import sha256
from uuid import UUID, uuid5

from .db import Database
from .recipe_costing import PantryLot, PantryStock, cents, pantry_identity
from .recipe_library import RecipeLibraryError
from .recipe_measures import UNIT_ALIASES

_ZERO = Fraction(0)
_AMOUNT = re.compile(r"[0-9]{1,9}(?:[/.][0-9]{1,9})?")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")
_UNITS = frozenset(UNIT_ALIASES.values())
_FIELDS = {"product", "query", "unit", "acquired", "used", "acquired_cost_cents"}
_LOT_FIELDS = {"lot_id", "opened", "label_date", "date_kind"}
_COLUMNS = ("id, product, query, unit, quantity_numerator, quantity_denominator, cost_numerator, cost_denominator, "
            "opened, label_date, date_kind")
_Key = tuple[str, str, str]


def _invalid() -> RecipeLibraryError:
    return RecipeLibraryError(400, "Перевірте складник, міру, кількість, вартість і дані етикетки комори")


def _quantity(value: object) -> Fraction:
    if not isinstance(value, str) or not _AMOUNT.fullmatch(value):
        raise _invalid()
    try:
        return Fraction(value)
    except ZeroDivisionError:
        raise _invalid() from None


def _uuid(value: object) -> UUID:
    if not isinstance(value, str) or len(value) != 36:
        raise _invalid()
    try:
        return UUID(value)
    except ValueError:
        raise _invalid() from None


def _revision(value: object) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise _invalid()
    return value


def _money(value: object) -> int | None:
    return None if value is None else _revision(value)


def _rounded(value: Fraction | None) -> int | None:
    return None if value is None else cents(value)


def _sum_cost(*values: Fraction | None) -> Fraction | None:
    return None if None in values else sum(values, _ZERO)


@dataclass(frozen=True, slots=True)
class _Label:
    opened: str = "unknown"
    label_date: date | None = None
    kind: str | None = None

    @classmethod
    def parse(cls, row: dict) -> '_Label':
        opened, day, kind = row["opened"], row["label_date"], row["date_kind"]
        if opened not in ("unknown", "closed", "opened"):
            raise _invalid()
        if day is None and kind is None:
            return cls(opened)
        if not isinstance(day, str) or not _DATE.fullmatch(day) or kind not in ("use_by", "best_before"):
            raise _invalid()
        try:
            return cls(opened, date.fromisoformat(day), kind)
        except ValueError:
            raise _invalid() from None

    def payload(self) -> dict:
        return {"opened": self.opened, "label_date": self.label_date.isoformat() if self.label_date else None,
                "date_kind": self.kind}


_UNKNOWN = _Label()


@dataclass(frozen=True, slots=True)
class _Line:
    key: _Key
    acquired: Fraction
    used: Fraction
    cost: int | None
    correction: bool
    corrected_cost: int | None
    id: UUID | None
    label: _Label | None
    remove: bool

    @classmethod
    def parse(cls, row: object, lots: bool) -> '_Line':
        required = _FIELDS | _LOT_FIELDS if lots else _FIELDS
        optional = {"corrected_cost_cents", "remove_lot"} if lots else {"corrected_cost_cents"}
        if not isinstance(row, dict) or not required <= row.keys() <= required | optional:
            raise _invalid()
        product, query, unit = row["product"], row["query"], row["unit"]
        if not all(isinstance(value, str) and 0 < len(value) <= 200 and not _INVALID_TEXT.search(value)
                   for value in (product, query, unit)) or unit not in _UNITS:
            raise _invalid()
        product, query = pantry_identity(product, query)
        acquired, used = _quantity(row["acquired"]), _quantity(row["used"])
        cost, corrected_cost = _money(row["acquired_cost_cents"]), _money(row.get("corrected_cost_cents"))
        correction = "corrected_cost_cents" in row
        lot_id = _uuid(row["lot_id"]) if lots and row["lot_id"] is not None else None
        label = _Label.parse(row) if lots else None
        remove = row.get("remove_lot", False)
        if (type(remove) is not bool or (remove and (lot_id is None or used or correction))
                or not product or not query or (not acquired and cost is not None)
                or (not lots and not (acquired or used or correction))
                or (lots and (not acquired or used >= acquired) and lot_id is None)
                or (lot_id is not None and acquired)):
            raise _invalid()
        if unit in {"kg", "l"}:
            unit = "g" if unit == "kg" else "ml"
            acquired *= 1000
            used *= 1000
        return cls((product, query, unit), acquired, used, cost, correction, corrected_cost, lot_id, label, remove)

    def fingerprint(self) -> tuple:
        base = (self.key, str(self.acquired), str(self.used), self.cost, self.correction, self.corrected_cost)
        return (*base, str(self.id) if self.id else None, self.label.payload(), self.remove) if self.label else base


@dataclass(frozen=True, slots=True)
class _Change:
    id: UUID
    revision: int
    policy_revision: int | None
    lines: tuple[_Line, ...]

    @classmethod
    def parse(cls, body: dict) -> '_Change':
        lots = "policy_revision" in body
        required = {"confirmation_id", "revision", "lines"} | ({"policy_revision"} if lots else set())
        if body.keys() != required or not isinstance(lines := body["lines"], list) or not 1 <= len(lines) <= 100:
            raise _invalid()
        parsed = tuple(_Line.parse(line, lots) for line in lines)
        distinct = [line.id for line in parsed if line.id is not None] if lots else [line.key for line in parsed]
        if len(set(distinct)) != len(distinct):
            raise RecipeLibraryError(400, "Об’єднайте повторні рухи того самого запасу")
        return cls(_uuid(body["confirmation_id"]), _revision(body["revision"]),
                   _revision(body["policy_revision"]) if lots else None, parsed)

    def fingerprint(self) -> bytes:
        data = [self.revision, [line.fingerprint() for line in self.lines]]
        if self.policy_revision is not None:
            data.append(self.policy_revision)
        return sha256(json.dumps(data, ensure_ascii=False).encode()).digest()


@dataclass(frozen=True, slots=True)
class _Lot:
    id: UUID
    key: _Key
    quantity: Fraction
    cost: Fraction | None
    label: _Label = _UNKNOWN

    @classmethod
    def from_row(cls, row) -> '_Lot':
        return cls(row["id"], (row["product"], row["query"], row["unit"]),
                   Fraction(int(row["quantity_numerator"]), int(row["quantity_denominator"])),
                   None if row["cost_numerator"] is None else
                   Fraction(int(row["cost_numerator"]), int(row["cost_denominator"])),
                   _Label(row["opened"], row["label_date"], row["date_kind"]))

    def metadata(self) -> PantryLot:
        return PantryLot(str(self.id), self.label.opened, self.label.label_date, self.label.kind)

    def stock(self, lots: bool) -> PantryStock:
        product, query, unit = self.key
        return PantryStock(product, query, self.quantity, unit, self.cost, self.metadata() if lots else None)

    def payload(self) -> dict:
        product, query, unit = self.key
        return {"id": str(self.id), "product": product, "query": query, "unit": unit,
                "quantity": str(self.quantity), "cost_cents": _rounded(self.cost)}

    def values(self) -> tuple:
        return (self.id, *self.key, self.quantity.numerator, self.quantity.denominator,
                None if self.cost is None else self.cost.numerator, None if self.cost is None else self.cost.denominator,
                self.label.opened, self.label.label_date, self.label.kind)


def _by_key(lots: Iterable[_Lot]) -> dict[_Key, list[_Lot]]:
    grouped = defaultdict(list)
    for lot in lots:
        grouped[lot.key].append(lot)
    return grouped


def _aggregate(lots: list[_Lot]) -> _Lot:
    # Зберігаємо id старого рядка, доки він є в проєкції; нові надходження без метаданих поповнюють його.
    first = next((lot for lot in lots if lot.label == _UNKNOWN), lots[0])
    return first if len(lots) == 1 else replace(first, quantity=sum(lot.quantity for lot in lots),
                                                cost=_sum_cost(*(lot.cost for lot in lots)))


def _after(line: _Line, available: Fraction) -> Fraction:
    after = available - line.used
    if after < 0:
        raise RecipeLibraryError(400, "Витрата перевищує наявний запас комори")
    if not after and line.corrected_cost:
        raise _invalid()
    return after


def _adjust_lot(line: _Line, lot: _Lot, after: Fraction, *, total: Fraction) -> _Lot:
    if not after:
        cost = _ZERO
    elif line.correction:
        cost = None if line.corrected_cost is None else line.corrected_cost * after / total
    else:
        cost = None if lot.cost is None else lot.cost * after / lot.quantity
    return replace(lot, quantity=after, cost=cost)


def _moves(change: _Change, rows) -> tuple[list[_Lot], list[dict]]:
    grouped = _by_key(map(_Lot.from_row, rows))
    updated, payloads = [], []
    for index, line in enumerate(change.lines):
        current = grouped.get(line.key, ())
        if line.label is not None:
            if line.id is None:
                before = _ZERO
                lot = _Lot(uuid5(change.id, str(index)), line.key, line.acquired,
                           None if line.cost is None else Fraction(line.cost), line.label)
            else:
                lot = next((lot for lot in current if lot.id == line.id), None)
                if lot is None or not (line.remove or line.used or line.correction or line.label != lot.label):
                    raise _invalid()
                before = lot.quantity
                lot = replace(lot, label=line.label)
            after = _ZERO if line.remove else _after(line, lot.quantity)
            result = _adjust_lot(line, lot, after, total=after)
            updated.append(result)
        else:
            before = sum((lot.quantity for lot in current), _ZERO)
            available = before + line.acquired
            after = _after(line, available)
            components = list(current)
            if line.acquired:
                cost = None if line.cost is None else Fraction(line.cost)
                for i, lot in enumerate(components):
                    if lot.label == _UNKNOWN:
                        components[i] = replace(lot, quantity=lot.quantity + line.acquired, cost=_sum_cost(lot.cost, cost))
                        break
                else:
                    components.append(_Lot(uuid5(change.id, str(index)), line.key, line.acquired, cost))
            for i, lot in enumerate(components):
                components[i] = _adjust_lot(line, lot, lot.quantity * after / available, total=after)
            updated.extend(components)
            result = _aggregate(components) if components else _Lot(change.id, line.key, _ZERO, _ZERO)
        product, query, unit = line.key
        payloads.append({"product": product, "query": query, "unit": unit, "before": str(before),
                         "acquired": str(line.acquired), "used": str(before if line.remove else line.used), "after": str(after),
                         "acquired_cost_cents": line.cost, "cost_cents": _rounded(result.cost),
                         **({"lot_id": str(result.id), **result.label.payload()} if line.label is not None else {})})
    return updated, payloads


async def _all(connection):
    # Один знімок PostgreSQL: ревізія, залишки та ревізія політики не можуть розійтися.
    return await connection.fetch(f"""
        SELECT revision, {_COLUMNS}, (SELECT value FROM settings WHERE key = 'policy_revision') AS policy_revision
        FROM recipe_pantry_revision LEFT JOIN recipe_pantry_stock ON true
        ORDER BY product, query, unit, id
        """)


def _state(rows, today: date | None, reminder_days: int | None) -> dict:
    lots = [_Lot.from_row(row) for row in rows if row["id"] is not None]
    groups = _by_key(lots)
    if today is None:
        return {"revision": rows[0]["revision"], "entries": [_aggregate(group).payload() for group in groups.values()]}
    totals = [{"product": product, "query": query, "unit": unit,
               "quantity": str(sum((lot.quantity for lot in group), _ZERO))}
              for (product, query, unit), group in groups.items()]
    lots.sort(key=lambda lot: lot.metadata().order(today))
    entries = []
    for lot in lots:
        day = lot.label.label_date
        remaining = None if day is None else (day - today).days
        entries.append({**lot.payload(), **lot.label.payload(),
                        "date_status": "unknown" if remaining is None else "past" if remaining < 0 else "upcoming",
                        "days_to_label": remaining,
                        "reminder": reminder_days is not None and remaining is not None and 0 <= remaining <= reminder_days})
    return {"revision": rows[0]["revision"], "policy_revision": rows[0]["policy_revision"],
            "day": today.isoformat(), "entries": entries, "totals": totals}


@dataclass(frozen=True, slots=True)
class PantrySnapshot:
    revision: int
    entries: tuple[PantryStock, ...]


class RecipePantry:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def snapshot(self, *, lots_enabled: bool = False) -> PantrySnapshot:
        async with self._database.acquire() as connection:
            rows = await _all(connection)
        lots = (_Lot.from_row(row) for row in rows if row["id"] is not None)
        entries = (tuple(lot.stock(True) for lot in lots) if lots_enabled else
                   tuple(_aggregate(group).stock(False) for group in _by_key(lots).values()))
        return PantrySnapshot(rows[0]["revision"], entries)

    async def revision(self) -> int:
        async with self._database.acquire() as connection:
            return await connection.fetchval("SELECT revision FROM recipe_pantry_revision")

    async def view(self, *, today: date | None = None, reminder_days: int | None = None) -> dict:
        async with self._database.acquire() as connection:
            return _state(await _all(connection), today, reminder_days)

    async def adjust(self, body: dict, check_enabled: Callable[[], None], *, confirm: bool,
                     today: date | None = None, reminder_days: int | None = None) -> dict:
        change = _Change.parse(body)
        lots = change.policy_revision is not None
        if lots and today is None:
            raise RecipeLibraryError(403, "Партії комори вимкнено")
        if not lots and today is not None:
            raise RecipeLibraryError(409, "Увімкнено партії. Відкрийте комору знову")
        fingerprint = change.fingerprint() if confirm else None
        keys = tuple(zip(*dict.fromkeys(line.key for line in change.lines), strict=True))
        async with self._database.acquire() as connection, connection.transaction(
                isolation="read_committed" if confirm else "repeatable_read", readonly=not confirm):
            if confirm or lots:
                # Серіалізуємо підтвердження та збереження перемикачів.
                policy_revision = await connection.fetchval(
                    "SELECT value FROM settings WHERE key = 'policy_revision'" + (" FOR SHARE" if confirm else ""))
                flags = dict(await connection.fetch("""
                    SELECT key, value FROM settings WHERE key IN ('policy.recipe_pantry_enabled',
                        'policy.recipes_enabled', 'policy.recipe_pantry_lots_enabled')
                    """))
                if not flags.get("policy.recipes_enabled", True) or not flags.get("policy.recipe_pantry_enabled", False):
                    raise RecipeLibraryError(403, "Комору або рецепти вимкнено")
                if lots != flags.get("policy.recipe_pantry_lots_enabled", False):
                    raise RecipeLibraryError(403, "Режим партій комори змінився")
            revision = await connection.fetchval("SELECT revision FROM recipe_pantry_revision FOR UPDATE" if confirm
                                                 else "SELECT revision FROM recipe_pantry_revision")
            check_enabled()
            if confirm:
                prior = await connection.fetchrow("""
                    SELECT request_hash, result FROM recipe_pantry_confirmations WHERE id = $1
                    """, change.id)
                if prior is not None:
                    if prior["request_hash"] == fingerprint:
                        return prior["result"]
                    raise RecipeLibraryError(409, "Цей ідентифікатор уже підтвердив інший рух")
            if lots and change.policy_revision != policy_revision:
                raise RecipeLibraryError(409, "Налаштування змінилися. Відкрийте комору знову",
                                         current=_state(await _all(connection), today, reminder_days))
            if revision != change.revision:
                raise RecipeLibraryError(409, "Запас змінився. Перевірте актуальні залишки й підтвердьте знову",
                                         current=_state(await _all(connection), today, reminder_days))
            rows = await connection.fetch(f"""
                SELECT {_COLUMNS} FROM recipe_pantry_stock
                JOIN unnest($1::text[], $2::text[], $3::text[]) AS changes(product, query, unit)
                USING (product, query, unit) ORDER BY id
                """, *keys)
            updated, movements = _moves(change, rows)
            check_enabled()
            result = {"confirmation_id": str(change.id), "revision": revision + int(confirm), "lines": movements}
            if confirm:
                removed = [lot.id for lot in updated if not lot.quantity]
                if removed:
                    await connection.execute("DELETE FROM recipe_pantry_stock WHERE id = ANY($1::uuid[])", removed)
                await connection.executemany(f"""
                    INSERT INTO recipe_pantry_stock ({_COLUMNS}) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                    ON CONFLICT (id) DO UPDATE SET
                        quantity_numerator = EXCLUDED.quantity_numerator, quantity_denominator = EXCLUDED.quantity_denominator,
                        cost_numerator = EXCLUDED.cost_numerator, cost_denominator = EXCLUDED.cost_denominator,
                        opened = EXCLUDED.opened, label_date = EXCLUDED.label_date, date_kind = EXCLUDED.date_kind
                    """, (lot.values() for lot in updated if lot.quantity))
                await connection.execute("UPDATE recipe_pantry_revision SET revision = $1", result["revision"])
                await connection.execute("""
                    INSERT INTO recipe_pantry_confirmations (id, request_hash, result) VALUES ($1, $2, $3)
                    """, change.id, fingerprint, result)
                check_enabled()
            return result
