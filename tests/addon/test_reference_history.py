from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from PIL import Image

from price_radar.app.reference.pereplata import parse_pereplata, pereplata_query
from price_radar.app.reference.storage import (
    IndexEntry, ReferencePoint, Tombstone, VerifiedFact, apply_release, cleanup, iter_archive, read_index,
    reference_key, write_index, write_page,
)
from price_radar.app.server import DATABASE, REFERENCE_SESSION

from test_price_collection import Catalogue, METRO, OTHER, read_png, request
from test_product_history import offer_at, panel_history
from test_product_panel_search import configure, ingress
from test_store_discovery import drive, open_ready

GTIN = "4823005209379"


async def test_reference_is_independent_and_keeps_regions_kinds_and_missing_days(open_client, postgres_dsn, clock):
    catalogue = Catalogue()
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",))
    await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    offer = replace(offer_at(clock), ean=GTIN)
    db = api.app[DATABASE]
    await db.remember_products([offer])
    params = {"product_key": offer.product_key, "store_id": METRO}
    baseline = await request(api, "GET", "/api/history", params=params)
    assert baseline["points"] == baseline["reference"] == []

    def parse(city, price):
        query = pereplata_query(GTIN, city)
        text = (f"Ціни оновлено 20 січня о 06:00 за Києвом. Мережі: місто {city}.\n\n"
                f"Бренд: Тест; штрихкод {GTIN}.\n\n- METRO: {price} ₴\n- VARUS: 99,00 ₴\n")
        result = parse_pereplata(text, query, clock.now())
        assert not result.diagnostics
        return result.points

    today = clock.today()
    kyiv, other_chain = parse("Київ", "45,00")
    lviv, _ = parse("Львів", "46,00")
    different_kind = replace(kyiv, price_kind="card", price=Decimal("42"))
    past = replace(kyiv, day=today - timedelta(days=2), price=Decimal("43"),
                   source_updated_at=kyiv.source_updated_at - timedelta(days=2))
    invalid = replace(kyiv, gtin="036000291453")
    async with db.acquire() as conn:
        result = await write_page(conn, (kyiv, other_chain, lviv, different_kind, past, invalid))
        assert (result.written, result.skipped, result.errors) == (5, 0, ((6, "invalid_gtin"),))
        replay = await write_page(conn, (replace(kyiv, fetched_at=kyiv.fetched_at + timedelta(hours=7)),
                                         replace(kyiv, source_updated_at=None, price=Decimal("1"))))
        assert (replay.written, replay.repeated, replay.stale) == (0, 1, 1)
        conflict = await write_page(conn, (replace(kyiv, price=Decimal("9")),))
        assert (conflict.written, conflict.conflicts, conflict.errors) == (0, 1, ((1, "conflict"),))

    history = await request(api, "GET", "/api/history", params=params)
    rows = history.pop("reference")
    assert history == {key: val for key, val in baseline.items() if key != "reference"}
    by_scope = {(row["source_scope"], row["price_kind"]): row for row in rows}
    assert set(by_scope) == {("city:kyiv", "unknown"), ("city:kyiv", "card"), ("city:lviv", "unknown")}
    kyiv_row = by_scope["city:kyiv", "unknown"]
    assert (kyiv_row["region"], kyiv_row["source_url"], kyiv_row["via_match"]) == ("Київ", kyiv.source_url, False)
    assert by_scope["city:lviv", "unknown"]["region"] == "Львів"
    assert [(point["day"], point["price"]) for point in kyiv_row["points"]] == [
        (past.day.isoformat(), 43.0), (today.isoformat(), 45.0),
    ]
    assert (await request(api, "GET", "/api/history", params={**params, "store_id": OTHER}))["reference"] == []
    finite = await request(api, "GET", "/api/history", params={**params, "days": "1"})
    assert all(point["day"] == today.isoformat() for row in finite["reference"] for point in row["points"])

    # Без ряду мережі в потрібному вікні довідка може показати іншу мережу того самого GTIN.
    async with db.acquire() as conn:
        assert await cleanup(conn, {"pereplata": today + timedelta(days=1)}) == 5
        await write_page(conn, (other_chain,))
    fallback, = (await request(api, "GET", "/api/history", params=params))["reference"]
    assert fallback["chain"] == "varus" and not fallback["via_match"]


