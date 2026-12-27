from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
import pytest

from price_radar.app.bootstrap import BootstrapError, Record, daily_point, read_admissions, read_manifest, reference_entry, verify_part
from price_radar.app.bootstrap_build import build_release, normalize_own_observations
from price_radar.app.bootstrap_records import daily_record
from price_radar.app.bootstrap_store import LocalBootstrapStore
from price_radar.app.reference.storage import apply_release, write_page
from price_radar.app.server import DATABASE, REFERENCE_SESSION
from tools.build_bootstrap import main

from test_price_collection import Catalogue, METRO, request
from test_product_history import offer_at
from test_product_panel_search import configure
from test_silpo import LOCAL

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "history"
_INPUT_SHA = sha256(b"synthetic public observations").hexdigest()
_SIGNER = Ed25519PrivateKey.generate()


@pytest.fixture
def admissions():
    return read_admissions((_FIXTURES / "bootstrap-admissions.json").read_bytes())


@pytest.fixture
def sample():
    return json.loads((_FIXTURES / "daily-v1.json").read_text(encoding="utf-8"))


def _entry(row, *, level="B", source="public-probe", geography="kyiv", revision=None, evidence="exact_public", row_id="r1"):
    wire = dict(record=row, level=level, source=source, geography=geography, source_revision=revision,
                evidence=evidence, row_id=row_id, input_sha256=_INPUT_SHA, rules_version="d11-v1")
    if row["type"] in {"price", "reference", "comparison"}:
        wire["currency"] = "UAH"
    return wire


def _selection(records, *, revision=1, released_on="2026-12-20", source_revisions=None, **extra):
    return dict(format="price-radar-public-selection", version=1, revision=revision, released_on=released_on,
                schema_version=27, taxonomy_version="test-1", categories={"dairy": "Молочні"}, records=records,
                source_revisions=source_revisions or {}, **extra)


def _build(tmp_path, admissions, records, *, label="r1", base=None, archives=None, **kwargs):
    output = tmp_path / label
    data = _selection(records, **kwargs)
    result = build_release(json.dumps(data, ensure_ascii=False).encode(), output, admissions=admissions,
                           base_directory=base, withdrawal_snapshots=archives, signing_key=_SIGNER)
    return output, result


def _read(directory, manifest):
    rows = {}
    for part in manifest.parts:
        with verify_part(directory / part.name, manifest, part) as checked:
            for item in checked.rows:
                if isinstance(item, Record):
                    assert item.key not in rows
                    rows[item.key] = item
    return rows


def _reference(*, price="31,20", scope="city:kyiv", kind="retail", source="minfin", fact_day="2026-11-15", gtin="4820000195461"):
    return dict(type="reference", source=source, chain="silpo", gtin=gtin, day=fact_day, source_scope=scope,
                price_kind=kind, price=price, source_url="https://index.minfin.com.ua/synthetic/milk", category="dairy")


def _ref_entry(row, revision, *, row_id="ref", geography="kyiv"):
    return _entry(row, level="C", source=row["source"], geography=geography, revision=revision,
                  evidence="explicit_withdrawal" if row["type"] == "tombstone" else "exact_variant", row_id=row_id)


def test_02_local_a_keeps_public_b_winner_and_both_memberships(sample):
    local = sample["observations"]["watch_mcp"]
    public = sample["observations"]["catalog"]
    _, card, _, other_area, _ = sample["archive_rows"]
    for entries in ((local, public), (public, local)):
        rows, conflicts = normalize_own_observations([("A" if item is local else "B", item) for item in entries] + [("B", other_area)])
        assert not conflicts
        assert [(row.scope_id, row.facts.price) for row in rows] == [("kyiv-01", Decimal("105.25")), ("lviv-02", Decimal("107.50"))]
        assert rows[0].watch_seen and rows[0].catalog_seen
        assert rows[0].day == date(2026, 12, 15) and rows[0].facts.package["size_value"] == "900" != card["size_value"]
        assert rows[0].facts.seen_at.microsecond == 123456
    ambiguous, conflicts = normalize_own_observations([("A", sample["observations"]["catalog_conflict"]), ("B", public)])
    assert ambiguous == () and conflicts == (("silpo:milk-001", "kyiv-01", date(2026, 12, 15)),)


