import importlib
import json
import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from freezegun import freeze_time
from homeassistant import config_entries
from homeassistant.components import persistent_notification, repairs
from homeassistant.const import CONF_URL, STATE_UNAVAILABLE
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry, issue_registry
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

DOMAIN = "price_radar"
URL = "http://local-price-radar:8097"
ROOT = Path(__file__).resolve().parents[2]
SETTINGS = {"radius_km": 8, "chains": [], "min_real_discount": 21}


def golden(name):
    return json.loads((ROOT / "tests/fixtures/api" / f"{name}.json").read_text(encoding="utf-8"))


class FakeAddonClient:
    def __init__(self, error):
        self.error = error
        self.health = {"api_version": 1, "database": "ok", "last_scan": "2025-01-20T22:30:04+00:00"}
        self.watches = golden("watchlist")
        self.stores = golden("stores")
        self.settings = []
        self.online = True
        self.polls = 0

    async def async_health(self):
        self.polls += 1
        if not self.online:
            raise self.error("cannot_connect")
        return self.health.copy()

    async def async_chains(self):
        return [{"id": "metro", "name": "METRO"}, {"id": "avrora", "name": "Аврора"}, {"id": "eva", "name": "EVA"}]

    async def async_set_settings(self, settings):
        self.settings.append(settings)

    async def async_watchlist(self):
        return self.watches

    async def async_stores(self):
        return self.stores


@pytest.fixture
def installation(hass, monkeypatch, enable_custom_integrations, tmp_path):
    config = tmp_path
    monkeypatch.setattr(hass.config, "config_dir", str(config))
    integration = config / "custom_components" / DOMAIN
    shutil.copytree(ROOT / "price_radar/integration" / DOMAIN, integration)
    monkeypatch.syspath_prepend(str(config))
    import custom_components

    monkeypatch.setattr(custom_components, "__path__", [str(integration.parent)])
    monkeypatch.setattr(hass.config, "latitude", 50.4501)
    monkeypatch.setattr(hass.config, "longitude", 30.5234)
    return integration


@pytest.fixture
def addon(installation, monkeypatch):
    client = importlib.import_module("custom_components.price_radar.client")
    fake = FakeAddonClient(client.AddonError)
    monkeypatch.setattr(client, "AddonClient", lambda session, url: fake)
    return fake


async def install(hass, url=URL):
    entry = MockConfigEntry(domain=DOMAIN, title="Ціновий радар", unique_id=DOMAIN,
                            data={CONF_URL: url}, options=SETTINGS)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = entity_registry.async_get(hass)
    watch_id = registry.async_get_entity_id("sensor", DOMAIN, "watch_1")
    return registry, watch_id


@pytest.mark.parametrize("source", [config_entries.SOURCE_USER, config_entries.SOURCE_HASSIO])
async def test_discovery_and_settings(hass, addon, source):
    info = (HassioServiceInfo({"host": "local-price-radar", "port": 8097}, "Ціновий радар", "local_price_radar", "example")
            if source == config_entries.SOURCE_HASSIO else None)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": source}, data=info)
    if info:
        assert result["step_id"] == "hassio_confirm"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    else:
        assert result["step_id"] == "user"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL})
    assert result["step_id"] == "settings"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], SETTINGS)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.settings == [{**SETTINGS, "latitude": 50.4501, "longitude": 30.5234}]
    duplicate = await hass.config_entries.flow.async_init(DOMAIN, context={"source": source}, data=info)
    assert duplicate["type"] is FlowResultType.ABORT
    assert duplicate["reason"] == "already_configured"


async def test_real_client_reads_shared_api_contract(hass, installation, socket_enabled):
    responses = {
        "/health": {"api_version": 1, "database": "ok", "last_scan": "2025-01-20T22:30:04+00:00"},
        "/api/watchlist": golden("watchlist"),
        "/api/stores": golden("stores"),
    }
    received = []

    async def get_payload(request):
        return web.json_response(responses[request.path])

    async def post_settings(request):
        received.append(await request.json())
        return web.json_response(responses["/api/stores"])

    server = web.Application()
    for route in responses:
        server.router.add_get(route, get_payload)
    server.router.add_post("/api/settings", post_settings)
    async with TestServer(server) as endpoint:
        _, watch_id = await install(hass, str(endpoint.make_url("/")))
        assert hass.states.get(watch_id).state == "90.0"
        assert received == [{**SETTINGS, "latitude": 50.4501, "longitude": 30.5234}]


async def test_options_send_updated_settings(hass, addon):
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    settings = {"radius_km": 12, "chains": ["eva"], "min_real_discount": 32}
    result = await hass.config_entries.options.async_configure(result["flow_id"], settings)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.settings[-1] == {**settings, "latitude": 50.4501, "longitude": 30.5234}