async def test_undated_csv_replay_keeps_its_identity_and_cannot_replace_a_conflict(open_client, postgres_dsn, clock):
    api = await open_ready(open_client, postgres_dsn, Catalogue().transport, scan_times=("01:00",))
    point = ReferencePoint("file:manual", "metro", "036000291452", "unknown", "unknown",
                           clock.today(), Decimal("7.00"))
    conflicting = replace(point, price=Decimal("8.00"))
    async with api.app[DATABASE].acquire() as conn, conn.transaction():
        page = await write_page(conn, (point, conflicting))
        assert (page.written, page.repeated, page.conflicts) == (0, 0, 2)
        assert [row async for row in iter_archive(conn, sources={"file:manual"})] == []
        first = await write_page(conn, (point,))
        repeated = await write_page(conn, (replace(point, gtin="0036000291452"), conflicting))
        assert (first.written, repeated.written, repeated.repeated, repeated.conflicts) == (1, 0, 1, 1)
        bad_source = await write_page(conn, (replace(point, source="unknown"),))
        assert bad_source.errors == ((1, "unknown_source"),)
        row, = [row async for row in iter_archive(conn, sources={"file:manual"})]
        assert (row["gtin"], row["price"], row["source_url"], row["fetched_at"]) == (
            "0036000291452", Decimal("7.00"), None, None,
        )
        assert row["row_id"]


@pytest.mark.parametrize("snapshot", [False, True])
async def test_reference_withdrawal_is_durable_and_fenced_after_restart(open_client, postgres_dsn, clock, snapshot):
    catalogue = Catalogue()
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",))
    await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    offer = replace(offer_at(clock), ean=GTIN)
    db = api.app[DATABASE]
    await db.record_observation(offer, clock.now())
    params = {"product_key": offer.product_key, "store_id": METRO}
    initial = await request(api, "GET", "/api/history", params=params)
    chart_path = f"/api/chart/{offer.product_key}.png"
    initial_png = await read_png(api, chart_path, (800, 400), params={"store_id": METRO})
    today = clock.today()
    point = ReferencePoint("pereplata", "metro", GTIN, "city:kyiv", "unknown", today, Decimal("39.99"),
                           source_url=pereplata_query(GTIN, "Київ").url, region="Київ", fetched_at=clock.now())
    neighbor = replace(point, source_scope="city:lviv", region="Львів", source_url=pereplata_query(GTIN, "Львів").url)
    first, other = VerifiedFact(point, 1, "R1"), VerifiedFact(neighbor, 1, "R1")
    tombstone = Tombstone(reference_key(point), 2, "R2")
    if not snapshot:
        async with db.acquire() as conn:
            await apply_release(conn, "pereplata", 1, (first, other), current_session=api.app[REFERENCE_SESSION])
        assert len((await request(api, "GET", "/api/history", params=params))["reference"]) == 2
        assert await read_png(api, chart_path, (800, 400), params={"store_id": METRO}) != initial_png
    await api.close()
    api = await open_ready(open_client, postgres_dsn, catalogue.transport, scan_times=("01:00",))
    assert await request(api, "GET", "/api/history", params=params) == initial
    assert await read_png(api, chart_path, (800, 400), params={"store_id": METRO}) == initial_png
    db = api.app[DATABASE]
    async with db.acquire() as conn:
        result = await apply_release(conn, "pereplata", 2, (tombstone, other) if snapshot else (tombstone,),
                                     base_revision=None if snapshot else 1, current_session=api.app[REFERENCE_SESSION])
        assert result.withdrawn == 1
    withdrawn = await request(api, "GET", "/api/history", params=params)
    assert withdrawn["points"] == initial["points"] and withdrawn["ref_price"] == initial["ref_price"]
    lviv, = withdrawn["reference"]
    assert lviv["source_scope"] == "city:lviv"
    async with db.acquire() as conn:
        late = replace(point, fetched_at=clock.now() + timedelta(hours=1), price=Decimal("4"))
        result = await write_page(conn, (first, late, tombstone, VerifiedFact(late, 2, "R2")))
        assert (result.written, result.withdrawn, result.stale, result.repeated) == (0, 0, 3, 1)
        async with conn.transaction():
            records = [row async for row in iter_archive(conn, sources=("pereplata",), session_id=api.app[REFERENCE_SESSION])]
        assert [(row["source_scope"], row["revision"], row["tombstone"]) for row in records] == [
            ("city:kyiv", 2, True), ("city:lviv", 1, False),
        ]
    assert await request(api, "GET", "/api/history", params=params) == withdrawn
    async with db.acquire() as conn:
        assert await cleanup(conn, {"pereplata": today + timedelta(days=1)}) == 1
        assert (await write_page(conn, (first, other, late))).skipped == 3
        assert (await apply_release(conn, "pereplata", 1, (first,))).stale == 1
        await apply_release(conn, "pereplata", 3, (VerifiedFact(late, 3, "R3"),), base_revision=2,
                            current_session=api.app[REFERENCE_SESSION])
    fixed = await request(api, "GET", "/api/history", params=params)
    restored, = fixed["reference"]
    assert restored["points"] == [{"day": today.isoformat(), "price": 4, "old_price": None, "promo": "unknown"}]
    assert fixed["points"] == initial["points"]


