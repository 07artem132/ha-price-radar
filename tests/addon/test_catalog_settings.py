import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from price_radar.app.analysis import evaluate
from price_radar.app.settings import MIN_REAL_DISCOUNT, SCHEMA_VERSION, PolicyRegistry

from test_discount_analysis import OFFER, TODAY, history
from test_price_collection import Catalogue, request
from test_storage import expect_database, health


async def read_policy(client):
    return (await request(client, "GET", "/api/settings"))["policy"]


async def write_policy(client, policy, values, *, status=200, **section):
    result = await request(client, "POST", "/api/settings", status=status, json={"policy": {
        "schema_version": policy["schema_version"], "revision": policy["revision"], "values": values, **section,
    }})
    return result["policy"] if status == 200 else result


async def test_catalog_defaults_and_live_chain_inheritance(open_client, postgres_dsn):
    client = await open_client(postgres_dsn, transport=Catalogue().transport)
    await expect_database(client, "ok")
    initial = await read_policy(client)
    defaults = {
        "catalog_enabled": False, "catalog_analysis_enabled": True, "catalog_show_enabled": True,
        "catalog_window": ["01:00", "06:00"], "catalog_request_interval_seconds": 1,
        "catalog_host_budget": 900, "catalog_zakaz_host_budget": 3600, "catalog_scan_buffer_seconds": 60,
        "catalog_retention_days": "unlimited", "catalog_compression_enabled": True,
        "catalog_compression_after_days": 14, "catalog_publication_hours": 36, "catalog_sensor_limit": 20,
    }
    assert {key: initial["global"][key] for key in defaults} == {
        key: {"value": value, "source": "default"} for key, value in defaults.items()
    }
    assert initial["chains"]["metro"]["catalog_host_budget"] == {"value": 3600, "source": "default"}
    assert initial["chains"]["silpo"]["catalog_host_budget"] == {"value": 900, "source": "default"}

    fixture = Path(__file__).parents[1] / "fixtures/api/catalog-settings-policy.json"
    expected = json.loads(fixture.read_text(encoding="utf-8"))["policy"]
    configured = await write_policy(client, initial, expected["values"])
    assert await read_policy(client) == configured
    for key in ("schema_version", "revision", "pending_retention", "values"):
        assert configured[key] == expected[key]
    assert {key: configured["global"][key] for key in expected["global"]} == expected["global"]
    for chain, fields in expected["chains"].items():
        assert {key: configured["chains"][chain][key] for key in fields} == fields

    inherited = await write_policy(client, configured, {
        "catalog_window_overrides": {}, "catalog_host_budget_overrides": None,
    })
    assert inherited["chains"]["metro"]["catalog_window"] == inherited["global"]["catalog_window"]
    assert inherited["chains"]["metro"]["catalog_host_budget"] == configured["chains"]["megamarket"]["catalog_host_budget"]
    assert inherited["chains"]["metro"]["catalog_show_enabled"] == configured["chains"]["metro"]["catalog_show_enabled"]
    assert (await health(client)).get("last_scan") is None
    await client.close()
    client = await open_client(postgres_dsn, transport=Catalogue().transport)
    await expect_database(client, "ok")
    assert await read_policy(client) == inherited


async def test_catalog_patch_rejects_conflicts_and_fixed_verdict_fields_atomically(open_client, postgres_dsn):
    client = await open_client(postgres_dsn, transport=Catalogue().transport)
    await expect_database(client, "ok")
    configured = await write_policy(client, await read_policy(client), {
        "catalog_window": ["23:00", "02:00"], "catalog_window_overrides": {"metro": ["00:00", "01:30"]},
        "catalog_request_interval_seconds_overrides": {"metro": 2},
        "catalog_host_budget_overrides": {"metro": 1200},
    })
    for values, field in (
        ({"catalog_request_interval_seconds": 0.99}, "catalog_request_interval_seconds"),
        ({"catalog_request_interval_seconds": 2.5}, "catalog_request_interval_seconds_overrides"),
        ({"catalog_window": ["23:00", "01:00"]}, "catalog_window_overrides"),
        ({"catalog_window_overrides": {"metro": ["01:00", "00:00"]}}, "catalog_window_overrides"),
        ({"catalog_window": ["01:00", "01:00"]}, "catalog_window"),
        ({"catalog_zakaz_host_budget": 1100}, "catalog_host_budget_overrides"),
        ({"catalog_host_budget_overrides": {"silpo": 901}}, "catalog_host_budget_overrides"),
        ({"catalog_enabled_overrides": {"unknown": True}}, "catalog_enabled_overrides"),
        ({"catalog_scan_buffer_seconds_overrides": {"metro": 120}}, "catalog_scan_buffer_seconds_overrides"),
        ({"catalog_retention_days": 90}, "catalog_retention_days"),
        ({"catalog_sensor_limit": 21}, "catalog_sensor_limit"),
        ({"catalog_enrichment_daily_budget": 41}, "catalog_enrichment_daily_budget"),
        ({"catalog_enrichment_daily_budget": 1.5}, "catalog_enrichment_daily_budget"),
        ({"catalog_enrichment_enabled": "true"}, "catalog_enrichment_enabled"),
        ({"catalog_publication_hours": 37}, "catalog_publication_hours"),
        ({"fake_real_discount": 10}, "fake_real_discount"),
        ({"history_days": 7}, "history_days"),
    ):
        result = await write_policy(client, configured, {"catalog_show_enabled": False, **values}, status=400)
        assert result["field"] == field
        assert await read_policy(client) == configured

    # Once the new limits and overrides agree, they can be changed in one transaction.
    updated = await write_policy(client, configured, {
        "catalog_window": ["23:00", "01:00"], "catalog_window_overrides": {"metro": ["23:30", "01:00"]},
        "catalog_request_interval_seconds": 2.5, "catalog_request_interval_seconds_overrides": {"metro": 3},
        "catalog_zakaz_host_budget": 1100, "catalog_host_budget_overrides": {"metro": 1000},
    })
    assert updated["chains"]["metro"]["catalog_window"]["value"] == ["23:30", "01:00"]
    assert updated["chains"]["metro"]["catalog_host_budget"]["value"] == 1000