async def test_cannot_connect(hass, addon):
    addon.online = False
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL})
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}


async def tick(hass, frozen, minutes):
    target = dt_util.utcnow() + timedelta(minutes=minutes, seconds=1)
    async_fire_time_changed(hass, target)
    frozen.move_to(target)
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.fixture
def frozen():
    with freeze_time("2025-01-21T00:00:00Z", real_asyncio=True) as clock:
        yield clock


async def test_watch_survives_catalogue_and_connection_failures(hass, addon, frozen):
    registry, watch_id = await install(hass)
    state = hass.states.get(watch_id)
    assert state.state == "90.0"
    assert state.attributes["unit_of_measurement"] == "UAH"
    assert state.attributes["last_seen"] == "2025-01-20T06:00:03+00:00"
    assert state.attributes["stock"] == "out_of_stock"
    assert state.attributes["entity_picture"] == golden("watchlist")[0]["best"]["image"]
    last_scan = registry.async_get_entity_id("sensor", DOMAIN, "last_scan")
    assert hass.states.get(last_scan).state == "2025-01-20T22:30:04+00:00"

    addon.online = False
    await tick(hass, frozen, 30)
    for delay in (2, 5, 10, 15):
        count = addon.polls
        await tick(hass, frozen, delay - 1)
        assert addon.polls == count
        await tick(hass, frozen, delay)
        assert addon.polls == count + 1
        assert hass.states.get(watch_id).state == "90.0"

    await tick(hass, frozen, 360)
    assert hass.states.get(watch_id).state == STATE_UNAVAILABLE
    addon.online = True
    await tick(hass, frozen, 15)
    assert hass.states.get(watch_id).state == "90.0"
    addon.watches = []
    await tick(hass, frozen, 30)
    assert registry.async_get(watch_id) is None
    assert hass.states.get(watch_id) is None
    addon.watches = golden("watchlist")
    await tick(hass, frozen, 30)
    watch_id = registry.async_get_entity_id("sensor", DOMAIN, "watch_1")
    assert hass.states.get(watch_id).state == "90.0"


@pytest.mark.parametrize(("health", "issue"), [
    ({"api_version": 2}, "api_version_unsupported"),
    ({"api_version": 0}, "addon_outdated"),
    ({"database": "schema_newer"}, "addon_outdated"),
])
async def test_incompatible_addon_preserves_last_price(hass, addon, health, issue, frozen):
    _, watch_id = await install(hass)
    addon.health.update(health)
    addon.watches = []
    await tick(hass, frozen, 30)
    assert issue_registry.async_get(hass).async_get_issue(DOMAIN, issue)
    assert hass.states.get(watch_id).state == "90.0"


async def test_database_repair_survives_reload_and_clears_after_recovery(hass, addon, frozen):
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    addon.health["database"] = "unavailable"
    issues = issue_registry.async_get(hass)
    await tick(hass, frozen, 30)
    assert not issues.async_get_issue(DOMAIN, "database_unavailable")
    await tick(hass, frozen, 20)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await tick(hass, frozen, 11)
    assert issues.async_get_issue(DOMAIN, "database_unavailable")
    addon.health["database"] = "ok"
    await tick(hass, frozen, 15)
    assert not issues.async_get_issue(DOMAIN, "database_unavailable")


async def test_update_prompts_for_restart(hass, addon, installation):
    notices = []
    persistent_notification.async_register_callback(hass, lambda event, ids: notices.append((event, set(ids))))
    persistent_notification.async_create(hass, "Перезапустіть", notification_id="price_radar_restart")
    await install(hass)
    assert (persistent_notification.UpdateType.REMOVED, {"price_radar_restart"}) in notices

    file = installation / "manifest.json"
    manifest = json.loads(file.read_text(encoding="utf-8"))
    file.write_text(json.dumps({**manifest, "version": "99.0.0"}), encoding="utf-8")
    persistent_notification.async_create(hass, "Перезапустіть", notification_id="price_radar_restart")
    await hass.async_block_till_done(wait_background_tasks=True)
    issue = issue_registry.async_get(hass).async_get_issue(DOMAIN, "restart_required")
    assert issue and issue.is_fixable

    restarts = []

    @callback
    def restart(call):
        restarts.append(call.service)

    hass.services.async_register("homeassistant", "restart", restart)
    manager = repairs.repairs_flow_manager(hass)
    result = await manager.async_init(DOMAIN, data={"issue_id": "restart_required"})
    assert result["step_id"] == "confirm"
    assert restarts == []
    result = await manager.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert restarts == ["restart"]
