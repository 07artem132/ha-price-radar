import asyncio
import gzip
import json
import shutil
import tracemalloc
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path

import asyncpg
import pytest
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.analysis import evaluate
from price_radar.app.archive_format import ROW_BYTES
from price_radar.app.clock import KYIV
from price_radar.app.db import MIGRATIONS
from price_radar.app.history.contract import DailyFacts, DailyPoint, online_product_id
from price_radar.app.history.storage import write_page
from price_radar.app.http import ReplayTransport
from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE, create_app

from test_catalog_worker import enable, page, product, route, setup, until
from test_online_service import PROM, _budget, _online, _response, _target
from test_price_collection import METRO, Catalogue, request, wait_for_scan
from test_product_panel import ready
from test_providers import replay_json
from test_silpo import LOCAL, detail_route
from test_storage import DatabaseProxy, expect_database


_IMPORT = "/api/archive/import"
_EXPORT = "/api/archive/export"
_SAMPLE = Path(__file__).parents[1] / "fixtures" / "history" / "daily-v1.json"


@pytest.fixture
def sample():
    return json.loads(_SAMPLE.read_text(encoding="utf-8"))


async def _client(open_client, postgres_dsn, tmp_path):
    transport = ReplayTransport({})
    share = tmp_path / "share"
    share.mkdir()
    api = await open_client(postgres_dsn, transport=transport, data_dir=tmp_path, archive_dir=share,
                            scan_times=("01:00",))
    await ready(api)
    return api, share, transport


def _archive(share, name, rows):
    with gzip.open(share / name, "wt", encoding="utf-8") as file:
        for row in rows:
            file.write(json.dumps(row, ensure_ascii=False) + "\n")
    return name


def _rows(share, name):
    with gzip.open(share / name, "rt", encoding="utf-8") as file:
        return [json.loads(row) for row in file]


async def _import(api, name, status=200):
    return await request(api, "POST", _IMPORT, json={"file": name}, status=status)


async def test_archive_canonical_round_trip_and_legacy_rows(open_client, postgres_dsn, clock, tmp_path, sample):
    api, share, transport = await _client(open_client, postgres_dsn, tmp_path)
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    header, card, own, other, reference = sample["archive_rows"]
    old = {k: v for k, v in other.items() if k not in {"catalog_seen", "from_mcp", "winner_source", "package"}}
    old["watch_seen"] = False
    old.update(day="2021-12-15", seen_at="2021-12-15T00:50:00+00:00")
    watch_old = {**old, "scope_id": "lviv-old", "watch_seen": True}
    absent_old = {k: v for k, v in {**old, "scope_id": "kyiv-old"}.items() if k != "watch_seen"}
    name = _archive(share, "restore.jsonl.gz", [header, own, other, old, watch_old, absent_old, reference,
                    {**card, "url": "https://example.invalid/p?token=private-only", "provider_data": {"private": 9}}])
    network = transport.requests.copy()
    assert await _import(api, name) == {
        "kind": "archive", "products": 1, "prices": 5, "reference": 1, "skipped": 0, "errors": [],
    }
    async with api.app[DATABASE].acquire() as conn:
        await conn.execute("""
            INSERT INTO chain_accounts (chain, state, label, secret)
            VALUES ('silpo', 'connected', 'private-account-name', $1)
            """, b"private-account-secret")
        await conn.execute("""
            INSERT INTO personal_offers (chain, product_key, kind, price, auto_applied, conditions, fetched_at)
            VALUES ('silpo', $1, 'personal', 1.00, false, 'private-personal-offer', $2)
            """, card["product_key"], clock.now())
    first, second = await asyncio.gather(request(api, "POST", _EXPORT), request(api, "POST", _EXPORT))
    assert {first["file"], second["file"]} == {"price-radar-20261220-100000.jsonl.gz", "price-radar-20261220-100000-2.jsonl.gz"}
    assert (first["products"], first["prices"], first["reference"]) == (1, 5, 1)
    exported = _rows(share, first["file"])
    assert exported == _rows(share, second["file"])
    assert exported[0] == {**header, "schema_version": api.app[DATABASE].schema_version}
    assert exported[1]["size_value"] == "850.000"
    assert exported[1]["url"] == "https://example.invalid/p"
    prices = {(row["scope_id"], row["day"]): row for row in exported[2:] if row["type"] == "price"}
    assert prices[own["scope_id"], own["day"]] == {**own, "quantity_terms": []}
    for row in (old, watch_old, absent_old):
        restored = prices[row["scope_id"], row["day"]]
        assert (restored["watch_seen"], restored["catalog_seen"], restored["from_mcp"], restored["winner_source"],
                restored["package"]) == (row.get("watch_seen", True), not row.get("watch_seen", True), True, "unknown", None)
    assert "private-" not in json.dumps(exported)
    assert await _import(api, name) == {
        "kind": "archive", "products": 0, "prices": 5, "reference": 0, "skipped": 2, "errors": [],
    }
    assert _rows(share, name)[0] == header
    assert transport.requests == network


def four_offer_records(sample):
    header, card, local, *_ = sample["archive_rows"]
    records = [header, card, local]
    expected = {(local["product_key"], local["scope_id"]): (local["price"], [])}
    for index, online in enumerate(sample["online_offers"]):
        sku = online_product_id(*online["ids"])
        key = f"{online['source']}:{sku}"
        tiers = [] if index == 1 else [
            {**sample["quantity_terms"][0], "price": online["price"]},
            {**sample["quantity_terms"][1], "minimum": str(12 + index)},
        ]
        row = {**local, "product_key": key, "scope_id": "*", "price": online["price"],
               "package": None, "quantity_terms": tiers, "delivery": online["delivery"], "stock": "in_stock",
               "seller_contact": "not-for-archive"}
        records.extend([{**card, "product_key": key, "chain": online["source"], "product_id": sku}, row])
        expected[key, "*"] = (online["price"], tiers)
    return records, expected


