"""Роздільні добові бюджети акаунтів у київському часі."""

import logging

from ..clock import Clock
from ..db import Database

_LOGGER = logging.getLogger(__name__)


class BudgetExhausted(Exception):
    pass


class RequestBudget:
    def __init__(self, db: Database, clock: Clock, chain: str, scope: str, limit: int) -> None:
        self._db, self._clock = db, clock
        self._chain, self._scope, self._limit = chain, scope, limit
        self._warned = False

    async def charge(self) -> None:
        async with self._db.acquire() as connection:
            accepted = await connection.fetchval("""
                INSERT INTO account_request_limits (chain, scope, day, used) VALUES ($1, $2, $3, 1)
                ON CONFLICT (chain, scope, day) DO UPDATE SET used = account_request_limits.used + 1
                WHERE account_request_limits.used < $4 RETURNING used
                """, self._chain, self._scope, self._clock.today(), self._limit)
        if accepted is None:
            if not self._warned:
                _LOGGER.warning("Вичерпано бюджет запитів акаунта мережі %s (%s)", self._chain, self._scope)
                self._warned = True
            raise BudgetExhausted
