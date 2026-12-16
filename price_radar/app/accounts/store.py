"""Стан акаунтів і доступ до зашифрованих сесій."""

import asyncio
import json
import logging
import shutil
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime
from pathlib import Path

import asyncpg
from aiohttp import ClientError
from cryptography.fernet import InvalidToken

from ..clock import Clock
from ..db import Database
from ..http import HostBlocked, HostPaused
from . import CHAINS, AccountReason, AccountState
from .vault import Vault

LOGGER = logging.getLogger(__name__)
_PUBLIC_FIELDS = "chain, state, label, connected_at, expires_at, last_sync, reason, bonuses::text AS bonuses"
_CLEAR_ACCOUNT = """
    state = 'needs_login', label = NULL, secret = NULL, expires_at = NULL,
    connected_at = NULL, last_sync = NULL, reason = NULL, bonuses = NULL
"""
Revoker = Callable[[dict], Awaitable[None]]


def _public_account(chain: str, row: asyncpg.Record | None) -> dict:
    if row is None:
        return {
            "chain": chain, "state": "needs_login", "label": None, "connected_at": None,
            "expires_at": None, "last_sync": None, "reason": None, "bonuses": None,
            "ever_connected": False,
        }
    account = dict(row)
    for key in ("connected_at", "expires_at", "last_sync"):
        if (value := account[key]) is not None:
            account[key] = value.isoformat()
    if (bonuses := account["bonuses"]) is not None:
        account["bonuses"] = json.loads(bonuses)
    account["ever_connected"] = True
    return account


class AccountStore:
    def __init__(self, pool: asyncpg.Pool | Database, vault: Vault, clock: Clock, data_dir: Path) -> None:
        self._pool = pool
        self._vault = vault
        self._clock = clock
        self._accounts_dir = data_dir / "accounts"
        self._revokers: dict[str, Revoker] = {}
        self._before_logout: Callable[[str], Awaitable[None]] | None = None
        self._locks = {chain: asyncio.Lock() for chain in CHAINS}

    async def list(self) -> list[dict]:
        async with self._pool.acquire() as connection:
            rows = {row["chain"]: row for row in await connection.fetch(f"SELECT {_PUBLIC_FIELDS} FROM chain_accounts")}
        return [_public_account(chain, rows.get(chain)) for chain in CHAINS]

    async def state(self, chain: str) -> AccountState:
        async with self._pool.acquire() as connection:
            return await connection.fetchval("SELECT state FROM chain_accounts WHERE chain = $1", chain) or "needs_login"

    async def get_secret(self, chain: str) -> dict | None:
        async with self._pool.acquire() as connection:
            encrypted = await connection.fetchval("SELECT secret FROM chain_accounts WHERE chain = $1", chain)
        return self._vault.decrypt(encrypted) if encrypted is not None else None

    async def connect(self, chain: str, secret: dict, label: str, expires_at: datetime | None) -> None:
        async with self._locks[chain]:
            encrypted = self._vault.encrypt(secret)
            async with self._pool.acquire() as connection, connection.transaction():
                await connection.execute("""
                    INSERT INTO chain_accounts (chain, state, label, secret, expires_at, connected_at)
                    VALUES ($1, 'connected', $2, $3, $4, $5)
                    ON CONFLICT (chain) DO UPDATE SET
                        state = 'connected', label = EXCLUDED.label, secret = EXCLUDED.secret,
                        expires_at = EXCLUDED.expires_at, connected_at = EXCLUDED.connected_at, reason = NULL
                    """, chain, label, encrypted, expires_at, self._clock.now())
                await connection.execute("DELETE FROM personal_offers WHERE chain = $1", chain)

    async def update_secret(self, chain: str, secret: dict, expires_at: datetime | None) -> None:
        async with self._locks[chain]:
            encrypted = self._vault.encrypt(secret)
            async with self._pool.acquire() as connection:
                await connection.execute("""
                    UPDATE chain_accounts SET secret = $2, expires_at = $3
                    WHERE chain = $1 AND secret IS NOT NULL
                    """, chain, encrypted, expires_at)

    async def set_state(self, chain: str, state: AccountState, reason: AccountReason | None = None) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute("UPDATE chain_accounts SET state = $2, reason = $3 WHERE chain = $1",
                                     chain, state, reason)

    async def set_session_state(self, chain: str, state: AccountState, reason: AccountReason | None = None) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute("""
                UPDATE chain_accounts SET state = $2, reason = $3 WHERE chain = $1 AND secret IS NOT NULL
                """, chain, state, reason)

    async def mark_synced(self, chain: str, at: datetime) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute("UPDATE chain_accounts SET last_sync = $2 WHERE chain = $1", chain, at)

    async def set_bonuses(self, chain: str, bonuses: dict | None) -> None:
        payload = None if bonuses is None else json.dumps({k: bonuses.get(k) for k in ("amount", "unit", "card")})
        async with self._pool.acquire() as connection:
            await connection.execute("UPDATE chain_accounts SET bonuses = $2::text::jsonb WHERE chain = $1",
                                     chain, payload)

    def register_revoker(self, chain: str, revoker: Revoker) -> None:
        self._revokers[chain] = revoker

    def before_logout(self, callback: Callable[[str], Awaitable[None]]) -> None:
        self._before_logout = callback

    async def logout(self, chain: str) -> dict:
        if self._before_logout is not None:
            await self._before_logout(chain)
        async with self._locks[chain]:
            if (revoker := self._revokers.get(chain)) is not None:
                try:
                    secret = await self.get_secret(chain)
                except (FileNotFoundError, InvalidToken):
                    secret = None
                if secret is not None:
                    try:
                        await revoker(secret)
                    except (ClientError, OSError, HostBlocked, HostPaused):
                        # Виняток мережі може містити секрет із запиту або відповіді.
                        LOGGER.warning("Не вдалося відкликати сесію акаунта %s.", chain)
            async with self._pool.acquire() as connection, connection.transaction():
                row = await connection.fetchrow(f"""
                    UPDATE chain_accounts SET {_CLEAR_ACCOUNT} WHERE chain = $1
                    RETURNING {_PUBLIC_FIELDS}
                    """, chain)
                await connection.execute("DELETE FROM personal_offers WHERE chain = $1", chain)
            with suppress(FileNotFoundError):
                await asyncio.to_thread(shutil.rmtree, self._accounts_dir / chain / "profile")
        return _public_account(chain, row)

    async def reconcile_key(self) -> None:
        if not self._vault.has_key():
            async with self._pool.acquire() as connection, connection.transaction():
                await connection.execute(f"UPDATE chain_accounts SET {_CLEAR_ACCOUNT} WHERE secret IS NOT NULL")
                await connection.execute("DELETE FROM personal_offers")