async def test_reference_display_does_not_supply_checkout_price_or_own_history(
    open_client, postgres_dsn, clock, tmp_path,
):
    catalogue = Catalogue()
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    gtin = catalogue.ean.removeprefix("0")
    key = f"metro:{catalogue.ean}"
    offer = replace(offer_at(clock), product_id=catalogue.ean, ean=gtin)
    params = {"product_key": key, "store_id": METRO}
    today = clock.today()
    url = pereplata_query(gtin, "Київ").url

    async def evaluated(path):
        result = await drive(clock, request(api, "GET", path, params={"q": "гречка", "evaluate": "true"}))
        row = next(row for row in result["offers"] if row["product_key"] == key)
        return {field: row[field] for field in ("price", "old_price", "stock", "personal", "evaluation")}

    async def plan_line():
        result = await drive(clock, request(api, "POST", "/api/plan", json={
            "items": [{"product_key": key, "amount": 1}], "criteria": {"chains": ["metro"]},
        }))
        store, = result["stores"]
        item, = store["items"]
        return item

    async def chart(status=200, **kwargs):
        async with api.get(f"/api/chart/{key}.png", params={**params, "days": "all", **kwargs}) as reply:
            assert reply.status == status
            assert reply.headers["Cache-Control"] == "no-store"
            if status == 200:
                with Image.open(BytesIO(await reply.read())) as png:
                    assert (png.format, png.size) == ("PNG", (800, 400))
                    assert png.info["Reference 1"] == f"Pereplata · МЕТРО (довідково)\n{url}"
                    png.verify()

    endpoints = ("/api/search", "/api/compare")
    initial = [await evaluated(path) for path in endpoints]
    baseline = await request(api, "GET", "/api/history", params=params)
    assert baseline["points"] == baseline["reference"] == []
    await chart(status=404)
    original_item = await plan_line()

    point = ReferencePoint("pereplata", "metro", gtin, "city:kyiv", "card", today, Decimal("2.50"),
                           source_url=url, region="Київ", fetched_at=clock.now())
    facts = tuple(VerifiedFact(replace(point, day=today - timedelta(days=age)), 1, "R1")
                  for age in range(1, 15))
    async with api.app[DATABASE].acquire() as conn:
        assert (await apply_release(conn, "pereplata", 1, facts, current_session=api.app[REFERENCE_SESSION])).written == 14

    await chart()
    await chart(status=404, store_id=OTHER)
    for path, before in zip(endpoints, initial, strict=True):
        shown = await evaluated(path)
        evaluation = shown["evaluation"]
        assert evaluation.pop("reference") == {
            "source": "pereplata", "chain": "metro", "region": "Київ", "source_scope": "city:kyiv",
            "price_kind": "card", "median_90d": 2.5, "days": 14,
        }
        assert evaluation["reasons"].pop() == (
            "Довідково: за даними Pereplata звична ціна в МЕТРО — 2.50 ₴ (Київ; ціна з карткою)"
        )
        assert shown == before
    planned = await plan_line()
    assert (planned["price"], planned["sum"], planned["verdict"]) == (
        original_item["price"], original_item["sum"], original_item["verdict"],
    )
    history = await request(api, "GET", "/api/history", params=params)
    row, = history.pop("reference")
    assert history == {field: value for field, value in baseline.items() if field != "reference"}
    assert row["source_url"] == url
    async with ingress(api, clock, tmp_path) as panel:
        result = await panel_history(panel, offer, "all")
        assert result["points"] == [] and result["summary"]["ref_price"] is None
        assert result["reference_from_day"] == (today - timedelta(days=14)).isoformat()
        assert result["reference"] == [{**row, "label": "Pereplata · МЕТРО (довідково)"}]

        tombstones = tuple(Tombstone(reference_key(fact.point), 2, "R2") for fact in facts)
        async with api.app[DATABASE].acquire() as conn:
            result = await apply_release(conn, "pereplata", 2, tombstones, base_revision=1,
                                         current_session=api.app[REFERENCE_SESSION])
            assert result.withdrawn == 14
        await chart(status=404)
        assert await request(api, "GET", "/api/history", params=params) == baseline
        assert "reference" not in await panel_history(panel, offer, "all")
    assert [await evaluated(path) for path in endpoints] == initial


async def test_reference_index_refresh_keeps_completed_backfill_for_unchanged_mapping(open_client, postgres_dsn, clock):
    api = await open_ready(open_client, postgres_dsn, Catalogue().transport, scan_times=("01:00",))
    async with api.app[DATABASE].acquire() as conn:
        now = clock.now()
        item = IndexEntry(f"metro:{GTIN}", {"url": "https://index.minfin.com.ua/?k=milk"}, now, now)
        other = IndexEntry("discarded", {"url": "https://index.minfin.com.ua/?k=old"}, now)
        await write_index(conn, "minfin", (item, other))
        current = replace(item, checked_at=now + timedelta(days=7), backfilled_at=None)
        await write_index(conn, "minfin", (current,), replace=True)
        assert await read_index(conn, "minfin") == {item.key: replace(current, backfilled_at=now)}
        changed = replace(current, ref={"url": "https://index.minfin.com.ua/?k=other"})
        await write_index(conn, "minfin", (changed,), replace=True)
        assert await read_index(conn, "minfin") == {item.key: changed}