async def test_archive_four_offer_keys_and_quantity_tiers(open_client, postgres_dsn, clock, tmp_path, sample):
    api, share, _ = await _client(open_client, postgres_dsn, tmp_path)
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    records, expected = four_offer_records(sample)
    header, card = records[:2]
    row = records[-1]
    tiers = row["quantity_terms"]
    records.append({**row, "quantity_terms": [{**tiers[0], "step": "0"}, tiers[1]]})
    name = _archive(share, "online.jsonl.gz", records)
    result = await _import(api, name)
    assert (result["products"], result["prices"], result["skipped"]) == (4, 4, 0)
    assert [error["line"] for error in result["errors"]] == [len(records)]
    output = await request(api, "POST", _EXPORT)
    rows = _rows(share, output["file"])
    assert {(r["product_key"], r["scope_id"]): (r["price"], r["quantity_terms"]) for r in rows if r.get("type") == "price"} == expected
    assert all(not {"delivery", "stock", "seller_contact"}.intersection(row) for row in rows)
    assert "not-for-archive" not in json.dumps(rows)
    async with api.app[DATABASE].acquire() as conn:
        assert not await conn.fetchval("SELECT EXISTS (SELECT FROM offers)")
    assert (await _import(api, output["file"]))["prices"] == 4
    next_output = await request(api, "POST", _EXPORT)
    assert _rows(share, next_output["file"]) == rows

    online = sample["online_offers"][0]
    sku = online_product_id(online["ids"][0], online["ids"][1], "v")
    key = f"{online['source']}:{sku}"
    variant = [
        header, {**card, "product_key": key, "chain": online["source"], "product_id": sku},
        {**row, "product_key": key, "price": "109.90", "quantity_terms": [], "condition": "used",
         "completeness": "partial"},
    ]
    result = await _import(api, _archive(share, "new-variant.jsonl.gz", variant))
    assert (result["products"], result["prices"], result["errors"]) == (1, 1, [])
    output = await request(api, "POST", _EXPORT)
    prices = {(r["product_key"], r["scope_id"]): (r["price"], r["quantity_terms"])
              for r in _rows(share, output["file"]) if r.get("type") == "price"}
    assert prices == {**expected, (key, "*"): ("109.90", [])}


async def test_archive_rejects_bad_container_without_partial_import(open_client, postgres_dsn, clock, tmp_path, sample):
    api, share, _ = await _client(open_client, postgres_dsn, tmp_path)
    header, card, point, *_ = sample["archive_rows"]
    for invalid in ("../../data/options.json", "a\\sub.jsonl.gz", "C:alt.jsonl.gz", "/a.jsonl.gz", "a.json"):
        await _import(api, invalid, 400)
    await _import(api, "nonexistent.jsonl.gz", 404)
    (share / "not-a-file.jsonl.gz").mkdir()
    await _import(api, "not-a-file.jsonl.gz", 400)
    (share / "reference.csv").write_text("reference\n", encoding="utf-8")
    assert await _import(api, "reference.csv", 400) == {"error": "Невалідний заголовок довідкового CSV."}
    outside = _archive(tmp_path, "escape.jsonl.gz", [header, card, point])
    (share / outside).symlink_to(tmp_path / outside)
    await _import(api, outside, 400)
    (share / "hardlink.jsonl.gz").hardlink_to(tmp_path / outside)
    await _import(api, "hardlink.jsonl.gz", 400)
    for key, value in (("format", "unknown"), ("version", 2), ("version", True),
                       ("schema_version", api.app[DATABASE].schema_version + 1), ("exported_at", "2026-12-20")):
        await _import(api, _archive(share, "header.jsonl.gz", [{**header, key: value}, card, point]), 400)
    name = _archive(share, "truncated.jsonl.gz", [header, card, point])
    file = share / name
    file.write_bytes(file.read_bytes()[:-3])
    await _import(api, name, 400)
    name = _archive(share, "unsafe.jsonl.gz", [header, card, point])
    with gzip.open(share / name, "ab") as stream:
        stream.write(b'{"type":"price","type":"product"}\n')
    await _import(api, name, 400)
    name = _archive(share, "large-line.jsonl.gz", [header, card])
    with gzip.open(share / name, "ab") as stream:
        stream.write(b'{"x":"' + b"x" * 262_144 + b'"}\n')
    await _import(api, name, 400)
    output = await request(api, "POST", _EXPORT)
    assert (output["products"], output["prices"]) == (0, 0)
    name = _archive(share, "rows.jsonl.gz", [header, card, *[{**point, "package": {"size_value": "bad"}}] * 25])
    restored = await _import(api, name)
    assert (restored["products"], restored["prices"]) == (1, 1)
    assert restored["errors"] == [{"line": line, "reason": "invalid_package"} for line in range(3, 23)]
    no_product = _archive(share, "orphan.jsonl.gz", [header, {**point, "product_key": "silpo:missing"}])
    response = await _import(api, no_product)
    assert response["errors"] == [{"line": 2, "reason": "product_missing"}]


