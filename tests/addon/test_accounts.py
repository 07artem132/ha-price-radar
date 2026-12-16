import asyncio
from datetime import timedelta
from stat import S_IMODE

import asyncpg
import pytest

from price_radar.app.server import ACCOUNTS, DATABASE

SECRET = {"access_token": "synthetic-account-token", "cookies": {"session": "synthetic-session-cookie"}}
LABEL = "+380•••••12"
BONUSES = {"amount": 152.4, "unit": "бали", "card": "Тестова картка"}


async def open_ready(open_client, postgres_dsn, data_dir):
    client = await open_client(postgres_dsn, data_dir=data_dir)
    async with asyncio.timeout(10):
        await client.app[DATABASE].wait_ready()
    return client


@pytest.fixture
async def account_client(open_client, postgres_dsn, tmp_path):
    return await open_ready(open_client, postgres_dsn, tmp_path)


@pytest.fixture
async def connection(postgres_dsn, schema):
    connection = await asyncpg.connect(postgres_dsn, server_settings={"search_path": schema})
    try:
        yield connection
    finally:
        await connection.close()


async def accounts(client):
    async with client.get("/api/accounts") as response:
        assert response.status == 200
        return await response.json()


async def connect(client, clock):
    expiry = clock.now() + timedelta(hours=1)
    await client.app[ACCOUNTS].connect("silpo", SECRET, LABEL, expiry)
    return expiry


async def test_fresh_database_accounts(account_client, tmp_path):
    assert await accounts(account_client) == [
        {"chain": chain, "state": "needs_login", "label": None, "connected_at": None,
         "expires_at": None, "last_sync": None, "reason": None, "bonuses": None,
         "ever_connected": False}
        for chain in ("silpo", "atb", "varus")
    ]
    assert not (tmp_path / "accounts.key").exists()
    assert (await account_client.delete("/api/accounts/eva")).status == 404


async def test_database_dump_does_not_contain_plaintext(account_client, connection, clock, tmp_path):
    await connect(account_client, clock)
    encrypted = await connection.fetchval("SELECT secret FROM chain_accounts WHERE chain = 'silpo'")
    assert encrypted
    assert SECRET["access_token"].encode() not in encrypted
    assert SECRET["cookies"]["session"].encode() not in encrypted
    assert await account_client.app[ACCOUNTS].get_secret("silpo") == SECRET
    assert S_IMODE((tmp_path / "accounts.key").stat().st_mode) == 0o600


async def test_startup_with_lost_key(account_client, connection, clock, open_client, postgres_dsn, tmp_path):
    await connect(account_client, clock)
    await account_client.close()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    restarted = await open_ready(open_client, postgres_dsn, replacement)
    silpo, _, _ = await accounts(restarted)
    assert silpo["state"] == "needs_login"
    assert silpo["ever_connected"] is True
    assert await connection.fetchval("SELECT secret IS NULL FROM chain_accounts WHERE chain = 'silpo'") is True
    assert not (replacement / "accounts.key").exists()


async def test_accounts_api_and_diagnostics_do_not_leak_secrets(account_client, clock, caplog):
    expiry = await connect(account_client, clock)
    account_store = account_client.app[ACCOUNTS]
    await account_store.set_bonuses("silpo", BONUSES)
    await account_store.mark_synced("silpo", clock.now())
    await account_store.set_state("silpo", "error", "tools_changed")
    rows = await accounts(account_client)
    assert rows[0] == {
        "chain": "silpo", "state": "error", "label": LABEL, "connected_at": clock.now().isoformat(),
        "expires_at": expiry.isoformat(), "last_sync": clock.now().isoformat(), "reason": "tools_changed",
        "bonuses": BONUSES, "ever_connected": True,
    }
    async with account_client.get("/health") as response:
        assert response.status == 200
        diagnostic = await response.text()
    for surface in (repr(rows), diagnostic, caplog.text):
        assert SECRET["access_token"] not in surface
        assert SECRET["cookies"]["session"] not in surface


@pytest.mark.parametrize("network_failure", [False, True])
async def test_logout_revokes_and_removes_profile_but_preserves_purchases(
    account_client, connection, tmp_path, clock, caplog, network_failure,
):
    await connect(account_client, clock)
    profile = tmp_path / "accounts" / "silpo" / "profile"
    profile.mkdir(parents=True)
    (profile / "cookies").write_text("synthetic profile", encoding="utf-8")
    async with account_client.post("/api/receipts", json={"text": "Сир 200г 68.00 А\nСУМА"}) as response:
        assert response.status == 200
        receipt = await response.json()
    revoked = []

    async def revoke(secret):
        revoked.append(secret)
        if network_failure:
            raise ConnectionError(secret["access_token"])

    account_client.app[ACCOUNTS].register_revoker("silpo", revoke)
    async with account_client.delete("/api/accounts/silpo") as response:
        assert response.status == 200
        logged_out = await response.json()
    assert logged_out == (await accounts(account_client))[0]
    assert logged_out["state"] == "needs_login"
    assert logged_out["ever_connected"] is True
    assert revoked == [SECRET]
    assert await account_client.app[ACCOUNTS].get_secret("silpo") is None
    assert not profile.exists()
    assert await connection.fetchval("SELECT title FROM purchases WHERE receipt_id = $1", receipt["id"]) == "Сир 200г"
    assert SECRET["access_token"] not in caplog.text
