import json
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import asyncpg
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from price_radar.app.analysis import evaluate
from price_radar.app.bootstrap_build import build_release
from price_radar.app.bootstrap_store import LocalBootstrapStore
from price_radar.app.catalog.scope import taxonomy_version
from price_radar.app.catalog.taxonomy import CATEGORIES
from price_radar.app.http import ReplayTransport
from price_radar.app.providers.base import Offer
from price_radar.app.reference.public import read_history
from price_radar.app.server import BOOTSTRAP, DATABASE, REFERENCE_SESSION, create_app

from test_archive import _EXPORT, _archive, _import, _rows, sample  # noqa: F401 - pytest fixture
from test_bootstrap_package import _ref_entry, _reference, _selection, admissions  # noqa: F401 - pytest fixture
from test_price_collection import Catalogue, request
from test_product_panel import ready
from test_product_panel_search import configure
from test_reference_collection import quota
from test_silpo import LOCAL, catalog, catalog_ready, control


def _set_sample_date(clock):
    clock.advance(datetime.fromisoformat("2026-12-21T08:00:00+00:00") - clock.now())


async def _own(api, clock, card, point):
    scope = point["product_key"], point["scope_id"]
    history = (await api.app[DATABASE].history_batch({scope}, clock.today())).get(scope, [])
    offer = Offer(card["chain"], point["scope_id"], "store", card["product_id"], card["title"], Decimal("80"),
                  "https://example.invalid/milk", "in_stock", clock.now())
    return history, evaluate(offer, history, today=clock.today()).verdict


async def _export(api, share):
    result = await request(api, "POST", _EXPORT)
    rows = _rows(share, result["file"])
    assert result["reference"] == sum(row.get("type") == "reference" for row in rows)
    return result["file"], rows


async def test_reference_archive_round_trip_on_clean_database_does_not_change_own_history(
    open_client, postgres_dsn, clock, tmp_path, sample,
):
    _set_sample_date(clock)
    share = tmp_path / "share"
    share.mkdir()
    transport = ReplayTransport({})
    options = dict(data_dir=tmp_path, archive_dir=share, scan_times=("01:00",), reference_sources=[])
    api = await open_client(postgres_dsn, transport=transport, **options)
    await ready(api)
    header, card, point, neighbor, reference = sample["archive_rows"]
    result = await _import(api, _archive(share, "owned.jsonl.gz", [header, card, point, neighbor]))
    assert (result["products"], result["prices"], result["errors"]) == (1, 2, [])
    own = await _own(api, clock, card, point)

    unsigned = dict(reference, source="minfin", source_url="https://index.minfin.com.ua/milk",
                    revision=1, release_id="a" * 64)
    private = dict(unsigned, revision=None, release_id=None, source_url=unsigned["source_url"] + "?token=secret")
    result = await _import(api, _archive(share, "reference.jsonl.gz", [header, reference, unsigned, private]))
    assert (result["reference"], result["prices"], result["errors"]) == (1, 0, [
        {"line": 3, "reason": "unverified_reference_revision"}, {"line": 4, "reason": "invalid_public_url"},
    ])
    assert await _own(api, clock, card, point) == own
    filename, exported = await _export(api, share)
    row, = [row for row in exported if row.get("type") == "reference"]
    assert {key: row[key] for key in reference} == reference
    assert "revision" not in row and "release_id" not in row
    prices = [row for row in exported if row.get("type") == "price"]
    assert [(row["scope_id"], row["price"], row["package"]["size_value"]) for row in prices] == [
        ("kyiv-01", "105.25", "900"), ("lviv-02", "107.50", "900"),
    ]

    clean_schema = f"radar_ref_{uuid4().hex}"
    target = create_app(postgres_dsn, schema=clean_schema, clock=clock, transport=ReplayTransport({}), **options)
    try:
        async with TestClient(TestServer(target)) as clean:
            await ready(clean)
            assert await _import(clean, filename) == {
                "kind": "archive", "products": 1, "prices": 2, "reference": 1, "skipped": 0, "errors": [],
            }
            assert await _own(clean, clock, card, point) == own
            assert (await _export(clean, share))[1] == exported
            repeated = await _import(clean, filename)
            assert (repeated["products"], repeated["reference"], repeated["skipped"], repeated["errors"]) == (0, 0, 2, [])
            assert await _own(clean, clock, card, point) == own
    finally:
        connection = await asyncpg.connect(postgres_dsn)
        try:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{clean_schema}" CASCADE')
        finally:
            await connection.close()
    assert transport.requests == []


def _signed_release(root, key, admissions, selection, *, base=None):
    result = build_release(json.dumps(selection).encode(), root, admissions=admissions,
                           base_directory=base, signing_key=key)
    assert result.rejected == ()
    return result.snapshot.sha256