async def test_archive_keeps_valid_prices_without_invalid_packages(open_client, postgres_dsn, clock, tmp_path, sample):
    api, share, _ = await _client(open_client, postgres_dsn, tmp_path)
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    header, card, _, other, reference = sample["archive_rows"]
    catalog = sample["observations"]["catalog"]
    watch = sample["observations"]["watch_public_tie"]
    changes = ({"size_unit": "oz"}, {"size_value": "0"}, {"size_value": "-1"}, {"gtin": "4820000195462"})
    broken = [{**watch, "scope_id": f"scope-{i}", "package": {**watch["package"], **change}}
              for i, change in enumerate(changes)]
    # Ані поточна картка, ані програшне спостереження чи довідка не доповнюють переможця.
    broken[0]["scope_id"] = watch["scope_id"]
    invalid_price = {**broken[1], "scope_id": "invalid", "price": "0"}
    name = _archive(share, "damaged.jsonl.gz", [header, card, *broken, invalid_price, catalog, other, reference])
    expected = [{"line": line, "reason": "invalid_package"} for line in range(3, 7)]
    expected.append({"line": 7, "reason": "invalid_number"})
    for _ in range(2):
        result = await _import(api, name)
        assert (result["prices"], result["errors"]) == (5, expected)
        output = await request(api, "POST", _EXPORT)
        prices = {row["scope_id"]: row for row in _rows(share, output["file"]) if row.get("type") == "price"}
        assert set(prices) == {row["scope_id"] for row in [*broken, other]}
        for row in broken:
            restored = prices[row["scope_id"]]
            assert restored["package"] is None and restored["price"] == watch["price"]
            assert restored["watch_seen"] and not restored["from_mcp"] and restored["winner_source"] == "watch"
            assert restored["catalog_seen"] == (row["scope_id"] == catalog["scope_id"])
        assert prices[other["scope_id"]]["package"] == other["package"]
    assert (await _import(api, output["file"]))["errors"] == []
    assert _rows(share, (await request(api, "POST", _EXPORT))["file"]) == _rows(share, output["file"])


async def test_catalog_and_watch_archive_restore_one_observation_per_store(open_client, postgres_dsn, clock, tmp_path):
    share = tmp_path / "share"
    share.mkdir()
    shop = product(1201, title="Мед липовий 500 г", displayRatio="500 г", ratio="шт", weighted=False,
                   price=99, oldPrice=None, stock=5, barcodes=["4820000195461"])
    smaller = {**shop, "title": "Мед липовий 450 г", "displayRatio": "450 г", "price": 95}
    api, _, _ = await setup(partial(open_client, archive_dir=share), postgres_dsn, clock, tmp_path, {
        route(): page(shop), detail_route(LOCAL, 1201): replay_json(200, smaller),
    })
    await enable(api, package_history_enabled=True)
    await until(api, clock, lambda s: s["state"] == "complete")
    first_file = (await request(api, "POST", _EXPORT))["file"]
    _, _, first = _rows(share, first_file)
    assert (first["price"], first["package"]["size_value"], first["winner_source"]) == ("99.00", "500", "catalog")
    await request(api, "POST", "/api/watchlist", json={"kind": "product", "product_key": first["product_key"]})
    prior = (await request(api, "GET", "/api/scan"))["last_scan"]
    clock.advance(timedelta(minutes=5))
    assert await request(api, "POST", "/api/scan") == {"started": True}
    await wait_for_scan(api, since=prior, clock=clock, timeout=10)
    latest_file = (await request(api, "POST", _EXPORT))["file"]
    header, card, latest = _rows(share, latest_file)
    assert (latest["price"], latest["package"]["size_value"], latest["winner_source"]) == ("95.00", "450", "watch")
    assert latest["watch_seen"] and latest["catalog_seen"] and not latest["from_mcp"]

    destination = await open_client(postgres_dsn, instance="restored", transport=ReplayTransport({}),
                                    data_dir=tmp_path / "restored", archive_dir=share, scan_times=("01:00",))
    await ready(destination)
    for name in (latest_file, first_file, latest_file):
        result = await _import(destination, name)
        assert result["prices"] == 1 and result["errors"] == []
    assert _rows(share, (await request(destination, "POST", _EXPORT))["file"]) == [header, card, latest]
    assert await request(destination, "GET", "/api/watchlist") == []
    async with destination.app[DATABASE].acquire() as conn:
        assert await conn.fetchval("SELECT NOT EXISTS (SELECT FROM catalog_runs UNION ALL SELECT FROM package_decisions)")


