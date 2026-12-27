from datetime import timedelta

from price_radar.app.package_history import checked_gtin
from price_radar.app.reference.storage import cleanup
from price_radar.app.server import DATABASE

from test_price_collection import Catalogue, METRO, read_png, request, scan
from test_product_panel_search import configure
from test_store_discovery import drive


async def test_reference_csv_changes_only_reference_and_cleanup_restores_original_chart(
    open_client, postgres_dsn, clock, tmp_path,
):
    catalogue = Catalogue()
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",),
                            archive_dir=tmp_path, data_dir=tmp_path, reference_sources=())
    last = await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    key = (await drive(clock, catalogue.watch(api, clock)))["product_key"]
    await drive(clock, scan(api, clock, last))
    today = clock.today()
    gtin = checked_gtin(catalogue.ean)
    assert gtin is not None
    history_params = {"product_key": key, "store_id": METRO, "days": 90}
    chart_params = {"store_id": METRO, "days": 90}
    chart_path = f"/api/chart/{key}.png"

    async def history():
        return await request(api, "GET", "/api/history", params=history_params)

    async def evaluation():
        clock.advance(timedelta(seconds=1))
        payload = await drive(clock, request(api, "GET", "/api/search", params={
            "q": "гречка", "chain": "metro", "evaluate": "true",
        }))
        offer, = payload["offers"]
        return offer["evaluation"]

    async def restore(name, *, status=200):
        return await request(api, "POST", "/api/archive/import", status=status, json={"file": name})

    own = await history()
    before = await evaluation()
    original = await read_png(api, chart_path, (800, 400), params=chart_params)
    assert own["reference"] == []
    assert len(own["points"]) == 1 and before["history_days"] == 0  # Сьогоднішня точка ще не є базою оцінки.

    header = "source_name,chain,gtin,day,price,old_price,promo,region\n"
    days = [today - timedelta(days=age) for age in range(14, 0, -1)]
    rows = [f"winter,metro,{gtin},{day},32.25,,no,Київ\n" for day in days]
    rows += [f"winter,metro,{gtin},{days[0]},777,,unknown,Львів\n", rows[0],
             f"winter,unknown,{gtin},{days[0]},100,,no,Київ\n",
             f"winter,metro,invalid,{days[0]},100,,no,Київ\n"]
    (tmp_path / "reference.csv").write_text(header + "".join(rows), encoding="utf-8")
    imported = await restore("reference.csv")
    assert {key: imported[key] for key in ("kind", "products", "prices", "reference", "skipped")} == {
        "kind": "reference", "products": 0, "prices": 0, "reference": 15, "skipped": 3,
    }
    assert imported["errors"] == [{"line": 18, "reason": "unknown_chain"},
                                  {"line": 19, "reason": "invalid_gtin"}]
    assert (await restore("reference.csv"))["reference"] == 0
    await restore("../reference.csv", status=400)
    (tmp_path / "bad.csv").write_text("not,a,header\n" + rows[0], encoding="utf-8")
    await restore("bad.csv", status=400)
    conflict = f"disputed,metro,{gtin},{days[0]},32.25,,no,Київ\n"
    (tmp_path / "conflict.csv").write_text(header + conflict * 129 + conflict.replace("32.25", "20.00"),
                                           encoding="utf-8")
    disputed = await restore("conflict.csv")
    assert (disputed["reference"], disputed["skipped"]) == (0, 130)
    assert disputed["errors"] == [{"line": line, "reason": "conflict"} for line in range(2, 22)]

    result = await history()
    series = {row["region"]: row for row in result.pop("reference")}
    assert result == {key: value for key, value in own.items() if key != "reference"}
    kyiv = series["Київ"]
    assert (kyiv["source"], kyiv["source_scope"], kyiv["price_kind"]) == ("file:winter", "city:київ", "unknown")
    assert [(row["day"], row["price"]) for row in kyiv["points"]] == [(str(day), 32.25) for day in days]
    assert series["Львів"]["points"][0]["price"] == 777
    with_note = await evaluation()
    assert with_note.pop("reference") == {
        "source": "file:winter", "chain": "metro", "source_scope": "city:київ", "region": "Київ",
        "price_kind": "unknown", "median_90d": 32.25, "days": 14,
    }
    assert with_note["reasons"][:-1] == before["reasons"]
    assert "Довідково" in with_note["reasons"][-1]
    assert {**with_note, "reasons": before["reasons"]} == before
    assert await read_png(api, chart_path, (800, 400), params=chart_params) != original

    async with api.app[DATABASE].acquire() as conn:
        assert await cleanup(conn, {"file:winter": today}) == 15
    assert await history() == own
    assert await evaluation() == before
    assert await read_png(api, chart_path, (800, 400), params=chart_params) == original