@pytest.mark.parametrize("store", [LOCAL, METRO])
def test_exact_retail_scope_round_trips_in_daily_fact_and_admissions(admissions, sample, store):
    public = sample["observations"]["catalog"]
    row = dict(public, scope_id=store, package=dict(public["package"], store_id=store))
    point = daily_point(row)
    restored = daily_point(daily_record(point))
    assert (restored.scope_id, restored.facts.package["store_id"], restored.day) == (
        store, store, date(2026, 12, 15),
    )

    metadata = admissions["public-probe"].metadata()
    allowed = json.dumps({"public-probe": dict(metadata, scopes=[["silpo", store, "kyiv"]])}).encode()
    assert read_admissions(allowed)["public-probe"].scopes == (("silpo", store, "kyiv"),)

    bad_store = store + "/private"
    with pytest.raises(BootstrapError, match="invalid_identifier"):
        daily_point(dict(row, scope_id=bad_store))
    with pytest.raises(BootstrapError, match="invalid_identifier"):
        read_admissions(json.dumps({"public-probe": dict(metadata, scopes=[["silpo", bad_store, "kyiv"]])}).encode())


def test_selection_keeps_a_private_and_c_d_e_out_of_own_history(tmp_path, admissions, sample):
    _, card, _, other_area, _ = sample["archive_rows"]
    own = sample["observations"]["catalog"]
    analog = dict(_reference(), type="comparison", source="example-analog", source_url="https://analog.example.invalid/example")
    stats = dict(type="statistic", source="example-stat", series_code="milk", measure="avg_price", territory_code="UA",
                 unit="UAH_per_kg", granularity="month", period="2026-11", value="32,105", source_url="https://stats.example.invalid/milk")
    records = [_entry(dict(card, category="dairy"), geography="all"), _entry(own), _entry(own),
               _entry(other_area, geography="lviv"), _entry(sample["observations"]["watch_mcp"], level="A"),
               _entry(dict(own, account_token="forbidden")),
               _entry(dict(own, package=dict(own["package"], private_address="forbidden"))),
               _entry(dict(own, product_key="silpo:other", day="2026-12-14")),
               _ref_entry(_reference(), 1), _ref_entry(_reference(kind="loyalty"), 1),
               _ref_entry(_reference(scope="city:lviv"), 1, geography="lviv"),
               _ref_entry(_reference(gtin="4820000195462"), 1),
               _ref_entry(_reference(source="kwrd"), 1),
               _entry(analog, level="D", source="example-analog", revision=1, evidence="comparison_only"),
               _entry(stats, level="E", source="example-stat", geography="ua", revision=1, evidence="official_series")]
    options = dict(source_revisions={"minfin": 1, "example-stat": 1, "example-analog": 1})
    first, result = _build(tmp_path, admissions, records, **options)
    second, _ = _build(tmp_path, admissions, list(reversed(records)), label="repeated", **options)
    assert {f.name: f.read_bytes() for f in (first / "snapshot").iterdir()} == {f.name: f.read_bytes() for f in (second / "snapshot").iterdir()}
    rows = _read(first / "snapshot", result.snapshot)
    assert [(item.line, item.reason) for item in result.rejected] == [
        (5, "private_level"), (6, "unapproved_fields"), (7, "unapproved_fields"), (8, "invalid_daily_key"),
        (12, "invalid_gtin"), (13, "source_not_admitted"),
    ]
    points = [daily_point(row.record) for row in rows.values() if row.record["type"] == "price"]
    assert {point.scope_id for point in points} == {"lviv-02", "kyiv-01"}
    assert {point.facts.package["size_value"] for point in points} == {"900"}
    comparison, = [entry for entry in rows.values() if entry.level == "D"]
    assert comparison.record["type"] == "comparison" and "product_key" not in comparison.record
    with pytest.raises(BootstrapError, match="not_reference_entry"):
        reference_entry(comparison, release_id=result.snapshot.sha256)
    statistic, = [entry.record for entry in rows.values() if entry.level == "E"]
    assert statistic["period"] == "2026-11" and "day" not in statistic and statistic["value"] == "32.105"
    assert {(item.record["source_scope"], item.record["price_kind"]) for item in rows.values() if item.level == "C"} == {
        ("city:kyiv", "retail"), ("city:kyiv", "loyalty"), ("city:lviv", "retail"),
    }
    price = next(part for part in result.snapshot.parts if part.kind == "price" and part.geography == "kyiv")
    deps = {part.kind for part in result.snapshot.parts if part.name in price.depends_on}
    assert price.categories == ("dairy",) and deps == {"dictionary", "product"}
    with pytest.raises(BootstrapError, match="source_not_admitted"):
        read_manifest((first / "snapshot" / "manifest.json").read_bytes(), max_schema_version=27)