async def test_archive_batch_preserves_duplicate_memberships_and_atomic_visibility(
    open_client, postgres_dsn, clock, tmp_path, sample,
):
    api, share, _ = await _client(open_client, postgres_dsn, tmp_path)
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    header, card, point, *_ = sample["archive_rows"]
    db = api.app[DATABASE]
    await _import(api, _archive(share, "initial.jsonl.gz", [header, card]))
    observations = sample["observations"]
    started = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def local_record():
        seen = datetime.fromisoformat(observations["watch_mcp"]["seen_at"])
        async with db.acquire() as conn, conn.transaction():
            await conn.fetchval("SELECT product_key FROM products WHERE product_key=$1 FOR UPDATE", point["product_key"])
            await write_page(conn, [DailyPoint(point["product_key"], point["scope_id"], DailyFacts(
                price=Decimal("100"), old_price=None, seen_at=seen, from_mcp=True, winner_source="watch"), True, False)],
                retention_day=clock.today())
            started.set_result(conn.get_server_pid())
            await release.wait()

    local = asyncio.create_task(local_record())
    local_pid = await asyncio.wait_for(started, 5)
    older = datetime.fromisoformat(point["seen_at"]) - timedelta(days=120)
    fillers = [{**point, "scope_id": f"other-{n}"} for n in range(270)]
    cards = [{**card, "product_id": f"batch-{n}", "product_key": f"silpo:batch-{n}"} for n in range(135)]
    records = [header, *cards, card, {**point, "watch_seen": False},
               {**point, "seen_at": older.isoformat(), "day": str(clock.today() - timedelta(days=125)),
                "watch_seen": False}, *fillers,
               {**observations["watch_mcp"], "seen_at": older.isoformat(), "day": str(clock.today() - timedelta(days=125))}]
    name = _archive(share, "large.jsonl.gz", records)
    async with db.acquire() as conn:
        for policy, value in (("catalog_retention_days", 91), ("history_retention_days", 365)):
            await conn.execute("INSERT INTO settings(key,value) VALUES($1,$2) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",
                               f"policy.{policy}", value)
    pending = asyncio.create_task(_import(api, name))
    catalog_started = asyncio.get_running_loop().create_future()

    async def catalog_record():
        seen = datetime.fromisoformat(point["seen_at"]).replace(microsecond=0)
        async with db.acquire() as conn, conn.transaction():
            catalog_started.set_result(conn.get_server_pid())
            await write_page(conn, [DailyPoint(point["product_key"], point["scope_id"], DailyFacts(
                price=Decimal("109"), old_price=None, seen_at=seen, from_mcp=False, winner_source="catalog"),
                False, True)], retention_day=clock.today())

    catalog = asyncio.create_task(catalog_record())
    try:
        catalog_pid = await asyncio.wait_for(catalog_started, 5)
        async with asyncio.timeout(5), db.acquire() as conn:
            while not await conn.fetchval("""
                SELECT cardinality(pg_blocking_pids($1)) > 0 AND EXISTS (
                    SELECT FROM pg_stat_activity WHERE pid <> $1
                    AND pg_blocking_pids(pid) && ARRAY[$1, $2::int]
                )
                """, catalog_pid, local_pid):
                if pending.done():
                    await pending
                    pytest.fail("Імпорт не дочекався місцевої транзакції")
                await asyncio.sleep(0.01)
        snapshot = await request(api, "POST", _EXPORT)
        assert (snapshot["products"], snapshot["prices"]) == (1, 0)
        await _import(api, name, 409)
    finally:
        release.set()
        await asyncio.gather(local, catalog)
    result = await pending
    assert (result["products"], result["prices"], result["skipped"], result["errors"]) == (135, 272, 1, [])
    result = await request(api, "POST", _EXPORT)
    rows = _rows(share, result["file"])
    own = {r["day"]: r for r in rows if r.get("scope_id") == point["scope_id"]}
    assert len(own) == 2
    for row in own.values():
        assert row["watch_seen"] and row["catalog_seen"] and row["winner_source"] == "catalog"
        assert row["price"] == point["price"] and row["package"] == point["package"]
    conflict = await _import(api, _archive(share, "conflict.jsonl.gz", [header, observations["catalog_conflict"]]))
    assert conflict["prices"] == 0 and [error["line"] for error in conflict["errors"]] == [2]
    new_output = await request(api, "POST", _EXPORT)
    assert _rows(share, new_output["file"]) == rows


async def _wait_job(api, job, condition, *, timeout=5):
    async with asyncio.timeout(timeout):
        while True:
            status = await request(api, "GET", f"/api/archive/jobs/{job['id']}")
            if condition(status):
                return status
            assert status["state"] == "running", status
            await asyncio.sleep(0.01)


async def test_background_archive_gives_manual_scan_priority_and_publishes_after_commit(
    open_client, postgres_dsn, clock, tmp_path, sample,
):
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    catalog = Catalogue()
    share = tmp_path / "share"
    share.mkdir()
    api = await open_client(postgres_dsn, transport=catalog.transport, data_dir=tmp_path, archive_dir=share,
                            scan_times=("01:00",))
    await ready(api)
    await catalog.settings(api)
    last_scan = await wait_for_scan(api)
    watch = await catalog.watch(api, clock)
    db = api.app[DATABASE]
    local = await request(api, "POST", _EXPORT)
    header, metro, *_ = _rows(share, local["file"])
    assert metro["product_key"] == watch["product_key"]
    card = sample["archive_rows"][1]
    tail = {**card, "product_id": "zzz", "product_key": "silpo:zzz"}
    await _import(api, _archive(share, "tail.jsonl.gz", [header, tail]))
    records = [{**card, "product_id": f"batch-{n}", "product_key": f"silpo:batch-{n}"} for n in range(65)]
    name = _archive(share, "background.jsonl.gz", [header, metro, *records, tail])
    async with db.acquire() as conn, conn.transaction():
        await conn.fetchval("SELECT product_key FROM products WHERE product_key=$1 FOR UPDATE", tail["product_key"])
        job = await request(api, "POST", _IMPORT, params={"background": "1"}, json={"file": name}, status=202)
        await _wait_job(api, job, lambda status: status["phase"] == "products" and status["processed"] >= 64)
        assert await conn.fetchval("SELECT count(*) FROM products WHERE product_key LIKE 'silpo:batch-%'") == 0
        catalog.offer(METRO, price=9200)
        assert await request(api, "POST", "/api/scan") == {"started": True}
        # Скан має завершитися до зняття блокування хвоста: імпорт вже тримає рядок METRO.
        await wait_for_scan(api, last_scan, clock=clock)
        watchlist = await request(api, "GET", "/api/watchlist")
        assert watchlist[0]["best"]["price"] == 92.0
        assert await conn.fetchval("SELECT count(*) FROM products WHERE product_key LIKE 'silpo:batch-%'") == 0
    imported = await _wait_job(api, job, lambda status: status["state"] != "running")
    assert imported["state"] == "completed", imported
    assert imported["result"] == {"kind": "archive", "products": 65, "prices": 0,
                                  "reference": 0, "skipped": 2, "errors": []}
    export = await request(api, "POST", _EXPORT, params={"background": "1"}, status=202)
    exported = await _wait_job(api, export, lambda status: status["state"] != "running")
    assert exported["state"] == "completed", exported
    result = exported["result"]
    with gzip.open(share / result["file"], "rt", encoding="utf-8") as stream:
        assert sum(json.loads(line).get("type") == "product" for line in stream) == result["products"] == 67
    assert not list(share.glob("*.part"))


