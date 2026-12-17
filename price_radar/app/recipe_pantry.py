"""Фактичні рухи локальної комори; знімки й попередній перегляд не пишуть у БД."""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from hashlib import sha256
from uuid import UUID, uuid4

from .db import Database
from .recipe_costing import PantryStock, cents, pantry_identity
from .recipe_library import RecipeLibraryError
from .recipe_measures import UNIT_ALIASES

_ZERO = Fraction(0)
_AMOUNT = re.compile(r"[0-9]{1,9}(?:[/.][0-9]{1,9})?")
_INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")
_UNITS = frozenset(UNIT_ALIASES.values())
_FIELDS = {"product", "query", "unit", "acquired", "used", "acquired_cost_cents"}
_COLUMNS = "id, product, query, unit, quantity_numerator, quantity_denominator, cost_numerator, cost_denominator"


def _invalid() -> RecipeLibraryError:
    return RecipeLibraryError(400, "Перевірте складник, міру, кількість і вартість руху комори")


def _quantity(value: object) -> Fraction:
    if not isinstance(value, str) or not _AMOUNT.fullmatch(value):
        raise _invalid()
    try:
        return Fraction(value)
    except ZeroDivisionError:
        raise _invalid() from None


def _money(value: object) -> int | None:
    if value is not None and (type(value) is not int or not 0 <= value < 2**63):
        raise _invalid()
    return value


def _rounded(value: Fraction | None) -> int | None:
    return None if value is None else cents(value)


@dataclass(frozen=True, slots=True)
class _Line:
    key: tuple[str, str, str]
    acquired: Fraction
    used: Fraction
    cost: int | None
    correction: bool
    corrected_cost: int | None

    @classmethod
    def parse(cls, row: object) -> '_Line':
        if not isinstance(row, dict) or not _FIELDS <= row.keys() <= _FIELDS | {"corrected_cost_cents"}:
            raise _invalid()
        product, query, unit = row["product"], row["query"], row["unit"]
        if not all(isinstance(value, str) and 0 < len(value) <= 200 and not _INVALID_TEXT.search(value)
                   for value in (product, query, unit)) or unit not in _UNITS:
            raise _invalid()
        product, query = pantry_identity(product, query)
        acquired, used = _quantity(row["acquired"]), _quantity(row["used"])
        cost, corrected_cost = _money(row["acquired_cost_cents"]), _money(row.get("corrected_cost_cents"))
        correction = "corrected_cost_cents" in row
        if not product or not query or (not acquired and cost is not None) or not (acquired or used or correction):
            raise _invalid()
        # Масу й об'єм фіксуємо в базовій точній мірі. Довідкових мас і кухонних мір не вгадуємо.
        if unit in {"kg", "l"}:
            unit = "g" if unit == "kg" else "ml"
            acquired *= 1000
            used *= 1000
        return cls((product, query, unit), acquired, used, cost, correction, corrected_cost)


@dataclass(frozen=True, slots=True)
class _Change:
    id: UUID
    revision: int
    lines: tuple[_Line, ...]

    @classmethod
    def parse(cls, body: dict) -> '_Change':
        if body.keys() != {"confirmation_id", "revision", "lines"}:
            raise _invalid()
        confirmation, revision, lines = body["confirmation_id"], body["revision"], body["lines"]
        if (not isinstance(confirmation, str) or len(confirmation) != 36 or type(revision) is not int
                or not 0 <= revision < 2**63 or not isinstance(lines, list) or not 1 <= len(lines) <= 100):
            raise _invalid()
        try:
            confirmation_id = UUID(confirmation)
        except ValueError:
            raise _invalid() from None
        parsed = tuple(map(_Line.parse, lines))
        if len({line.key for line in parsed}) != len(parsed):
            raise RecipeLibraryError(400, "Об’єднайте повторні рухи того самого складника")
        return cls(confirmation_id, revision, parsed)

    def fingerprint(self) -> bytes:
        # У журналі немає другої копії сирого запиту. Однакові дроби мають один відбиток.
        return sha256(json.dumps([self.revision, [
            (line.key, str(line.acquired), str(line.used), line.cost, line.correction, line.corrected_cost)
            for line in self.lines
        ]], ensure_ascii=False).encode()).digest()


def _stock(row) -> PantryStock:
    quantity = Fraction(int(row["quantity_numerator"]), int(row["quantity_denominator"]))
    cost = None if row["cost_numerator"] is None else Fraction(int(row["cost_numerator"]), int(row["cost_denominator"]))
    return PantryStock(row["product"], row["query"], quantity, row["unit"], cost)


def _entry(row) -> dict:
    stock = _stock(row)
    return {"id": str(row["id"]), "product": stock.product, "query": stock.query, "unit": stock.unit,
            "quantity": str(stock.quantity), "cost_cents": _rounded(stock.cost_cents)}


