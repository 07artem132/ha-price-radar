import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.clock import ManualClock
from price_radar.app.server import create_app


def _test_dsn(variable: str) -> str:
    if dsn := os.environ.get(variable):
        return dsn
    if os.environ.get("CI", "").lower() == "true":
        pytest.fail(f"Потрібно задати {variable}")
    pytest.skip(f"Потрібно задати {variable}")


@pytest.fixture
def postgres_dsn() -> str:
    return _test_dsn("PRICE_RADAR_TEST_DSN")


@pytest.fixture
def old_postgres_dsn() -> str:
    return _test_dsn("PRICE_RADAR_TEST_OLD_DSN")


@pytest.fixture
def abkit_host() -> Path:
    # Справжній ABHost (linux-x86_64): шлях друкує tools/fetch-abkit.sh.
    return Path(_test_dsn("PRICE_RADAR_ABKIT_HOST"))


@pytest_asyncio.fixture
async def schema(postgres_dsn: str, socket_enabled) -> AsyncIterator[str]:
    # Схему має створити сам застосунок, а не фікстура.
    name = f"radar_test_{uuid4().hex}"
    yield name
    connection = await asyncpg.connect(postgres_dsn)
    try:
        await connection.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
    finally:
        await connection.close()


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(datetime(2025, 1, 20, 6, tzinfo=UTC))


@pytest_asyncio.fixture
async def open_client(schema: str, clock: ManualClock):
    clients = []
    instances = {}

    async def open_(dsn, *, instance=None, **kwargs):
        if instance is None:
            target = schema
        else:
            address = dsn, instance
            if address not in instances:
                instances[address] = f"radar_test_{uuid4().hex}"
            target = instances[address]
        client = TestClient(TestServer(create_app(dsn, schema=target, clock=clock, **kwargs)))
        clients.append(client)
        await client.start_server()
        return client

    yield open_
    await asyncio.gather(*(client.close() for client in clients))
    for (dsn, _), target in instances.items():
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{target}" CASCADE')
        finally:
            await connection.close()