async def test_background_import_does_not_buffer_decompressed_file(
    open_client, postgres_dsn, clock, tmp_path, sample,
):
    api, share, _ = await _client(open_client, postgres_dsn, tmp_path)
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    header, card, price, *_ = sample["archive_rows"]
    name = "many-records.jsonl.gz"
    # Понад 40 МіБ після декомпресії, хоча допустима проєкція кожного рядка дуже мала.
    filler = "A" * (ROW_BYTES - 4096)
    with gzip.open(share / name, "wb", compresslevel=1) as stream:
        stream.write((json.dumps(header) + "\n" + json.dumps(card) + "\n").encode("utf-8"))
        for index in range(400):
            row = {**price, "scope_id": f"scope-{index}", "ignored": filler}
            stream.write((json.dumps(row) + "\n").encode("utf-8"))
    del row
    tracemalloc.start()
    try:
        job = await request(api, "POST", _IMPORT, params={"background": "1"}, json={"file": name}, status=202)
        result = await _wait_job(api, job, lambda status: status["state"] != "running", timeout=12)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result["state"] == "completed", result
    assert (result["result"]["products"], result["result"]["prices"], result["result"]["errors"]) == (1, 400, [])
    assert peak < 16 * 1024 * 1024

    export = await request(api, "POST", _EXPORT, params={"background": "1"}, status=202)
    terminal = await _wait_job(api, export, lambda status: status["state"] != "running")
    assert terminal["state"] == "completed", terminal
    assert terminal["result"]["prices"] == 400
    expected = {f"scope-{n}" for n in range(400)}
    with gzip.open(share / terminal["result"]["file"], "rt", encoding="utf-8") as stream:
        assert json.loads(next(stream))["format"] == "price-radar-archive"
        for line in stream:
            row = json.loads(line)
            if row["type"] == "price":
                expected.remove(row["scope_id"])
                assert row["day"] == price["day"]
                assert Decimal(row["price"]) == Decimal(price["price"])
                assert row["public_quantity"] == price["public_quantity"]
    assert not expected


async def test_archive_cancel_rolls_back_and_persists_terminal_result(
    open_client, postgres_dsn, clock, tmp_path, sample,
):
    api, share, _ = await _client(open_client, postgres_dsn, tmp_path)
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    header, card, point, *_ = sample["archive_rows"]
    await _import(api, _archive(share, "card.jsonl.gz", [header, card]))
    source = _archive(share, "point.jsonl.gz", [header, card, point])
    async with api.app[DATABASE].acquire() as conn, conn.transaction():
        await conn.fetchval("SELECT product_key FROM products WHERE product_key=$1 FOR UPDATE", card["product_key"])
        job = await request(api, "POST", _IMPORT, params={"background": "1"}, json={"file": source}, status=202)
        await _wait_job(api, job, lambda status: status["phase"] == "products")
        path = f"/api/archive/jobs/{job['id']}"
        terminal = await request(api, "DELETE", path)
        assert (terminal["id"], terminal["state"]) == (job["id"], "cancelled")
        assert await request(api, "GET", path) == terminal
        assert await request(api, "DELETE", path) == terminal
    assert (await request(api, "POST", _EXPORT))["prices"] == 0
    assert (await _import(api, source))["prices"] == 1
    assert await request(api, "GET", path) == terminal


async def test_background_archive_records_interruption_and_can_retry(
    open_client, postgres_dsn, schema, clock, tmp_path, sample,
):
    api, share, transport = await _client(open_client, postgres_dsn, tmp_path)
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    header, card, point, *_ = sample["archive_rows"]
    await _import(api, _archive(share, "original.jsonl.gz", [header, card]))
    source = _archive(share, "retry.jsonl.gz", [header, card, point])
    blocker = await asyncpg.connect(postgres_dsn, server_settings={"search_path": schema})
    try:
        async with blocker.transaction():
            await blocker.fetchval("SELECT product_key FROM products WHERE product_key=$1 FOR UPDATE", card["product_key"])
            job = await request(api, "POST", _IMPORT, params={"background": "1"}, json={"file": source}, status=202)
            await _wait_job(api, job, lambda status: status["phase"] == "products")
            async with asyncio.timeout(5):
                await api.close()
    finally:
        await blocker.close()
    restored = await open_client(postgres_dsn, transport=ReplayTransport({}), data_dir=tmp_path, archive_dir=share,
                                 scan_times=("01:00",))
    await ready(restored)
    status = await request(restored, "GET", f"/api/archive/jobs/{job['id']}")
    assert status["state"] == "interrupted" and "перезапущено" in status["error"]
    empty = await request(restored, "POST", _EXPORT)
    assert (empty["products"], empty["prices"]) == (1, 0)
    assert (await _import(restored, source))["prices"] == 1


