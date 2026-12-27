"""Стартовий архів через внутрішній HTTP API справжнього add-on'а (S1)."""

import asyncio
import gzip
import json

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from price_radar.app.bootstrap_store import LocalBootstrapStore
from price_radar.app.http import ReplayTransport
from price_radar.app.server import DATABASE

from test_bootstrap_consumer import _ADMISSIONS, _DAY, _card, _price, _release


async def bootstrap(client, method="GET", suffix="", *, code=200, **kwargs):
    async with client.request(method, f"/api/bootstrap{suffix}", **kwargs) as response:
        assert response.status == code
        assert response.headers["Cache-Control"] == "no-store"
        return await response.json()


async def test_pending_archive_is_optional_persisted_and_local(open_client, postgres_dsn, tmp_path):
    transport = ReplayTransport({})
    client = await open_client(postgres_dsn, data_dir=tmp_path, transport=transport)
    await client.server.app[DATABASE].wait_ready()

    state = await bootstrap(client)
    assert (state["state"], state["reason"], state["enabled"]) == ("waiting", "choice_pending", False)
    assert (state["since"], state["priority_days"]) == (None, 90)
    for name in ("available_periods", "download_bytes", "expanded_bytes", "coverage", "sources", "received_periods"):
        assert state[name] is None
    health = await client.get("/health")
    assert health.status == 200
    body = await health.json()
    assert body["database"] == "ok" and body["bootstrap"]["reason"] == "choice_pending"
    assert body["bootstrap"]["download_bytes"] is None and body["bootstrap"]["accepted"] is None

    preview = await bootstrap(client, suffix="/preview", params=[("chain", "silpo"), ("chain", "metro")])
    assert (preview["state"], preview["reason"], preview["download_bytes"]) == ("waiting", "no_archive", None)
    skipped = await bootstrap(client, "POST", "/choice", json={"download": False})
    assert (skipped["state"], skipped["reason"], skipped["enabled"]) == ("paused", "user_skipped", False)
    await client.close()

    client = await open_client(postgres_dsn, data_dir=tmp_path, transport=transport)
    await client.server.app[DATABASE].wait_ready()
    repeated = await bootstrap(client, "POST", "/choice", json={"download": True})
    assert repeated["reason"] == "user_skipped"
    chosen = await bootstrap(client, "POST", "/start", json={"since": "2024-01-01", "priority_days": 45})
    assert (chosen["since"], chosen["priority_days"], chosen["reason"]) == ("2024-01-01", 45, "no_archive")
    paused = await bootstrap(client, "POST", "/stop")
    assert (paused["state"], paused["reason"], paused["enabled"]) == ("paused", "user_paused", False)
    await client.close()

    client = await open_client(postgres_dsn, data_dir=tmp_path, transport=transport)
    await client.server.app[DATABASE].wait_ready()
    assert (await bootstrap(client))["reason"] == "user_paused"
    assert (await bootstrap(client, suffix="/preview", params={"chain": "silpo"}))["reason"] == "no_archive"
    for request, error in (
        ({"json": {"since": "20240101"}}, "invalid_since"),
        ({"json": {"since": "2025-01-21"}}, "invalid_since"),
        ({"json": {"priority_days": True}}, "invalid_priority_days"),
        ({"json": {"repository": "https://archive.example.invalid/"}}, "invalid_payload"),
        ({"data": "["}, "invalid_payload"),
    ):
        assert await bootstrap(client, "POST", "/start", code=400, **request) == {"error": error}
    assert (await bootstrap(client))["reason"] == "user_paused"
    resumed = await bootstrap(client, "POST", "/resume")
    assert (resumed["since"], resumed["priority_days"], resumed["reason"]) == ("2024-01-01", 45, "no_archive")
    refreshed = await bootstrap(client, "POST", "/refresh")
    assert (refreshed["since"], refreshed["priority_days"], refreshed["reason"]) == (
        "2024-01-01", 45, "no_archive",
    )
    repeated = await bootstrap(client, "POST", "/choice", json={"download": False})
    assert repeated["enabled"] and repeated["since"] == "2024-01-01"
    default = await bootstrap(client, "POST", "/start")
    assert (default["since"], default["priority_days"]) == (None, 90)
    assert transport.requests == []