def test_public_online_sellers_and_quantity_tiers_remain_separate(tmp_path, admissions, sample):
    cards = []
    points = []
    for item in sample["online_keys"][:2]:
        product_id = item["product_id"]
        key = f"market:{product_id}"
        cards.append(_entry(dict(type="product", product_key=key, chain="market", product_id=product_id, title="Синтетичне молоко",
                                 ean="036000291452", last_seen="2026-12-15T07:00:00Z"), geography="all"))
        points.append(_entry(dict(type="price", product_key=key, scope_id="*", day="2026-12-15", watch_seen=False,
                                  catalog_seen=True, price="95", seen_at="2026-12-15T07:00:00Z", from_mcp=False,
                                  winner_source="catalog", quantity_terms=sample["quantity_terms"]), geography="ua"))
    output, result = _build(tmp_path, admissions, cards + points)
    assert result.rejected == ()
    rows = _read(output / "snapshot", result.snapshot).values()
    assert {row.record["ean"] for row in rows if row.record["type"] == "product"} == {"0036000291452"}
    prices = [daily_point(row.record) for row in rows if row.record["type"] == "price"]
    assert {row.product_key for row in prices} == {item["record"]["product_key"] for item in points}
    assert all([(tier.minimum, tier.price) for tier in row.facts.quantity_terms] ==
               [(Decimal(1), Decimal(95)), (Decimal(12), Decimal(80))] for row in prices)


def test_conflict_is_quarantined_instead_of_selecting_by_order(tmp_path, admissions, sample):
    public = sample["observations"]["catalog"]
    card = sample["archive_rows"][1]
    records = [_entry(card, geography="all"), _entry(public), _entry(dict(public, price="1.30"), row_id="conflict")]
    output, result = _build(tmp_path, admissions, records)
    assert [(item.line, item.reason) for item in result.rejected] == [(2, "equal_rank_conflict"), (3, "equal_rank_conflict")]
    assert all(item.record["type"] != "price" for item in _read(output / "snapshot", result.snapshot).values())


def test_d3_dates_are_shared_with_direct_parser(tmp_path, admissions):
    gtin = "4823005209379"
    body = (f"Ціни оновлено 16 грудня о 04:57 за Києвом. Мережі: місто Київ.\n\n"
            f"Бренд: Синтетичний; штрихкод {gtin}.\n\n- VARUS: 33,90 ₴ (акція до 7 січня, без акції 46,90 ₴)\n")
    def captured(date, text, row_id):
        return _entry(dict(type="pereplata_snapshot", gtin=gtin, city="Київ", body=text, fetched_at=date),
                      level="C", source="pereplata", revision=1, evidence="date_from_d3", row_id=row_id)
    rows = [captured(f"2026-12-{day}T07:00:00Z", body, str(day)) for day in (16, 17)]
    rows.append(captured("2026-12-17T07:00:00Z", body.split(". ", 1)[1], "undated"))
    r1, result = _build(tmp_path, admissions, rows, source_revisions={"pereplata": 1})
    entry, = _read(r1 / "snapshot", result.snapshot).values()
    point = entry.record
    assert (point["day"], point["promo_until"], point["old_price"]) == ("2026-12-16", "2027-01-07", "46.9")
    assert entry.input_sha256 == sha256(body.encode()).hexdigest()
    assert [item.line for item in result.rejected] == [3]