async def test_live_archive_survives_peer_start_and_concurrent_result_reads(
    open_client, postgres_dsn, schema, clock, tmp_path, sample,
):
    api, share, transport = await _client(open_client, postgres_dsn, tmp_path)
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    header, card, point, *_ = sample["archive_rows"]
    await _import(api, _archive(share, "card.jsonl.gz", [header, card]))
    source = _archive(share, "point.jsonl.gz", [header, card, point])
    async with api.app[DATABASE].acquire() as conn, conn.transaction():
        await conn.fetchval("SELECT product_key FROM products WHERE product_key=$1 FOR UPDATE", card["product_key"])
        job = await request(api, "POST", _IMPORT, params={"background": "1"}, json={"file": source}, status=202)
        path = f"/api/archive/jobs/{job['id']}"
        await _wait_job(api, job, lambda status: status["phase"] == "products")
        peer = await open_client(postgres_dsn, transport=transport, data_dir=tmp_path, archive_dir=share,
                                 scan_times=("01:00",))
        await ready(peer)
        assert (await request(peer, "GET", path))["state"] == "running"
        await _import(peer, source, status=409)

    first, second = await asyncio.gather(*(
        _wait_job(client, job, lambda status: status["state"] != "running") for client in (api, peer)
    ))
    assert first == second
    assert first["state"] == "completed"
    assert first["result"] == {"kind": "archive", "products": 0, "prices": 1,
                               "reference": 0, "skipped": 1, "errors": []}

    other_schema = schema + "_other"
    try:
        async with TestClient(TestServer(create_app(
            postgres_dsn, schema=other_schema, clock=clock, transport=transport, data_dir=tmp_path, archive_dir=share,
            scan_times=("01:00",),
        ))) as other:
            await ready(other)
            await request(other, "GET", path, status=404)
    finally:
        async with api.app[DATABASE].acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{other_schema}" CASCADE')


async def test_background_archive_reconnects_and_reads_prior_results(
    open_client, postgres_dsn, clock, tmp_path, caplog,
):
    api, share, transport = await _client(open_client, postgres_dsn, tmp_path)
    job = await request(api, "POST", _EXPORT, params={"background": "1"}, status=202)
    done = await _wait_job(api, job, lambda status: status["state"] != "running")
    assert done["state"] == "completed" and (share / done["result"]["file"]).is_file()

    failed = await request(api, "POST", _IMPORT, params={"background": "1"},
                           json={"file": "missing.jsonl.gz"}, status=202)
    error = await _wait_job(api, failed, lambda status: status["state"] != "running")
    assert error["state"] == "failed" and error["http_status"] == 404
    await api.close()
    caplog.clear()
    async with DatabaseProxy(postgres_dsn) as proxy:
        restored = await open_client(proxy.dsn, transport=transport, data_dir=tmp_path / "fresh", archive_dir=share,
                                     scan_times=("01:00",))
        async with asyncio.timeout(3):
            while "PostgreSQL недоступний" not in caplog.text:
                await asyncio.sleep(0.01)
        await expect_database(restored, "unavailable", version=0)
        path = f"/api/archive/jobs/{job['id']}"
        await request(restored, "GET", path, status=503)
        await request(restored, "POST", _EXPORT, params={"background": "1"}, status=503)
        proxy.available = True
        clock.advance(timedelta(seconds=5))
        await ready(restored)
        assert await request(restored, "GET", path) == done
        assert await request(restored, "GET", f"/api/archive/jobs/{failed['id']}") == error
        resumed = await request(restored, "POST", _EXPORT, params={"background": "1"}, status=202)
        assert (await _wait_job(restored, resumed, lambda status: status["state"] != "running"))["state"] == "completed"
        await restored.close()


async def test_archive_recovers_abandoned_partial_without_touching_live_export(
    open_client, postgres_dsn, clock, tmp_path,
):
    api, share, transport = await _client(open_client, postgres_dsn, tmp_path)
    async with api.app[DATABASE].acquire() as conn, conn.transaction():
        await conn.execute("LOCK TABLE products IN ACCESS EXCLUSIVE MODE")
        job = await request(api, "POST", _EXPORT, params={"background": "1"}, status=202)
        part = share / f".archive-{job['id']}.part"
        await _wait_job(api, job, lambda status: status["phase"] == "writing" and part.is_file())
        peer = await open_client(postgres_dsn, transport=transport, data_dir=tmp_path, archive_dir=share,
                                 scan_times=("01:00",))
        await ready(peer)
        path = f"/api/archive/jobs/{job['id']}"
        assert (await request(peer, "GET", path))["state"] == "running" and part.is_file()
        assert await conn.fetchval("""
            SELECT pg_terminate_backend(lock.pid, 1000)
            FROM archive_jobs AS job
            JOIN pg_locks AS lock ON lock.locktype = 'advisory' AND lock.granted
                AND lock.classid = 'archive_jobs'::regclass::oid AND lock.objid = job.seq::oid AND lock.objsubid = 2
                AND lock.database = (SELECT oid FROM pg_database WHERE datname = current_database())
            WHERE job.id = $1
            """, job["id"])
        terminal = await _wait_job(peer, job, lambda status: status["state"] != "running")
        assert terminal["state"] == "interrupted"
        assert await request(api, "GET", path) == terminal
        assert not part.exists()
        assert not list(share.glob("*.jsonl.gz"))


