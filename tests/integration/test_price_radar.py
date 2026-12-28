import asyncio
import importlib
import io
import json
import shutil
from base64 import b64decode
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

import pytest
import voluptuous as vol
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from freezegun import freeze_time
from homeassistant import config_entries
from homeassistant.components import persistent_notification, repairs
from homeassistant.components.http.auth import async_sign_path
from homeassistant.components.mcp_server.server import create_server
from homeassistant.components.notify import BaseNotificationService
from homeassistant.components.notify.legacy import NOTIFY_SERVICES
from homeassistant.components.todo.const import TodoListEntityFeature
from homeassistant.const import ATTR_SUPPORTED_FEATURES, CONF_URL, STATE_UNAVAILABLE
from homeassistant.core import Context, callback
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound, ServiceValidationError, Unauthorized
from homeassistant.helpers import config_validation as ha_cv, entity_registry, issue_registry, llm, translation
from homeassistant.helpers.script import Script
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image
from pytest_homeassistant_custom_component.common import MockConfigEntry

from price_radar.app.browser import AbHost

DOMAIN = "price_radar"
URL = "http://local-price-radar:8097"
ROOT = Path(__file__).resolve().parents[2]
SETTINGS = {"radius_km": 8, "chains": [], "min_real_discount": 21}
RECEIPT_URL = "https://check.checkbox.ua/00000000-0000-4000-8000-000000000091"
RECEIPT_TEXT = "Крупа гречана 500 г\n2 x 38.00 = 76.00 А"
RECEIPT_ITEM = {"title": "Крупа гречана 500 г", "qty": 2, "price": 38.0, "total": 76.0}
PURCHASE = {"count": 1, "average_interval_days": None, "days_since_last": 0, "average_price": 38.0}
PNG = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aHCsAAAAASUVORK5CYII=")


def golden(name):
    return json.loads((ROOT / "tests/fixtures/api" / f"{name}.json").read_text(encoding="utf-8"))


class FakeAddonClient:
    def __init__(self, error, response_error):
        self.error = error
        self.response_error = response_error
        self.policy = None
        self.policy_error = None
        self.policy_changes = []
        self.reset_settings = None
        self.health = {"api_version": 1, "database": "ok", "last_scan": "2025-01-20T22:30:04+00:00"}
        self.recipe_suggestion_requests = []
        self.recipe_suggestions = {"suggestions": [], "reason": None, "truncated": False}
        self.recipe_suggestions_error = None
        self.recipe_summary = {"minimum_uah": None, "expires_at": None}
        self.recipe_summary_error = None
        self.recipe_summary_calls = 0
        self.catalog_filters = []
        self.catalog_queries = []
        self.catalog_query_result = {"version": 1, "items": [], "total": 0, "offer_total": 0, "next_cursor": None,
                                     "filter_descriptions": []}
        self.watches = golden("watchlist")
        self.stores = golden("stores")
        self.deals = {"deals": [], "fakes": []}
        self.targets = []
        self.targets_online = True
        self.accounts = {
            chain: {
                "chain": chain, "state": "needs_login", "ever_connected": False, "label": None,
                "connected_at": None, "expires_at": None, "last_sync": None, "reason": None, "bonuses": None,
            }
            for chain in ("silpo", "atb", "varus")
        }
        self.settings = []
        self.online = True
        self.polls = 0
        self.offers = []
        self.plans = {}
        self.plan_reads = []
        self.recipe_claims = []
        self.recipe_commands = []
        self.recipe_reports = []
        self.recipe_report_handler = None
        self.carts = {}
        self.store_queries = []
        self.running = False
        self.settings_scan_pending = False
        self.watch_starts_scan = False
        self.next_watch = 2
        self.shopping = []
        self.shopping_online = True
        self.receipts = []
        self.receipt_error = None
        self.media = {}
        self.media_reads = []
        self.archive_operations = {}
        self.archive_finished = asyncio.Event()

    async def async_import_archive(self, name, *, background=False):
        operation = self.archive_operations[name]
        if background:
            return operation
        return await self.async_wait_archive(operation)

    async def async_archive_status(self, job_id):
        return next(operation for operation in self.archive_operations.values() if operation["id"] == job_id)

    async def async_cancel_archive(self, job_id):
        operation = await self.async_archive_status(job_id)
        if operation["state"] == "running":
            operation.update(state="cancelled", error="Операцію архіву скасовано.", http_status=409)
            self.archive_finished.set()
        return operation.copy()

    async def async_wait_archive(self, operation):
        await self.archive_finished.wait()
        result = await self.async_archive_status(operation["id"])
        if result["state"] == "completed":
            return result["result"]
        raise self.response_error(result["http_status"], reason=result["error"])

    async def async_health(self):
        # Як і HTTP-запит, опитування віддає керування перед читанням відповіді.
        await asyncio.sleep(0)
        self.polls += 1
        if not self.online:
            raise self.error("cannot_connect")
        return self.health.copy()

    async def async_price_target_candidates(self):
        if not self.targets_online:
            raise self.error("cannot_connect")
        from custom_components.price_radar.client import PriceTargetCandidate

        return [PriceTargetCandidate.from_payload(row) for row in self.targets]

    async def async_recipe_suggestions(self, *, servings=None, limit=None):
        self.recipe_suggestion_requests.append((servings, limit, False))
        if not self.online:
            raise self.error("cannot_connect")
        if self.recipe_suggestions_error:
            raise self.recipe_suggestions_error
        return self.recipe_suggestions

    async def async_recipe_suggestion_summary(self):
        self.recipe_suggestion_requests.append((None, None, True))
        self.recipe_summary_calls += 1
        if not self.online:
            raise self.error("cannot_connect")
        if self.recipe_summary_error:
            raise self.recipe_summary_error
        return self.recipe_summary

    async def async_catalog(self, filters):
        self.catalog_filters.append(filters)
        return {"schema_version": 1, "enabled": True, "coverage": "known",
                "offers": [{"title": "Молоко", "chain": "silpo"}]}

    async def async_catalog_query(self, query):
        self.catalog_queries.append(query)
        if isinstance(self.catalog_query_result, Exception):
            raise self.catalog_query_result
        return self.catalog_query_result

    async def async_chains(self):
        return [{"id": "metro", "name": "METRO"}, {"id": "avrora", "name": "Аврора"},
                {"id": "eva", "name": "EVA"}, {"id": "silpo", "name": "Сільпо"}]

    async def async_accounts(self):
        return [account.copy() for account in self.accounts.values()]

    async def async_set_settings(self, settings):
        self.settings.append(settings)
        self.running |= self.settings_scan_pending
        return self.settings_scan_pending

    async def async_initialize_settings(self, settings):
        return self.policy is not None, await self.async_set_settings(settings)

    async def async_settings(self):
        if not self.online:
            raise self.error("cannot_connect")
        if self.policy is None:
            raise self.response_error(404)
        return self.policy

    async def async_write_policy(self, policy, changes, *, confirm_retention=None):
        self.policy_changes.append(changes if confirm_retention is None else (changes, confirm_retention))
        if self.policy_error:
            raise self.policy_error
        if policy["revision"] != self.policy["revision"]:
            raise self.response_error(409)
        return self.policy

    async def async_reset_policy(self, policy):
        self.policy_changes.append(("reset", policy["revision"], policy["reset"]["shortenings"]))
        if self.policy_error:
            raise self.policy_error
        if policy["revision"] != self.policy["revision"]:
            raise self.response_error(409)
        self.policy = self.reset_settings
        return self.policy

    async def async_scan_now(self):
        self.running = True

    async def async_scan_running(self):
        return self.running

    async def async_sync_shopping(self, items):
        if not self.shopping_online:
            raise self.error("cannot_connect")
        self.shopping.append(items)

    async def async_watchlist(self):
        return self.watches

    async def async_search_evaluated(self, query, chains=None):
        if not self.online:
            raise self.error("cannot_connect")
        found = await self.async_search(query)
        if chains:
            found["offers"] = [offer for offer in found["offers"] if offer["chain"] in chains]
        return found

    async def async_saved_plan(self, plan_id, *, for_pickup=False):
        self.plan_reads.append((plan_id, for_pickup))
        if plan_id not in self.plans:
            raise self.response_error(404)
        return self.plans[plan_id]

    async def async_claim_recipe_command(self, session, targets, *, close=False):
        self.recipe_claims.append((session, targets, close))
        return self.recipe_commands.pop(0) if self.recipe_commands and not close else None

    async def async_report_recipe_command(self, command_id, session, row, status):
        self.recipe_reports.append((command_id, session, row, status))
        if self.recipe_report_handler:
            await self.recipe_report_handler(row, status)

    async def async_plan(self, items, criteria):
        return next(iter(self.plans.values()))

    async def async_view_cart(self, chain):
        return self.carts.get(chain, {"error": "unsupported"})

    async def async_prepare_cart(self, chain, plan_id, mode=None):
        cart = self.carts.setdefault(chain, {"items": [], "applied_bonuses": 0})
        if cart["items"] and mode is None:
            return {"error": "cart_not_empty", "items": cart["items"]}
        new = next(row["items"] for row in self.plans[plan_id]["stores"] if row["store"]["chain"] == chain)
        items = cart["items"] + new if mode == "merge" else new
        cart.update(items=items, total=sum(row["price"] for row in items), checkout_url="https://silpo.ua/checkout")
        return {**cart, "added": new}

    async def async_apply_bonuses(self, chain, amount):
        if chain not in self.carts:
            return {"error": "unsupported"}
        cart = self.carts[chain]
        cart["total"] += cart["applied_bonuses"] - amount
        cart["applied_bonuses"] = amount
        return cart

    async def async_stores(self, *, chain=None, all_stores=False):
        if chain is not None:
            self.store_queries.append((chain, all_stores))
            return {**self.stores, "stores": [item for item in self.stores["stores"] if item["chain"] == chain]}
        return self.stores

    async def async_search(self, query, chain=None):
        return {"offers": [offer for offer in self.offers if query.casefold() in offer["title"].casefold()], "errors": {}}

    async def async_add_watch(self, payload):
        if payload["kind"] == "product":
            offer = next(item for item in self.offers if item["product_key"] == payload["product_key"])
            extra = {"title": offer["title"], "matches": [], "best": offer}
        else:
            extra = {"title": payload["query"], "product_key": None, "candidates": [], "best": None}
        watch = {"id": self.next_watch, "sources": ["manual"], **payload, **extra}
        self.next_watch += 1
        self.watches.append(watch)
        self.running |= self.watch_starts_scan
        return {**watch, "scan_pending": self.watch_starts_scan}

    async def async_remove_watch(self, watch_id):
        self.watches = [watch for watch in self.watches if watch["id"] != watch_id]

    async def async_reject_match(self, watch_id, product_key):
        watch = next(item for item in self.watches if item["id"] == watch_id)
        field = "matches" if watch["kind"] == "product" else "candidates"
        if product_key not in {item["product_key"] for item in watch[field]}:
            raise self.error("candidate_not_found")
        watch[field] = [item for item in watch[field] if item["product_key"] != product_key]
        if watch["best"] and watch["best"].get("product_key") == product_key:
            watch["best"] = None

    async def async_import_receipt(self, payload):
        if self.receipt_error:
            raise self.error(self.receipt_error)
        duplicate = bool(self.receipts)
        self.receipts.append(payload)
        if not duplicate:
            self.watches = [{**watch, "purchase": PURCHASE} for watch in self.watches]
        return {"id": "synthetic-receipt", "duplicate": duplicate, "items": [RECEIPT_ITEM], "unparsed": []}

    async def async_deals(self):
        return self.deals

    async def async_media(self, path, content_type, *, params):
        self.media_reads.append((path, dict(params or {})))
        if path in self.media:
            return 200, self.media[path]
        return 404, b""


def tiny_png():
    with io.BytesIO() as output:
        Image.new("RGB", (2, 2)).save(output, format="PNG")
        return output.getvalue()


@pytest.fixture
def installation(hass, monkeypatch, enable_custom_integrations, tmp_path):
    config = tmp_path
    monkeypatch.setattr(hass.config, "config_dir", str(config))
    integration = config / "custom_components" / DOMAIN
    shutil.copytree(ROOT / "price_radar/integration" / DOMAIN, integration, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.syspath_prepend(str(config))
    import custom_components

    monkeypatch.setattr(custom_components, "__path__", [str(integration.parent)])
    monkeypatch.setattr(hass.config, "latitude", 50.4501)
    monkeypatch.setattr(hass.config, "longitude", 30.5234)
    return integration


@pytest.fixture
def addon(installation, monkeypatch):
    client = importlib.import_module("custom_components.price_radar.client")
    fake = FakeAddonClient(client.AddonError, client.AddonResponseError)
    monkeypatch.setattr(client, "AddonClient", lambda session, url: fake)
    return fake


async def install(hass, url=URL, **options):
    entry = MockConfigEntry(domain=DOMAIN, title="Ціновий радар", unique_id=DOMAIN,
                            data={CONF_URL: url}, options={**SETTINGS, **options})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = entity_registry.async_get(hass)
    watch_id = registry.async_get_entity_id("sensor", DOMAIN, "watch_1")
    return registry, watch_id


async def test_dashboard_card_module_loads_without_manual_resource(
    hass, addon, installation, hass_client_no_auth, hass_storage,
):
    hass_storage["onboarding"] = {
        "version": 4, "minor_version": 1, "key": "onboarding",
        "data": {"done": ["user", "core_config", "integration", "analytics"]},
    }
    await install(hass)
    version = json.loads((installation / "manifest.json").read_text(encoding="utf-8"))["version"]
    path = f"/price_radar_static/price-radar-card.js?v={version}"

    client = await hass_client_no_auth()
    async with client.get("/") as response:
        assert response.status == 200
        assert path in await response.text()
    async with client.get(path) as response:
        assert response.status == 200
        assert response.content_type in {"text/javascript", "application/javascript"}
        assert "price-radar-card" in await response.text()


@pytest.mark.browser
async def test_dashboard_card_modes_in_browser(
    hass, addon, installation, abkit_host, tmp_path, hass_ws_client, hass_client_no_auth,
):
    deal, = golden("deals")["deals"]
    deal["offer"].update(stock="running_out", image="/sample-photo.png")
    watched = addon.watches[0]["best"]
    watched.update(product_key="metro:another-match", image=None, url=None)
    watched_chart = f"/api/chart/{quote(watched['product_key'], safe='')}.png"
    store_id = "метро #&+"
    addon_chart = f"/api/chart/{quote(deal['offer']['product_key'], safe='')}.png"
    png = tiny_png()
    addon.media.update({addon_chart: png, watched_chart: png})
    deal["offer"]["store_id"] = store_id
    deal["evaluation"]["flags"].append("short_history")
    fake = {
        **deal, "id": "fake", "offer": {**deal["offer"], "title": "Оманлива ціна", "image": None},
        "evaluation": {**deal["evaluation"], "verdict": "fake", "reasons": ["Ціна не знижувалась"]},
    }
    fake["evaluation"]["promotion_evidence"] = {
        "earlier": {"start": "2025-04-01", "end": "2025-05-30", "observed": 60, "days": 60,
                    "gaps": [], "median": 80},
        "before": {"start": "2025-05-31", "end": "2025-06-29", "observed": 4, "days": 30,
                   "gaps": [["2025-05-31", "2025-06-25"]], "maximum": 110, "maximum_days": 4},
        "promotion": {"start": "2025-06-30", "end": "2025-07-02", "observed": 2, "days": 3,
                      "gaps": [["2025-07-01", "2025-07-01"]], "price": 88, "old_price": 110},
    }
    single_peak = {**fake, "id": "single", "evaluation": {
        **fake["evaluation"], "promotion_evidence": {
            **fake["evaluation"]["promotion_evidence"],
            "before": {"start": "2025-05-31", "end": "2025-06-29", "observed": 1, "days": 30,
                       "gaps": [["2025-05-31", "2025-06-28"]], "maximum": 110, "maximum_days": 1},
        },
    }}
    addon.deals = {"deals": [deal, {**deal, "id": "second"}], "fakes": [deal, fake, single_peak]}
    addon.stores["stores"].append({
        "chain": "metro", "store_id": store_id, "name": "METRO Київ",
        "address": "вул. Сержа Лифаря, 2А", "distance_km": 9.79, "manual": False, "pickup_mode": "shelf",
    })
    registry, watch_id = await install(hass)
    deals_id = registry.async_get_entity_id("sensor", DOMAIN, "deals")
    registry.async_update_entity(deals_id, new_entity_id="sensor.pereimenovano")
    await hass.async_block_till_done()
    ids = ("sensor.pereimenovano", registry.async_get_entity_id("sensor", DOMAIN, "fake_discounts"), watch_id)
    states = {entity_id: hass.states.get(entity_id).as_dict() for entity_id in ids}
    assert await async_setup_component(hass, "auth", {})
    ws = await hass_ws_client()
    client = await hass_client_no_auth()

    async def page(request):
        return web.Response(text='<script type="module" src="/card.js"></script>', content_type="text/html")

    async def module(request):
        return web.FileResponse(installation / "frontend/price-radar-card.js")

    async def photo(request):
        return web.Response(body=png, content_type="image/png")

    async def call_ws(request):
        await ws.send_json_auto_id(await request.json())
        return web.json_response(await ws.receive_json())

    async def chart(request):
        async with client.get(request.rel_url) as response:
            body = await response.read()
            addon.media.pop(addon_chart, None)
            return web.Response(body=body, status=response.status, content_type=response.content_type,
                                headers={"Cache-Control": "no-store"})

    site = web.Application()
    site.router.add_get("/", page)
    site.router.add_get("/card.js", module)
    site.router.add_get("/sample-photo.png", photo)
    site.router.add_post("/ws-command", call_ws)
    site.router.add_get("/api/price_radar/media/chart/{key}", chart)
    async with TestServer(site) as server:
        browser = await AbHost.start(abkit_host, tmp_path / "profile")
        try:
            async with asyncio.timeout(8):
                block = (await browser.call("open", url=str(server.make_url("/"))))["block"]
                after = 0
                while True:
                    events = await browser.call("events", block=block, after=after, wait=True)
                    if any(event["type"] == "loaded" for event in events["events"]):
                        break
                    after = events["next"]
                result = await browser.call(
                    "eval", block=block, world="page", args=[json.loads(json.dumps(states, default=str))],
                    function=(ROOT / "tests/integration/card_scenarios.js").read_text(encoding="utf-8"),
                )
                assert result["value"] == []
                assert addon.media_reads == [
                    (addon_chart, {"store_id": store_id}),
                    (addon_chart, {"store_id": store_id, "days": "90"}),
                    (watched_chart, {"store_id": watched["store_id"]}),
                ]
        finally:
            await browser.close()


@pytest.mark.parametrize("source", [config_entries.SOURCE_USER, config_entries.SOURCE_HASSIO])
async def test_discovery_and_settings(hass, addon, source):
    todo_source = await create_todo(hass, "Покупки")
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
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**SETTINGS, "todo_entity": todo_source})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.settings == [{**SETTINGS, "latitude": 50.4501, "longitude": 30.5234}]
    assert addon.shopping == [[]]
    duplicate = await hass.config_entries.flow.async_init(DOMAIN, context={"source": source}, data=info)
    assert duplicate["type"] is FlowResultType.ABORT
    assert duplicate["reason"] == "already_configured"


@pytest.mark.parametrize("which", ["automatic", "skip", "period", "retry"])
async def test_first_archive_choice_with_real_ha_client(hass, installation, socket_enabled, which):
    status = {
        "state": "waiting", "reason": "choice_pending", "enabled": False, "priority_days": 90,
        "since": None, "available_periods": None, "download_bytes": None, "expanded_bytes": None, "sources": None,
    }
    routes = {
        "/health": {"api_version": 1, "database": "ok", "bootstrap": status},
        "/api/chains": [{"id": "silpo", "name": "Сільпо"}, {"id": "metro", "name": "METRO"}],
        "/api/watchlist": golden("watchlist"), "/api/stores": golden("stores"),
        "/api/deals": {"deals": [], "fakes": []}, "/api/accounts": [],
    }
    commands, previews = [], []
    admitted = which != "retry"

    async def get_data(request):
        return web.json_response(routes[request.path])

    async def settings(request):
        commands.append(("settings", (await request.json())["chains"]))
        return web.json_response(routes["/api/stores"])

    async def preview(request):
        assert request.query.getall("chain") == ["silpo"]
        since = request.query.get("since")
        previews.append(since)
        return web.json_response({**status, "reason": "no_archive", "since": since})

    async def archive_status(request):
        return web.json_response(status)

    async def archive(request):
        action = request.match_info["action"]
        body = await request.json() if request.can_read_body else None
        commands.append((action, body))
        if action == "choice":
            if not admitted:
                return web.json_response({"error": "database_unavailable"}, status=503)
            if status["reason"] == "choice_pending":
                status.update(
                    since=body["since"], enabled=body["download"],
                    state="waiting" if body["download"] else "paused",
                    reason="no_archive" if body["download"] else "user_skipped",
                )
        elif action == "stop":
            status.update(state="paused", reason="user_paused", enabled=False)
        elif action == "resume":
            status.update(state="waiting", reason="no_archive", enabled=True)
        return web.json_response(status)

    site = web.Application()
    for path in routes:
        site.router.add_get(path, get_data)
    site.router.add_post("/api/settings", settings)
    site.router.add_get("/api/bootstrap/preview", preview)
    site.router.add_get("/api/bootstrap", archive_status)
    site.router.add_post("/api/bootstrap/{action}", archive)
    async with TestServer(site) as server:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: str(server.make_url("/"))})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {**SETTINGS, "chains": ["silpo"]})
        assert result["step_id"] == "bootstrap_archive"
        shown = result["description_placeholders"]
        assert shown["reason"] not in {"none", shown["state"]}
        assert shown["traffic"] == shown["disk"] == shown["available"] and shown["traffic"] != "0"
        assert commands == [] and previews == [None]
        since = "2024-01-01" if which == "period" else None
        if since:
            result = await hass.config_entries.flow.async_configure(result["flow_id"], {"since": since})
            assert result["type"] is FlowResultType.FORM and result["step_id"] == "bootstrap_archive"
            assert result["description_placeholders"]["since"] == since
            assert commands == [] and previews == [None, since]
        form = {"download": False} if which == "skip" else ({"since": since} if since else {})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], form)
        await hass.async_block_till_done()
        assert result["type"] is FlowResultType.CREATE_ENTRY
        entry = result["result"]
        expected = ("choice", {"download": which != "skip", "since": since})
        assert commands[:2] == [("settings", ["silpo"]), expected]
        assert ("bootstrap_pending" in entry.data) is (which == "retry")

        admitted = True
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        confirmed = [command for command in commands if command[0] == "choice"]
        assert confirmed == [expected] * (2 if which == "retry" else 1)
        assert "bootstrap_pending" not in entry.data

        menu = await open_options(hass, "settings")
        form = await select_step(hass, menu, next_step_id="bootstrap_archive")
        assert (form["description_placeholders"]["state"] != shown["state"]) is (which == "skip")
        form = await select_step(hass, form, action="refresh")
        assert form["type"] is FlowResultType.FORM and commands[-1] == ("refresh", None)
        form = await select_step(hass, form, action="stop")
        assert form["type"] is FlowResultType.FORM and commands[-1] == ("stop", None)
        assert form["description_placeholders"]["state"] != shown["state"]
        form = await select_step(hass, form, action="resume")
        assert form["description_placeholders"]["state"] == shown["state"]
        assert commands[-1] == ("resume", None)
        assert (await select_step(hass, form, action="keep"))["type"] is FlowResultType.CREATE_ENTRY