async def test_preview_verified_local_release_before_first_store_selection(open_client, postgres_dsn, tmp_path):
    directory, staging = tmp_path / "package", tmp_path / "stage"
    key = Ed25519PrivateKey.generate()
    release = _release(directory, key, [_card("honey", "honey"), _price("honey", "honey")])
    store = LocalBootstrapStore(directory, key=key.public_key(), admissions=_ADMISSIONS, staging=staging)
    transport = ReplayTransport({})
    client = await open_client(postgres_dsn, data_dir=tmp_path, bootstrap_store=store, transport=transport)
    db = client.server.app[DATABASE]
    await db.wait_ready()

    preview = await bootstrap(client, suffix="/preview", params={"chain": "silpo"})
    assert preview["state"] == "ready" and preview["available_periods"] == ["2025-01"]
    assert (preview["revision"], preview["released_on"]) == (1, str(_DAY))
    assert preview["download_bytes"] == sum(part.compressed_bytes for part in release.snapshot.parts)
    assert preview["expanded_bytes"] == sum(part.expanded_bytes for part in release.snapshot.parts)
    source, = preview["sources"]
    assert (source["id"], source["level"], source["attribution"]) == ("test-catalog", "B", "Синтетичні ціни")
    assert "source_url" not in source
    assert "policy" not in preview
    shorter = await bootstrap(client, suffix="/preview", params={"chain": "silpo", "since": "2025-01-20"})
    assert shorter["since"] == "2025-01-20"
    async with db.acquire() as connection:
        assert not await connection.fetchval("SELECT EXISTS (SELECT FROM bootstrap_parts)")
    assert not staging.exists()

    (directory / "snapshot" / "manifest.json.sig").write_bytes(bytes(64))
    error = await bootstrap(client, suffix="/preview", params={"chain": "silpo"})
    assert (error["state"], error["reason"], error["download_bytes"], error["sources"]) == (
        "error", "invalid_signature", None, None,
    )
    assert transport.requests == []


async def test_signed_bootstrap_populates_history_before_first_night(
    open_client, postgres_dsn, clock, tmp_path,
):
    directory, staging = tmp_path / "package", tmp_path / "stage"
    key = Ed25519PrivateKey.generate()
    point = _price("honey", "honey")
    archived = point["record"]
    old = _price("honey", "honey", day="2024-06-01", seen_at="2024-06-01T08:00:00+00:00", price="80")
    old["row_id"] = "price-honey-2024-06-01"
    _release(directory, key, [_card("honey", "honey"), point, old])
    store = LocalBootstrapStore(directory, key=key.public_key(), admissions=_ADMISSIONS, staging=staging)
    transport = ReplayTransport({})
    client = await open_client(postgres_dsn, data_dir=tmp_path, bootstrap_store=store, transport=transport)
    app = client.server.app
    db = app[DATABASE]
    await db.wait_ready()
    async with db.acquire() as conn, conn.transaction():
        await conn.execute("""
            INSERT INTO settings (key, value) VALUES ('discovery', '{"chains":["silpo"]}'),
                                                     ('policy.catalog_enabled', 'false')
            """)
        await conn.execute("""
            INSERT INTO catalog_storage_policy (quota_bytes, reserve_bytes) VALUES ($1, $2)
            """, 1 << 40, 1 << 25)
        await conn.execute("""
            INSERT INTO stores (chain, store_id, name, address, lat, lon, pickup_mode, refreshed_at)
            VALUES ('silpo', $1, 'Синтетичний магазин', 'Приклад', 50, 30, 'shelf', $2)
            """, archived["scope_id"], clock.now())
        await conn.execute("""
            INSERT INTO store_selection (chain, store_id, manual, selected_at)
            VALUES ('silpo', $1, true, $2)
            """, archived["scope_id"], clock.now())
    first_scan = await db.last_scan()
    before = await bootstrap(client, suffix="/preview", params={"chain": "silpo"})
    assert before["available_periods"] == ["2024-06", "2025-01"]
    await bootstrap(client, "POST", "/choice", json={"download": True})
    async with asyncio.timeout(5):
        while (progress := await bootstrap(client))["applied_revision"] != 1:
            assert progress["state"] not in {"error", "paused"}, progress
            await asyncio.sleep(0)
    params = {"product_key": archived["product_key"], "store_id": archived["scope_id"], "days": "all"}
    async with client.get("/api/history", params=params) as response:
        assert response.status == 200
        points = (await response.json())["points"]
        assert [(point["day"], point["origin"], point["archive_source"]) for point in points] == [
            ("2024-06-01", "B", "test-catalog"), (str(_DAY), "B", "test-catalog"),
        ]
    async with client.get("/api/deals") as response:
        assert await response.json() == {"deals": [], "fakes": []}
    async with client.get("/health") as response:
        data = await response.json()
        assert data["last_scan"] == first_scan
        assert data["catalog"]["chains"]["silpo"]["last_complete"] is None
    async with db.acquire() as conn:
        assert not await conn.fetchval("SELECT EXISTS (SELECT FROM catalog_publications)")
    assert transport.requests == []