async def test_archive_keeps_latest_results_by_completion_without_pruning_active_import(
    open_client, postgres_dsn, clock, tmp_path, sample,
):
    api, share, _ = await _client(open_client, postgres_dsn, tmp_path)
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    header, card, point, *_ = sample["archive_rows"]
    await _import(api, _archive(share, "card.jsonl.gz", [header, card]))
    source = _archive(share, "point.jsonl.gz", [header, card, point])
    async with api.app[DATABASE].acquire() as conn, conn.transaction():
        await conn.fetchval("SELECT product_key FROM products WHERE product_key=$1 FOR UPDATE", card["product_key"])
        job = await request(api, "POST", _IMPORT, params={"background": "1"}, json={"file": source}, status=202)
        await _wait_job(api, job, lambda status: status["phase"] == "products")
        exports = []
        for _ in range(33):
            export = await request(api, "POST", _EXPORT, params={"background": "1"}, status=202)
            exports.append(export)
            assert (await _wait_job(api, export, lambda status: status["state"] != "running"))["state"] == "completed"
        await request(api, "GET", f"/api/archive/jobs/{exports[0]['id']}", status=404)
        assert (await request(api, "GET", f"/api/archive/jobs/{job['id']}"))["state"] == "running"

    assert (await _wait_job(api, job, lambda status: status["state"] != "running"))["state"] == "completed"
    await request(api, "GET", f"/api/archive/jobs/{exports[1]['id']}", status=404)
    assert (await request(api, "GET", f"/api/archive/jobs/{exports[2]['id']}"))["state"] == "completed"


async def test_archive_opens_previous_migration_set_and_accepts_its_archive(
    open_client, postgres_dsn, clock, tmp_path, sample,
):
    old_migrations = tmp_path / "old-migrations"
    old_migrations.mkdir()
    migrations = sorted(MIGRATIONS.glob("*.sql"))
    previous = next(i for i, migration in enumerate(migrations) if migration.name.endswith("_archive_jobs.sql"))
    for migration in migrations[:previous]:
        shutil.copyfile(migration, old_migrations / migration.name)
    transport = ReplayTransport({})
    share = tmp_path / "share"
    share.mkdir()
    old = await open_client(postgres_dsn, migrations=old_migrations, transport=transport,
                            data_dir=tmp_path, archive_dir=share, scan_times=("01:00",))
    await expect_database(old, "ok", version=previous)
    await request(old, "POST", _EXPORT, params={"background": "1"}, status=503)
    await request(old, "GET", "/api/archive/jobs/" + "0" * 32, status=503)
    await old.close()

    current = await open_client(postgres_dsn, transport=transport, data_dir=tmp_path, archive_dir=share,
                                scan_times=("01:00",))
    await expect_database(current, "ok", version=len(migrations))
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    header, card, point, *_ = sample["archive_rows"]
    source = _archive(share, "older.jsonl.gz", [{**header, "schema_version": previous}, card, point])
    assert (await _import(current, source))["prices"] == 1


async def test_online_verdict_projects_each_day_at_one_quantity_without_delivery(
    open_client, postgres_dsn, clock, tmp_path, sample,
):
    api, share, _ = await _client(open_client, postgres_dsn, tmp_path)
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    wholesale = "https://prom.ua/ua/p1386075258-fruktovo-yagidnij-kizilovij.html"
    responses = {
        ("GET", PROM): _response("prom/retail-and-wholesale.html"),
        ("GET", wholesale): _response("prom/wholesale-only.html"),
    }
    service, _ = _online(api, clock, responses)
    await service.save_selection({"revision": 0, "targets": [
        _target("prom", url, kind="listing") for url in (PROM, wholesale)
    ]})
    for job in await service.jobs(clock.today()):
        collector, replay = _online(api, clock, responses)
        assert (await collector.run(job, budget=_budget))["accepted"] == 1
        assert replay.requests == [("GET", job.selection.target.key)]
    header, card, *_ = sample["archive_rows"]
    expected = [
        (("3325549", "1357829570", None), "600", "400", 15),
        (("other-seller", "1357829570", None), "900", "280", 12),
        (("3325549", "1357829570", "v2"), "750", "560", 12),
    ]
    records = [header]
    keys = []
    for ids, base, bulk, threshold in expected:
        sku = online_product_id(*ids)
        key = f"prom:{sku}"
        keys.append(key)
        records.append({**card, "product_key": key, "chain": "prom", "product_id": sku, "url": PROM,
                        "last_seen": (clock.now() - timedelta(days=1)).isoformat()})
        for age in range(1, 15):
            seen = clock.now() - timedelta(days=age)
            terms = [
                {**sample["quantity_terms"][0], "maximum": str(threshold - 1), "price": base},
                {**sample["quantity_terms"][1], "minimum": str(threshold), "price": bulk},
            ]
            records.append({"type": "price", "product_key": key, "scope_id": "*", "day": seen.date().isoformat(),
                            "seen_at": seen.isoformat(), "price": base, "old_price": None, "catalog_seen": True,
                            "watch_seen": False, "from_mcp": False, "winner_source": "catalog",
                            "quantity_terms": terms, "delivery": str(100 * age)})
    result = await _import(api, _archive(share, "online-quantity.jsonl.gz", records))
    assert result["prices"] == 42 and not result["errors"]

    async def history(key, units):
        async with service.history(key, None, quantity=Decimal(units)) as result:
            return result, [point["price"] async for point in result.points]

    retail, series = await history(keys[0], 1)
    assert retail.current_price == 600 and series == [600] * 15
    assert (retail.evaluation.ref_price, retail.evaluation.real_pct, retail.evaluation.verdict,
            retail.evaluation.history_days) == (600, 0, "normal", 14)
    bulk, series = await history(keys[0], 14)
    assert series == [8400] * 14 + [4872]
    assert (bulk.current_price, bulk.evaluation.real_pct, bulk.evaluation.verdict) == (4872, 42, "great")
    bulk, series = await history(keys[0], 15)
    assert series == [6000] * 14 + [5220]
    assert (bulk.evaluation.ref_price, bulk.evaluation.real_pct, bulk.evaluation.verdict) == (6000, 13, "normal")
    for key, price in zip(keys[1:], (3920, 7840), strict=True):
        other, series = await history(key, 14)
        assert (other.state, other.current_price, other.evaluation) == ("stale", None, None)
        assert series == [price] * 14

    wholesale_key = f"prom:{online_product_id('3154791', '1386075258', None)}"
    not_retail, series = await history(wholesale_key, 1)
    assert (not_retail.reason, not_retail.current_price, not_retail.evaluation, series) == (
        "quantity_not_confirmed", None, None, [],
    )
    exact, series = await history(wholesale_key, 36)
    assert (exact.current_price, series) == (792, [792])
    assert exact.evaluation.history_days == 0
    async with service.history(keys[0], 1, quantity=Decimal(14)) as one_day:
        assert one_day.evaluation.history_days == 14
        assert [point["price"] async for point in one_day.points] == [4872]