async def create_todo(hass, title):
    Path(hass.config.path(".storage")).mkdir(exist_ok=True)
    result = await hass.config_entries.flow.async_init(
        "local_todo", context={"source": config_entries.SOURCE_USER}, data={"todo_list_name": title},
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entity_id = entity_registry.async_get(hass).async_get_entity_id("todo", "local_todo", result["result"].entry_id)
    assert entity_id is not None
    return entity_id


async def todo_action(hass, entity_id, action, **fields):
    await hass.services.async_call("todo", action, fields, target={"entity_id": entity_id}, blocking=True)


async def test_todo_batches_changes_and_ignores_pickup_items(hass, addon, frozen):
    source = await create_todo(hass, "Покупки")
    pickup = await create_todo(hass, "Самовивіз")
    await install(hass, todo_entity=source, pickup_todo_entity=pickup)
    assert addon.shopping == [[]]

    await todo_action(hass, source, "add_item", item="Сир", description="Для сніданку")
    await todo_action(hass, source, "add_item", item="Молоко 2 шт")
    await todo_action(hass, source, "add_item", item="Гречка × 2 — Сільпо",
                      description="Самовивіз\nprice_radar:plan:abc123")
    assert addon.shopping == [[]]
    await tick(hass, frozen, 0.5)
    assert addon.shopping == [[], [
        {"summary": "Молоко 2 шт", "description": None},
        {"summary": "Сир", "description": "Для сніданку"},
    ]]

    await todo_action(hass, pickup, "add_item", item="Не зі списку покупок")
    await todo_action(hass, source, "update_item", item="Гречка × 2 — Сільпо", rename="Гречка × 3 — Сільпо")
    await tick(hass, frozen, 0.5)
    assert len(addon.shopping) == 2

    # Перейменування не змінює лічильник невиконаних пунктів у стані todo.
    await todo_action(hass, source, "update_item", item="Сир", rename="Твердий сир", description="На бутерброди")
    await tick(hass, frozen, 0.5)
    assert addon.shopping[-1] == [
        {"summary": "Молоко 2 шт", "description": None},
        {"summary": "Твердий сир", "description": "На бутерброди"},
    ]

    await todo_action(hass, source, "update_item", item="Молоко 2 шт", status="completed")
    await todo_action(hass, source, "remove_item", item="Твердий сир")
    await tick(hass, frozen, 0.5)
    assert addon.shopping[-1] == []
    assert len(addon.shopping) == 4

    entry, = hass.config_entries.async_entries(DOMAIN)
    await todo_action(hass, source, "add_item", item="Хліб")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await tick(hass, frozen, 0.5)
    assert len(addon.shopping) == 4


async def test_todo_retries_a_snapshot_after_failed_post(hass, addon, frozen):
    source = await create_todo(hass, "Покупки")
    await install(hass, todo_entity=source)
    addon.shopping_online = False
    await todo_action(hass, source, "add_item", item="Сир")
    await tick(hass, frozen, 0.5)
    assert addon.shopping == [[]]

    addon.shopping_online = True
    await tick(hass, frozen, 2)
    assert addon.shopping == [[], [{"summary": "Сир", "description": None}]]


async def test_real_client_reads_shared_api_and_media_contract(
    hass, installation, hass_client_no_auth, hass_access_token, hass_ws_client,
):
    responses = {
        "/health": {"api_version": 1, "database": "ok", "last_scan": "2025-01-20T22:30:04+00:00"},
        "/api/chains": [{"id": "megamarket", "name": "Мегамаркет"}],
        "/api/watchlist": golden("watchlist"),
        "/api/stores": golden("stores"),
        "/api/deals": golden("deals"),
        "/api/accounts": [{
            "chain": "atb", "state": "connected", "ever_connected": True, "label": None,
            "last_sync": None, "reason": None, "bonuses": {"amount": 0, "unit": "грн", "card": None},
        }],
    }
    responses["/api/stores"]["stores"].append({
        "chain": "metro", "store_id": "48215633", "name": "METRO Київ",
        "address": "вул. Сержа Лифаря, 2А", "distance_km": 9.79, "manual": False, "pickup_mode": "shelf",
    })
    received = []
    farther_store = {**responses["/api/stores"]["stores"][0], "store_id": "48267601", "distance_km": 8.5}
    media_reads = []
    key = responses["/api/watchlist"][0]["product_key"]
    deal_id = responses["/api/deals"]["deals"][0]["id"]
    jpeg = b"\xff\xd8\xff\xd9"

    async def get_payload(request):
        payload = responses[request.path]
        if request.path == "/api/stores" and dict(request.query) == {"chain": "megamarket", "all": "true"}:
            stores = [store for store in payload["stores"] if store["chain"] == "megamarket"]
            payload = {**payload, "stores": [*stores, farther_store]}
        return web.json_response(payload)

    async def get_image(request):
        media_reads.append(dict(request.query))
        if request.match_info["key"] != key:
            return web.json_response({"error": "Фото немає"}, status=404)
        return web.Response(body=jpeg, content_type="image/jpeg")

    async def get_chart(request):
        assert request.match_info["key"] == responses["/api/deals"]["deals"][0]["offer"]["product_key"]
        media_reads.append(dict(request.query))
        return web.Response(body=PNG, content_type="image/png")

    async def get_card(request):
        if request.match_info["deal_id"] != deal_id:
            return web.Response(status=404)
        return web.Response(body=PNG, content_type="image/png")

    async def post_settings(request):
        received.append(await request.json())
        return web.json_response(responses["/api/stores"])

    shopping = []

    async def post_shopping(request):
        shopping.append(await request.json())
        return web.Response(status=204)

    source = await create_todo(hass, "Покупки")
    await todo_action(hass, source, "add_item", item="Гречка", description="Крупа")
    server = web.Application()
    server.router.add_post("/api/shopping", post_shopping)
    for route in responses:
        server.router.add_get(route, get_payload)
    server.router.add_post("/api/settings", post_settings)
    server.router.add_get("/api/image/{key}", get_image)
    server.router.add_get("/api/chart/{key}.png", get_chart)
    server.router.add_get("/api/deals/{deal_id}/card.png", get_card)
    async with TestServer(server) as endpoint:
        registry, watch_id = await install(hass, str(endpoint.make_url("/")), todo_entity=source)
        watch = hass.states.get(watch_id)
        expected = responses["/api/watchlist"][0]["best"]
        assert watch.state == "90.0"
        assert watch.attributes["entity_picture"] == watch.attributes["image_url"] == expected["image"]
        assert watch.attributes["product_url"] == expected["url"]
        bonuses_id = registry.async_get_entity_id("sensor", DOMAIN, "bonuses_atb")
        bonuses = hass.states.get(bonuses_id)
        assert bonuses.state == "0"
        assert bonuses.attributes["unit_of_measurement"] == "грн"
        assert shopping == [{"items": [{"summary": "Гречка", "description": "Крупа"}]}]
        deals_id = registry.async_get_entity_id("sensor", DOMAIN, "deals")
        state = hass.states.get(deals_id)
        assert state.state == "1"
        assert state.attributes["price_radar_kind"] == "deals"
        deal, = state.attributes["deals"]
        assert (deal["store_address"], deal["distance_km"]) == ("вул. Сержа Лифаря, 2А", 9.79)
        assert deal["product_url"] == responses["/api/deals"]["deals"][0]["offer"]["url"]
        assert deal["image_url"] == responses["/api/deals"]["deals"][0]["offer"]["image"]
        assert received == [{**SETTINGS, "latitude": 50.4501, "longitude": 30.5234}]

        assert await async_setup_component(hass, "auth", {})
        websocket = await hass_ws_client()
        client = await hass_client_no_auth()
        path = f"/api/price_radar/media/image/{key}"
        expired = async_sign_path(hass, path, -timedelta(minutes=1))
        for denied in (path, expired, f"/api/price_radar/media/card/{deal_id}"):
            async with client.get(denied) as response:
                assert response.status == 401
        assert media_reads == []

        signed = async_sign_path(hass, path, timedelta(minutes=5))
        authorization = {"Authorization": f"Bearer {hass_access_token}"}
        for url, headers in ((signed, {}), (path, authorization)):
            async with client.get(url, headers=headers) as response:
                assert response.status == 200
                assert response.content_type == "image/jpeg"
                assert response.headers["Cache-Control"] == "private, max-age=3600"
                assert await response.read() == jpeg
        assert media_reads == [{}, {}]  # Підпис і токен залишаються в HA.

        async with client.get(path + "-missing", headers=authorization) as response:
            assert response.status == 404

        store_id = deal["offer"]["store_id"]
        chart_ref = quote(deal["offer"]["product_key"], safe="")
        assert deal["chart_path"] == f"/api/price_radar/media/chart/{chart_ref}?store_id={store_id}"
        assert deal["card_path"] == f"/api/price_radar/media/card/{quote(deal_id, safe='')}"
        async with client.get(deal["card_path"], headers=authorization) as response:
            assert response.status == 200
            assert response.content_type == "image/png"
            assert response.headers["Cache-Control"] == "private, max-age=3600"
            assert await response.read() == PNG
        async with client.get(deal["card_path"] + "-missing", headers=authorization) as response:
            assert response.status == 404

        await websocket.send_json({
            "id": 1, "type": "auth/sign_path", "path": deal["chart_path"] + "&days=30", "expires": 300,
        })
        signed = (await websocket.receive_json())["result"]["path"]
        async with client.get(signed) as response:
            assert response.status == 200
            assert response.content_type == "image/png"
            assert await response.read() == PNG
        assert media_reads[-1] == {"store_id": store_id, "days": "30"}

        result = await open_options(hass, "stores")
        result = await select_step(hass, result, next_step_id="store_chain")
        result = await select_step(hass, result, chain="megamarket")
        result = await select_step(hass, result, store_id=f"store:{farther_store['store_id']}")
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done(wait_background_tasks=True)
        assert received[-1]["store_overrides"] == {"megamarket": farther_store["store_id"]}


async def select_step(hass, result, **data):
    return await hass.config_entries.options.async_configure(result["flow_id"], data)


async def open_options(hass, step):
    entry, = hass.config_entries.async_entries(DOMAIN)
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    assert menu["type"] is FlowResultType.MENU
    return await select_step(hass, menu, next_step_id=step)


async def test_watch_sensor_reports_public_promo_until(hass, addon):
    watch = addon.watches[0]
    best = watch["best"]
    watch["best"] = {**best, "promo_until": "2026-12-23", "promotion_ends_at": "2026-12-22T15:00:00Z"}
    _, watch_id = await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    assert hass.states.get(watch_id).attributes["promo_until"] == "2026-12-23"

    private_only = {**best, "promotion_ends_at": "2026-12-22T15:00:00Z"}
    addon.watches = [{**watch, "best": private_only}]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(watch_id).attributes["promo_until"] is None

    addon.watches = [{**watch, "best": None}]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(watch_id).attributes["promo_until"] is None


async def test_receipt_options_show_items_and_refresh_purchase_attributes(hass, addon):
    addon.watches[0] = {**addon.watches[0], "best": None, "purchase": None}
    _, watch_id = await install(hass)
    assert hass.states.get(watch_id).attributes["purchase"] is None

    form = await open_options(hass, "import_receipt")
    for invalid in ({}, {"text": " \n "}, {"text": RECEIPT_TEXT, "url": RECEIPT_URL}):
        form = await select_step(hass, form, **invalid)
        assert form["errors"] == {"base": "invalid_receipt_input"}
    assert addon.receipts == []

    addon.receipt_error = "HTTP 502"
    form = await select_step(hass, form, url=RECEIPT_URL)
    assert form["errors"] == {"base": "cannot_import_receipt"}
    assert hass.states.get(watch_id).attributes["purchase"] is None

    addon.receipt_error = None
    summary = await select_step(hass, form, url=f" {RECEIPT_URL} ")
    assert summary["type"] is FlowResultType.FORM
    assert summary["step_id"] == "receipt_summary"
    assert "Крупа гречана 500 г — 2 × 38.00 ₴ = 76.00 ₴" in summary["description_placeholders"]["items"]
    assert hass.states.get(watch_id).attributes["purchase"] == PURCHASE
    assert (await select_step(hass, summary))["type"] is FlowResultType.CREATE_ENTRY
    assert addon.receipts == [{"url": RECEIPT_URL}]

    later_purchase = {**PURCHASE, "days_since_last": 2}
    addon.watches = [{**watch, "purchase": later_purchase} for watch in addon.watches]
    form = await open_options(hass, "import_receipt")
    summary = await select_step(hass, form, url=RECEIPT_URL)
    assert summary["step_id"] == "receipt_duplicate"
    assert summary["description_placeholders"]["items"] == "- Крупа гречана 500 г — 2 × 38.00 ₴ = 76.00 ₴"
    assert hass.states.get(watch_id).attributes["purchase"] == later_purchase
    assert (await select_step(hass, summary))["type"] is FlowResultType.CREATE_ENTRY
    assert addon.receipts == [{"url": RECEIPT_URL}, {"url": RECEIPT_URL}]
    assert len(addon.settings) == 1


async def test_receipt_service_returns_optional_response_and_refreshes(hass, addon, frozen):
    _, watch_id = await install(hass)

    async def call(payload, *, respond=False):
        return await hass.services.async_call(
            DOMAIN, "import_receipt", payload, blocking=True, return_response=respond,
        )

    for invalid in ({}, {"url": " \t "}, {"text": RECEIPT_TEXT, "url": RECEIPT_URL}):
        with pytest.raises(vol.Invalid):
            await call(invalid)
    assert addon.receipts == []

    addon.receipt_error = "HTTP 400"
    with pytest.raises(HomeAssistantError) as error:
        await call({"text": RECEIPT_TEXT})
    assert error.value.translation_key == "action_failed"

    addon.receipt_error = None
    assert await call({"url": f" {RECEIPT_URL} "}, respond=True) == {
        "id": "synthetic-receipt", "duplicate": False, "items": [RECEIPT_ITEM], "unparsed": [],
    }
    assert hass.states.get(watch_id).attributes["purchase"] == PURCHASE

    later_purchase = {**PURCHASE, "days_since_last": 2}
    addon.watches = [{**watch, "purchase": later_purchase} for watch in addon.watches]
    assert await call({"text": f" {RECEIPT_TEXT} "}) is None
    await tick(hass, frozen, 1)
    assert hass.states.get(watch_id).attributes["purchase"] == later_purchase
    assert addon.receipts == [{"url": RECEIPT_URL}, {"text": RECEIPT_TEXT}]


@pytest.mark.parametrize("action", ["scan_now", "add_watch", "settings"])
async def test_refreshes_after_background_scan(hass, addon, frozen, action):
    addon.watch_starts_scan = action == "add_watch"
    registry, _ = await install(hass)
    last_scan_id = registry.async_get_entity_id("sensor", DOMAIN, "last_scan")
    previous = addon.health["last_scan"]

    if action == "settings":
        addon.settings_scan_pending = True
        result = await open_options(hass, "stores")
        result = await select_step(hass, result, next_step_id="city")
        await select_step(hass, result, city_override="Київ")
        await hass.async_block_till_done()
    else:
        data = {"query": "гречка"} if action == "add_watch" else None
        await hass.services.async_call(DOMAIN, action, data, blocking=True)
    assert addon.running
    assert hass.states.get(last_scan_id).state == previous

    frozen.tick(timedelta(seconds=20))
    await asyncio.sleep(0)
    await hass.async_block_till_done()
    assert hass.states.get(last_scan_id).state == previous

    if action == "add_watch":
        addon.watches = [
            {**watch, "best": golden("watchlist")[0]["best"]} if watch["id"] == 2 else watch
            for watch in addon.watches
        ]
    addon.health["last_scan"] = dt_util.utcnow().isoformat()
    addon.running = False
    await tick(hass, frozen, 1)
    assert hass.states.get(last_scan_id).state == addon.health["last_scan"]
    if action == "add_watch":
        watch_id = registry.async_get_entity_id("sensor", DOMAIN, "watch_2")
        assert hass.states.get(watch_id).state == "90.0"


async def test_scan_wait_timeout_returns_to_regular_polling(hass, addon, frozen):
    registry, _ = await install(hass)
    last_scan_id = registry.async_get_entity_id("sensor", DOMAIN, "last_scan")
    await hass.services.async_call(DOMAIN, "scan_now", blocking=True)
    await hass.async_block_till_done()
    assert addon.running

    addon.health["last_scan"] = dt_util.utcnow().isoformat()
    await tick(hass, frozen, 11)
    # HA не очікує на задачу, доки asyncio.timeout обробляє скасування.
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(last_scan_id).state == addon.health["last_scan"]

    frozen.tick(timedelta(minutes=1))
    addon.health["last_scan"] = dt_util.utcnow().isoformat()
    addon.running = False
    await tick(hass, frozen, 1)
    assert hass.states.get(last_scan_id).state != addon.health["last_scan"]


@pytest.fixture
def archive_addon(socket_enabled):
    """Підробка add-on'а на межі HTTP, клієнт і реєстр дій HA справжні."""
    watch, = golden("watchlist")
    state = {
        "watch": watch, "reads": 0, "calls": [],
        "export": (200, {"file": "price-radar-20261226-120000-2.jsonl.gz", "products": 120,
                         "prices": 9000, "reference": 0}),
        "import": (200, {"kind": "archive", "products": 1, "prices": 1, "reference": 0, "skipped": 1,
                         "errors": [{"line": 5, "reason": "invalid_day"}]}),
    }

    async def response(request):
        if request.path == "/api/watchlist":
            state["reads"] += 1
            return web.json_response([state["watch"]])
        return web.json_response({
            "/health": {"api_version": 1, "database": "ok"},
            "/api/stores": golden("stores"),
            "/api/settings": golden("stores"),
            "/api/deals": {"deals": [], "fakes": []},
        }[request.path])

    async def archive(request):
        action = request.match_info["action"]
        payload = await request.json() if request.can_read_body else None
        state["calls"].append((action, payload))
        assert request.query.get("background") == "1"
        status, result = state[action]
        return web.json_response(result, status=status)

    async def status(request):
        job = state.get("job")
        if job is None or request.match_info["id"] != state.get("requested_job_id", job["id"]):
            return web.json_response({"error": "Операцію архіву не знайдено."}, status=404)
        return web.json_response(job)

    app = web.Application()
    app.add_routes([
        web.get("/health", response), web.get("/api/watchlist", response),
        web.get("/api/stores", response), web.get("/api/deals", response), web.post("/api/settings", response),
        web.post("/api/archive/{action:export|import}", archive),
        web.get("/api/archive/jobs/{id}", status),
    ])
    return app, state


async def test_archive_actions_are_explicit_admin_actions_and_return_summaries(
    hass, installation, archive_addon, frozen, hass_admin_user, hass_read_only_user,
):
    app, state = archive_addon
    async with TestServer(app) as endpoint:
        _, watch_id = await install(hass, str(endpoint.make_url("/")))
        reads = state["reads"]
        assert state["calls"] == []
        context = Context(user_id=hass_admin_user.id)

        for action, data in (("export_archive", {}), ("import_archive", {"file": "restore.jsonl.gz"})):
            with pytest.raises(Unauthorized):
                await hass.services.async_call(
                    DOMAIN, action, data, blocking=True, return_response=True,
                    context=Context(user_id=hass_read_only_user.id),
                )
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN, "export_archive", {"file": "chosen.jsonl.gz"}, blocking=True, context=context,
            )
        for data in ({}, {"file": 1}, {"file": "../other.csv"}, {"file": "/share/price_radar/other.csv"},
                     {"file": r"C:\other.csv"}, {"file": "export.csv:alternate.csv"}, {"file": "bad\x00.csv"},
                     {"file": "bad.csv\n"}, {"file": "backup.jsonl"}, {"file": "я" * 126 + ".csv"}):
            with pytest.raises(vol.Invalid):
                await hass.services.async_call(DOMAIN, "import_archive", data, blocking=True, context=context)
        assert state["calls"] == []

        script = Script(hass, ha_cv.SCRIPT_SCHEMA([
            {"action": f"{DOMAIN}.export_archive", "response_variable": "backup"},
        ]), "Резервна копія", "script")
        assert (await script.async_run()).variables["backup"] == state["export"][1]
        assert await hass.services.async_call(DOMAIN, "export_archive", blocking=True, context=context) is None
        await tick(hass, frozen, 1)
        assert state["reads"] == reads

        watch = state["watch"]
        state["watch"] = {**watch, "best": {**watch["best"], "price": 79.0}}
        assert await hass.services.async_call(
            DOMAIN, "import_archive", {"file": "restore.jsonl.gz"}, blocking=True, return_response=True,
            context=context,
        ) == state["import"][1]
        await tick(hass, frozen, 1)
        assert hass.states.get(watch_id).state == "79.0"

        csv_name = "я" * 125 + "x.csv"
        state["import"] = (200, {"kind": "reference", "products": 0, "prices": 0, "reference": 1, "skipped": 0,
                                 "errors": []})
        assert await hass.services.async_call(
            DOMAIN, "import_archive", {"file": csv_name}, blocking=True, context=context,
        ) is None
        assert state["calls"] == [
            ("export", None), ("export", None), ("import", {"file": "restore.jsonl.gz"}),
            ("import", {"file": csv_name}),
        ]