def test_old_corrections_and_full_withdrawal_match_snapshot_and_delta(tmp_path, admissions):
    kyiv = _reference()
    lviv = _reference(scope="city:lviv", price="31.01")
    r1, first = _build(tmp_path, admissions, [_ref_entry(kyiv, 1), _ref_entry(lviv, 1, geography="lviv")], source_revisions={"minfin": 1})
    r2, second = _build(tmp_path, admissions, [], label="r2", base=r1 / "snapshot", revision=2,
                        released_on="2026-12-21", source_revisions={"minfin": 2},
                        withdraw_releases=[dict(source="minfin", revision=1, row_id="withdraw-r1")])
    r3, third = _build(tmp_path, admissions, [_ref_entry(dict(kyiv, price="27.42"), 3), _ref_entry(lviv, 1, geography="lviv")],
                       label="r3", base=r2 / "snapshot", revision=3, released_on="2026-12-22", source_revisions={"minfin": 3})
    assert second.delta.base_revision == first.snapshot.revision
    assert second.delta.base_sha256 == first.snapshot.sha256
    assert second.delta.source_bases == {"minfin": 1}
    tombstones = _read(r2 / "delta", second.delta)
    assert {entry.source_revision for entry in tombstones.values()} == {2}
    assert {entry.record["type"] for entry in tombstones.values()} == {"tombstone"}
    assert all(part.categories == () and part.has_uncategorized for part in second.delta.parts if part.kind == "tombstone")
    active = _read(r1 / "snapshot", first.snapshot)
    active.update(tombstones)
    active.update(_read(r3 / "delta", third.delta))
    assert active == _read(r3 / "snapshot", third.snapshot)
    assert {entry.record["type"] for entry in active.values()} == {"reference", "tombstone"}
    assert {(entry.geography, entry.partition[-1], entry.source_revision) for entry in active.values()} == {
        ("kyiv", "2026-11", 3), ("lviv", "2026-11", 2),
    }


def test_withdrawal_of_older_release_includes_keys_reissued_since_then(tmp_path, admissions):
    original = _reference()
    gap = dict(source="minfin", chain="silpo", geography="lviv", month="2026-11", reason="not_collected")
    r1, _ = _build(tmp_path, admissions, [_ref_entry(original, 1)], source_revisions={"minfin": 1}, coverage_gaps=[gap])
    r2, _ = _build(tmp_path, admissions, [_ref_entry(dict(original, price="29.10"), 2)], label="r2",
                   base=r1 / "snapshot", revision=2, released_on="2026-12-21", source_revisions={"minfin": 2})
    options = dict(label="r3", base=r2 / "snapshot", revision=3, released_on="2026-12-22", source_revisions={"minfin": 3},
                   withdraw_releases=[dict(source="minfin", revision=1, row_id="withdraw-r1")])
    with pytest.raises(BootstrapError, match="withdrawal_requires_historical_snapshot"):
        _build(tmp_path, admissions, [], **options)
    r3, result = _build(tmp_path, admissions, [], archives={("minfin", 1): r1 / "snapshot"}, **options)
    marker, = _read(r3 / "delta", result.delta).values()
    assert marker.source_revision == 3 and marker.record["type"] == "tombstone"
    assert marker.record["day"] == original["day"]
    assert [item.wire for item in result.delta.gaps] == [gap]