@dataclass(frozen=True, slots=True)
class _Move:
    id: UUID | None
    line: _Line
    before: Fraction
    after: Fraction
    cost: Fraction | None

    def payload(self) -> dict:
        product, query, unit = self.line.key
        return {"product": product, "query": query, "unit": unit, "before": str(self.before),
                "acquired": str(self.line.acquired), "used": str(self.line.used), "after": str(self.after),
                "acquired_cost_cents": self.line.cost, "cost_cents": _rounded(self.cost)}

    def stock_values(self) -> tuple:
        return (self.id or uuid4(), *self.line.key, self.after.numerator, self.after.denominator,
                None if self.cost is None else self.cost.numerator, None if self.cost is None else self.cost.denominator)


def _moves(change: _Change, rows) -> list[_Move]:
    current = {(row["product"], row["query"], row["unit"]): row for row in rows}
    moves = []
    for line in change.lines:
        row = current.get(line.key)
        stock = _stock(row) if row is not None else None
        before, prior_cost = (stock.quantity, stock.cost_cents) if stock is not None else (_ZERO, _ZERO)
        available = before + line.acquired
        after = available - line.used
        if after < 0:
            raise RecipeLibraryError(400, "Витрата перевищує наявний запас комори")
        if line.correction:
            if not after and line.corrected_cost:
                raise _invalid()
            cost = Fraction(line.corrected_cost) if line.corrected_cost is not None else None
        elif not after:
            cost = _ZERO
        elif prior_cost is None or (line.acquired and line.cost is None):
            cost = None
        else:
            cost = (prior_cost + (line.cost or 0)) * after / available
        moves.append(_Move(row["id"] if row is not None else None, line, before, after, cost))
    return moves


async def _all(connection):
    # Один знімок PostgreSQL: ревізія не може випередити прочитані залишки чи навпаки.
    return await connection.fetch(f"""
        SELECT revision, {_COLUMNS}
        FROM recipe_pantry_revision LEFT JOIN recipe_pantry_stock ON true
        ORDER BY product, query, unit
        """)


def _state(rows) -> dict:
    return {"revision": rows[0]["revision"], "entries": [_entry(row) for row in rows if row["id"] is not None]}


@dataclass(frozen=True, slots=True)
class PantrySnapshot:
    revision: int
    entries: tuple[PantryStock, ...]


class RecipePantry:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def snapshot(self) -> PantrySnapshot:
        async with self._database.acquire() as connection:
            rows = await _all(connection)
        return PantrySnapshot(rows[0]["revision"], tuple(_stock(row) for row in rows if row["id"] is not None))

    async def revision(self) -> int:
        async with self._database.acquire() as connection:
            return await connection.fetchval("SELECT revision FROM recipe_pantry_revision")

    async def view(self) -> dict:
        async with self._database.acquire() as connection:
            return _state(await _all(connection))

    async def adjust(self, body: dict, check_enabled: Callable[[], None], *, confirm: bool) -> dict:
        change = _Change.parse(body)
        fingerprint = change.fingerprint() if confirm else None
        keys = tuple(zip(*(line.key for line in change.lines), strict=True))
        async with self._database.acquire() as connection, connection.transaction(
                isolation="read_committed" if confirm else "repeatable_read", readonly=not confirm):
            if confirm:
                # Серіалізуємо збереження перемикачів та підтвердження. Ввімкнена комора має рядок ревізії політики.
                await connection.fetchval("SELECT value FROM settings WHERE key = 'policy_revision' FOR SHARE")
                flags = dict(await connection.fetch("""
                    SELECT key, value FROM settings WHERE key IN ('policy.recipe_pantry_enabled', 'policy.recipes_enabled')
                    """))
                if not flags.get("policy.recipes_enabled", True) or not flags.get("policy.recipe_pantry_enabled", False):
                    raise RecipeLibraryError(403, "Комору або рецепти вимкнено")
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
            if revision != change.revision:
                raise RecipeLibraryError(409, "Запас змінився. Перевірте актуальні залишки й підтвердьте знову",
                                         current=_state(await _all(connection)))
            rows = await connection.fetch(f"""
                SELECT {_COLUMNS} FROM recipe_pantry_stock
                JOIN unnest($1::text[], $2::text[], $3::text[]) AS changes(product, query, unit)
                USING (product, query, unit)
                """, *keys)
            moves = _moves(change, rows)
            check_enabled()
            result = {"confirmation_id": str(change.id), "revision": revision + int(confirm),
                      "lines": [move.payload() for move in moves]}
            if confirm:
                removed = [(move.id,) for move in moves if move.id is not None and not move.after]
                if removed:
                    await connection.executemany("DELETE FROM recipe_pantry_stock WHERE id = $1", removed)
                await connection.executemany(f"""
                    INSERT INTO recipe_pantry_stock ({_COLUMNS}) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                    ON CONFLICT (product, query, unit) DO UPDATE SET
                        quantity_numerator = EXCLUDED.quantity_numerator, quantity_denominator = EXCLUDED.quantity_denominator,
                        cost_numerator = EXCLUDED.cost_numerator, cost_denominator = EXCLUDED.cost_denominator
                    """, (move.stock_values() for move in moves if move.after))
                await connection.execute("UPDATE recipe_pantry_revision SET revision = $1", result["revision"])
                await connection.execute("""
                    INSERT INTO recipe_pantry_confirmations (id, request_hash, result) VALUES ($1, $2, $3)
                    """, change.id, fingerprint, result)
                check_enabled()
            return result