async def test_archive_background_reports_exact_result_and_refreshes_after_import(
    hass, addon, frozen, hass_admin_user, hass_read_only_user,
):
    _, watch_id = await install(hass)
    job_id = uuid4().hex
    baseline = hass.states.get(watch_id).state
    watch, = addon.watches
    addon.watches = [{**watch, "best": {**watch["best"], "price": 78.0}}]
    start = {"id": job_id, "action": "import", "state": "running", "phase": "validating",
             "processed": 32, "total": None}
    addon.archive_operations["long.jsonl.gz"] = start

    async def call(action, data, *, user=hass_admin_user, response=True):
        return await hass.services.async_call(
            DOMAIN, action, data, blocking=True, return_response=response, context=Context(user_id=user.id),
        )

    for action in ("archive_status", "archive_cancel"):
        with pytest.raises(Unauthorized):
            await call(action, {"id": job_id}, user=hass_read_only_user)
        with pytest.raises(vol.Invalid):
            await call(action, {"id": "../other"})
    with pytest.raises(ServiceValidationError):
        await call("import_archive", {"file": "long.jsonl.gz", "background": True}, response=False)
    assert await call("import_archive", {"file": "long.jsonl.gz", "background": True}) == start
    assert await call("archive_status", {"id": job_id}) == start
    assert hass.states.get(watch_id).state == baseline

    summary = {"kind": "archive", "products": 14, "prices": 367, "reference": 9, "skipped": 3,
               "errors": [{"line": 73, "reason": "invalid_day"}]}
    completed = {**start, "state": "completed", "phase": "prices", "processed": 367, "total": 367, "result": summary}
    addon.archive_operations["long.jsonl.gz"] = completed
    addon.archive_finished.set()
    await tick(hass, frozen, 1)
    assert hass.states.get(watch_id).state == "78.0"
    assert await call("archive_status", {"id": job_id}) == completed

    cancelled_id = uuid4().hex
    addon.archive_operations["cancel.jsonl.gz"] = {**start, "id": cancelled_id}
    cancelled = await call("archive_cancel", {"id": cancelled_id})
    assert cancelled["state"] == "cancelled"
    assert (await call("archive_status", {"id": cancelled_id})) == cancelled


async def test_archive_http_status_rejects_mismatched_jobs_and_invalid_results(
    hass, installation, archive_addon, hass_admin_user,
):
    app, state = archive_addon
    async with TestServer(app) as endpoint:
        await install(hass, str(endpoint.make_url("/")))
        job = {"id": uuid4().hex, "action": "import", "state": "completed", "phase": "prices",
               "processed": 1, "total": 1, "result": state["import"][1]}

        async def status():
            return await hass.services.async_call(
                DOMAIN, "archive_status", {"id": job["id"]}, blocking=True, return_response=True,
                context=Context(user_id=hass_admin_user.id),
            )

        state["job"] = job
        assert (await status())["result"] == job["result"]
        state["job"] = {**job, "result": {**job["result"], "prices": True}}
        with pytest.raises(HomeAssistantError):
            await status()
        state["requested_job_id"] = job["id"]
        state["job"] = {**job, "id": uuid4().hex}
        with pytest.raises(HomeAssistantError):
            await status()
        state["import"] = (202, {**job, "action": "export", "state": "running"})
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN, "import_archive", {"file": "archive.jsonl.gz", "background": True},
                blocking=True, return_response=True, context=Context(user_id=hass_admin_user.id),
            )


async def test_archive_actions_surface_safe_errors_without_refresh(hass, installation, archive_addon, frozen):
    app, state = archive_addon
    async with TestServer(app) as endpoint:
        _, watch_id = await install(hass, str(endpoint.make_url("/")))
        reads = state["reads"]
        initial_price = hass.states.get(watch_id).state
        private_path = "/data/private.csv"

        async def call(action):
            data = {"file": "nope.jsonl.gz"} if action == "import" else {}
            return await hass.services.async_call(
                DOMAIN, f"{action}_archive", data, blocking=True, return_response=True,
            )

        for status, message in (
            (404, "Файл архіву не знайдено."),
            (400, "Невідомий формат або версія архіву."),
            (409, "Імпорт уже триває."),
        ):
            state["import"] = (status, {"error": message, "path": private_path})
            with pytest.raises(HomeAssistantError) as error:
                await call("import")
            assert str(error.value) == message

        import_result = {"kind": "archive", "products": 0, "prices": 0, "reference": 0, "skipped": 1,
                         "errors": [{"line": 2, "reason": private_path}]}
        export_result = {**state["export"][1], "file": private_path}
        for action, response in (
            ("import", (400, {"error": f"Не вдалося прочитати {private_path}"})),
            ("import", (200, import_result)),
            ("export", (200, export_result)),
        ):
            state[action] = response
            with pytest.raises(HomeAssistantError) as error:
                await call(action)
            assert error.value.translation_key == "action_failed"
            assert private_path not in str(error.value)

        await tick(hass, frozen, 1)
        assert state["reads"] == reads
        assert hass.states.get(watch_id).state == initial_price


async def test_automation_actions_use_addon_and_refresh_sensors(hass, installation, socket_enabled, frozen):
    watch, = golden("watchlist")
    key = watch["product_key"]
    health = {"api_version": 1, "database": "ok", "last_scan": "2025-01-20T22:30:04+00:00"}
    watches = []
    search_result = {"offers": [golden("deals")["deals"][0]["offer"]], "errors": {"silpo": "timeout"}}

    async def search(request):
        assert dict(request.query) == {"q": "гречка & рис", "chain": "metro"}
        return web.json_response(search_result)

    async def add_watch(request):
        assert await request.json() == {"kind": "product", "product_key": key}
        watches.append(watch)
        return web.json_response(watch)

    async def reject_match(request):
        assert int(request.match_info["id"]) == watch["id"]
        assert await request.json() == {"product_key": "silpo:123"}
        watches[0] = {**watch, "best": {**watch["best"], "price": 99.0}}
        return web.Response(status=204)

    async def remove_watch(request):
        assert int(request.match_info["id"]) == watch["id"]
        watches.clear()
        return web.Response(status=204)

    async def scan(request):
        health["last_scan"] = "2025-01-21T00:02:02+00:00"
        return web.json_response({"started": True})

    async def response(request):
        return web.json_response({
            "/health": health,
            "/api/watchlist": watches,
            "/api/stores": golden("stores"),
            "/api/settings": golden("stores"),
            "/api/deals": {"deals": [], "fakes": []},
        }[request.path])

    server = web.Application()
    server.add_routes([
        web.get("/health", response), web.get("/api/watchlist", response),
        web.get("/api/stores", response), web.get("/api/deals", response),
        web.post("/api/settings", response), web.get("/api/search", search),
        web.post("/api/watchlist", add_watch), web.post("/api/watchlist/{id}/reject", reject_match),
        web.delete("/api/watchlist/{id}", remove_watch), web.post("/api/scan", scan),
    ])

    async def call(action, data=None, *, return_response=False):
        return await hass.services.async_call(DOMAIN, action, data, blocking=True, return_response=return_response)

    async with TestServer(server) as endpoint:
        registry, watch_id = await install(hass, str(endpoint.make_url("/")))
        assert watch_id is None

        with pytest.raises(ServiceValidationError):
            await call("search", {"query": "гречка & рис", "chain": "metro"})
        assert await call("search", {"query": " гречка & рис ", "chain": "metro"}, return_response=True) == search_result

        await call("add_watch", {"product_key": key})
        await hass.async_block_till_done()
        watch_id = registry.async_get_entity_id("sensor", DOMAIN, "watch_1")
        assert hass.states.get(watch_id).state == "90.0"

        await call("reject_match", {"watch_id": 1, "product_key": "silpo:123"})
        await tick(hass, frozen, 1)
        assert hass.states.get(watch_id).state == "99.0"

        await call("remove_watch", {"watch_id": 1})
        await tick(hass, frozen, 1)
        assert hass.states.get(watch_id) is None

        await call("scan_now")
        await tick(hass, frozen, 31)
        scan_id = registry.async_get_entity_id("sensor", DOMAIN, "last_scan")
        assert hass.states.get(scan_id).state == health["last_scan"] == "2025-01-21T00:02:02+00:00"

        entry, = hass.config_entries.async_entries(DOMAIN)
        assert await hass.config_entries.async_unload(entry.entry_id)
        with pytest.raises(ServiceValidationError) as error:
            await call("scan_now")
        assert error.value.translation_key == "integration_not_loaded"


async def test_add_watch_validates_input_and_creates_need(hass, installation, socket_enabled):
    need = {"id": 1, "kind": "need", "title": "гречка", "product_key": None, "best": None, "sources": ["manual"]}
    watches = []

    async def add_watch(request):
        assert await request.json() == {"kind": "need", "query": "гречка"}
        watches.append(need)
        return web.json_response(need)

    async def response(request):
        return web.json_response({
            "/health": {"api_version": 1, "database": "ok"},
            "/api/watchlist": watches,
            "/api/stores": golden("stores"),
            "/api/settings": golden("stores"),
            "/api/deals": {"deals": [], "fakes": []},
        }[request.path])

    server = web.Application()
    server.add_routes([
        web.get("/health", response), web.get("/api/watchlist", response),
        web.get("/api/stores", response), web.get("/api/deals", response),
        web.post("/api/settings", response), web.post("/api/watchlist", add_watch),
    ])
    async with TestServer(server) as endpoint:
        registry, _ = await install(hass, str(endpoint.make_url("/")))
        for data in ({}, {"query": "  "}, {"query": "гречка", "product_key": "metro:123"}):
            with pytest.raises(vol.Invalid):
                await hass.services.async_call(DOMAIN, "add_watch", data, blocking=True)
        await hass.services.async_call(DOMAIN, "add_watch", {"query": " гречка "}, blocking=True)
        await hass.async_block_till_done()
        watch_id = registry.async_get_entity_id("sensor", DOMAIN, "watch_1")
        assert hass.states.get(watch_id).name.endswith("гречка")


async def test_silpo_connection_creates_and_updates_account_sensors(hass, addon, frozen):
    registry, _ = await install(hass)

    def sensor_id(unique_id):
        return registry.async_get_entity_id("sensor", DOMAIN, unique_id)

    assert sensor_id("account_silpo") is None
    assert sensor_id("bonuses_silpo") is None
    last_sync = "2025-01-21T00:15:00+00:00"
    addon.accounts["silpo"].update(
        state="connected", ever_connected=True, label="+380•••••12", last_sync=last_sync,
        bonuses={"amount": 152.40, "unit": "бали", "card": "Тестова картка"},
    )
    await tick(hass, frozen, 30)
    account_id, bonuses_id = sensor_id("account_silpo"), sensor_id("bonuses_silpo")
    assert account_id is not None and bonuses_id is not None
    account = hass.states.get(account_id)
    assert account.state == "connected"
    assert account.attributes["device_class"] == "enum"
    assert account.attributes["options"] == ["needs_login", "connected", "expired", "error"]
    assert {key: account.attributes[key] for key in ("label", "last_sync", "reason")} == {
        "label": "+380•••••12", "last_sync": last_sync, "reason": None,
    }
    bonuses = hass.states.get(bonuses_id)
    assert bonuses.state == "152.4"
    assert bonuses.attributes["unit_of_measurement"] == "бали"
    assert bonuses.attributes["card"] == "Тестова картка"
    assert sensor_id("account_atb") is None

    addon.accounts["silpo"].update(state="needs_login", label=None, bonuses=None)
    await tick(hass, frozen, 30)
    assert hass.states.get(account_id).state == "needs_login"
    assert hass.states.get(bonuses_id).state == "unknown"
    assert "card" not in hass.states.get(bonuses_id).attributes


@pytest.mark.parametrize("restored_state", ["connected", "needs_login"])
async def test_expired_varus_links_to_panel_until_reconnected_or_logged_out(hass, addon, frozen, restored_state):
    await install(hass, "http://1234abcd-price-radar:8097")
    issue = issue_registry.async_get(hass)
    assert issue.async_get_issue(DOMAIN, "account_expired_varus") is None
    addon.accounts["varus"].update(state="expired", ever_connected=True)
    await tick(hass, frozen, 30)
    repair = issue.async_get_issue(DOMAIN, "account_expired_varus")
    assert repair is not None
    assert repair.learn_more_url == "homeassistant://app/1234abcd_price_radar/accounts"
    assert repair.translation_key == "account_expired"
    assert repair.translation_placeholders == {"chain": "Varus"}
    assert not repair.is_fixable

    addon.accounts["varus"]["state"] = restored_state
    await tick(hass, frozen, 30)
    assert issue.async_get_issue(DOMAIN, "account_expired_varus") is None


async def test_options_show_all_account_states_and_discovered_panel(hass, addon):
    hass.config.language = "uk"
    addon.accounts["silpo"].update(state="connected", ever_connected=True)
    addon.accounts["varus"].update(state="expired", ever_connected=True)
    info = HassioServiceInfo({"host": "radar-alias", "port": 8097}, "Ціновий радар", "abcd1234_price_radar", "example")
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "hassio"}, data=info)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.config_entries.flow.async_configure(result["flow_id"], SETTINGS)
    await hass.async_block_till_done()
    entry, = hass.config_entries.async_entries(DOMAIN)
    options_before = dict(entry.options)

    result = await open_options(hass, "accounts")
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "accounts"
    assert not result["data_schema"]
    strings = await translation.async_get_translations(hass, "uk", "options", [DOMAIN])
    assert strings[f"component.{DOMAIN}.options.step.init.menu_options.accounts"] == "Акаунти мереж"
    description = strings[f"component.{DOMAIN}.options.step.accounts.description"].format(
        **result["description_placeholders"],
    )
    assert "Сільпо: Підключено" in description
    assert "АТБ: Потрібен вхід" in description
    assert "Varus: Сеанс завершився" in description
    assert "[Відкрити панель акаунтів](/app/abcd1234_price_radar/accounts)" in description
    result = await select_step(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == options_before


async def scanning_option(hass, step):
    groups = await open_options(hass, "settings")
    scanning = await select_step(hass, groups, next_step_id="scanning")
    return await select_step(hass, scanning, next_step_id=step)


async def test_schedule_write_checks_saved_policy_after_ambiguous_response(installation, socket_enabled):
    module = importlib.import_module(f"custom_components.{DOMAIN}.client")
    current = golden("settings-policy")["policy"]
    received = []
    apply = False

    async def read_policy(_request):
        return web.json_response({"policy": current})

    async def write_policy(request):
        update = (await request.json())["policy"]
        received.append(update)
        if apply:
            current["revision"] += 1
            current["values"].update(update["values"])
        return web.Response(status=503)

    server = web.Application()
    server.router.add_get("/api/settings", read_policy)
    server.router.add_post("/api/settings", write_policy)
    async with TestServer(server) as endpoint, ClientSession() as session:
        client = module.AddonClient(session, str(endpoint.make_url("/")))
        previous = await client.async_settings()
        changes = {"scan_times": ["07:45"]}
        with pytest.raises(module.AddonError, match="unconfirmed_settings"):
            await client.async_write_policy(previous, changes)
        apply = True
        confirmed = await client.async_write_policy(previous, changes)
    assert confirmed["values"]["scan_times"] == ["07:45"]
    assert confirmed["revision"] == previous["revision"] + 1
    assert received == [{
        "schema_version": previous["schema_version"], "revision": previous["revision"], "values": changes,
    }] * 2


async def test_options_show_ukrainian_groups_and_retain_actions(hass, addon):
    hass.config.language = "uk"
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    strings = await translation.async_get_translations(hass, "uk", "options", [DOMAIN])
    prefix = f"component.{DOMAIN}.options.step"
    actions = {"add_watch": "Додати товар", "remove_watch": "Видалити зі стеження",
               "reject_match": "Прибрати хибний відповідник", "import_receipt": "Імпорт чека",
               "stores": "Магазини", "accounts": "Акаунти мереж", "settings": "Налаштування"}
    assert {key: strings[f"{prefix}.init.menu_options.{key}"]
            for key in menu["menu_options"]} == actions
    groups = await select_step(hass, menu, next_step_id="settings")
    assert "scanning" in groups["menu_options"]
    assert strings[f"{prefix}.settings.menu_options.scanning"] == "Сканування"
    scanning = await select_step(hass, groups, next_step_id="scanning")
    assert "poll_interval" in scanning["menu_options"]
    poll = await select_step(hass, scanning, next_step_id="poll_interval")
    description = strings[f"{prefix}.poll_interval.description"]
    assert "5" in description and "120" in description
    assert strings[f"{prefix}.poll_interval.data.poll_interval"] == "Інтервал, хв"


async def test_options_send_updated_settings(hass, addon):
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data
    result = await scanning_option(hass, "scan_networks")
    network = {"radius_km": 12, "chains": ["eva"]}
    assert (await select_step(hass, result, **network))["type"] is FlowResultType.CREATE_ENTRY
    result = await open_options(hass, "settings")
    result = await select_step(hass, result, next_step_id="discounts")
    result = await select_step(hass, result, next_step_id="discount_global")
    discount = {"min_real_discount": 32}
    assert (await select_step(hass, result, **discount))["type"] is FlowResultType.CREATE_ENTRY
    result = await open_options(hass, "settings")
    result = await select_step(hass, result, next_step_id="notifications")
    notify = {"notify_target": "", "quiet_hours": {"start": "23:30:00", "end": "07:30:00"}}
    assert (await select_step(hass, result, **notify))["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert addon.settings[-1] == {**network, **discount, "latitude": 50.4501, "longitude": 30.5234}
    assert entry.options == {**network, **discount, **notify, "notify_repeat_days": 7}
    assert entry.runtime_data is coordinator


async def test_account_sync_options_only_offer_supported_chains(hass, addon):
    hass.config.language = "uk"
    addon.policy = golden("settings-policy")["policy"]
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data
    groups = await open_options(hass, "settings")
    strings = await translation.async_get_translations(hass, "uk", "options", [DOMAIN])
    prefix = f"component.{DOMAIN}.options.step"
    assert strings[f"{prefix}.settings.menu_options.account_settings"] == "Акаунти"
    menu = await select_step(hass, groups, next_step_id="account_settings")
    form = await select_step(hass, menu, next_step_id="account_sync_chain")
    choices, = form["data_schema"].schema.values()
    assert choices.config["options"] == [{"value": "silpo", "label": "Сільпо"}]
    form = await select_step(hass, form, chain="silpo")
    assert form["description_placeholders"]["current"] == "1"
    assert form["description_placeholders"]["chain"] == "Сільпо"
    result = await select_step(hass, form, sync_mode="off")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"account_sync_days_overrides": {"silpo": "off"}}

    addon.policy["values"]["account_sync_days_overrides"] = {"silpo": "off"}
    addon.policy["chains"]["silpo"]["account_sync_days"] = {"value": "off", "source": "ha_chain"}
    groups = await open_options(hass, "settings")
    menu = await select_step(hass, groups, next_step_id="account_settings")
    form = await select_step(hass, menu, next_step_id="account_sync_chain")
    form = await select_step(hass, form, chain="silpo")
    assert form["description_placeholders"]["current"] == "Вимкнено"
    result = await select_step(hass, form, sync_mode="inherit")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"account_sync_days_overrides": {}}

    groups = await open_options(hass, "settings")
    menu = await select_step(hass, groups, next_step_id="account_settings")
    form = await select_step(hass, menu, next_step_id="account_sync_global")
    invalid = await select_step(hass, form, sync_mode="interval", account_sync_days=1.5)
    assert invalid["errors"] == {"account_sync_days": "invalid_account_sync_days"}
    result = await select_step(hass, invalid, sync_mode="interval", account_sync_days=3)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"account_sync_days": 3}
    assert entry.runtime_data is coordinator
    assert "account_sync_days" not in entry.options


async def test_schedule_options_show_source_reject_failed_save_and_reset(hass, addon):
    addon.policy = golden("settings-policy")["policy"]
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data
    assert not {"radius_km", "chains", "min_real_discount"} & entry.options.keys()

    result = await scanning_option(hass, "scan_global")
    assert result["description_placeholders"]["current"] == "09:00, 21:00"
    invalid = await select_step(hass, result, scan_times="09:00 09:00", inherit=False)
    assert invalid["errors"] == {"scan_times": "invalid_scan_times"}
    assert not addon.policy_changes

    addon.policy_error = addon.response_error(409)
    result = await select_step(hass, result, scan_times="18:00\n07:30", inherit=False)
    assert result["errors"] == {"base": "stale_settings"}
    assert addon.policy_changes[-1] == {"scan_times": ["07:30", "18:00"]}
    assert entry.runtime_data is coordinator

    addon.policy_error = addon.error("unconfirmed_settings")
    result = await select_step(hass, result, scan_times="18:00", inherit=False)
    assert result["errors"] == {"base": "cannot_confirm_settings"}
    assert result["description_placeholders"]["current"] == "09:00, 21:00"
    assert entry.runtime_data is coordinator
    addon.policy_error = None
    result = await select_step(hass, result, inherit=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"scan_times": None}

    result = await scanning_option(hass, "scan_chain")
    result = await select_step(hass, result, chain="metro")
    assert result["description_placeholders"]["current"] == "12:35"
    result = await select_step(hass, result, inherit=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"scan_times_overrides": {"eva": ["15:00"]}}