def test_cli_refuses_backup_and_reader_refuses_corruption(tmp_path, admissions, sample, capsys):
    selection = tmp_path / "selection.json"
    key = Ed25519PrivateKey.generate()
    private_pem = tmp_path / "ed25519.pem"
    private_pem.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    flags = ["--admissions", str(_FIXTURES / "bootstrap-admissions.json"), "--signing-key", str(private_pem)]
    selection.write_text(json.dumps(sample["archive_rows"][0]), encoding="utf-8")
    assert main([str(selection), str(tmp_path / "denied"), *flags]) == 2
    assert "price-radar-archive" not in capsys.readouterr().err
    assert not (tmp_path / "denied").exists()
    example = _FIXTURES / "bootstrap-selection.json"
    output = tmp_path / "ready"
    assert main([str(example), str(output), *flags]) == 0
    manifest_path = output / "snapshot" / "manifest.json"
    data = manifest_path.read_bytes()

    def checked(directory, kind):
        store = LocalBootstrapStore(directory, key=key.public_key(), admissions=admissions, staging=tmp_path / "stage")
        return store.manifest(kind, max_schema_version=27, today=date(2026, 12, 21))

    manifest = checked(output, "snapshot")
    summary = json.loads(capsys.readouterr().out)
    assert summary["snapshot_sha256"] == manifest.sha256 and not summary["rejected"]
    facts = _read(output / "snapshot", manifest)
    price, = [daily_point(row.record) for row in facts.values() if row.record["type"] == "price"]
    assert price.scope_id == LOCAL
    next_selection = json.loads(example.read_bytes()) | dict(revision=2, released_on="2026-12-21", records=[])
    selection.write_text(json.dumps(next_selection), encoding="utf-8")
    following = tmp_path / "next"
    base = ["--base-snapshot", str(output / "snapshot")]
    assert main([str(selection), str(following), *flags, *base]) == 0
    delta = checked(following, "delta")
    assert (delta.base_sha256, delta.head_sha256) == (manifest.sha256, checked(following, "snapshot").sha256)
    manifest_path.write_bytes(data + b"\n")
    assert main([str(selection), str(tmp_path / "tampered"), *flags, *base]) == 2
    assert json.loads(capsys.readouterr().err)["error"] == "invalid_signature"
    assert not (tmp_path / "tampered").exists()
    with pytest.raises(BootstrapError, match="unsupported_schema"):
        read_manifest(data, admissions=admissions, max_schema_version=26)
    part = next(part for part in manifest.parts if part.kind == "reference")
    path = output / "snapshot" / part.name
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(BootstrapError):
        with verify_part(path, manifest, part):
            pytest.fail("A corrupted part must not reach the activation boundary")


async def test_verified_daily_delta_preserves_own_history_and_fences_late_price(tmp_path, admissions, open_client, postgres_dsn, clock):
    catalogue = Catalogue()
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",))
    await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    gtin = "4823005209379"
    offer = replace(offer_at(clock), ean=gtin)
    db = api.app[DATABASE]
    await db.record_observation(offer, clock.now())
    params = {"product_key": offer.product_key, "store_id": METRO}
    baseline = await request(api, "GET", "/api/history", params=params)
    # Синтетичний операторський допуск цього ряду; не змінює production DEFAULT_ADMISSIONS.
    admissions = dict(admissions, minfin=replace(admissions["minfin"], scopes=(("metro", "unknown", "ua"),)))
    point = dict(_reference(scope="unknown", fact_day=clock.today().isoformat(), gtin=gtin), chain="metro")
    first, r1 = _build(tmp_path, admissions, [_ref_entry(point, 1, geography="ua")], released_on=clock.today().isoformat(),
                       source_revisions={"minfin": 1})
    second, r2 = _build(tmp_path, admissions, [], label="r2", base=first / "snapshot", revision=2,
                        released_on=(clock.today() + timedelta(days=1)).isoformat(), source_revisions={"minfin": 2},
                        withdraw_releases=[dict(source="minfin", revision=1, row_id="withdraw-r1")])
    fact, = [reference_entry(row, release_id=r1.snapshot.sha256) for row in _read(first / "snapshot", r1.snapshot).values()]
    marker, = [reference_entry(row, release_id=r2.delta.sha256) for row in _read(second / "delta", r2.delta).values()]
    async with db.acquire() as conn:
        await apply_release(conn, "minfin", r1.snapshot.source_revisions["minfin"], [fact], current_session=api.app[REFERENCE_SESSION])
    history = await request(api, "GET", "/api/history", params=params)
    series, = history["reference"]
    assert series["points"][0]["price"] == 31.2
    async with db.acquire() as conn:
        await apply_release(conn, "minfin", r2.delta.source_revisions["minfin"], [marker],
                            base_revision=r2.delta.source_bases["minfin"], current_session=api.app[REFERENCE_SESSION])
        await write_page(conn, [replace(fact.point, price=Decimal("1"), fetched_at=clock.now() + timedelta(hours=1))])
    assert await request(api, "GET", "/api/history", params=params) == baseline