async def test_catalog_shortening_is_confirmed_separately_and_d13_stays_protected(open_client, postgres_dsn):
    client = await open_client(postgres_dsn, transport=Catalogue().transport)
    await expect_database(client, "ok")
    initial = await read_policy(client)
    configured = await write_policy(client, initial, {"history_retention_days": 240},
                                    confirm_retention={"history_retention_days": 240})
    assert configured["pending_retention"]["shortenings"] == {"history_retention_days": 240}
    changes = {"catalog_retention_days": 91, "catalog_compression_enabled": False}
    rejected = await write_policy(client, configured, changes, status=400)
    assert rejected == {"error": "unconfirmed_retention", "field": "confirm_retention"}
    assert await read_policy(client) == configured
    rejected = await write_policy(client, configured, changes, status=400,
                                  confirm_retention={"catalog_retention_days": 92})
    assert rejected["error"] == "unconfirmed_retention"
    shortened = await write_policy(client, configured, changes, confirm_retention={"catalog_retention_days": 91})
    assert shortened["global"]["catalog_retention_days"] == {"value": 91, "source": "ha_global"}
    assert shortened["global"]["catalog_compression_enabled"] == {"value": False, "source": "ha_global"}
    assert shortened["global"]["history_retention_days"] == configured["global"]["history_retention_days"]
    assert shortened["pending_retention"] == configured["pending_retention"]
    assert await read_policy(client) == shortened

    for key, value in (("catalog_collection_mode", "selected"), ("catalog_included_categories", ["cheese"]),
                       ("catalog_excluded_categories", ["pet_food"])):
        assert key not in shortened["global"]
        result = await write_policy(client, shortened, {key: value, "catalog_enabled": True}, status=403)
        assert result == {"error": "admin_required", "field": key}
        assert await read_policy(client) == shortened
    reset = await write_policy(client, shortened, {"catalog_retention_days": None})
    assert reset["global"]["catalog_retention_days"] == initial["global"]["catalog_retention_days"]
    assert reset["pending_retention"] == configured["pending_retention"]


@pytest.mark.parametrize(("price", "earlier_low", "low_verdict", "high_verdict"), [
    (80, False, "great", "normal"), (85, True, "good", "normal"), (91, False, "fake", "fake"),
])
def test_catalog_threshold_changes_only_the_recommendation(price, earlier_low, low_verdict, high_verdict):
    registry = PolicyRegistry(("metro", "silpo"), {})
    state = registry.patch({}, {"schema_version": SCHEMA_VERSION, "revision": 0, "values": {
        "min_real_discount": 30, "min_real_discount_overrides": {"metro": 15},
    }})
    points = history((1, 75, None), (13, 100, None)) if earlier_low else history((14, 100, None))
    offer = replace(OFFER, price=Decimal(price), old_price=Decimal(160))
    at_15 = evaluate(offer, points, today=TODAY,
                     min_real_discount=registry.resolve(MIN_REAL_DISCOUNT.key, state["values"], {}, "metro")["value"])
    at_30 = evaluate(replace(offer, chain="silpo"), points, today=TODAY,
                     min_real_discount=registry.resolve(MIN_REAL_DISCOUNT.key, state["values"], {}, "silpo")["value"])
    assert (at_15.verdict, at_30.verdict) == (low_verdict, high_verdict)
    assert at_15.flags == at_30.flags
    assert {"inflated_old_price", "overstated_discount"} <= set(at_15.flags)
    assert (at_15.history_days, at_30.history_days) == (14, 14)