async def test_archive_requires_current_exact_membership_and_r2_blocks_stale_rows_after_restart(
    open_client, postgres_dsn, clock, tmp_path, sample, admissions,
):
    _set_sample_date(clock)
    share = tmp_path / "share"
    share.mkdir()
    root = tmp_path / "repository"
    key = Ed25519PrivateKey.generate()
    reference = dict(_reference(), fetched_at="2026-11-16T11:10:00+00:00",
                     source_updated_at="2026-11-15T12:00:00+00:00", region="Київ")
    sibling = dict(reference, source_scope="city:lviv", price="30.05", region="Львів")
    taxonomy = taxonomy_version({category.key: category.parent for category in CATEGORIES})
    first = _selection([_ref_entry(reference, 1), _ref_entry(sibling, 1, geography="lviv", row_id="neighbor")],
                       source_revisions={"minfin": 1})
    r1 = _signed_release(root, key, admissions, dict(first, taxonomy_version=taxonomy))
    r2_path = tmp_path / "r2"
    record_key = {name: reference[name] for name in ("source", "chain", "gtin", "source_scope", "price_kind", "day")}
    marker = dict(record_key, type="tombstone")
    second = _selection([_ref_entry(marker, 2, row_id="withdraw-ref")], revision=2, released_on="2026-12-21",
                        source_revisions={"minfin": 2})
    r2 = _signed_release(r2_path, key, admissions, dict(second, taxonomy_version=taxonomy), base=root / "snapshot")

    store = LocalBootstrapStore(root, key=key.public_key(), admissions=admissions, staging=tmp_path / "staging")
    catalogue = Catalogue()
    catalogue.responses.update({**catalog(), control(LOCAL): catalog_ready(LOCAL)})
    options = dict(transport=catalogue.transport, data_dir=tmp_path, archive_dir=share, scan_times=("01:00",),
                   reference_sources=[], bootstrap_store=store)
    api = await open_client(postgres_dsn, **options)
    await configure(api, clock, catalogue, chains=["silpo"], store_overrides={"silpo": LOCAL})
    header, card, point, *_ = sample["archive_rows"]
    assert (await _import(api, _archive(share, "owned.jsonl.gz", [header, card, point])))["prices"] == 1
    own = await _own(api, clock, card, point)

    async def visible(client):
        async with client.app[DATABASE].acquire() as conn:
            return await read_history(conn, card["product_key"], card["chain"], LOCAL,
                                      datetime.fromisoformat(reference["day"]).date(), clock.today(),
                                      session_id=client.app[REFERENCE_SESSION])

    await quota(api, clock, tmp_path)
    await api.app[BOOTSTRAP].start()
    await api.app[BOOTSTRAP].refresh()
    assert (await api.app[BOOTSTRAP].status())["state"] == "complete"
    assert {row["source_scope"] for row in await visible(api)} == {"city:kyiv", "city:lviv"}
    backup, exported = await _export(api, share)
    kyiv, = [row for row in exported if row.get("source_scope") == "city:kyiv"]
    assert (kyiv["revision"], kyiv["release_id"], kyiv["fetched_at"], kyiv["source_updated_at"],
            kyiv["row_id"], kyiv["rules_version"]) == (1, r1, reference["fetched_at"], reference["source_updated_at"],
                                                       "ref", "d11-v1")
    assert len(kyiv["input_sha256"]) == 64
    genuine = await _import(api, _archive(share, "genuine.jsonl.gz", [header, kyiv]))
    assert (genuine["reference"], genuine["skipped"], genuine["errors"]) == (0, 1, [])

    archive_key = dict(record_key, type="reference")
    claims = [dict(kyiv, revision=3), dict(kyiv, price="0.01"), dict(kyiv, row_id="not-a-member"),
              dict(kyiv, fetched_at="2026-12-20T12:00:00+00:00"),
              dict(archive_key, revision=1, release_id=r1, tombstone=True)]
    rejected = await _import(api, _archive(share, "false-membership.jsonl.gz", [header, *claims]))
    assert rejected["reference"] == 0 and rejected["skipped"] == 0
    assert rejected["errors"] == [{"line": i, "reason": "unverified_reference_revision"} for i in range(2, 7)]

    (root / "snapshot").rename(tmp_path / "r1-snapshot")
    (r2_path / "snapshot").rename(root / "snapshot")
    (r2_path / "delta").rename(root / "delta")
    await api.app[BOOTSTRAP].refresh()
    late = {k: v for k, v in kyiv.items() if k not in {"revision", "release_id"}}
    late["fetched_at"] = clock.now().isoformat()
    late_name = _archive(share, "late-direct.jsonl.gz", [header, late])

    async def assert_withdrawn(client):
        assert [row["source_scope"] for row in await visible(client)] == ["city:lviv"]
        old = await _import(client, backup)
        assert (old["reference"], old["skipped"], [err["reason"] for err in old["errors"]]) == (
            0, 2, ["unverified_reference_revision"],
        )
        late_result = await _import(client, late_name)
        assert (late_result["reference"], late_result["skipped"], late_result["errors"]) == (0, 1, [])
        tombstone, = [row for row in (await _export(client, share))[1] if row.get("source_scope") == "city:kyiv"]
        assert tombstone == dict(archive_key, revision=2, release_id=r2, tombstone=True)
        name = _archive(share, "genuine-tombstone.jsonl.gz", [header, tombstone])
        applied = await _import(client, name)
        assert (applied["reference"], applied["skipped"], applied["errors"]) == (0, 1, [])
        assert await _own(client, clock, card, point) == own
        assert [row["source_scope"] for row in await visible(client)] == ["city:lviv"]

    await assert_withdrawn(api)
    previous_session = api.app[REFERENCE_SESSION]
    await api.close()
    restarted = await open_client(postgres_dsn, **options)
    await ready(restarted)
    assert restarted.app[REFERENCE_SESSION] != previous_session
    await restarted.app[BOOTSTRAP].refresh()
    await assert_withdrawn(restarted)
