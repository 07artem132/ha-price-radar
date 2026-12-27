import json
from datetime import UTC, datetime, timedelta

from yarl import URL

from price_radar.app.clock import ManualClock
from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from tools.derzhstat_d10 import (
    CSV_TYPE, DONETSK, FIXTURES, KEY, MILK, SLICES, UA, XML_DATA, check, data_url,
    read_history, read_rows,
)


async def test_recorded_derzhstat_monthly_series_preserve_units_region_and_gaps():
    csv = (FIXTURES / "prices.csv").read_bytes()
    projected_rows = read_rows(csv.decode("utf-8"))
    lines = csv.splitlines(keepends=True)
    assert len(projected_rows) == len(lines) - 1
    by_key = {tuple(row[field] for field in KEY): line
              for row, line in zip(projected_rows, lines[1:], strict=True)}
    replies = {}
    for region, representative, *months in SLICES:
        body = lines[0] + b"".join(by_key[region, representative, month] for month in months)
        replies["GET", str(URL(data_url(region, representative, *months)))] = HttpResponse(
            200, body, {"Content-Type": CSV_TYPE},
        )
    revision_url = data_url(UA, MILK, "2025-M01", includeHistory="true")
    replies["GET", str(URL(revision_url))] = HttpResponse(
        200, (FIXTURES / "history.xml").read_bytes(), {"Content-Type": XML_DATA},
    )
    clock = ManualClock(datetime(2026, 12, 26, tzinfo=UTC))
    http = HttpClient(ReplayTransport(replies), clock, MemoryPauseStore())
    rows = []
    for region, representative, *months in SLICES:
        reply = await http.request("GET", data_url(region, representative, *months))
        rows.extend(read_rows(reply.body.decode("utf-8")))
        clock.advance(timedelta(seconds=1))
    reply = await http.request("GET", revision_url)
    history = read_history(reply.body.decode("utf-8"))
    codes = json.loads((FIXTURES / "codelists.json").read_text(encoding="utf-8"))
    check(rows, codes, history)
    cells = {(row["REGION"], row["TIME_PERIOD"]): row["OBS_VALUE"]
             for row in rows if row["GOODS_SERVICES_TYPE"] == MILK}
    assert cells[DONETSK, "2022-M04"] == ""
    assert cells[UA, "2022-M04"] == "31.46"
    assert len(history) == 1 and history[0]["validFromDate"] is None