async def test_archive_price_origin_survives_backup_and_local_winner(open_client, postgres_dsn, clock, tmp_path):
    share = tmp_path / "share"
    share.mkdir()
    client = await open_client(postgres_dsn, data_dir=tmp_path, archive_dir=share, transport=ReplayTransport({}))
    db = client.server.app[DATABASE]
    await db.wait_ready()

    async def backup(action, name=None):
        options = {} if name is None else {"json": {"file": name}}
        async with client.post(f"/api/archive/{action}", **options) as response:
            assert response.status == 200
            return await response.json()

    def rows(name):
        with gzip.open(share / name, "rt", encoding="utf-8") as file:
            return [json.loads(row) for row in file]

    def write(name, contents):
        with gzip.open(share / name, "wt", encoding="utf-8") as file:
            for row in contents:
                file.write(json.dumps(row, ensure_ascii=False) + "\n")

    card = _card("honey", "honey")["record"]
    price = _price("honey", "honey")["record"]
    exported_at = clock.now().isoformat()
    header = {"format": "price-radar-archive", "version": 1, "schema_version": db.schema_version,
              "exported_at": exported_at}
    archived = {**price, "archive_source": "test-catalog"}
    write("first.jsonl.gz", [header, card, archived])
    assert (await backup("import", "first.jsonl.gz"))["prices"] == 1
    first = (await backup("export"))["file"]
    assert next(row for row in rows(first) if row.get("type") == "price")["archive_source"] == "test-catalog"

    # Restore the generated backup without an existing fact masking a lost provenance field.
    async with db.acquire() as connection:
        await connection.execute("DELETE FROM prices WHERE product_key = $1", price["product_key"])
    assert (await backup("import", first))["prices"] == 1
    async with db.acquire() as connection:
        assert not await connection.fetchval(
            "SELECT EXISTS (SELECT FROM offers WHERE product_key = $1)", price["product_key"],
        )

    params = {"product_key": price["product_key"], "store_id": price["scope_id"], "days": "all"}
    async with client.get("/api/history", params=params) as response:
        assert response.status == 200
        point, = (await response.json())["points"]
        assert (point["origin"], point["archive_source"]) == ("B", "test-catalog")

    write("local.jsonl.gz", [{**header, "schema_version": 46}, card, price])
    assert (await backup("import", "local.jsonl.gz"))["prices"] == 1
    # Late reimport of the archive does not undo independently confirmed provenance.
    assert (await backup("import", first))["prices"] == 1
    second = (await backup("export"))["file"]
    assert "archive_source" not in next(row for row in rows(second) if row.get("type") == "price")
    async with client.get("/api/history", params=params) as response:
        assert response.status == 200
        point, = (await response.json())["points"]
        assert "origin" not in point and "archive_source" not in point