async def test_settings_reset_keeps_local_options_until_confirmed_and_delivers_queue(hass, addon, frozen, notices):
    frozen.move_to("2025-01-21T15:00:00Z")
    sent = []
    hass.services.async_register("notify", "custom", lambda call: sent.append(dict(call.data)))
    deal, = golden("deals")["deals"]
    snapshot(addon, deals=[deal])
    addon.accounts["silpo"].update(state="connected", ever_connected=True)
    addon.policy = golden("settings-policy")["policy"]
    addon.policy["global"]["history_retention_days"] = {"value": 240, "source": "ha_global"}
    addon.policy["global"]["deal_retention_days"] = {"value": 45, "source": "ha_global"}
    addon.policy["reset"] = {
        "changed": True, "private": False,
        "global": {"min_real_discount": {"value": 15, "source": "default"},
                   "history_retention_days": {"value": "unlimited", "source": "default"},
                   "deal_retention_days": {"value": 30, "source": "default"}},
        "chains": {"metro": {"min_real_discount": {"value": 15, "source": "default"}}},
        "shortenings": {"deal_retention_days": 30},
    }
    addon.reset_settings = {**addon.policy, "revision": addon.policy["revision"] + 1,
                            "reset": {"changed": False},
                            "pending_retention": {"revision": addon.policy["revision"],
                                                  "values": {"deal_retention_days": None},
                                                  "shortenings": {"deal_retention_days": 30}}}
    hass.config.language = "uk"
    await install(hass, notify_target="notify.custom", poll_interval=5, notify_repeat_days=20,
                  quiet_hours={"start": "10:00:00", "end": "21:00:00"})
    entry, = hass.config_entries.async_entries(DOMAIN)
    options = dict(entry.options)
    coordinator = entry.runtime_data
    watches = await addon.async_watchlist()
    assert not sent and "price_radar_deals" not in notices

    groups = await open_options(hass, "settings")
    preview = await select_step(hass, groups, next_step_id="reset_settings")
    assert preview["step_id"] == "reset_settings"
    strings = await translation.async_get_translations(hass, "uk", "options", [DOMAIN])
    prefix = f"component.{DOMAIN}.options.step."
    assert strings[f"{prefix}settings.menu_options.reset_settings"] == "Скинути до типових"
    assert "Видалені дані не можна відновити" in strings[f"{prefix}reset_settings.description"]
    assert "45 → 30" in preview["description_placeholders"]["reductions"]
    assert "240 → ∞" in preview["description_placeholders"]["addon_changes"]
    assert "METRO" in preview["description_placeholders"]["addon_changes"]
    assert "5 → 30" in preview["description_placeholders"]["local_changes"]
    assert not addon.policy_changes
    groups = await select_step(hass, preview, confirm=False)
    assert groups["step_id"] == "settings" and not addon.policy_changes

    preview = await select_step(hass, groups, next_step_id="reset_settings")
    addon.policy_error = addon.response_error(409)
    preview = await select_step(hass, preview, confirm=True)
    assert preview["errors"] == {"base": "stale_settings"}
    assert entry.options == options
    addon.policy_error = addon.error("cannot_connect")
    preview = await select_step(hass, preview, confirm=True)
    assert preview["errors"] == {"base": "cannot_confirm_settings"}
    assert entry.options == options and not sent
    addon.policy_error = None
    result = await select_step(hass, preview, confirm=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data is coordinator
    assert entry.options == {k: v for k, v in options.items()
                             if k not in {"poll_interval", "quiet_hours", "notify_repeat_days"}}
    assert await addon.async_watchlist() == watches
    assert addon.accounts["silpo"]["state"] == "connected"
    assert addon.policy_changes[-1] == ("reset", addon.policy["revision"] - 1, {"deal_retention_days": 30})
    snapshot(addon)
    await tick(hass, frozen, 31)
    assert len(sent) == 1 and "79.90 ₴" in sent[0]["message"]


@pytest.mark.parametrize("committed", [False, True])
async def test_real_settings_client_confirms_reset_after_lost_reply(installation, socket_enabled, committed):
    client_module = importlib.import_module("custom_components.price_radar.client")
    current = golden("settings-policy")["policy"]
    current["global"]["deal_retention_days"] = {"value": 45, "source": "ha_global"}
    reductions = {"deal_retention_days": 30}
    current["reset"] = {"changed": True, "shortenings": reductions,
                        "global": {"deal_retention_days": {"value": 30, "source": "default"}}}
    after = {**current, "revision": current["revision"] + 1, "reset": {"changed": False}}
    if committed:
        after["pending_retention"] = {"revision": current["revision"], "shortenings": reductions,
                                      "values": {"deal_retention_days": None}}
    requests = []

    async def read(_request):
        requests.append("GET")
        return web.json_response({"policy": after})

    async def reset(request):
        requests.append(await request.json())
        request.transport.close()
        return web.Response()

    server = web.Application()
    server.router.add_get("/api/settings", read)
    server.router.add_post("/api/settings", reset)
    async with TestServer(server) as endpoint, ClientSession() as session:
        client = client_module.AddonClient(session, str(endpoint.make_url("/")))
        if committed:
            assert await client.async_reset_policy(current) == after
        else:
            with pytest.raises(client_module.AddonError, match="unconfirmed_settings"):
                await client.async_reset_policy(current)
    assert requests == [
        {"policy": {"schema_version": 1, "revision": current["revision"], "values": {},
                    "reset": True, "confirm_retention": reductions}},
        "GET",
    ]


async def test_settings_diagnostics_allowlists_sources_and_pending(hass, addon):
    addon.policy = golden("settings-policy")["policy"]
    addon.policy["pending_retention"] = {
        "revision": addon.policy["revision"], "values": {"history_retention_days": 730, "secret": "blocked"},
        "shortenings": {"history_retention_days": 730, "secret": "blocked"},
    }
    addon.policy["global"]["secret"] = {"value": "blocked", "source": "ha_global"}
    addon.policy["global"]["scan_times"]["extra"] = "blocked"
    addon.policy["chains"]["blocked"] = addon.policy["chains"]["metro"]
    addon.policy["chains"]["metro"]["radius_km"] = {"value": {"address": "blocked"}, "source": "ha_global"}
    await install(hass, notify_target="notify.private_target", todo_entity="todo.private_list", poll_interval=5)
    entry, = hass.config_entries.async_entries(DOMAIN)
    diagnostics = importlib.import_module("custom_components.price_radar.diagnostics")
    result = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    assert result["addon"]["available"] is True
    assert result["addon"]["schema_version"] == 1
    assert result["addon"]["revision"] == addon.policy["revision"]
    assert result["addon"]["global"]["history_retention_days"] == {"value": "unlimited", "source": "default"}
    assert result["addon"]["chains"]["metro"]["min_real_discount"] == {"value": 25, "source": "ha_chain"}
    assert result["addon"]["pending_retention"]["fields"] == {
        "history_retention_days": {"active": "unlimited", "pending": 730},
    }
    assert result["local"]["notify_target"] == {"configured": True}
    assert result["local"]["poll_interval"] == {"value": 5, "source": "ha_global"}
    assert result["local"]["notify_repeat_days"] == {"value": 7, "source": "default"}
    assert all(value not in str(result) for value in ("private_target", "private_list", URL, "blocked"))
    addon.online = False
    unavailable = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    assert unavailable["addon"] == {"available": False}
    assert unavailable["local"] == result["local"]


async def test_retention_preview_cancel_confirm_and_refresh_stale_revision(hass, addon):
    addon.policy = golden("settings-policy")["policy"]
    limits = {"deal_retention_days": 30, "plan_retention_days": 7}
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data
    hass.config.language = "uk"
    strings = await translation.async_get_translations(hass, "uk", "options", [DOMAIN])
    prefix = f"component.{DOMAIN}.options.step"
    assert strings[f"{prefix}.settings.menu_options.retention"] == "Зберігання"
    assert "не можна відновити" in strings[f"{prefix}.retention_confirm.description"]

    groups = await open_options(hass, "settings")
    result = await select_step(hass, groups, next_step_id="retention")
    back = await select_step(hass, result, back=True)
    assert back["step_id"] == "settings"
    result = await select_step(hass, back, next_step_id="retention")
    invalid = await select_step(hass, result, history_retention_days=90.5, deal_retention_days=30,
                                plan_retention_days=7)
    assert invalid["errors"] == {"history_retention_days": "invalid_retention_days"}
    changes = {**limits, "history_retention_days": 730}
    preview = await select_step(hass, invalid, **changes)
    assert preview["step_id"] == "retention_confirm"
    assert "∞ → 730" in preview["description_placeholders"]["reductions"]
    assert not addon.policy_changes

    result = await select_step(hass, preview, confirm=False)
    assert result["step_id"] == "retention"
    assert not addon.policy_changes
    preview = await select_step(hass, result, **changes)
    addon.policy = {**addon.policy, "revision": addon.policy["revision"] + 1,
                    "global": {**addon.policy["global"],
                               "history_retention_days": {"value": 900, "source": "ha_global"}}}
    result = await select_step(hass, preview, confirm=True)
    assert result["step_id"] == "retention"
    assert result["errors"] == {"base": "stale_settings"}
    assert "900" in result["description_placeholders"]["history_retention_days"]

    preview = await select_step(hass, result, **changes)
    assert "900 → 730" in preview["description_placeholders"]["reductions"]
    result = await select_step(hass, preview, confirm=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == ({"history_retention_days": 730}, {"history_retention_days": 730})
    addon.policy["pending_retention"] = {"revision": addon.policy["revision"],
                                         "values": {"history_retention_days": 730},
                                         "shortenings": {"history_retention_days": 730}}
    groups = await open_options(hass, "settings")
    result = await select_step(hass, groups, next_step_id="retention")
    assert "730" in result["description_placeholders"]["pending"]
    result = await select_step(hass, result, **limits, history_retention_days=0)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"history_retention_days": "unlimited"}
    assert entry.runtime_data is coordinator


async def catalog_option(hass, step, *, field=None, chain=None):
    menu = await open_options(hass, "settings")
    menu = await select_step(hass, menu, next_step_id="catalog")
    form = await select_step(hass, menu, next_step_id=step)
    if chain is not None:
        form = await select_step(hass, form, chain=chain)
    return form if field is None else await select_step(hass, form, field=field)


async def test_catalog_options_write_v1_and_display_server_refusal(hass, installation, socket_enabled):
    hass.config.language = "uk"
    policy = golden("catalog-settings-policy")["policy"]
    writes = []
    refuse = True
    deal_reads = 0

    responses = {
        "/health": {"api_version": 1, "database": "ok", "last_scan": None},
        "/api/watchlist": golden("watchlist"),
        "/api/stores": golden("stores"),
        "/api/deals": {"deals": [], "fakes": []},
        "/api/settings": {"policy": policy},
    }

    async def read(request):
        nonlocal deal_reads
        if request.path == "/api/deals":
            deal_reads += 1
        return web.json_response(responses[request.path])

    async def write(request):
        nonlocal refuse
        payload = await request.json()
        if "policy" not in payload:
            return web.json_response({"settings_schema_version": 1})
        writes.append((dict(request.query), payload))
        if refuse:
            refuse = False
            return web.json_response(
                {"field": "catalog_window_overrides", "error": "catalog_window_outside_global"}, status=400,
            )
        policy["revision"] += 1
        for key, value in payload["policy"]["values"].items():
            policy["values"][key] = value
            policy["global"][key] = {"value": value, "source": "ha_global"}
        return web.json_response({"policy": policy})

    server = web.Application()
    server.add_routes([web.get(path, read) for path in responses])
    server.router.add_post("/api/settings", write)
    async with TestServer(server) as endpoint:
        await install(hass, str(endpoint.make_url("/")))
        entry, = hass.config_entries.async_entries(DOMAIN)
        coordinator, original_options = entry.runtime_data, entry.options.copy()
        form = await catalog_option(hass, "catalog_global", field="catalog_window")
        invalid = await select_step(hass, form, inherit=False, window_start="01:30", window_end="01:30")
        assert invalid["errors"] == {"base": "invalid_catalog_window"}
        assert not writes
        refused = await select_step(hass, invalid, inherit=False, window_start="00:30", window_end="03:00")
        assert refused["errors"] == {"base": "catalog_rejected"}
        assert "Нічне вікно" in refused["description_placeholders"]["refusal"]
        assert "має повністю вкладатися" in refused["description_placeholders"]["refusal"]
        assert refused["description_placeholders"]["current"] == "23:00–02:00"

        saved = await select_step(hass, refused, inherit=False, window_start="22:00", window_end="03:00")
        assert saved["type"] is FlowResultType.CREATE_ENTRY
        form = await catalog_option(hass, "catalog_global", field="catalog_window")
        assert form["description_placeholders"]["current"] == "22:00–03:00"
        form = await catalog_option(hass, "catalog_global", field="catalog_show_enabled")
        baseline_reads = deal_reads
        assert (await select_step(hass, form, inherit=False, value=False))["type"] is FlowResultType.CREATE_ENTRY
        form = await catalog_option(hass, "catalog_global", field="catalog_show_enabled")
        assert form["description_placeholders"]["current"] == "Вимкнено"
        assert policy["global"]["catalog_enabled"]["value"] is True
        assert entry.runtime_data is coordinator
        assert entry.options == original_options
        assert deal_reads > baseline_reads

        form = await catalog_option(hass, "catalog_global", field="catalog_retention_days")
        preview = await select_step(hass, form, inherit=False, value=365)
        assert (await select_step(hass, preview, confirm=True))["type"] is FlowResultType.CREATE_ENTRY
        form = await catalog_option(hass, "catalog_global", field="catalog_retention_days")
        assert form["description_placeholders"]["current"] == "365"

        form = await catalog_option(hass, "catalog_global", field="catalog_enrichment_daily_budget")
        assert (await select_step(hass, form, inherit=False, value=0))["type"] is FlowResultType.CREATE_ENTRY
        form = await catalog_option(hass, "catalog_global", field="catalog_enrichment_enabled")
        assert form["description_placeholders"]["current"] == "Вимкнено"
        assert (await select_step(hass, form, inherit=False, value=True))["type"] is FlowResultType.CREATE_ENTRY
        form = await catalog_option(hass, "catalog_global", field="catalog_enrichment_enabled")
        assert form["description_placeholders"]["current"] == "Увімкнено"
        form = await catalog_option(hass, "catalog_global", field="catalog_enrichment_daily_budget")
        assert form["description_placeholders"]["current"] == "0"

    assert writes == [
        ({}, {"policy": {"schema_version": 1, "revision": 1, "values": {"catalog_window": ["00:30", "03:00"]}}}),
        ({}, {"policy": {"schema_version": 1, "revision": 1, "values": {"catalog_window": ["22:00", "03:00"]}}}),
        ({}, {"policy": {"schema_version": 1, "revision": 2, "values": {"catalog_show_enabled": False}}}),
        ({}, {"policy": {"schema_version": 1, "revision": 3, "values": {"catalog_retention_days": 365},
                         "confirm_retention": {"catalog_retention_days": 365}}}),
        ({}, {"policy": {"schema_version": 1, "revision": 4, "values": {"catalog_enrichment_daily_budget": 0}}}),
        ({}, {"policy": {"schema_version": 1, "revision": 5, "values": {"catalog_enrichment_enabled": True}}}),
    ]


async def test_catalog_options_inherit_without_overwriting_other_chains(hass, addon):
    hass.config.language = "uk"
    addon.policy = golden("catalog-settings-policy")["policy"]
    addon.policy["values"]["catalog_window_overrides"]["silpo"] = ["00:30", "01:00"]
    await install(hass)

    form = await catalog_option(hass, "catalog_chain", chain="metro", field="catalog_window")
    assert form["description_placeholders"]["current"] == "00:00–01:30"
    assert form["description_placeholders"]["source"] == "мережеве HA"
    assert (await select_step(hass, form, inherit=True))["type"] is FlowResultType.CREATE_ENTRY

    form = await catalog_option(hass, "catalog_chain", chain="eva", field="catalog_enabled")
    assert (await select_step(hass, form, inherit=True))["type"] is FlowResultType.CREATE_ENTRY

    form = await catalog_option(hass, "catalog_global", field="catalog_request_interval_seconds")
    assert (await select_step(hass, form, inherit=True))["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes == [
        {"catalog_window_overrides": {"silpo": ["00:30", "01:00"]}},
        {"catalog_enabled_overrides": None},
        {"catalog_request_interval_seconds": None},
    ]


async def test_catalog_retention_requires_fresh_exact_confirmation(hass, addon):
    addon.policy = golden("catalog-settings-policy")["policy"]
    await install(hass)
    field = "catalog_retention_days"
    form = await catalog_option(hass, "catalog_global", field=field)
    invalid = await select_step(hass, form, inherit=False, value=90)
    assert invalid["errors"] == {"base": "invalid_catalog_retention"}
    preview = await select_step(hass, invalid, inherit=False, value=365)
    assert preview["step_id"] == "catalog_retention_confirm"
    assert preview["description_placeholders"] == {"current": "∞", "target": "365"}
    form = await select_step(hass, preview, confirm=False)
    assert form["step_id"] == "catalog_edit"
    assert not addon.policy_changes

    preview = await select_step(hass, form, inherit=False, value=365)
    addon.policy = {**addon.policy, "revision": 2, "global": {
        **addon.policy["global"], field: {"value": 500, "source": "ha_global"},
    }, "values": {**addon.policy["values"], field: 500}}
    stale = await select_step(hass, preview, confirm=True)
    assert stale["errors"] == {"base": "stale_settings"}
    assert stale["description_placeholders"]["current"] == "500"

    preview = await select_step(hass, stale, inherit=False, value=300)
    assert preview["description_placeholders"] == {"current": "500", "target": "300"}
    assert (await select_step(hass, preview, confirm=True))["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == ({field: 300}, {field: 300})

    form = await catalog_option(hass, "catalog_global", field=field)
    assert (await select_step(hass, form, inherit=False, value=0))["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {field: "unlimited"}


async def test_catalog_options_link_to_ingress_without_editing_protected_scope(hass, addon):
    hass.config.language = "uk"
    addon.policy = golden("catalog-settings-policy")["policy"]
    await install(hass)
    form = await catalog_option(hass, "catalog_global")
    with pytest.raises(InvalidData):
        await select_step(hass, form, field="catalog_included_categories")
    scope = await catalog_option(hass, "catalog_scope")
    strings = await translation.async_get_translations(hass, "uk", "options", [DOMAIN])
    description = strings[f"component.{DOMAIN}.options.step.catalog_scope.description"].format(
        **scope["description_placeholders"],
    )
    assert "(/app/local_price_radar)" in description
    assert "Товари → Фоновий збір цін" in description
    assert not addon.policy_changes and not addon.catalog_filters


async def test_empty_background_scope_keeps_explicit_watch_and_scan_available(hass, addon, frozen):
    registry, watch_id = await install(hass)
    last_scan = registry.async_get_entity_id("sensor", DOMAIN, "last_scan")
    assert hass.states.get(watch_id).state == "90.0"

    addon.health["catalog"] = golden("catalog-empty-scope")
    await tick(hass, frozen, 30)
    assert hass.states.get(watch_id).state == "90.0"

    await hass.services.async_call(DOMAIN, "scan_now", blocking=True)
    await hass.async_block_till_done()
    assert addon.running
    watch, = addon.watches
    addon.watches = [{**watch, "best": {**watch["best"], "price": 80.0, "unit_price": 80.0}}]
    addon.running = False
    addon.health["last_scan"] = dt_util.utcnow().isoformat()
    await tick(hass, frozen, 1)
    assert hass.states.get(last_scan).state == addon.health["last_scan"]
    assert hass.states.get(watch_id).state == "80.0"


async def test_live_analysis_settings_show_bounds_and_inherit(hass, addon):
    addon.policy = golden("settings-policy")["policy"]
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    groups = await open_options(hass, "settings")
    analysis = await select_step(hass, groups, next_step_id="discounts")
    chain = await select_step(hass, analysis, next_step_id="discount_chain")
    form = await select_step(hass, chain, chain="metro")
    assert form["description_placeholders"]["current"] == "25"
    with pytest.raises(InvalidData):
        await select_step(hass, form, min_real_discount=101, inherit=False)
    assert not addon.policy_changes
    result = await select_step(hass, form, inherit=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"min_real_discount_overrides": {"eva": 0}}
    assert "min_real_discount" not in entry.options


async def test_promotion_evidence_switch_refreshes_without_reloading(hass, addon):
    addon.policy = golden("settings-policy")["policy"]
    addon.policy["global"]["promotion_evidence_enabled"] = {"value": True, "source": "default"}
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data
    groups = await open_options(hass, "settings")
    analysis = await select_step(hass, groups, next_step_id="discounts")
    form = await select_step(hass, analysis, next_step_id="promotion_evidence")
    polls = addon.polls

    saved = await select_step(hass, form, promotion_evidence_enabled=False, inherit=False)

    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"promotion_evidence_enabled": False}
    assert entry.runtime_data is coordinator
    assert addon.polls > polls


async def test_conditional_explanations_switch_is_live_and_can_inherit(hass, addon):
    addon.policy = golden("settings-policy")["policy"]
    addon.policy["global"]["conditional_explanations_enabled"] = {"value": False, "source": "default"}
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data

    async def form():
        groups = await open_options(hass, "settings")
        pickup = await select_step(hass, groups, next_step_id="pickup_plan")
        return await select_step(hass, pickup, next_step_id="conditional_explanations_enabled")

    saved = await select_step(hass, await form(), conditional_explanations_enabled=True, inherit=False)
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"conditional_explanations_enabled": True}
    inherited = await select_step(hass, await form(), inherit=True)
    assert inherited["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"conditional_explanations_enabled": None}
    assert entry.runtime_data is coordinator


async def test_pickup_plan_and_candidate_policy_show_values_and_save(hass, addon):
    hass.config.language = "uk"
    addon.policy = golden("settings-policy")["policy"]
    await install(hass)
    strings = await translation.async_get_translations(hass, "uk", "options", [DOMAIN])
    group = f"component.{DOMAIN}.options.step.settings.menu_options"
    assert strings[f"{group}.discounts"] == "Аналіз знижок"
    assert strings[f"{group}.pickup_plan"] == "План самовивозу"

    result = await scanning_option(hass, "candidate_global")
    assert result["description_placeholders"] == {"current": "5", "source": "типове", "chain": ""}
    result = await select_step(hass, result, need_candidate_limit=1.5, inherit=False)
    assert result["errors"] == {"need_candidate_limit": "invalid_policy_value"}
    assert not addon.policy_changes
    result = await select_step(hass, result, need_candidate_limit=1, inherit=False)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"need_candidate_limit": 1}

    result = await open_options(hass, "settings")
    result = await select_step(hass, result, next_step_id="pickup_plan")
    result = await select_step(hass, result, next_step_id="plan_max_distance_km")
    assert result["description_placeholders"]["current"] == "Без обмеження"
    assert (await select_step(hass, result, inherit=False, unlimited=True))["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"plan_max_distance_km": "unlimited"}


async def test_discount_options_reject_a_stale_form_until_resubmitted(hass, addon):
    addon.policy = golden("settings-policy")["policy"]
    await install(hass)
    result = await open_options(hass, "settings")
    result = await select_step(hass, result, next_step_id="discounts")
    result = await select_step(hass, result, next_step_id="discount_global")
    addon.policy = {**addon.policy, "revision": addon.policy["revision"] + 1}

    result = await select_step(hass, result, min_real_discount=32, inherit=False)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "stale_settings"}
    entry, = hass.config_entries.async_entries(DOMAIN)
    assert "min_real_discount" not in entry.options

    result = await select_step(hass, result, min_real_discount=32, inherit=False)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "min_real_discount" not in entry.options


async def test_package_history_option_writes_live_policy_and_can_inherit(hass, addon):
    hass.config.language = "uk"
    addon.policy = golden("settings-policy")["policy"]
    addon.policy["global"]["package_history_enabled"] = {"value": False, "source": "default"}
    await install(hass)

    async def package_option():
        result = await open_options(hass, "settings")
        result = await select_step(hass, result, next_step_id="discounts")
        return await select_step(hass, result, next_step_id="package_history")

    form = await package_option()
    assert form["description_placeholders"]["current"] == "Вимкнено"
    assert (await select_step(hass, form, package_history_enabled=True, inherit=False))["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"package_history_enabled": True}
    addon.policy["values"]["package_history_enabled"] = True
    addon.policy["global"]["package_history_enabled"] = {"value": True, "source": "ha_global"}
    form = await package_option()
    assert form["description_placeholders"]["current"] == "Увімкнено"
    assert (await select_step(hass, form, inherit=True))["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"package_history_enabled": None}


async def test_price_target_switch_writes_live_addon_policy(hass, addon):
    hass.config.language = "uk"
    addon.policy = golden("settings-policy")["policy"]
    addon.policy["global"]["price_targets_enabled"] = {"value": False, "source": "default"}
    await install(hass)
    result = await open_options(hass, "settings")
    form = await select_step(hass, result, next_step_id="price_targets_enabled")
    assert form["description_placeholders"]["current"] == "Вимкнено"
    result = await select_step(hass, form, price_targets_enabled=True, inherit=False)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes[-1] == {"price_targets_enabled": True}
    entry, = hass.config_entries.async_entries(DOMAIN)
    assert "price_targets_enabled" not in entry.options


@pytest.mark.parametrize(("key", "default", "override"), [
    ("recipe_menu_preview_enabled", False, True),
    ("recipe_suggestion_count", 3, 6),
])
async def test_menu_preview_options_patch_and_inherit_live(hass, addon, key, default, override):
    addon.policy = golden("settings-policy")["policy"]
    addon.policy["global"][key] = {"value": default, "source": "default"}
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data

    async def open_recipe_option():
        menu = await open_options(hass, "settings")
        menu = await select_step(hass, menu, next_step_id="recipes")
        return await select_step(hass, menu, next_step_id=key)

    form = await open_recipe_option()
    result = await select_step(hass, form, inherit=False, **{key: override})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes == [{key: override}]

    # Наступний GET відображає збережену політику add-on’а.
    addon.policy["revision"] += 1
    addon.policy["values"][key] = override
    addon.policy["global"][key] = {"value": override, "source": "ha_global"}
    form = await open_recipe_option()
    result = await select_step(hass, form, inherit=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes == [{key: override}, {key: None}]
    assert key not in entry.options
    assert entry.runtime_data is coordinator


async def test_recipe_options_share_revision_and_keep_sensor_local(hass, addon):
    addon.policy = golden("settings-policy")["policy"]
    addon.policy["values"]["recipe_servings"] = 6
    addon.policy["global"]["recipe_servings"] = {"value": 6, "source": "ha_global"}
    addon.policy["recipe_private"] = {
        "recipe_sites": {"count": 2, "source": "ha_global", "host": "private.example"},
        "recipe_have_by_default": {"count": True, "source": "ha_global"},
        "recipe_measure_overrides": {"count": 7, "source": "ha_chain"},
    }
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)

    async def recipe_option(step):
        menu = await open_options(hass, "settings")
        menu = await select_step(hass, menu, next_step_id="recipes")
        return await select_step(hass, menu, next_step_id=step)

    form = await recipe_option("recipe_servings")
    assert form["description_placeholders"]["current"] == "6"
    form = await select_step(hass, form, recipe_servings=6.5, inherit=False)
    assert form["errors"] == {"recipe_servings": "invalid_recipe_value"}
    assert not addon.policy_changes
    addon.policy = {**addon.policy, "revision": addon.policy["revision"] + 1}
    form = await select_step(hass, form, inherit=True)
    assert form["errors"] == {"base": "stale_settings"}
    assert addon.policy_changes == [{"recipe_servings": None}]
    assert (await select_step(hass, form, inherit=True))["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes == [{"recipe_servings": None}] * 2
    assert "recipe_servings" not in entry.options

    form = await recipe_option("recipe_panel")
    assert form["description_placeholders"]["panel_url"] == "/app/local_price_radar/recipe-settings"
    form = await recipe_option("recipe_sensor")
    assert (await select_step(hass, form, recipe_sensor=True))["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["recipe_sensor"] is True
    assert addon.policy_changes == [{"recipe_servings": None}] * 2
    diagnostics = importlib.import_module("custom_components.price_radar.diagnostics")
    result = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    assert result["local"]["recipe_sensor"] == {"value": True, "source": "ha_global"}
    assert result["addon"]["recipe_private"] == {"recipe_sites": {"count": 2, "source": "ha_global"}}
    assert "private.example" not in str(result)

    addon.policy = None
    form = await recipe_option("recipe_servings")
    assert form["errors"] == {"base": "unsupported_settings"}
    assert addon.policy_changes == [{"recipe_servings": None}] * 2


async def test_pantry_lot_policy_uses_addon_and_diagnostics_exports_only_safe_values(hass, addon):
    addon.policy = golden("settings-policy")["policy"]
    addon.policy["global"].update({
        "recipe_pantry_lots_enabled": {"value": True, "source": "addon"},
        "recipe_pantry_reminders_enabled": {"value": False, "source": "default"},
        "recipe_pantry_reminder_days": {"value": 3, "source": "default"},
        "recipe_pantry_entries": {"value": [{"label_date": "2042-01-01"}], "source": "addon"},
    })
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    menu = await open_options(hass, "settings")
    menu = await select_step(hass, menu, next_step_id="recipes")
    form = await select_step(hass, menu, next_step_id="recipe_pantry_reminder_days")
    assert form["description_placeholders"]["current"] == "3"
    form = await select_step(hass, form, recipe_pantry_reminder_days=0.5, inherit=False)
    assert form["errors"] == {"recipe_pantry_reminder_days": "invalid_recipe_value"}
    assert not addon.policy_changes
    assert (await select_step(hass, form, recipe_pantry_reminder_days=0.0, inherit=False))["type"] is FlowResultType.CREATE_ENTRY
    assert addon.policy_changes == [{"recipe_pantry_reminder_days": 0}]
    assert "recipe_pantry_reminder_days" not in entry.options
    diagnostics = importlib.import_module("custom_components.price_radar.diagnostics")
    result = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    assert "2042-01-01" not in str(result)


async def test_modern_addon_keeps_chain_radius_out_of_ha_options(hass, addon):
    addon.policy = golden("settings-policy")["policy"]
    addon.stores["stores"][0]["chain"] = "metro"
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data

    async def save(**values):
        result = await scanning_option(hass, "stores")
        result = await select_step(hass, result, next_step_id="store_chain")
        result = await select_step(hass, result, chain="metro")
        return await select_step(hass, result, store_id="nearest", **values)

    assert (await save(chain_radius_km=12))["type"] is FlowResultType.CREATE_ENTRY
    assert addon.settings[-1] == {"store_choice": {"chain": "metro", "radius_km": 12, "store_id": None}}
    assert (await save())["type"] is FlowResultType.CREATE_ENTRY
    assert addon.settings[-1] == {"store_choice": {"chain": "metro", "radius_km": None, "store_id": None}}
    assert "radius_overrides" not in entry.options
    assert entry.runtime_data is coordinator


async def test_legacy_addon_has_local_poll_settings_but_cannot_save_schedule(hass, addon):
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data
    result = await scanning_option(hass, "scan_global")
    assert result["errors"] == {"base": "unsupported_settings"}
    result = await select_step(hass, result, scan_times="08:30", inherit=False)
    assert result["errors"] == {"base": "unsupported_settings"}
    assert not addon.policy_changes

    addon.online = False
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(minutes=2)
    result = await scanning_option(hass, "poll_interval")
    assert (await select_step(hass, result, poll_interval=45))["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert coordinator.update_interval == timedelta(minutes=2)
    assert entry.runtime_data is coordinator
    addon.online = True
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(minutes=45)


async def test_options_search_add_and_remove_watches(hass, addon):
    registry, _ = await install(hass)
    addon.offers = [{**addon.watches[0]["best"], "product_key": "silpo:961183", "chain": "silpo",
                     "title": "Крупа гречана Ситий двір ядриця", "price": 109, "stock": "in_stock"}]

    result = await open_options(hass, "add_watch")
    result = await select_step(hass, result, query="   ")
    assert result["errors"] == {"query": "invalid_query"}
    result = await select_step(hass, result, query=" гречана ")
    choices = result["data_schema"].schema["product_key"].config["options"]
    assert any(option["label"].endswith("109.00 ₴ (Сільпо)") for option in choices)
    result = await select_step(hass, result, product_key="silpo:961183")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    watch = addon.watches[-1]
    assert (watch["kind"], watch["product_key"]) == ("product", "silpo:961183")
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"watch_{watch['id']}")
    assert hass.states.get(entity_id).state == "109"

    result = await open_options(hass, "add_watch")
    result = await select_step(hass, result, query=" сир ")
    result = await select_step(hass, result, product_key="need")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    need = addon.watches[-1]
    assert (need["kind"], need["query"]) == ("need", "сир")
    assert registry.async_get_entity_id("sensor", DOMAIN, f"watch_{need['id']}")

    result = await open_options(hass, "remove_watch")
    result = await select_step(hass, result, watch_id=str(watch["id"]))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(entity_id) is None
    assert registry.async_get_entity_id("sensor", DOMAIN, f"watch_{watch['id']}") is None
    assert len(addon.settings) == 1


@pytest.mark.parametrize(("kind", "field"), [("need", "candidates"), ("product", "matches")])
async def test_options_reject_selected_match(hass, addon, kind, field):
    candidate = {"product_key": "silpo:961183", "title": "Крупа гречана"}
    addon.watches[0].update(kind=kind, **{field: [candidate]})
    await install(hass)
    result = await open_options(hass, "reject_match")
    result = await select_step(hass, result, watch_id="1")
    result = await select_step(hass, result, product_key=candidate["product_key"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await open_options(hass, "reject_match")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_matches"


async def test_options_explain_when_all_stores_are_outside_radius(hass, addon):
    hass.config.language = "uk"
    addon.stores["stores"] = [{
        **addon.stores["stores"][0], "chain": "silpo", "store_id": "42",
        "name": "Сільпо", "address": "Київ", "distance_km": 6.49,
    }]
    addon.stores["missing"] = []  # З all=true API повертає перелік, а не стан автоматичного вибору.
    await install(hass, radius_km=5)

    result = await open_options(hass, "stores")
    result = await select_step(hass, result, next_step_id="store_chain")
    result = await select_step(hass, result, chain="silpo")

    assert result["step_id"] == "choose_store"
    choices = result["data_schema"].schema["store_id"].config["options"]
    assert choices == [
        {"value": "nearest", "label": "Найближчий у межах 5 км (немає магазинів)"},
        {"value": "store:42", "label": "Сільпо — Київ (6.49 км)"},
    ]
    strings = await translation.async_get_translations(hass, "uk", "options", [DOMAIN])
    description = strings[f"component.{DOMAIN}.options.step.choose_store.description"].format(
        **result["description_placeholders"],
    )
    assert "виберіть магазин вручну або збільште радіус" in description

    result = await select_step(hass, result, store_id="store:42")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert addon.settings[-1]["store_overrides"] == {"silpo": "42"}


async def test_options_set_and_clear_one_chain_radius(hass, addon):
    hass.config.language = "uk"
    store = {**addon.stores["stores"][0], "address": "Київ", "distance_km": 6.49}
    addon.stores["stores"] = [{**store, "chain": chain} for chain in ("silpo", "metro")]
    await install(hass, radius_km=5)

    async def choose(chain):
        result = await open_options(hass, "stores")
        result = await select_step(hass, result, next_step_id="store_chain")
        return await select_step(hass, result, chain=chain)

    def automatic_label(result):
        return result["data_schema"].schema["store_id"].config["options"][0]["label"]

    result = await choose("silpo")
    strings = await translation.async_get_translations(hass, "uk", "options", [DOMAIN])
    assert strings[f"component.{DOMAIN}.options.step.choose_store.data.chain_radius_km"] == (
        "Радіус для цієї мережі, км"
    )
    result = await select_step(hass, result, store_id="nearest", chain_radius_km=7)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert addon.settings[-1]["radius_overrides"] == {"silpo": 7}
    assert addon.settings[-1]["radius_km"] == 5

    result = await choose("silpo")
    assert automatic_label(result) == "Найближчий у межах 7 км"
    assert automatic_label(await choose("metro")) == "Найближчий у межах 5 км (немає магазинів)"

    result = await select_step(hass, result, store_id="nearest")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert addon.settings[-1]["radius_overrides"] == {}
    assert automatic_label(await choose("silpo")) == "Найближчий у межах 5 км (немає магазинів)"


async def test_options_choose_city_store_and_nearest(hass, addon):
    hass.config.language = "uk"
    await install(hass, store_overrides={"eva": "17"})
    entry, = hass.config_entries.async_entries(DOMAIN)
    addon.stores["stores"].append({**addon.stores["stores"][0], "chain": "silpo", "store_id": "42"})

    result = await open_options(hass, "stores")
    result = await select_step(hass, result, next_step_id="city")
    result = await select_step(hass, result, city_override=" Київ ")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert {key: addon.settings[-1][key] for key in ("city_override", "store_overrides")} == {
        "city_override": "Київ", "store_overrides": {},
    }

    for store_id, expected in (("store:42", {"silpo": "42"}), ("nearest", {})):
        result = await open_options(hass, "stores")
        result = await select_step(hass, result, next_step_id="store_chain")
        result = await select_step(hass, result, chain="silpo")
        choices = result["data_schema"].schema["store_id"].config["options"]
        assert choices[0] == {"value": "nearest", "label": "Найближчий у межах 8 км"}
        result = await select_step(hass, result, store_id=store_id)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.options["store_overrides"] == expected
        assert addon.settings[-1] == {
            **SETTINGS, "latitude": 50.4501, "longitude": 30.5234,
            "city_override": "Київ", "store_overrides": expected,
        }
    assert addon.store_queries == [("silpo", True), ("silpo", True)]

    result = await open_options(hass, "stores")
    result = await select_step(hass, result, next_step_id="city")
    await select_step(hass, result, city_override="")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert addon.settings[-1]["city_override"] is None


async def test_options_choose_independent_todo_lists(hass, addon, frozen):
    source = await create_todo(hass, "Покупки")
    pickup = await create_todo(hass, "Самовивіз")
    await install(hass)
    assert addon.shopping == []
    entry, = hass.config_entries.async_entries(DOMAIN)
    result = await scanning_option(hass, "local_lists")
    await select_step(hass, result, todo_entity=source)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options["todo_entity"] == source
    await tick(hass, frozen, 0)
    _, targets, _ = addon.recipe_claims[-1]
    assert targets["shopping"]["status"] == "ready"
    assert targets["pickup"]["status"] == "unconfigured"
    assert addon.settings[-1] == {**SETTINGS, "latitude": 50.4501, "longitude": 30.5234}

    result = await scanning_option(hass, "local_lists")
    assert result["description_placeholders"] == {"shopping": "supports writing items", "pickup": "not configured"}
    await select_step(hass, result, todo_entity=source, pickup_todo_entity=pickup)
    await tick(hass, frozen, 0)
    assert addon.recipe_claims[-1][1]["pickup"]["name"] == "Самовивіз"

    result = await scanning_option(hass, "local_lists")
    await select_step(hass, result)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "todo_entity" not in entry.options
    assert "pickup_todo_entity" not in entry.options
    await tick(hass, frozen, 0)
    assert all(target["status"] == "unconfigured" for target in addon.recipe_claims[-1][1].values())


async def test_cannot_connect(hass, addon):
    addon.online = False
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL})
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}


async def tick(hass, frozen, minutes):
    frozen.tick(timedelta(minutes=minutes, seconds=1))
    # Спочатку дати циклу подій запустити прострочені таймери HA.
    await asyncio.sleep(0)
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.fixture
def frozen(hass, monkeypatch):
    monkeypatch.setattr(hass.config, "time_zone", "UTC")
    real_loop_time = monotonic
    with freeze_time("2025-01-21T00:00:00Z", real_asyncio=True) as clock, monkeypatch.context() as patch:
        start = dt_util.utcnow()
        patch.setattr(hass.loop, "time", lambda: real_loop_time() + (dt_util.utcnow() - start).total_seconds())
        yield clock


@pytest.fixture
def notices(hass):
    received = {}
    persistent_notification.async_register_callback(hass, lambda _event, items: received.update(items))
    return received


def listen_to_deals(hass):
    events = []

    @callback
    def append(event):
        events.append(dict(event.data))

    hass.bus.async_listen("price_radar_deal", append)
    return events


def snapshot(addon, *, deals=(), fakes=()):
    addon.deals = {"deals": list(deals), "fakes": list(fakes)}
    addon.health["last_scan"] = dt_util.utcnow().isoformat()


def new_price(deal, price):
    return {**deal, "id": f"{deal['id'].rsplit('@', 1)[0]}@{price}",
            "offer": {**deal["offer"], "price": float(price)},
            "message_parts": [
                {**part, "text": part["text"].replace("79.90 ₴", f"{price} ₴")}
                for part in deal["message_parts"]
            ]}


async def test_notify_entity_deduplicates_after_reload_and_renews(hass, addon, frozen, notices):
    frozen.move_to("2025-01-21T09:00:00Z")
    sent = []
    hass.states.async_set("notify.rozumnii_dim", "unknown")
    hass.services.async_register("notify", "send_message", lambda call: sent.append(dict(call.data)))
    events = listen_to_deals(hass)
    deal, = golden("deals")["deals"]
    second = new_price(deal, "74.90")
    fake = {**deal, "id": "fake", "message_parts": [{"style": "plain", "text": "нечесна знижка"}]}
    snapshot(addon, deals=[deal, second], fakes=[fake])
    await install(hass)
    notice = notices["price_radar_deals"]
    assert notice["title"] == "Ціновий радар: 2 вигідні пропозиції"
    assert "Не ведіться" in notice["message"] and "нечесна знижка" in notice["message"]
    assert r"**Сир 3\*200г \[x\] \| \~ \` — онлайн-ціна 79.90 ₴**" in notice["message"]
    assert f"[Відкрити на сайті METRO]({deal['offer']['url']})" in notice["message"]
    assert len(sent) == 1
    assert sent[0]["entity_id"] == "notify.rozumnii_dim"
    assert "Сир 3*200г [x] | ~ ` — онлайн-ціна 79.90 ₴" in sent[0]["message"]
    assert "**" not in sent[0]["message"]
    assert "нечесна знижка" not in sent[0]["message"]
    assert sent[0]["message"].splitlines().count(deal["offer"]["url"]) == 2
    assert len(events) == 2 and {event["id"] for event in events} == {deal["id"], second["id"]}
    assert events[0]["evaluation"] == deal["evaluation"]
    assert events[0]["image_url"] == deal["offer"]["image"]
    assert events[0]["product_url"] == deal["offer"]["url"]
    assert events[0]["card_path"] == f"/api/price_radar/media/card/{quote(deal['id'], safe='')}"

    entry, = hass.config_entries.async_entries(DOMAIN)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(sent) == 1 and len(events) == 2

    snapshot(addon)
    await tick(hass, frozen, 30)
    addon.online = False
    await tick(hass, frozen, 8 * 24 * 60)
    assert len(sent) == 1 and len(events) == 2
    addon.online = True
    snapshot(addon, deals=[deal])
    await tick(hass, frozen, 30)
    assert len(sent) == 2 and len(events) == 3


async def test_persistent_media_signatures_and_assistant_url(
    hass, addon, frozen, notices, hass_client_no_auth,
):
    frozen.move_to("2025-01-21T09:00:00Z")
    hass.config.external_url = "https://ha.example.com"
    deal, = golden("deals")["deals"]
    deal["id"] = "metro:сир?#(1)@магазин@79.90"
    fake = {
        **deal,
        "id": "fake",
        "offer": {**deal["offer"], "product_key": "metro:сир?#(2)", "store_id": "A & B+2"},
        "message_parts": [{"style": "plain", "text": "нечесна знижка"}],
    }
    snapshot(addon, deals=[deal], fakes=[fake])
    addon.media[f"/api/deals/{quote(deal['id'], safe='')}/card.png"] = PNG
    addon.media[f"/api/chart/{quote(fake['offer']['product_key'], safe='')}.png"] = PNG
    registry, _ = await install(hass)
    state = hass.states.get(registry.async_get_entity_id("sensor", DOMAIN, "fake_discounts"))
    fake_attr, = state.attributes["fakes"]
    chart_path = f"/api/price_radar/media/chart/{quote(fake['offer']['product_key'], safe='')}?store_id=A+%26+B%2B2"
    assert fake_attr["chart_path"] == chart_path
    assert fake_attr["card_path"] == "/api/price_radar/media/card/fake"
    assert fake_attr["image_url"] == fake["offer"]["image"]
    assert fake_attr["product_url"] == fake["offer"]["url"]

    message = notices["price_radar_deals"]["message"]
    card = message.split("![Картка пропозиції](", 1)[1].split(")", 1)[0]
    chart = message.split("[графік ціни](", 1)[1].split(")", 1)[0]
    assert card.startswith(f"/api/price_radar/media/card/{quote(deal['id'], safe='')}?authSig=")
    assert chart.startswith(chart_path + "&authSig=")
    helpers = importlib.import_module("custom_components.price_radar.media")
    external = helpers.async_assistant_media_url(hass, chart_path + "&days=60")
    assert external.startswith(f"https://ha.example.com{chart_path}&days=60&authSig=")
    client = await hass_client_no_auth()

    async def expect(url, status):
        async with client.get(url) as response:
            assert response.status == status
            if status == 200:
                assert await response.read() == PNG
                expected_cache = "private, no-store" if "/media/chart/" in url else "private, max-age=3600"
                assert response.headers["Cache-Control"] == expected_cache

    assistant_path = external.removeprefix("https://ha.example.com")
    for url in (card, chart, assistant_path):
        await expect(url, 200)

    # Зовнішній клієнт (наприклад, Telegram) завантажує актуальний PNG за тим самим підписом.
    addon_path = f"/api/chart/{quote(fake['offer']['product_key'], safe='')}.png"
    latest = tiny_png()
    addon.media[addon_path] = latest
    async with client.get(assistant_path) as response:
        assert response.status == 200 and await response.read() == latest
        assert response.headers["Cache-Control"] == "private, no-store"
    del addon.media[addon_path]
    async with client.get(assistant_path) as response:
        assert response.status == 404 and response.headers["Cache-Control"] == "private, no-store"
    addon.media[addon_path] = PNG
    await expect(assistant_path.replace("days=60", "days=61"), 401)
    frozen.tick(timedelta(hours=24, seconds=1))
    await expect(assistant_path, 401)
    frozen.tick(timedelta(days=28))
    await expect(card, 200)
    await expect(chart, 200)
    frozen.tick(timedelta(days=1))
    await expect(card, 401)
    await expect(chart, 401)


async def test_quiet_hours_queue_survives_reload_and_batches_at_end(hass, addon, frozen, monkeypatch, notices):
    monkeypatch.setattr(hass.config, "time_zone", "Europe/Kyiv")
    frozen.move_to("2025-01-21T21:10:00Z")
    sent = []
    hass.services.async_register("notify", "signal", lambda call: sent.append(dict(call.data)))
    events = listen_to_deals(hass)
    deal, = golden("deals")["deals"]
    snapshot(addon, deals=[deal])
    await install(hass, notify_target="notify.signal")
    assert "price_radar_deals" not in notices and sent == events == []
    entry, = hass.config_entries.async_entries(DOMAIN)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    second = new_price(deal, "74.90")
    snapshot(addon, deals=[deal, second])
    await tick(hass, frozen, 8 * 60 + 40)
    assert "price_radar_deals" not in notices and sent == events == []
    await tick(hass, frozen, 30)
    assert len(sent) == 1 and "entity_id" not in sent[0]
    assert "79.90 ₴" in sent[0]["message"] and "74.90 ₴" in sent[0]["message"]
    assert len(events) == 2 and {event["id"] for event in events} == {deal["id"], second["id"]}


def price_target(index, *, sequence=1, minutes_ago=0, ttl=24 * 60, kind="unit", amount="700.00"):
    target_id = str(UUID(int=index))
    crossed = dt_util.utcnow() - timedelta(minutes=minutes_ago)
    return {
        "key": f"{target_id}:1:{sequence}", "target_id": target_id, "name": f"Ціль {index} [тест]",
        "kind": kind, "amount_uah": amount, "threshold_uah": "700.00" if kind == "unit" else "600.00",
        "unit": "kg" if kind == "unit" else "list", "crossed_at": crossed.isoformat(),
        "valid_until": (crossed + timedelta(minutes=ttl)).isoformat(), "link": f"?tab=targets&target={target_id}",
        "items": ["private ingredient"], "address": "private address", "recipe": "private recipe",
    }


def listen_to_price_targets(hass):
    events = []

    @callback
    def append(event):
        events.append(dict(event.data))

    hass.bus.async_listen("price_radar_price_target", append)
    return events


async def target_poll(hass):
    entry, = hass.config_entries.async_entries(DOMAIN)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    return entry


async def test_price_targets_quiet_crosses_midnight_and_keeps_other_notifications(hass, addon, frozen, monkeypatch, notices):
    monkeypatch.setattr(hass.config, "time_zone", "Europe/Kyiv")
    frozen.move_to("2025-01-21T21:45:00Z")  # 23:45 за Києвом
    old, new = [], []
    hass.services.async_register("notify", "old", lambda call: old.append(dict(call.data)))
    hass.services.async_register("notify", "new", lambda call: new.append(dict(call.data)))
    target_events, deal_events = listen_to_price_targets(hass), listen_to_deals(hass)
    await install(hass, notify_target="notify.old", quiet_hours={"start": "23:00", "end": "08:00"})
    original_scan = addon.health["last_scan"]
    frozen.move_to("2025-01-21T22:05:00Z")
    one, two, cancelled = price_target(1), price_target(2, kind="list", amount="599.00"), price_target(3)
    addon.targets = [one, two, cancelled]
    entry = await target_poll(hass)
    assert old == new == target_events == deal_events == []
    assert "price_radar_price_targets" not in notices

    hass.config_entries.async_update_entry(entry, options={**entry.options, "notify_target": "notify.new"})
    await hass.async_block_till_done()
    addon.targets = [{**two, "amount_uah": "595.00"}, one]
    frozen.move_to("2025-01-22T05:59:59Z")
    await target_poll(hass)
    assert old == new == target_events == []
    frozen.move_to("2025-01-22T06:00:00Z")
    deal, = golden("deals")["deals"]
    addon.deals = {"deals": [deal], "fakes": []}
    await target_poll(hass)
    assert addon.health["last_scan"] == original_scan
    assert not old and len(new) == 2
    assert len(deal_events) == 1 and deal_events[0]["id"] == deal["id"]
    assert "price_radar_deals" in notices
    summary = notices["price_radar_price_targets"]["message"]
    assert "700.00 ₴ за кг" in summary and "595.00 ₴ за список" in summary and "Ціль 3" not in summary
    assert [item["key"] for item in target_events] == [one["key"], two["key"]]
    assert target_events[1] == {
        "key": two["key"], "kind": "list", "amount_uah": "595.00", "threshold_uah": "600.00",
        "unit": "list", "crossed_at": two["crossed_at"], "link": "/app/local_price_radar" + two["link"],
    }
    assert "private" not in summary and "private" not in str(new)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await target_poll(hass)
    assert len(target_events) == 2 and len(new) == 2


async def test_price_targets_only_current_episodes_after_first_success(hass, addon, frozen, notices):
    frozen.move_to("2025-01-21T12:00:00Z")
    events = listen_to_price_targets(hass)
    addon.targets_online = False
    await install(hass, notify_target="")
    frozen.move_to("2025-01-21T12:01:00Z")
    old = price_target(1)
    addon.targets = [old]
    frozen.move_to("2025-01-21T12:02:00Z")
    addon.targets_online = True
    entry = await target_poll(hass)
    assert events == []
    frozen.move_to("2025-01-21T12:03:00Z")
    first = price_target(1, sequence=2)
    expired = price_target(2, ttl=1)
    cancelled = price_target(3)
    addon.targets = [first, expired, cancelled]
    addon.targets_online = False
    await target_poll(hass)
    assert entry.runtime_data.last_update_success and events == []

    frozen.move_to("2025-01-21T12:04:00Z")
    addon.targets_online = True
    addon.targets = [expired]  # Втрата повноти та скасована ціль не створюють черги HA.
    await target_poll(hass)
    assert events == [] and "price_radar_price_targets" not in notices
    frozen.move_to("2025-01-21T12:05:00Z")
    addon.targets = [first]  # Поточний повний знімок відновив той самий епізод.
    await target_poll(hass)
    assert [item["key"] for item in events] == [first["key"]]
    assert "price_radar_price_targets" in notices


async def test_price_target_failed_notify_is_not_retried_after_reload(hass, addon, frozen, notices):
    frozen.move_to("2025-01-21T12:00:00Z")
    attempted = []

    async def reject(call):
        attempted.append(call.data["message"])
        raise HomeAssistantError("ambiguous delivery")

    hass.services.async_register("notify", "broken", reject)
    events = listen_to_price_targets(hass)
    await install(hass, notify_target="notify.broken")
    frozen.move_to("2025-01-21T12:01:00Z")
    first = price_target(1, ttl=2)
    addon.targets = [first]
    entry = await target_poll(hass)
    assert len(attempted) == 1 and events[0]["key"] == first["key"]
    assert "price_radar_price_targets" in notices

    frozen.move_to("2025-01-21T12:04:00Z")
    addon.targets = [{**first, "valid_until": "2025-01-21T13:00:00+00:00"}]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await target_poll(hass)
    assert len(attempted) == len(events) == 1
    second = price_target(1, sequence=2)
    addon.targets = [second]
    await target_poll(hass)
    assert len(attempted) == 2 and [item["key"] for item in events] == [first["key"], second["key"]]


async def test_addon_client_rejects_invalid_price_target_feed(installation, frozen, socket_enabled):
    from custom_components.price_radar.client import AddonClient, AddonError

    candidate = price_target(1)
    response = {"enabled": True, "candidates": [candidate]}

    async def read(request):
        assert request.query == {"projection": "candidates"}
        return web.json_response(response)

    site = web.Application()
    site.router.add_get("/api/price-targets", read)
    async with TestServer(site) as endpoint, ClientSession() as session:
        client = AddonClient(session, str(endpoint.make_url("/")))
        assert (await client.async_price_target_candidates())[0].link == candidate["link"]
        for bad in ({"link": "//outside.example/path"}, {"crossed_at": "2025-01-32T05:00:00Z"}):
            response["candidates"] = [{**candidate, **bad}]
            with pytest.raises(AddonError, match="invalid_price_targets"):
                await client.async_price_target_candidates()
        response["enabled"] = False
        assert await client.async_price_target_candidates() == []


async def test_live_notification_options_keep_queue_history_and_entities(hass, addon, frozen, notices):
    frozen.move_to("2025-01-21T23:00:00Z")
    old, new = [], []
    hass.services.async_register("notify", "old", lambda call: old.append(dict(call.data)))
    hass.services.async_register("notify", "new", lambda call: new.append(dict(call.data)))
    events = listen_to_deals(hass)
    deal, = golden("deals")["deals"]
    fake = {**deal, "id": "fake", "message_parts": [{"style": "plain", "text": "нечесна знижка"}]}
    snapshot(addon, deals=[deal], fakes=[fake])
    registry, _ = await install(hass, notify_target="notify.old")
    entry, = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, "fake_discounts")
    entity = registry.async_get(entity_id)
    assert old == new == events == []
    assert "price_radar_deals" not in notices

    groups = await open_options(hass, "settings")
    form = await select_step(hass, groups, next_step_id="notifications")
    proposed = {"notify_target": "notify.new", "quiet_hours": {"start": "10:00:00", "end": "10:00:00"}}
    invalid = await select_step(hass, form, **proposed, notify_repeat_days=1.5)
    assert invalid["errors"] == {"notify_repeat_days": "invalid_notify_repeat_days"}
    assert entry.options["notify_target"] == "notify.old"
    result = await select_step(hass, invalid, **proposed, notify_repeat_days=1)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert old == new == events == []
    assert entry.runtime_data is coordinator
    assert registry.async_get(entity_id) is entity

    await tick(hass, frozen, 30)
    assert old == [] and len(new) == len(events) == 1
    assert "нечесна знижка" in notices["price_radar_deals"]["message"]
    assert "нечесна знижка" not in new[0]["message"]
    await tick(hass, frozen, 2 * 24 * 60)
    snapshot(addon, deals=[deal])
    await tick(hass, frozen, 30)
    assert len(new) == len(events) == 1  # Безперервна пропозиція не повторюється.
    snapshot(addon)
    await tick(hass, frozen, 30)
    await tick(hass, frozen, 24 * 60)
    snapshot(addon, deals=[deal])
    await tick(hass, frozen, 30)
    assert old == [] and len(new) == len(events) == 2


async def test_delivers_pre_media_pending_deal_when_offer_is_no_longer_visible(hass, addon, frozen, notices):
    frozen.move_to("2025-01-21T09:00:00Z")
    deal, = golden("deals")["deals"]
    entry = MockConfigEntry(domain=DOMAIN, title="Ціновий радар", unique_id=DOMAIN, data={CONF_URL: URL})
    entry.add_to_hass(hass)
    store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.notifications")
    await store.async_save({"deals": {"seen": {}, "pending": {deal["id"]: deal}}})
    events = listen_to_deals(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    card_path = f"/api/price_radar/media/card/{quote(deal['id'], safe='')}"
    assert [event["card_path"] for event in events] == [card_path]
    assert f"![Картка пропозиції]({card_path}?authSig=" in notices["price_radar_deals"]["message"]


@pytest.mark.parametrize("legacy_error", [False, True])
async def test_unavailable_notify_keeps_notice_and_event(hass, addon, frozen, caplog, legacy_error, notices):
    frozen.move_to("2025-01-21T09:00:00Z")

    @callback
    def broken_service(_call):
        raise HomeAssistantError("Служба недоступна")

    if legacy_error:
        hass.services.async_register("notify", "missing", broken_service)
    events = listen_to_deals(hass)
    deal, = golden("deals")["deals"]
    snapshot(addon, deals=[deal])
    await install(hass, notify_target="notify.missing")
    assert "79.90 ₴" in notices["price_radar_deals"]["message"]
    assert [event["id"] for event in events] == [deal["id"]]
    assert "notify.missing" in caplog.text


def register_signal_entity(hass, rich_handler, *, schema=None):
    entity = entity_registry.async_get(hass).async_get_or_create("notify", "signal_wsrpc", "group")
    hass.states.async_set(entity.entity_id, "unknown")
    hass.services.async_register("signal_wsrpc", "send_message", rich_handler, schema=schema)
    return entity.entity_id


async def test_signal_rich_message_contains_six_cards_but_all_deals(hass, addon, frozen, notices):
    frozen.move_to("2025-01-21T09:00:00Z")
    rich = []
    plain = []
    target = register_signal_entity(hass, lambda call: rich.append(dict(call.data)))
    hass.services.async_register("notify", "send_message", lambda call: plain.append(dict(call.data)))
    deal, = golden("deals")["deals"]
    deals = [new_price(deal, f"{price}.90") for price in range(79, 72, -1)]
    cards = [PNG + bytes([index]) for index in range(7)]
    for deal, card in zip(deals, cards, strict=True):
        addon.media[f"/api/deals/{quote(deal['id'], safe='')}/card.png"] = card
    snapshot(addon, deals=deals)
    await install(hass, notify_target=target)

    message, = rich
    assert message["entity_id"] == target
    assert message["text_mode"] == "styled"
    assert message["message_id"] == sha256("\n".join(sorted(deal["id"] for deal in deals)).encode()).hexdigest()
    assert r"**Сир 3\*200г \[x\] \| \~ \` — онлайн-ціна 73.90 ₴**" in message["message"]
    assert "**реально −20.1% від звичної 100.00 ₴**" in message["message"]
    assert message["message"].splitlines().count(deal["offer"]["url"]) == 7
    assert [(part["filename"], part["content_type"], b64decode(part["data"], validate=True))
            for part in message["attachments"]] == [
                (f"deal-{index}.png", "image/png", card) for index, card in enumerate(cards[:6], start=1)
            ]
    assert not plain
    assert notices["price_radar_deals"]["title"] == "Ціновий радар: 7 вигідних пропозицій"


@pytest.mark.parametrize(("failure", "retry_rich"), [
    ("schema", False),
    (vol.Invalid("old schema"), False),
    (ServiceValidationError("old handler"), False),
    (ServiceNotFound("signal_wsrpc", "send_message"), False),
    (HomeAssistantError(translation_domain="signal_wsrpc", translation_key="attachments_unsupported"), False),
    (ConnectionError("connection lost"), True),
    (RuntimeError("Signal integration failed"), True),
    (HomeAssistantError("attachments_unsupported"), True),  # Текст винятку не визначає сумісність.
])
async def test_signal_falls_back_by_error_type_across_cycles(hass, addon, frozen, notices, failure, retry_rich):
    frozen.move_to("2025-01-21T09:00:00Z")
    rich = []
    plain = []

    async def fail(call):
        rich.append(dict(call.data))
        raise failure

    if failure == "schema":
        def reject_attachments(data):
            rich.append(dict(data))
            return vol.Schema({"entity_id": str, "message": str})(data)

        target = register_signal_entity(hass, fail, schema=reject_attachments)
    else:
        target = register_signal_entity(hass, fail)
    hass.services.async_register("notify", "send_message", lambda call: plain.append(dict(call.data)))
    events = listen_to_deals(hass)
    deal, = golden("deals")["deals"]
    snapshot(addon, deals=[deal])
    addon.media[f"/api/deals/{quote(deal['id'], safe='')}/card.png"] = PNG
    await install(hass, notify_target=target)
    assert len(rich) == len(plain) == len(events) == 1
    assert plain[0]["entity_id"] == target
    assert plain[0]["message"] == deal["message"]
    assert "79.90 ₴" in notices["price_radar_deals"]["message"]

    entry, = hass.config_entries.async_entries(DOMAIN)
    second = new_price(deal, "74.90")
    snapshot(addon, deals=[second])
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(rich) == 1 + retry_rich
    assert len(plain) == len(events) == 2
    assert "74.90 ₴" in plain[1]["message"]


async def test_legacy_signal_is_styled_without_attachments(hass, addon, frozen):
    frozen.move_to("2025-01-21T09:00:00Z")
    sent = []

    class LegacySignal(BaseNotificationService):
        async def async_send_message(self, message="", **kwargs):
            sent.append((message, kwargs["data"]))

    service = LegacySignal()
    await service.async_setup(hass, "signal", "signal")
    await service.async_register_services()
    hass.data.setdefault(NOTIFY_SERVICES, {})["signal_messenger"] = [service]

    deal, = golden("deals")["deals"]
    snapshot(addon, deals=[deal])
    await install(hass, notify_target="notify.signal")
    (message, data), = sent
    assert r"**Сир 3\*200г \[x\] \| \~ \` — онлайн-ціна 79.90 ₴**" in message
    assert "**реально −20.1% від звичної 100.00 ₴**" in message
    assert data == {"text_mode": "styled"}


def test_render_plain_styled_and_markdown(installation):
    render = importlib.import_module("custom_components.price_radar.notify_send").render
    deal, = golden("deals")["deals"]
    title = deal["offer"]["title"]
    assert render(deal) == deal["message"]
    styled = render(deal, styled=True)
    assert r"**Сир 3\*200г \[x\] \| \~ \` — онлайн-ціна 79.90 ₴**" in styled
    assert "\n**реально −20.1% від звичної 100.00 ₴** (заявлено −27.4%)" in styled
    assert styled.splitlines()[-1] == deal["offer"]["url"]

    # Старий знімок не видається за поличну ціну, а посилання не ламає markdown.
    deal["message_parts"][0]["text"] = f"{title} — 79.90 ₴"
    deal["message_parts"][-1]["href"] = "https://example.com/сир(новий)"
    markdown = render(deal, markdown=True)
    assert "онлайн-ціна 79.90 ₴" in markdown
    assert "[Відкрити на сайті METRO](https://example.com/%D1%81%D0%B8%D1%80%28" in markdown
    deal["message_parts"][-1]["href"] = "javascript:evil()"
    assert "javascript:" not in render(deal, markdown=True)


async def test_sensor_keeps_addon_evaluation_and_caps_deal_attributes(hass, addon, frozen):
    evaluation = {"verdict": "normal", "flags": [], "reasons": ["звична ціна"],
                  "ref_price": 100, "real_pct": 1, "claimed_pct": None, "history_days": 31,
                  "min_price_90d": 80, "pre_promo_min": 95, "score": 0.36}
    addon.watches[0]["best"]["evaluation"] = evaluation
    deal, = golden("deals")["deals"]
    many = [new_price(deal, f"{price}.90") for price in range(22)]
    snapshot(addon, deals=many, fakes=many)
    registry, watch_id = await install(hass)
    watch = hass.states.get(watch_id)
    assert {key: watch.attributes[key] for key in evaluation} == evaluation
    for unique_id, attribute in (("deals", "deals"), ("fake_discounts", "fakes")):
        state = hass.states.get(registry.async_get_entity_id("sensor", DOMAIN, unique_id))
        assert state.state == "22"
        listed = many[:20] if attribute == "deals" else many
        assert [item["id"] for item in state.attributes[attribute]] == [item["id"] for item in listed]
        assert attribute in state.state_info["unrecorded_attributes"]


async def test_catalog_fakes_use_shared_api_example_and_expire_offline(hass, addon, frozen, notices):
    frozen.move_to("2025-01-21T06:00:00Z")
    addon.deals = golden("catalog-fakes")
    legacy, = golden("deals")["deals"]
    events = listen_to_deals(hass)
    registry, _ = await install(hass)
    fake_id = registry.async_get_entity_id("sensor", DOMAIN, "fake_discounts")
    good_id = registry.async_get_entity_id("sensor", DOMAIN, "deals")
    entry, = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data

    def view():
        return hass.states.get(fake_id)

    state = view()
    assert state.state == "2" and state.attributes["catalog_total"] == 2
    assert state.attributes["catalog_truncated"] is True
    assert state.attributes["catalog_valid_until"] == addon.deals["catalog_fakes"]["valid_until"]
    item, = state.attributes["fakes"]
    assert item["source_label"] == "Каталог"
    assert item["id"] == addon.deals["catalog_fakes"]["items"][0]["id"]
    assert "card_path" not in item
    assert hass.states.get(good_id).state == "0"

    # Зміна номера звичайного скану не перетворює каталожний підсумок на сповіщення.
    await tick(hass, frozen, 1)
    addon.health["last_scan"] = dt_util.utcnow().isoformat()
    await coordinator.async_refresh()
    assert events == [] and "price_radar_deals" not in notices

    tracked = {**legacy, "id": "tracked-fake", "evaluation": {**legacy["evaluation"], "verdict": "fake"}}
    addon.deals["fakes"] = [tracked]
    addon.deals["deals"] = [legacy]
    await coordinator.async_refresh()
    assert view().state == "3"
    assert "source_label" not in view().attributes["fakes"][0]
    good = hass.states.get(good_id)
    assert good.state == "1"

    addon.online = False
    await coordinator.async_refresh()
    assert view().state == "3"
    await tick(hass, frozen, 118)
    assert view().state == "3"
    await tick(hass, frozen, 1)
    state = view()
    assert state.state == "1" and state.attributes["catalog_total"] is None
    assert [row["id"] for row in state.attributes["fakes"]] == [tracked["id"]]
    assert "catalog_valid_until" not in state.attributes
    assert hass.states.get(good_id).attributes == good.attributes

    frozen.move_to("2025-01-21T12:00:00Z")
    addon.online = True
    await coordinator.async_refresh()  # Запізнілі дані, які мали спливти о 08:00.
    assert view().state == "1" and view().attributes["catalog_total"] is None
    addon.deals["catalog_fakes"].update(
        observed_at=dt_util.utcnow().isoformat(), valid_until=(dt_util.utcnow() + timedelta(hours=2)).isoformat(),
        revision="updated-publication",
    )
    await coordinator.async_refresh()
    assert view().state == "3" and view().attributes["catalog_total"] == 2


async def test_catalog_show_confirmation_rejects_an_old_deals_response(hass, addon, frozen, monkeypatch):
    frozen.move_to("2025-01-21T06:00:00Z")
    field = "catalog_show_enabled"
    addon.policy = golden("settings-policy")["policy"]
    addon.policy.update(revision=1)
    addon.policy["global"][field] = {"value": True, "source": "default"}
    addon.deals = golden("catalog-fakes")
    registry, _ = await install(hass)
    eid = registry.async_get_entity_id("sensor", DOMAIN, "fake_discounts")
    entry, = hass.config_entries.async_entries(DOMAIN)
    assert hass.states.get(eid).state == "2"

    async def confirm(policy, changes, *, confirm_retention=None):
        assert policy["revision"] == 1 and changes == {field: False}
        addon.policy = {**policy, "revision": 2, "values": {**policy["values"], field: False},
                        "global": {**policy["global"], field: {"value": False, "source": "ha_global"}}}
        return addon.policy

    async def stale_response():
        # Навіть перед отриманням нового знімка локальна картка вже не показує старий внесок.
        state = hass.states.get(eid)
        assert state.state == "0" and state.attributes["catalog_total"] is None
        return old

    old = addon.deals
    with monkeypatch.context() as patch:
        patch.setattr(addon, "async_write_policy", confirm)
        patch.setattr(addon, "async_deals", stale_response)
        menu = await open_options(hass, "settings")
        catalog = await select_step(hass, menu, next_step_id="catalog")
        global_fields = await select_step(hass, catalog, next_step_id="catalog_global")
        form = await select_step(hass, global_fields, field=field)
        result = await select_step(hass, form, inherit=False, value=False)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert hass.states.get(eid).attributes["catalog_total"] is None

    # Порожній, але чинний підсумок відрізняється від невідомого.
    addon.deals = {**old, "catalog_fakes": {**old["catalog_fakes"], "items": [], "total": 0,
                                          "next_cursor": None, "truncated": False, "policy_revision": 3}}
    await entry.runtime_data.async_refresh()
    assert hass.states.get(eid).attributes["catalog_total"] == 0


async def test_catalog_fakes_do_not_follow_an_old_store_response(hass, addon, frozen, monkeypatch):
    frozen.move_to("2025-01-21T06:00:00Z")
    addon.policy = golden("settings-policy")["policy"]
    addon.policy["chains"]["silpo"] = addon.policy["chains"]["metro"].copy()
    addon.deals = golden("catalog-fakes")
    current, = addon.stores["stores"]
    current.update(chain="silpo", store_id=addon.deals["catalog_fakes"]["items"][0]["offer"]["store_id"])
    other = {**current, "store_id": "1edb6b3e-a1b6-6e00-b76a-51de6a88d469", "address": "Інша адреса"}
    addon.stores["stores"].append(other)
    registry, _ = await install(hass)
    eid = registry.async_get_entity_id("sensor", DOMAIN, "fake_discounts")
    assert hass.states.get(eid).attributes["catalog_total"] == 2

    await tick(hass, frozen, 1)
    old = addon.deals

    async def old_store_response():
        assert hass.states.get(eid).attributes["catalog_total"] is None
        return old

    with monkeypatch.context() as patch:
        patch.setattr(addon, "async_deals", old_store_response)
        form = await scanning_option(hass, "stores")
        form = await select_step(hass, form, next_step_id="store_chain")
        form = await select_step(hass, form, chain="silpo")
        saved = await select_step(hass, form, store_id=f"store:{other['store_id']}")
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert addon.settings[-1] == {"store_choice": {"chain": "silpo", "radius_km": None,
                                                  "store_id": other["store_id"]}}
    assert hass.states.get(eid).attributes["catalog_total"] is None


async def test_recipe_minimum_sensor_expires_without_polling(hass, addon, frozen):
    addon.health["recipes_enabled"] = True
    expiry = dt_util.utcnow() + timedelta(minutes=1)
    addon.recipe_summary = {"minimum_uah": 24.50, "expires_at": expiry.isoformat()}
    registry, _ = await install(hass, recipe_sensor=True)
    sensor = registry.async_get_entity_id("sensor", DOMAIN, "recipe_minimum")
    state = hass.states.get(sensor)
    assert float(state.state) == 24.50
    assert state.attributes["unit_of_measurement"] == "UAH"
    assert state.attributes["expires_at"] == expiry.isoformat()
    assert state.attributes.keys() <= {"unit_of_measurement", "expires_at", "device_class", "friendly_name"}

    entry, = hass.config_entries.async_entries(DOMAIN)
    expiry += timedelta(minutes=1)
    addon.recipe_summary = {"minimum_uah": 21.50, "expires_at": expiry.isoformat()}
    await entry.runtime_data.async_refresh()
    polls = addon.polls
    assert addon.recipe_summary_calls == 2

    await tick(hass, frozen, 1)
    assert float(hass.states.get(sensor).state) == 21.50
    assert hass.states.get(sensor).attributes["expires_at"] == expiry.isoformat()
    await tick(hass, frozen, 1)
    state = hass.states.get(sensor)
    assert state.state == "unknown"
    assert "expires_at" not in state.attributes
    assert addon.polls == polls and addon.recipe_summary_calls == 2
    assert addon.store_queries == []


async def test_recipe_minimum_sensor_distinguishes_empty_and_failed_summary(hass, addon, frozen):
    addon.health["recipes_enabled"] = True
    summary = {"minimum_uah": 24, "expires_at": (dt_util.utcnow() + timedelta(minutes=10)).isoformat()}
    addon.recipe_summary = summary
    registry, watch_id = await install(hass, recipe_sensor=True)
    sensor = registry.async_get_entity_id("sensor", DOMAIN, "recipe_minimum")
    entry, = hass.config_entries.async_entries(DOMAIN)
    assert float(hass.states.get(sensor).state) == 24

    addon.recipe_summary = {"minimum_uah": None, "expires_at": None}
    await entry.runtime_data.async_refresh()
    assert hass.states.get(sensor).state == "unknown"

    addon.recipe_summary = summary
    await entry.runtime_data.async_refresh()
    assert float(hass.states.get(sensor).state) == 24
    addon.recipe_summary_error = addon.error("cannot_connect")
    await entry.runtime_data.async_refresh()
    assert hass.states.get(sensor).state == STATE_UNAVAILABLE
    assert hass.states.get(watch_id).state == "90.0"

    addon.recipe_summary_error = None
    await entry.runtime_data.async_refresh()
    assert float(hass.states.get(sensor).state) == 24
    addon.online = False
    await entry.runtime_data.async_refresh()
    assert hass.states.get(sensor).state == STATE_UNAVAILABLE
    assert hass.states.get(watch_id).state == "90.0"


async def test_recipe_minimum_sensor_follows_live_local_and_addon_settings(hass, addon, frozen):
    addon.health["recipes_enabled"] = True
    addon.recipe_summary = {"minimum_uah": 24, "expires_at": (dt_util.utcnow() + timedelta(minutes=10)).isoformat()}
    registry, _ = await install(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, "recipe_minimum") is None
    assert addon.recipe_summary_calls == 0
    entry, = hass.config_entries.async_entries(DOMAIN)

    hass.config_entries.async_update_entry(entry, options={**entry.options, "recipe_sensor": True})
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    sensor = registry.async_get_entity_id("sensor", DOMAIN, "recipe_minimum")
    assert float(hass.states.get(sensor).state) == 24
    assert addon.recipe_summary_calls == 1

    hass.config_entries.async_update_entry(entry, options={**entry.options, "recipe_sensor": False})
    await hass.async_block_till_done()
    assert hass.states.get(sensor).state == STATE_UNAVAILABLE
    await entry.runtime_data.async_refresh()
    assert addon.recipe_summary_calls == 1

    addon.health["recipes_enabled"] = False
    hass.config_entries.async_update_entry(entry, options={**entry.options, "recipe_sensor": True})
    await hass.async_block_till_done()
    assert hass.states.get(sensor).state == STATE_UNAVAILABLE
    await entry.runtime_data.async_refresh()
    assert addon.recipe_summary_calls == 1

    addon.health["recipes_enabled"] = True
    await entry.runtime_data.async_refresh()
    assert float(hass.states.get(sensor).state) == 24

    addon.health["recipes_enabled"] = False
    await entry.runtime_data.async_refresh()
    assert hass.states.get(sensor).state == STATE_UNAVAILABLE
    assert addon.recipe_summary_calls == 2

    addon.health["recipes_enabled"] = True
    addon.recipe_summary["minimum_uah"] = 22
    await entry.runtime_data.async_refresh()
    assert float(hass.states.get(sensor).state) == 22
    assert addon.recipe_summary_calls == 3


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
    unavailable_watch = hass.states.get(watch_id)
    assert unavailable_watch.state == STATE_UNAVAILABLE
    assert unavailable_watch.attributes["price_radar_kind"] == "watch"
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


async def test_database_version_repair_is_immediate_and_clears_after_upgrade(hass, addon, frozen):
    _, watch_id = await install(hass, poll_interval=5)
    addon.health["database"] = "version_unsupported"
    issues = issue_registry.async_get(hass)
    await tick(hass, frozen, 5)
    issue = issues.async_get_issue(DOMAIN, "database_version_unsupported")
    assert issue and not issues.async_get_issue(DOMAIN, "database_unavailable")
    strings = await translation.async_get_translations(hass, "uk", "issues", [DOMAIN])
    description = strings[f"component.{DOMAIN}.issues.{issue.translation_key}.description"]
    assert "PostgreSQL 17" in description and "PostgreSQL 18" in description
    assert hass.states.get(watch_id).state == "90.0"
    addon.health["database"] = "ok"
    await tick(hass, frozen, 2)
    assert not issues.async_get_issue(DOMAIN, "database_version_unsupported")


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


def assistant_context(user):
    return llm.LLMContext(
        platform="mcp_server", context=Context(user_id=user.id), language="uk",
        assistant="conversation", device_id=None,
    )


async def call_tool(api, name, **arguments):
    return await api.async_call_tool(llm.ToolInput(tool_name=name, tool_args=arguments))


async def test_assistant_api_lifetime_and_admin(hass, addon, hass_admin_user, hass_read_only_user):
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    api_id = f"{DOMAIN}-{entry.entry_id}"
    assert api_id in {api.id for api in llm.async_get_apis(hass)}
    with pytest.raises(Unauthorized):
        await llm.async_get_api(hass, api_id, assistant_context(hass_read_only_user))
    api = await llm.async_get_api(hass, api_id, assistant_context(hass_admin_user))
    tools = {tool.name: tool for tool in api.tools}
    readers = {"search_products", "compare_prices", "check_availability", "get_deals",
               "get_price_history", "get_watchlist", "plan_pickup", "view_cart"}
    writers = {"add_watch", "remove_watch", "reject_match", "create_pickup_list", "prepare_cart", "apply_bonuses"}
    assert set(tools) == readers | writers
    for name in readers:
        annotations = tools[name].annotations
        assert annotations.read_only and annotations.idempotent and not annotations.destructive
    assert all(not tools[name].annotations.read_only for name in writers)
    assert "не оформлюй" in api.api_prompt.lower() and "не оплачуй" in api.api_prompt.lower()
    server = await create_server(hass, api_id, assistant_context(hass_admin_user))
    async with create_connected_server_and_client_session(server) as session:
        exported = {tool.name: tool for tool in (await session.list_tools()).tools}
    assert set(exported) == readers | writers
    search = exported["search_products"]
    assert search.annotations.readOnlyHint and "Знайти товари" in search.description
    assert search.inputSchema["required"] == ["query"]
    assert exported["get_watchlist"].inputSchema["properties"] == {}
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert api_id not in {api.id for api in llm.async_get_apis(hass)}


async def test_assistant_choice_through_mcp_uses_public_catalog_without_receipts(hass, addon, hass_admin_user):
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    server = await create_server(hass, f"{DOMAIN}-{entry.entry_id}", assistant_context(hass_admin_user))
    now = "2026-10-11T07:00:00+00:00"
    review = {"mean": 4.6, "count": 32, "source": "silpo", "observed_at": now}
    card = {"title": "Шпроти тестові 190 г", "brand": "Тестові", "size_value": 190, "size_unit": "g",
            "price_scope": "store", "url": "https://silpo.ua/product/test-42", "image": "https://images.silpo.ua/test",
            "content_hash": "PRIVATE"}
    facts = {"source": "open_food_facts", "confidence": "exact_variant", "observed_at": now,
             "url": "https://world.openfoodfacts.org/product/4820000000000", "source_updated_at": None,
             "attribution": "Open Food Facts", "license": "ODbL / DbCL", "valid_until": "2027-01-09T07:00:00+00:00"}
    ingredients = {"state": "conflict", "evidence": [{**facts, "value": v, "note": "PRIVATE"}
                   for v in ("Кілька, олія, сіль", "Салака, олія, сіль")]}
    allergens = {"state": "known", "evidence": [{**facts, "value": ["en:fish"]}]}
    card["label_evidence"] = {"ingredients": ingredients, "allergens": allergens, "photo": "PRIVATE"}
    offer = {"product_key": "silpo:42", "store_id": "branch", "chain": "silpo", "status": "live", "card": card,
             "stock": "in_stock", "reported_stock": "running_out", "source": "catalog", "observed_at": now,
             "valid_until": "2026-10-12T07:00:00+00:00", "price": 149, "old_price": 279,
             "unit_price": 784.21, "unit_price_unit": "kg", "review": {**review, "author": "PRIVATE"},
             "promo_until": "2026-10-15", "conditional_offer": "від двох банок", "personal": "PRIVATE",
             "attributes": {"sale_form": "packaged"},
             "evaluation": {"verdict": "normal", "history_days": 32, "ref_price": 151, "claimed_pct": 46.59,
                            "real_pct": 1.32, "receipt": "PRIVATE"}}
    peer = {**offer, "store_id": "other", "chain": "atb", "product_key": "atb:44", "price": 155,
            "card": {"title": card["title"], "size_value": 190, "size_unit": "g"},
            "unit_price": 815.79, "evaluation": None, "old_price": None, "review": None}
    addon.catalog_query_result.update(enabled=True, observed_at=now, total=7, offer_total=8, next_cursor="following",
        stores=[{"chain": "silpo", "store_id": "branch", "name": "Тестовий", "coordinates": "PRIVATE"}],
        items=[{"variant_key": "same-tin", "offers": [offer, peer], "personal": "PRIVATE", "ranking": "PRIVATE"}])
    arguments = {"query": "шпроти", "source": "catalog"}
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("search_products", arguments)
        assert not result.isError and "PRIVATE" not in result.content[0].text
        page = json.loads(result.content[0].text)
        assert page["variant_total"] == 7 and page["offer_total"] == 8 and page["next_cursor"] == "following"
        rated, other = page["offers"]
        assert rated["variant_key"] == other["variant_key"] == "same-tin"
        assert (rated["price"], rated["price_per_100g"], other["price_per_100g"]) == ("149.00", "78.42", "81.58")
        assert rated["review"] == {**review, "scale": 5} and other["review"] is None
        assert (rated["store_name"], rated["stock"], rated["observed_at"]) == ("Тестовий", "running_out", now)
        assert (rated["product_url"], rated["image_url"]) == (card["url"], card["image"])
        assert rated["conditional_offer"] == "від двох банок" and rated["promo_until"] == "2026-10-15"
        assert rated["evaluation"]["ref_price"] == "151.00"
        assert rated["evaluation"]["real_pct"] == 1.32 and rated["evaluation"]["claimed_pct"] == 46.59
        assert rated["verdict"] == "normal" and other["evaluation"] is None
        assert rated["attributes"] == {"sale_form": "packaged"}
        label = rated["label_evidence"]
        assert "label_evidence" not in other and label["allergens"] == allergens
        assert label["ingredients"]["state"] == "conflict"
        assert label["ingredients"]["evidence"] == [{**facts, "value": value}
                                                     for value in ("Кілька, олія, сіль", "Салака, олія, сіль")]
        assert addon.catalog_queries == [{"version": 1, "mode": "recommendations", "text": "шпроти", "page_size": 6}]
        addon.catalog_query_result.update(next_cursor=None, items=[{"variant_key": "unknown", "offers": [
            {**peer, "unit_price": None, "unit_price_unit": None, "review": {**review, "count": 0}},
            {**offer, "card": {"title": "Олія", "size_unit": "ml", "size_value": 750},
             "price": 95, "unit_price": 126.67, "unit_price_unit": "l"},
            {**peer, "card": {"title": "Яйця"}, "unit_price": 7.5, "unit_price_unit": "pcs"},
        ]}])
        tail = await session.call_tool("search_products", {**arguments, "cursor": page["next_cursor"]})
        unknown, oil, eggs = json.loads(tail.content[0].text)["offers"]
        assert oil["price_per_100ml"] == "12.67" and "price_per_100g" not in oil
        assert not {"price_per_100g", "price_per_100ml"}.intersection(eggs)
        assert not unknown.get("price_per_100g") and unknown["review"] is None
        assert addon.catalog_queries[-1]["cursor"] == "following"


async def test_assistant_catalog_empty_disabled_and_changed_are_distinct(hass, addon, hass_admin_user):
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    api = await llm.async_get_api(hass, f"{DOMAIN}-{entry.entry_id}", assistant_context(hass_admin_user))
    arguments = {"query": "шпроти", "source": "catalog", "chains": ["silpo"]}
    addon.catalog_query_result["enabled"] = True
    empty = await call_tool(api, "search_products", **arguments)
    assert not empty.error and not empty.data["offers"] and empty.data["variant_total"] == 0
    assert addon.catalog_queries[-1]["chain"] == "silpo"
    addon.catalog_query_result["enabled"] = False
    disabled = await call_tool(api, "search_products", **arguments)
    assert disabled.error and "вимкнено" in disabled.data["message"]
    addon.catalog_query_result = addon.response_error(409, reason="selection_changed")
    changed = await call_tool(api, "search_products", **arguments, cursor="old")
    assert changed.error and "зміни" in changed.data["message"]
    assert (await call_tool(api, "search_products", query="шпроти", cursor="old")).error
    assert (await call_tool(api, "search_products", **{**arguments, "chains": ["atb", "silpo"]})).error
    assert (await call_tool(api, "compare_prices", query="шпроти", review_source="listex")).error


def recipe_tool_policy(addon, enabled):
    addon.policy = golden("settings-policy")["policy"]
    addon.policy["global"]["recipes_enabled"] = {"value": enabled, "source": "addon"}


def recipe_suggestion():
    return {
        "title": "<b>Гречка</b>",
        "servings": 2,
        "checkout_uah": 80.25,
        "used_uah": 43.10,
        "checkout_per_serving_uah": 40.13,
        "used_per_serving_uah": 21.55,
        "stores": [{"chain": "silpo", "name": "Київ"}],
        "deals": [{"ingredient": "Гречка", "verdict": "great"}],
        "source": {"name": "Кухня", "url": "https://example.com/recipes/kasha?id=17"},
    }


async def test_recipe_tool_live_policy_and_admin(hass, addon, hass_admin_user, hass_read_only_user):
    recipe_tool_policy(addon, False)
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    api_id = f"{DOMAIN}-{entry.entry_id}"
    context = assistant_context(hass_admin_user)
    name = "suggest_cheap_recipes"
    server = await create_server(hass, api_id, context)
    async with create_connected_server_and_client_session(server) as session:
        assert name not in {tool.name for tool in (await session.list_tools()).tools}

        recipe_tool_policy(addon, True)
        exported = {tool.name: tool for tool in (await session.list_tools()).tools}
        tool = exported[name]
        assert tool.annotations.readOnlyHint and tool.annotations.idempotentHint
        assert not tool.annotations.destructiveHint
        assert tool.inputSchema.get("required", []) == []
        for key, maximum in (("servings", 24), ("limit", 10)):
            parameter = tool.inputSchema["properties"][key]
            assert (parameter["type"], parameter["minimum"], parameter["maximum"]) == ("integer", 1, maximum)

        with pytest.raises(Unauthorized):
            await llm.async_get_api(hass, api_id, assistant_context(hass_read_only_user))
        await hass.auth.async_deactivate_user(hass_admin_user)
        with pytest.raises(Unauthorized):
            await llm.async_get_api(hass, api_id, context)
        await hass.auth.async_activate_user(hass_admin_user)

        api = await llm.async_get_api(hass, api_id, context)
        recipe_tool_policy(addon, False)
        addon.recipe_suggestions_error = addon.response_error(403)
        result = await call_tool(api, name)
        assert result.error and "вимкнено" in result.data["message"]
        assert name not in {tool.name for tool in (await session.list_tools()).tools}


async def test_recipe_tool_strict_inputs_and_public_result(hass, addon, hass_admin_user):
    recipe_tool_policy(addon, True)
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    api = await llm.async_get_api(hass, f"{DOMAIN}-{entry.entry_id}", assistant_context(hass_admin_user))
    name = "suggest_cheap_recipes"
    before = list(addon.recipe_suggestion_requests)
    for arguments in (
        {"servings": 0}, {"servings": 25}, {"limit": 0}, {"limit": 11},
        {"servings": True}, {"limit": True}, {"servings": 2.0}, {"limit": 1.5},
        {"servings": "2"}, {"limit": None}, {"query": "гречка"},
    ):
        result = await call_tool(api, name, **arguments)
        assert result.error and "параметри" in result.data["message"], arguments
    assert addon.recipe_suggestion_requests == before

    public = recipe_suggestion()
    addon.recipe_suggestions = {"suggestions": [{
        **public, "instructions": "Текст рецепта", "pantry": {"гречка": 100}, "account": {"label": "Приватне"},
        "stores": [{**public["stores"][0], "address": "Приватна адреса"}],
        "deals": [{**public["deals"][0], "product_key": "silpo:42"}],
        "source": {**public["source"], "raw_html": "<p>Приватне</p>"},
    }], "reason": None, "truncated": False, "private": "Приватне"}
    result = await call_tool(api, name, servings=24, limit=1)
    assert result == llm.ToolResult({"suggestions": [public], "reason": None, "truncated": False})
    assert addon.recipe_suggestion_requests[len(before):] == [(24, 1, False)]
    assert not addon.plans and not addon.policy_changes and not addon.shopping and not addon.running

    reason = "Знайдіть і збережіть рецепт у панелі."
    addon.recipe_suggestions = {"suggestions": [], "reason": reason, "truncated": False}
    assert await call_tool(api, name) == llm.ToolResult(addon.recipe_suggestions)
    assert addon.recipe_suggestion_requests[-1] == (None, None, False)

    addon.recipe_suggestions_error = addon.error("докладні приватні дані про збій")
    assert await call_tool(api, name, servings=1, limit=10) == llm.ToolResult(
        {"message": "Add-on Цінового радара недоступний"}, error=True,
    )
    assert addon.recipe_suggestion_requests[-1] == (1, 10, False)


async def test_recipe_tool_mcp_budget_keeps_only_complete_prefix(hass, addon, hass_admin_user):
    recipe_tool_policy(addon, True)
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    server = await create_server(hass, f"{DOMAIN}-{entry.entry_id}", assistant_context(hass_admin_user))
    first = recipe_suggestion()
    oversized = {**first, "title": "ї" * 8500}
    tail = {**first, "title": "Суп"}
    async with create_connected_server_and_client_session(server) as session:
        for rows, expected in (([first, oversized, tail], [first]), ([oversized, tail], [])):
            addon.recipe_suggestions = {"suggestions": rows, "reason": None, "truncated": False}
            response = await session.call_tool("suggest_cheap_recipes", {})
            assert not response.isError
            (content,) = response.content
            assert len(content.text.encode()) <= 16 * 1024
            data = json.loads(content.text)
            assert data["truncated"] is True and data["suggestions"] == expected
            if not expected:
                assert data["reason"]


async def test_personal_offers_surface_in_watched_sensor_and_llm(hass, addon, hass_admin_user):
    card = {"kind": "card", "price": 85.25, "auto_applied": True, "conditions": "з карткою"}
    coupon = {"kind": "coupon", "price": None, "auto_applied": False, "conditions": "−20 % після активації"}
    addon.watches[0]["best"]["personal"] = [card, coupon]
    _, entity_id = await install(hass)
    sensor = hass.states.get(entity_id)
    assert sensor.state == "90.0"
    assert list(sensor.attributes["personal_price"]) == [card, coupon]

    entry, = hass.config_entries.async_entries(DOMAIN)
    api = await llm.async_get_api(hass, f"{DOMAIN}-{entry.entry_id}", assistant_context(hass_admin_user))
    response = await call_tool(api, "get_watchlist")
    (watched,) = response.data["watches"]
    assert watched["best"]["personal"] == [{**card, "price": "85.25"}, coupon]
    assert "personal_options" in api.api_prompt and "public_price" in api.api_prompt


async def test_assistant_changes_and_errors(hass, addon, hass_admin_user):
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    api = await llm.async_get_api(hass, f"{DOMAIN}-{entry.entry_id}", assistant_context(hass_admin_user))
    invalid = await call_tool(api, "add_watch", query="Сир", product_key="silpo:1")
    assert invalid.error and len(addon.watches) == 1

    added = await call_tool(api, "add_watch", query="Сир")
    assert not added.error
    watch_id = added.data["changes"][0]["id"]
    key = "silpo:42"
    addon.watches[-1]["candidates"] = [{"product_key": key, "title": "Сирок глазурований"}]
    rejected = await call_tool(api, "reject_match", watch_id=watch_id, product_key=key)
    assert rejected.data["changes"][0]["title"] == "Сирок глазурований"
    watches = await call_tool(api, "get_watchlist")
    assert not watches.data["watches"][-1]["candidates"]

    result = await call_tool(api, "remove_watch", watch_id=watch_id)
    assert result.data["changes"][0]["title"] == "Сир"
    assert all(watch["id"] != watch_id for watch in addon.watches)
    addon.online = False
    result = await call_tool(api, "search_products", query="Гречка")
    assert result == llm.ToolResult({"message": "Add-on Цінового радара недоступний"}, error=True)


async def test_assistant_reads_live_addon_and_signs_chart(
    hass, installation, hass_admin_user, hass_client_no_auth, socket_enabled,
):
    deal, = golden("deals")["deals"]
    offer = {**deal["offer"], "unit_price": 133.17, "unit_price_unit": "kg", "size_value": None,
             "evaluation": deal["evaluation"],
             "review": {"mean": 4.7, "count": 82, "source": "metro", "observed_at": "2026-10-11T09:00:00Z", "scale": 5}}
    key, store_id = offer["product_key"], offer["store_id"]
    store = {"chain": "metro", "store_id": store_id, "name": "METRO Київ",
             "address": "вул. Сержа Лифаря, 2А", "distance_km": 9.79, "pickup_mode": "shelf"}
    item = {"query": "сир", "amount": 1, "unit": "pack"}
    plan_item = {**offer, "packs": 1, "sum": 79.9, "requested": item}
    plan_id = "01918897-9e64-7eef-a5cb-07922855ddc4"
    cart_items = [{"title": "Сир", "quantity": 1, "price": 79.9}]
    cart_errors = {"/api/cart/silpo/prepare": (409, {"error": "cart_not_empty", "items": cart_items}),
                   "/api/cart/varus/bonuses": (501, {"error": "unsupported"})}
    payloads = {
        "/health": {"api_version": 1, "database": "ok", "last_scan": None},
        "/api/chains": [{"id": "metro", "name": "METRO"}],
        "/api/stores": {"stores": [store], "missing": []},
        "/api/settings": {"stores": [store], "missing": []},
        "/api/watchlist": [],
        "/api/deals": {"deals": [deal], "fakes": []},
        "/api/search": {"offers": [offer], "errors": {}},
        "/api/compare": {"offers": [offer, {**offer, "unit_price": 150.5}], "errors": {}},
        "/api/availability": {"items": [{**offer, "stock_qty": 3}], "errors": {}},
        "/api/history": {**offer, "scope_id": store_id, "price_scope": "store", "points": [
            {"day": "2024-10-12", "price": 60}, {"day": "2026-10-11", "price": 79.9},
        ], "ref_price": 100, "min_price_90d": 79.9, "pre_promo_min": 85},
        "/api/plan": {"plan_id": plan_id, "stores": [{
            "store": {**store, "site": "https://metro.zakaz.ua", "chain_name": "METRO",
                      "account": "unsupported", "pickup_hint": "Київ, вул. Сержа Лифаря, 2А"},
            "items": [plan_item],
        }]},
        "/api/cart/silpo": {"items": cart_items, "total": 79.9},
        "/api/cart/silpo/prepare": {},
        "/api/cart/varus/bonuses": {},
    }
    queries = {
        "/api/search": {"q": "сир", "chains": "metro", "evaluate": "true"},
        "/api/compare": {"q": "сир"},
        "/api/history": {"product_key": key, "store_id": store_id, "days": "365"},
    }
    bodies = {
        "/api/availability": {"product_keys": [key]},
        "/api/plan": {"items": [item], "criteria": {"max_stores": 1, "mode": "cheapest"}},
        "/api/cart/silpo/prepare": {"plan_id": plan_id},
        "/api/cart/varus/bonuses": {"amount": 100},
    }

    legacy_addon = False
    window = "365"

    async def payload(request):
        if request.path == "/api/history" and legacy_addon:
            if request.query.get("days") == "365":
                return web.json_response({"error": "invalid_days"}, status=400)
            assert dict(request.query) == {**queries["/api/history"], "days": "180"}
        elif request.path == "/api/history":
            assert dict(request.query) == {**queries[request.path], "days": window}
        elif request.path in queries:
            assert dict(request.query) == queries[request.path]
        if request.path in bodies:
            assert await request.json() == bodies[request.path]
        status, content = cart_errors.get(request.path, (200, payloads[request.path]))
        return web.json_response(content, status=status)

    async def chart(request):
        assert request.match_info["key"] == key
        if legacy_addon and request.query.get("days") == "365":
            return web.json_response({"error": "invalid_days"}, status=400)
        assert dict(request.query) == {"store_id": store_id, "days": "180" if legacy_addon else window}
        return web.Response(body=PNG, content_type="image/png")

    server = web.Application()
    for path in payloads:
        server.router.add_route("POST" if path in bodies or path == "/api/settings" else "GET", path, payload)
    server.router.add_get("/api/chart/{key}.png", chart)

    async with TestServer(server) as endpoint:
        await install(hass, str(endpoint.make_url("/")))
        hass.config.external_url = "https://ha.example.test"
        entry, = hass.config_entries.async_entries(DOMAIN)
        api = await llm.async_get_api(hass, f"{DOMAIN}-{entry.entry_id}", assistant_context(hass_admin_user))

        found, = (await call_tool(api, "search_products", query="сир", chains=["metro"])).data["offers"]
        assert (found["price"], found["unit_price"], found["stock"], found["verdict"]) == (
            "79.90", "133.17", "in_stock", "great",
        )
        assert (found["image_url"], found["product_url"], found["store_address"]) == (
            offer["image"], offer["url"], store["address"],
        )
        compared = await call_tool(api, "compare_prices", query="сир")
        assert [row["unit_price"] for row in compared.data["offers"]] == ["133.17", "150.50"]
        assert found["review"] == offer["review"] and found["price_per_100g"] == "13.32"
        assert compared.data["offers"][1]["price_per_100g"] == "15.05"
        queries["/api/compare"] = {"product_key": key, "review_source": "listex"}
        payloads["/api/compare"]["independent_review"] = {"for_product_key": key, "status": "no_rating"}
        external = await call_tool(api, "compare_prices", product_key=key, review_source="listex")
        assert external.data["independent_review"] == {"for_product_key": key, "status": "no_rating"}
        available, = (await call_tool(api, "check_availability", product_keys=[key])).data["items"]
        assert (available["stock"], available["stock_qty"], available["store_name"]) == ("in_stock", 3, store["name"])
        assert not (await call_tool(api, "get_deals", verdict="fake")).data["deals"]
        great, = (await call_tool(api, "get_deals", verdict="great")).data["deals"]
        assert great["evaluation"]["reasons"] == deal["evaluation"]["reasons"]
        planned = (await call_tool(api, "plan_pickup", items=[item], mode="cheapest", max_stores=1)).data
        assert planned["plan_id"] == plan_id and "План покупок" in planned["plan_panel_hint"]
        pickup, = planned["stores"]
        assert pickup["store"]["site"] == "https://metro.zakaz.ua"
        assert pickup["items"][0]["product_url"] == offer["url"]
        assert pickup["items"][0]["sum"] == "79.90"
        assert pickup["store"]["account"] == "unsupported"
        cart = await call_tool(api, "view_cart", chain="silpo")
        assert cart.data["total"] == "79.90"
        conflict = await call_tool(api, "prepare_cart", chain="silpo", plan_id=plan_id)
        assert not conflict.error and conflict.data["items"] == cart.data["items"]
        unsupported = await call_tool(api, "apply_bonuses", chain="varus", amount=100)
        assert unsupported.data == {"error": "unsupported"}

        client = await hass_client_no_auth()
        with freeze_time("2026-10-11T12:00:00Z", real_asyncio=True) as frozen:
            history = (await call_tool(api, "get_price_history", product_key=key, store_id=store_id, days=365)).data
            assert (history["price_scope"], history["ref_price"], history["min_price_90d"], history["pre_promo_min"]) == (
                "store", "100.00", "79.90", "85.00",
            )
            url = urlsplit(history["chart_url"])
            assert (url.scheme, url.netloc) == ("https", "ha.example.test")
            target = f"{url.path}?{url.query}"
            frozen.tick(timedelta(hours=23))
            async with client.get(target) as response:
                assert response.status == 200 and await response.read() == PNG

            for days in ("all", 900):
                window = str(days)
                full = (await call_tool(api, "get_price_history", product_key=key, store_id=store_id, days=days)).data
                assert [point["day"] for point in full["points"]] == ["2024-10-12", "2026-10-11"]
                url = urlsplit(full["chart_url"])
                assert f"days={window}" in url.query
                async with client.get(f"{url.path}?{url.query}") as response:
                    assert response.status == 200 and await response.read() == PNG

            legacy_addon = True
            legacy_history = (await call_tool(api, "get_price_history", product_key=key, store_id=store_id, days=365)).data
            assert legacy_history["window_days"] == 180
            assert "days=180" in legacy_history["chart_url"]
            async with client.get(target) as response:
                assert response.status == 200 and await response.read() == PNG

            frozen.tick(timedelta(hours=2))
            async with client.get(target) as response:
                assert response.status == 401


async def test_assistant_cart_handoff_and_explicit_bonus_request(hass, addon, hass_admin_user):
    await install(hass)
    entry, = hass.config_entries.async_entries(DOMAIN)
    api = await llm.async_get_api(hass, f"{DOMAIN}-{entry.entry_id}", assistant_context(hass_admin_user))
    plan_id = "01918897-9e64-7eef-a5cb-07922855ddc4"
    item = {"title": "Гречка", "price": 120.50, "packs": 1}
    addon.accounts["silpo"]["state"] = "connected"
    addon.plans[plan_id] = {"plan_id": plan_id, "stores": [
        {"store": {"chain": "silpo", "account": "connected"}, "items": [item]},
    ]}
    plan = await call_tool(api, "plan_pickup", items=[{"query": "Гречка", "amount": 1, "unit": "pack"}])
    assert plan.data["stores"][0]["store"]["account"] == "connected"
    assert 'account = "connected"' in api.api_prompt and "prepare_cart" in api.api_prompt
    assert "явного підтвердження із сумою перед apply_bonuses" in api.api_prompt

    prepared = await call_tool(api, "prepare_cart", chain="silpo", plan_id=plan.data["plan_id"])
    assert prepared.data["added"] == [{**item, "price": "120.50"}]
    assert prepared.data["total"] == "120.50" and prepared.data["checkout_url"] == "https://silpo.ua/checkout"
    view = await call_tool(api, "view_cart", chain="silpo")
    assert view.data["items"] == prepared.data["added"]
    conflict = await call_tool(api, "prepare_cart", chain="silpo", plan_id=plan_id)
    assert conflict.data["items"] == view.data["items"]
    assert all(option in conflict.data["message"] for option in ("merge", "replace", "користувача"))

    discounted = await call_tool(api, "apply_bonuses", chain="silpo", amount=100)
    assert discounted.data["total"] == "20.50"
    unsupported = await call_tool(api, "apply_bonuses", chain="atb", amount=100)
    assert unsupported.data["error"] == "unsupported"


async def test_assistant_creates_pickup_list_once(hass, addon, hass_admin_user):
    entity = await create_todo(hass, "Самовивіз")
    await install(hass, pickup_todo_entity=entity)
    entry, = hass.config_entries.async_entries(DOMAIN)
    api = await llm.async_get_api(hass, f"{DOMAIN}-{entry.entry_id}", assistant_context(hass_admin_user))
    plan_id = "01918897-9e64-7eef-a5cb-07922855ddc4"
    addon.plans[plan_id] = {"stores": [
        {"store": {"name": name}, "items": [{"title": title, "quantity": 2, "sum": price}
                                           for title in titles]}
        for name, price, titles in [("АТБ", 35, ["Гречка", "Сир", "Молоко"]),
                                     ("Сільпо", 49.2, ["Горошок", "Картопля"])]
    ]}
    first, second = await asyncio.gather(
        call_tool(api, "create_pickup_list", plan_id=plan_id),
        call_tool(api, "create_pickup_list", plan_id=plan_id),
    )
    assert sorted([len(first.data["changes"]), len(second.data["changes"])]) == [0, 5]
    empty = second if not second.data["changes"] else first
    assert empty.data["message"] == "Усі позиції вже є в списку."
    response = await hass.services.async_call(
        "todo", "get_items", {}, target={"entity_id": entity}, blocking=True, return_response=True,
    )
    items = response[entity]["items"]
    assert {item["summary"] for item in items} == {
        "Гречка × 2 — АТБ, 35.00 ₴", "Сир × 2 — АТБ, 35.00 ₴", "Молоко × 2 — АТБ, 35.00 ₴",
        "Горошок × 2 — Сільпо, 49.20 ₴", "Картопля × 2 — Сільпо, 49.20 ₴",
    }
    assert {item["description"] for item in items} == {f"price_radar:plan:{plan_id}"}

    other = await create_todo(hass, "Інший список")
    override = await call_tool(api, "create_pickup_list", plan_id=plan_id, todo_entity=other)
    assert override.error
    assert await read_todo(hass, other) == []


async def read_todo(hass, entity):
    response = await hass.services.async_call(
        "todo", "get_items", {}, target={"entity_id": entity}, blocking=True, return_response=True,
    )
    return [(item["summary"], item.get("description")) for item in response[entity]["items"]]


def queue_recipe_command(addon, kind, *rows, expires_at=None):
    _, targets, _ = addon.recipe_claims[-1]
    command = {
        "id": str(uuid4()), "kind": kind, "revision": targets[kind]["revision"],
        "expires_at": (expires_at or dt_util.utcnow() + timedelta(seconds=120)).isoformat(),
        "rows": [{"id": str(index), "summary": summary, "description": description}
                 for index, (summary, description) in enumerate(rows)],
    }
    addon.recipe_commands.append(command)
    return command


async def test_recipe_shopping_reconciles_exact_rows_and_retries_only_report(hass, addon, frozen):
    shopping = await create_todo(hass, "Покупки")
    pickup = await create_todo(hass, "Самовивіз")
    await todo_action(hass, shopping, "add_item", item="Борошно 18 г", description="Чужий пункт")
    await install(hass, todo_entity=shopping, pickup_todo_entity=pickup)
    session, targets, _ = addon.recipe_claims[-1]
    assert targets["shopping"] == {"revision": targets["shopping"]["revision"], "name": "Покупки", "status": "ready"}
    flour = ("Борошно 18 г", "2 ст. л.\nprice_radar:shopping:flour")
    pepper = ("Перець", "price_radar:shopping:pepper")
    first = queue_recipe_command(addon, "shopping", flour, pepper)
    lost = False

    async def lose_added_reply(row, status):
        nonlocal lost
        if row == "0" and status == "added" and not lost:
            lost = True
            raise addon.error("cannot_connect")

    addon.recipe_report_handler = lose_added_reply
    await tick(hass, frozen, 0)
    assert addon.recipe_reports == [(first["id"], session, row, status) for row, status in (
        ("0", "ready"), ("0", "added"), ("0", "added"), ("1", "ready"), ("1", "added"),
    )]
    queue_recipe_command(addon, "shopping", flour, pepper)
    await tick(hass, frozen, 0)
    assert [(row, status) for _, _, row, status in addon.recipe_reports[-2:]] == [("0", "present"), ("1", "present")]
    assert await read_todo(hass, shopping) == [("Борошно 18 г", "Чужий пункт"), flour, pepper]
    assert await read_todo(hass, pickup) == []
    await tick(hass, frozen, 0.1)
    assert {"summary": flour[0], "description": flour[1]} in addon.shopping[-1]
    assert {"summary": pepper[0], "description": pepper[1]} in addon.shopping[-1]


@pytest.mark.parametrize("interruption", ["lost_ready", "expired", "features", "changed_target", "unavailable"])
async def test_recipe_command_does_not_start_next_write_after_interruption(hass, addon, frozen, interruption):
    pickup = await create_todo(hass, "Самовивіз")
    replacement = await create_todo(hass, "Інший список")
    await install(hass, pickup_todo_entity=pickup)
    entry, = hass.config_entries.async_entries(DOMAIN)
    marker = "price_radar:plan:01918897-9e64-7eef-a5cb-07922855ddc4"
    rows = [("Яйця × 8 шт. — АТБ, 64.00 ₴", marker), ("Морква × 0.24 кг — АТБ, 9.60 ₴", marker)]
    queue_recipe_command(addon, "pickup", *rows)

    async def interrupt_after_first(row, status):
        if row == "1" and status == "ready":
            if interruption == "lost_ready":
                raise addon.error("cannot_connect")
            if interruption == "unavailable":
                state = hass.states.get(pickup)
                hass.states.async_set(pickup, STATE_UNAVAILABLE, state.attributes)
        if row == "0" and status == "added":
            if interruption == "expired":
                frozen.tick(timedelta(seconds=120))
            elif interruption == "features":
                state = hass.states.get(pickup)
                hass.states.async_set(pickup, state.state, {
                    **state.attributes, ATTR_SUPPORTED_FEATURES: TodoListEntityFeature.CREATE_TODO_ITEM,
                })
            elif interruption == "changed_target":
                hass.config_entries.async_update_entry(entry, options={**entry.options, "pickup_todo_entity": replacement})

    addon.recipe_report_handler = interrupt_after_first
    await tick(hass, frozen, 0)
    expected = [("0", "ready"), ("0", "added")]
    if interruption in {"lost_ready", "unavailable"}:
        expected.append(("1", "ready"))
    assert [(row, status) for _, _, row, status in addon.recipe_reports] == [*expected, ("1", "cancelled")]
    assert await read_todo(hass, pickup) == rows[:1]
    assert await read_todo(hass, replacement) == []
    if interruption in {"features", "unavailable"}:
        await tick(hass, frozen, 0)
        assert addon.recipe_claims[-1][1]["pickup"]["status"] == {
            "features": "unsupported_features", "unavailable": "unavailable",
        }[interruption]
    if interruption == "expired":
        await tick(hass, frozen, 0)
        queue_recipe_command(addon, "pickup", *rows)
        await tick(hass, frozen, 0)
        assert [(row, status) for _, _, row, status in addon.recipe_reports[-3:]] == [
            ("0", "present"), ("1", "ready"), ("1", "added"),
        ]
        assert await read_todo(hass, pickup) == rows


@pytest.mark.parametrize("platform", ["shopping_list", "mealie", "picnic", "unknown", None])
async def test_recipe_todo_rejects_non_local_platform_even_with_features(hass, addon, frozen, platform):
    local = await create_todo(hass, "Справжній Local to-do")
    entity_id = "todo.other_list"
    if platform is not None:
        entry = entity_registry.async_get(hass).async_get_or_create("todo", platform, "other-list")
        entity_id = entry.entity_id
    hass.states.async_set(entity_id, "0", {
        ATTR_SUPPORTED_FEATURES: TodoListEntityFeature.CREATE_TODO_ITEM | TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM,
        "friendly_name": "Список",
    })
    await install(hass, todo_entity=local, pickup_todo_entity=entity_id)
    assert addon.recipe_claims[-1][1]["pickup"]["status"] == "unsupported_platform"
    queue_recipe_command(addon, "pickup", ("Рядок", "price_radar:plan: test"))
    await tick(hass, frozen, 0)
    assert [status for _, _, _, status in addon.recipe_reports] == ["cancelled"]
    assert await read_todo(hass, local) == []


async def test_recipe_consumer_closes_active_session_without_finishing_write(hass, addon, frozen):
    entity = await create_todo(hass, "Список")
    await install(hass, pickup_todo_entity=entity)
    session, _, _ = addon.recipe_claims[-1]
    queue_recipe_command(addon, "pickup", ("Рядок", "price_radar:plan:test"))
    waiting = asyncio.Event()

    async def block_ready(_row, status):
        assert status == "ready"
        waiting.set()
        await asyncio.Future()

    addon.recipe_report_handler = block_ready
    frozen.tick(timedelta(seconds=2))
    await asyncio.wait_for(waiting.wait(), timeout=5)
    entry, = hass.config_entries.async_entries(DOMAIN)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert addon.recipe_claims[-1][0] == session and addon.recipe_claims[-1][2]
    assert await read_todo(hass, entity) == []
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert addon.recipe_claims[-1][0] != session
    assert [status for _, _, _, status in addon.recipe_reports] == ["ready"]
    assert await read_todo(hass, entity) == []


async def test_assistant_and_recipe_consumer_serialize_and_keep_exact_pickup_quantity(
    hass, addon, frozen, hass_admin_user,
):
    entity = await create_todo(hass, "Самовивіз")
    await install(hass, todo_entity=entity, pickup_todo_entity=entity)
    entry, = hass.config_entries.async_entries(DOMAIN)
    api = await llm.async_get_api(hass, f"{DOMAIN}-{entry.entry_id}", assistant_context(hass_admin_user))
    plan_id = "01918897-9e64-7eef-a5cb-07922855ddc4"
    marker = f"price_radar:plan:{plan_id}"
    eggs = ("Яйця × 8 шт. — АТБ, 64.00 ₴", marker)
    carrots = ("Морква × 0.24 кг — АТБ, 9.60 ₴", marker)
    addon.plans[plan_id] = {
        "recipe": {"valid_until": (dt_util.utcnow() + timedelta(minutes=10)).isoformat()},
        "stores": [{"store": {"name": "АТБ"}, "items": [
            {"title": "Яйця", "confirmed_quantity": "8", "sale_unit": "piece", "sum_cents": 6400},
            {"title": "Морква", "confirmed_quantity": "6/25", "sale_unit": "kg", "sum_cents": 960},
        ]}],
    }
    queue_recipe_command(addon, "pickup", eggs)
    awaiting_ack = asyncio.Event()
    release_ack = asyncio.Event()

    async def pause_ready(_row, status):
        if status == "ready":
            awaiting_ack.set()
            await release_ack.wait()

    addon.recipe_report_handler = pause_ready
    frozen.tick(timedelta(seconds=2))
    await asyncio.wait_for(awaiting_ack.wait(), timeout=5)
    assistant = asyncio.create_task(call_tool(api, "create_pickup_list", plan_id=plan_id))
    await asyncio.sleep(0)
    assert await read_todo(hass, entity) == []
    release_ack.set()
    result = await assistant
    assert result.data["changes"] == [{"summary": carrots[0], "description": marker}]
    assert addon.plan_reads == [(plan_id, True), (plan_id, True)]
    assert await read_todo(hass, entity) == [eggs, carrots]
    await tick(hass, frozen, 0.1)
    assert addon.shopping == [[]]