async def test_archive_restores_history_for_discount_and_local_winner(open_client, postgres_dsn, clock, tmp_path, sample):
    api, share, _ = await _client(open_client, postgres_dsn, tmp_path)
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    header, card, point, *_ = sample["archive_rows"]
    key, scope = point["product_key"], point["scope_id"]
    catalog = sample["observations"]["catalog"]
    annual = []
    for age in range(1, 61):
        seen = clock.now() - timedelta(days=age)
        annual.append({**catalog, "day": seen.astimezone(KYIV).date().isoformat(), "seen_at": seen.isoformat(),
                       "price": "100.00", "old_price": None, "conditional_offer": None, "public_quantity": None})
    initial = await _import(api, _archive(share, "restore-baseline.jsonl.gz", [header, card, *annual]))
    assert initial["prices"] == 60 and not initial["errors"]
    db = api.app[DATABASE]
    history = (await db.history_batch({(key, scope)}, clock.today()))[key, scope]
    offer = Offer(card["chain"], scope, "store", card["product_id"], card["title"], Decimal("80"),
                  "https://example.invalid/milk", "in_stock", clock.now())
    discount = evaluate(offer, history, today=clock.today())
    assert discount.history_days == 60 and discount.verdict == "great" and "short_history" not in discount.flags

    for archived in annual[:2]:
        when = datetime.fromisoformat(archived["seen_at"])
        async with db.acquire() as conn, conn.transaction():
            # Зворотний порядок від конкурентного сценарію: спочатку архів.
            await write_page(conn, [DailyPoint(key, scope, DailyFacts(
                price=Decimal("97"), old_price=None, seen_at=when + timedelta(hours=1),
                from_mcp=True, winner_source="watch"), True, False)], retention_day=clock.today())
            if archived is annual[0]:
                # Два публічні факти в ту саму мить: виграє стеження, а не каталог.
                await write_page(conn, [DailyPoint(key, scope, DailyFacts(
                    price=Decimal("90"), old_price=None, seen_at=when, from_mcp=False, winner_source="watch"),
                    True, False)], retention_day=clock.today())
    # Новіша локальна публічна ціна не замінюється старішим публічним фактом з імпорту.
    stale = {**annual[0], "seen_at": (datetime.fromisoformat(annual[0]["seen_at"]) - timedelta(hours=1)).isoformat()}
    older_card = {**card, "title": "Стара картка", "last_seen": "2026-11-01T12:00:00+00:00"}
    replay = await _import(api, _archive(share, "stale.jsonl.gz", [header, stale, older_card]))
    assert (replay["products"], replay["skipped"], replay["errors"]) == (0, 1, [])
    newer_card = {**card, "title": "Молоко 800 г", "last_seen": clock.now().isoformat(), "size_value": "800"}
    assert (await _import(api, _archive(share, "card.jsonl.gz", [header, newer_card])))["products"] == 1
    output = await request(api, "POST", _EXPORT)
    rows = _rows(share, output["file"])
    assert rows[1]["title"] == newer_card["title"] and rows[1]["size_value"] == "800.000"
    prices = {r["day"]: r for r in rows if r.get("type") == "price"}
    for archive_point, winner, price in zip(annual[:2], ("watch", "catalog"), ("90.00", "100.00"), strict=True):
        row = prices[archive_point["day"]]
        assert row["watch_seen"] and row["catalog_seen"] and not row["from_mcp"]
        assert (row["winner_source"], row["price"]) == (winner, price)
    assert prices[annual[1]["day"]]["package"]["size_value"] == "900"


@pytest.mark.parametrize("expired", ["watch", "catalog"])
async def test_archive_retention_applies_after_both_in_file_memberships(
    open_client, postgres_dsn, clock, tmp_path, sample, expired,
):
    api, share, _ = await _client(open_client, postgres_dsn, tmp_path)
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    header, card, *_ = sample["archive_rows"]
    db = api.app[DATABASE]
    async with db.acquire() as conn:
        await conn.executemany("INSERT INTO settings(key,value) VALUES($1,$2) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",
                               [("policy.history_retention_days", 90 if expired == "watch" else 365),
                                ("policy.catalog_retention_days", 91 if expired == "catalog" else 365)])
    seen = clock.now() - timedelta(days=120)
    day = seen.astimezone(KYIV).date().isoformat()
    catalog = {**sample["observations"]["catalog"], "day": day, "seen_at": seen.isoformat()}
    watch = {**sample["observations"]["watch_mcp"], "day": day, "seen_at": (seen + timedelta(hours=1)).isoformat()}
    observations = [watch, catalog] if expired == "watch" else [catalog, watch]
    expired_only = {**observations[0], "scope_id": "short-only"}
    result = await _import(api, _archive(share, "retained.jsonl.gz", [header, card, *observations, expired_only]))
    assert (result["products"], result["prices"], result["skipped"], result["errors"]) == (1, 1, 1, [])
    output = await request(api, "POST", _EXPORT)
    assert _rows(share, output["file"])[2:] == [{**catalog, "watch_seen": True, "quantity_terms": []}]
