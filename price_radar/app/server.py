"""Внутрішній HTTP API Цінового радара."""

import asyncio
import logging
import os
from collections import defaultdict
from collections.abc import Callable, Collection, Sequence
from contextlib import AsyncExitStack, suppress
from datetime import date, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

from aiohttp import ClientSession, ClientTimeout, DummyCookieJar, web
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import bootstrap_api
from .accounts import CHAINS
from .accounts.adapters import CartMode, CartRejected
from .accounts.browser_login import LoginBusy, LoginManager
from .accounts.cart import CartApi
from .accounts.silpo import SilpoAdapter
from .accounts.silpo_cart import SilpoCart
from .accounts.silpo_mcp import SilpoMcp
from .accounts.silpo_oauth import CALLBACK_PATH, SILPO_BASE_URL, SilpoLoginFlow, SilpoOAuth
from .accounts.store import AccountStore
from .accounts.sync import AccountSync
from .accounts.vault import Vault
from .analysis import REFERENCE_DAYS, Evaluation, describe_reference, history_read_days, history_window_start
from .archive import SHARE_DIR, ArchiveApi, ReferenceArchive, ReferenceCsv
from .bootstrap import MAX_MANIFEST, read_admissions
from .bootstrap_import import BootstrapService, archive_plan
from .bootstrap_store import LocalBootstrapStore
from .browser import BrowserEngine, BrowserTransport
from . import catalog_query_api
from .catalog.query_reader import CatalogQueries
from .catalog_access import CatalogAccess
from .catalog.capacity import storage_gate
from .catalog.deals import read_catalog_fakes
from .catalog.enrichment import CatalogEnrichment
from .catalog.enrichment_source import OpenFoodFacts
from .catalog.runs import Runs
from .catalog.targets import publication_targets
from .online.history_http import online_history
from .online.selection import READERS as ONLINE_READERS
from .online.service import OnlineService
from .clock import Clock
from .db import MIGRATIONS, Database, DatabaseUnavailable, PostgresPauseStore
from .discovery import Discovery
from .http import AiohttpTransport, HttpClient, Transport, public_https_session
from .listex import Listex
from .matching import Matching
from .media import ImageCache
from .messages import personal_message_parts
from .needs import NeedQuery
from .panel import PANEL_PORT, create_panel
from .payloads import evaluation_payload, json_fields, offer_payload, personalize_payload
from .plan_inputs import prepare_plan_inputs
from .plan_view import apply_plan_visibility, read_plan
from .planning import PlanCriteria, PlanItem, plan
from .price_targets import PriceTargetsApi
from .product_external_reviews import comparison_review
from .product_history import parse_history_days, stream_history
from .providers.base import Offer, ProviderError, Stock, Store
from .providers.registry import create_registry
from .purchases import Habit, purchase_stats
from .receipt_import import ReceiptImportError, import_receipt
from .recipe_commands import RecipeCommands
from .recipe_library import RecipeLibraryError
from .recipe_network import RecipeNetwork
from .recipe_plans import RecipePlans
from .recipe_search import RecipeSearch, RecipeSearchDisabled, RecipeSearchSettings
from .recipe_settings import RecipePolicies, recipe_policy_fields
from .recipe_sitemap_jobs import SitemapJobs
from .recipe_suggestions import RecipeSuggestions, SeasonalSnapshot
from .reference import DEFAULT_REFERENCE_SOURCES
from .reference.collection import ReferenceSources
from .reference.archive import ReferenceArchive as LocalReferenceArchive
from .reference.csv_import import import_csv
from .reference.public import read_histories, read_history as read_reference_history
from .render_cache import RenderCache
from .product_panel import read_catalog
from .scheduler import Scheduler
from .settings import (
    CATALOG_POLICY_FIELDS, PLAN_FIELDS, PRODUCTS_ENABLED, PROMOTION_EVIDENCE, SCAN_TIMES,
    InvalidSettings, PolicyField, PolicyRegistry, account_sync_field,
)
from .watchlist import Watchlist

API_VERSION = 1
PORT = 8097
DATABASE = web.AppKey("database", Database)
REFERENCE = web.AppKey("reference", ReferenceSources)
REFERENCE_SESSION = web.AppKey("reference_session", UUID)
BOOTSTRAP = web.AppKey("bootstrap", BootstrapService)
ACCOUNTS = web.AppKey("accounts", AccountStore)
LOGIN_MANAGER = web.AppKey("login_manager", LoginManager)
ACCOUNT_SYNC = web.AppKey("account_sync", AccountSync)
CART = web.AppKey("cart", CartApi)
SILPO_OAUTH = web.AppKey("silpo_oauth", SilpoOAuth)
SILPO_MCP = web.AppKey("silpo_mcp", SilpoMcp)
DISCOVERY = web.AppKey("discovery", Discovery)
MATCHING = web.AppKey("matching", Matching)
WATCHLIST = web.AppKey("watchlist", Watchlist)
SCHEDULER = web.AppKey("scheduler", Scheduler)
CLOCK = web.AppKey("clock", Clock)
BROWSER = web.AppKey("browser", BrowserTransport)
IMAGES = web.AppKey("images", ImageCache)
HTTP = web.AppKey("http", HttpClient)
LISTEX = web.AppKey("listex", Listex)
RECIPE_NETWORK = web.AppKey("recipe_network", RecipeNetwork)
RECIPE_SEARCH = web.AppKey("recipe_search", RecipeSearch)
RECIPE_POLICIES = web.AppKey("recipe_policies", RecipePolicies)
RECIPE_PLANS = web.AppKey("recipe_plans", RecipePlans)
RECIPE_COMMANDS = web.AppKey("recipe_commands", RecipeCommands)
RECIPE_SUGGESTIONS = web.AppKey("recipe_suggestions", RecipeSuggestions)
CATALOG_ACCESS = web.AppKey("catalog_access", CatalogAccess)
RECIPE_SEASONAL = web.AppKey("recipe_seasonal", SeasonalSnapshot)
SITEMAP_JOBS = web.AppKey("sitemap_jobs", SitemapJobs)
RENDERS = web.AppKey("renders", RenderCache)


async def _database_context(app: web.Application, *, archive: ArchiveApi):
    database = app[DATABASE]

    async def before_ready() -> None:
        await app[ACCOUNTS].reconcile_key()
        app[RECIPE_POLICIES].publish(*await database.settings_state(initializing=True))
        await archive.open()

    task = asyncio.create_task(database.run(before_ready=before_ready))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def _scheduler_context(app: web.Application):
    scheduler = app[SCHEDULER]
    task = asyncio.create_task(scheduler.run())
    try:
        yield
    finally:
        task.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await task
        finally:
            await scheduler.close()
            await app[ACCOUNT_SYNC].close()


async def _bootstrap_context(app: web.Application):
    service = app[BOOTSTRAP]
    task = asyncio.create_task(service.run())
    try:
        yield
    finally:
        task.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await task
        finally:
            await service.close()


async def _health(request: web.Request) -> web.Response:
    database = request.app[DATABASE]
    pauses, browser_hosts = {}, {}
    catalog = {"chains": {}}
    bootstrap = bootstrap_api.UNAVAILABLE
    last_scan = None
    ready = await database.check_ready()
    if ready:
        with suppress(DatabaseUnavailable):
            pauses = await database.active_host_pauses()
            browser_hosts = await database.browser_hosts()
            last_scan = await database.last_scan()
            catalog = await request.app[SCHEDULER].catalog.health(pauses)
        if database.schema_version >= bootstrap_api.SCHEMA_VERSION:
            with suppress(DatabaseUnavailable):
                bootstrap = bootstrap_api.health_fields(await request.app[BOOTSTRAP].status())
    browser = request.app.get(BROWSER)
    provider_errors = request.app[DISCOVERY].errors
    for chain, diagnostics in request.app[SCHEDULER].price_diagnostics.items():
        provider_errors[chain] = {**provider_errors.get(chain, {}), **diagnostics}
    try:
        app_search = request.app[RECIPE_SEARCH]
        app_search.require_enabled()
        recipes_enabled = True
    except RecipeSearchDisabled:
        recipes_enabled = False
    return web.json_response({
        "api_version": API_VERSION,
        "database": database.state,
        "recipes_enabled": recipes_enabled,
        "schema_version": database.schema_version,
        "history_storage": database.history_storage if database.state == "ok" else None,
        "history_storage_reason": database.history_storage_reason,
        "last_scan": last_scan,
        "catalog": catalog,
        "bootstrap": bootstrap,
        "providers": provider_errors,
        "reference": await request.app[REFERENCE].health(ready=ready),
        "host_pauses": {host: {"until": pause.until.isoformat(), "step": pause.step}
                        for host, pause in pauses.items()},
        "hosts": {host: {"transport": "browser", "until": until.isoformat()}
                  for host, until in browser_hosts.items()},
        "browser": browser.engine.as_dict() if browser is not None else {"state": "disabled"},
    })


async def _chains(request: web.Request) -> web.Response:
    return web.json_response([{"id": chain.id, "name": chain.name}
                              for chain in request.app[DISCOVERY].registry.values()])


async def _accounts(request: web.Request) -> web.Response:
    return web.json_response(await request.app[ACCOUNTS].list())


async def _logout_account(request: web.Request) -> web.Response:
    chain = request.match_info["chain"]
    if chain not in CHAINS:
        return web.json_response({"error": "unknown_chain"}, status=404)
    store = request.app.get(LOGIN_MANAGER, request.app[ACCOUNTS])
    try:
        return web.json_response(await store.logout(chain))
    except LoginBusy:
        return web.json_response({"error": "login_active"}, status=409)


async def _sync_account(request: web.Request) -> web.Response:
    result, status = await request.app[ACCOUNT_SYNC].start_manual(request.match_info["chain"])
    return web.json_response({"started": True} if status == 202 else {"error": result}, status=status)


async def _catalog(request: web.Request) -> web.Response:
    discovery = request.app[DISCOVERY]
    try:
        result = await read_catalog(request.app[DATABASE], discovery, request.app[CLOCK], request.query)
    except InvalidSettings as exc:
        return web.json_response({"error": str(exc)}, status=exc.status, headers={"Cache-Control": "no-store"})
    result["schema_version"] = 1
    for offer in result.get("offers", ()):
        offer.pop("_has_photo", None)
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def _get_settings(request: web.Request) -> web.Response:
    return web.json_response({"policy": await request.app[DISCOVERY].effective_settings()})


async def _settings(request: web.Request) -> web.Response:
    try:
        update = await request.json()
    except ValueError:
        return web.json_response({"error": "invalid_json"}, status=400)
    try:
        result, first, changed = await request.app[DISCOVERY].update(
            update, initialize=request.query.get("initialize") == "true",
        )
    except InvalidSettings as exc:
        result = {"error": str(exc)}
        if exc.field is not None:
            result["field"] = exc.field
        return web.json_response(result, status=exc.status)
    scheduler = request.app[SCHEDULER]
    scan_requested = request.query.get("scan") == "true"
    if first or (scan_requested and changed):
        await scheduler.start(follow_up=scan_requested)
    if scan_requested:
        result["scan_pending"] = scheduler.running
    return web.json_response(result)


async def _stores(request: web.Request) -> web.Response:
    if request.query.get("location") == "true":
        settings = await request.app[DATABASE].discovery_settings()
        return web.json_response({"city_override": settings.get("city_override")})
    discovery = request.app[DISCOVERY]
    chain = request.query.get("chain") or None
    if chain is not None and chain not in discovery.registry:
        return web.json_response({"error": "invalid_chain"}, status=400)
    return web.json_response(await discovery.stores(chain, all_stores=request.query.get("all") == "true"))


async def _explain_reference(
    app: web.Application, evaluated: Sequence[tuple[Offer, Evaluation]],
) -> list[dict]:
    if all(evaluation.history_days >= 14 for _, evaluation in evaluated):
        return [evaluation_payload(evaluation) for _, evaluation in evaluated]
    today = app[CLOCK].today()
    if today == date.min:
        return [evaluation_payload(evaluation) for _, evaluation in evaluated]
    start = history_window_start(today, REFERENCE_DAYS + 1)
    end = today - timedelta(days=1)
    registry = app[DISCOVERY].registry
    chain_names = {key: value.name for key, value in registry.items()}
    def key(offer: Offer):
        return offer.product_key, offer.chain, offer.store_id if offer.price_scope == "store" else None

    targets = {key(offer) for offer, evaluation in evaluated if evaluation.history_days < 14}
    async with app[DATABASE].acquire() as connection:
        series_by_scope = await read_histories(connection, targets, start, end, session_id=app[REFERENCE_SESSION])
    payload = []
    for offer, evaluation in evaluated:
        if evaluation.history_days < 14 and (series := series_by_scope.get(key(offer))):
            evaluation = describe_reference(evaluation, series, chain=offer.chain, today=today, chain_names=chain_names)
        payload.append(evaluation_payload(evaluation))
    return payload


def _choice_payload(offer: Offer) -> dict:
    row = offer_payload(offer)
    row["review"] = None if offer.review is None else json_fields({
        "source": offer.chain, "observed_at": offer.seen_at, "mean": offer.review.mean,
        "count": offer.review.count, "scale": 5,
    })
    if offer.public_quantity is not None:
        row["public_quantity"] = offer.public_quantity.to_record()
    return row


async def _search(request: web.Request) -> web.Response:
    discovery = request.app[DISCOVERY]
    query = request.query.get("q", "").strip()
    if not query:
        return web.json_response({"error": "invalid_query"}, status=400)
    chain = request.query.get("chain")
    chain_list = request.query.get("chains")
    chains = chain_list.split(",") if chain_list is not None else [chain] if chain is not None else []
    if (chain is not None and chain_list is not None) or any(value not in discovery.registry for value in chains):
        return web.json_response({"error": "invalid_chain"}, status=400)

    matching = request.app[MATCHING]
    evaluate = request.query.get("evaluate") == "true"
    if evaluate:
        _, policy = await request.app[DATABASE].settings_state()
        thresholds = matching.discount_thresholds(policy["values"])
    offers, errors = await matching.search(query, frozenset(chains))
    serialize = _choice_payload if evaluate else offer_payload
    payload = [serialize(offer) for offer in offers]
    await _personalize(request.app[DATABASE], payload)
    if offers and evaluate:
        evaluated = await matching.evaluate_groups(
            {index: [offer] for index, offer in enumerate(offers)}, thresholds,
            show_promotion_evidence=discovery.policy.resolve(PROMOTION_EVIDENCE.key, policy["values"], {})["value"],
        )
        explanations = await _explain_reference(request.app, [evaluated[index][0] for index in range(len(payload))])
        for row, explanation in zip(payload, explanations, strict=True):
            row["evaluation"] = explanation
    return web.json_response({"offers": payload, "errors": errors}, headers={"Cache-Control": "no-store"})


async def _compare(request: web.Request) -> web.Response:
    query = request.query.get("q", "").strip()
    key = request.query.get("product_key", "")
    independent = request.query.get("review_source")
    if independent is not None and (independent != "listex" or not key or len(request.query) != 2):
        return web.json_response({"error": "invalid_query"}, status=400)
    if bool(query) == bool(key):
        return web.json_response({"error": "invalid_query"}, status=400)
    if key:
        chain, _, ref = key.partition(":")
        if not ref or chain not in request.app[DISCOVERY].registry:
            return web.json_response({"error": "invalid_product_key"}, status=400)

    matching = request.app[MATCHING]
    _, policy = await request.app[DATABASE].settings_state()
    thresholds = matching.discount_thresholds(policy["values"])
    found = await matching.compare(query=query, key=key)
    if found is None:
        return web.json_response({"error": "product_not_found"}, status=404)
    offers, errors = found
    evidence = request.app[DISCOVERY].policy.resolve(PROMOTION_EVIDENCE.key, policy["values"], {})["value"]
    evaluated = (await matching.evaluate_groups({0: offers}, thresholds, show_promotion_evidence=evidence))[0] if offers else []
    explanations = await _explain_reference(request.app, evaluated)
    payload = [{**_choice_payload(offer), "evaluation": explanation}
               for (offer, _), explanation in zip(evaluated, explanations, strict=True)]
    await _personalize(request.app[DATABASE], payload)
    result = {"offers": payload, "errors": errors}
    if independent is not None:
        result["independent_review"] = await comparison_review(
            request.app[DATABASE], request.app[DISCOVERY], request.app[CLOCK], request.app[LISTEX], offers, key,
        )
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def _personalize(database: Database, offers: list[dict]) -> None:
    personal = await database.personal_offers({row["product_key"] for row in offers})
    for row in offers:
        personalize_payload(row, personal)


async def _availability(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except ValueError:
        return web.json_response({"error": "invalid_json"}, status=400)
    if (not isinstance(data, dict) or not isinstance(keys := data.get("product_keys"), list)
            or any(not isinstance(key, str) or not (parts := key.partition(":"))[0] or not parts[2] for key in keys)):
        return web.json_response({"error": "invalid_product_keys"}, status=400)
    if not keys:
        return web.json_response({"items": [], "errors": {}})

    database, discovery = request.app[DATABASE], request.app[DISCOVERY]
    refs = await database.products_by_key(keys)
    grouped = defaultdict(dict)
    for key in keys:
        if key not in refs:
            return web.json_response({"error": "product_not_found"}, status=404)
        product = refs[key]
        grouped[product["chain"]][key] = product["product_id"]

    stores = await discovery.selected_stores()
    started = request.app[CLOCK].now()
    items, errors = {}, {}

    async def check(store: Store, products: dict[str, str]) -> None:
        provider = discovery.registry[store.chain].provider
        error = None
        stocks: dict[str, tuple[Stock, Decimal | None]] = {}
        for key, ref in products.items():
            try:
                offer = await provider.fetch_offer(store, ref)
                if offer is None:
                    stock, qty = "out_of_stock", None
                elif offer.stock == "unknown":
                    stock, qty = (await provider.availability(store, [offer])).get(key, "unknown"), None
                else:
                    stock, qty = offer.stock, offer.stock_qty
            except ProviderError as exc:
                error = exc
                if exc.kind in ("blocked", "paused"):
                    break
                continue
            if stock != "unknown":
                stocks[key] = stock, qty
            product = refs[key]
            items[key] = json_fields({"product_key": key, "chain": store.chain, "store_id": store.store_id,
                                      "stock": stock, "stock_qty": qty, "title": product["title"],
                                      "url": product["url"], "image": product["image"]})

        await database.record_availability(store.store_id, stocks, started)
        discovery.record_provider_result(store.chain, error)
        if error is not None:
            errors[store.chain] = error.as_dict()

    await asyncio.gather(*(check(store, grouped[store.chain]) for store in stores if store.chain in grouped))
    return web.json_response({"items": [items[key] for key in dict.fromkeys(keys) if key in items], "errors": errors})


async def _watchlist(request: web.Request) -> web.Response:
    discovery = request.app[DISCOVERY]
    database, today = request.app[DATABASE], request.app[CLOCK].today()
    rows = await request.app[WATCHLIST].read()
    purchases = await database.purchases_for([row["id"] for row in rows], today)
    offers = []
    for watch in rows:
        bought = purchases.get(watch["id"], ())
        stats = purchase_stats(bought, today)
        watch["purchase"] = json_fields(stats) if stats is not None else None
        if watch["kind"] == "need":
            habit = Habit(bought, today)
            for candidate in watch["candidates"]:
                if habit.matches(candidate["title"], candidate.pop("brand")):
                    candidate["habitual"] = True
            selected = watch["best_habitual"]
            if selected is not None and not habit.matches(selected["title"], selected["brand"]):
                watch["best_habitual"] = None
        else:
            for match in watch["matches"]:
                match.pop("brand")
        for slot in ("best", "best_habitual"):
            if watch[slot] is not None:
                best = watch[slot] = json_fields(watch[slot])
                best["price_scope"] = discovery.registry[best["chain"]].price_scope
                best["last_seen"] = best["seen_at"]
                best.setdefault("promo_from", None)
                best.setdefault("promo_until", None)
                offers.append(best)
    await _personalize(database, offers)
    return web.json_response(rows)


async def _list_receipts(request: web.Request) -> web.Response:
    today = request.app[CLOCK].today()
    return web.json_response(await request.app[DATABASE].recent_receipts(today - timedelta(days=90), today))


async def _import_receipt(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except ValueError:
        return web.json_response({"error": "invalid_json"}, status=400)
    try:
        result = await import_receipt(request.app[DATABASE], request.app[HTTP], data)
    except ReceiptImportError as exc:
        error = {"error": str(exc)}
        if str(exc) == "no_receipt_items":
            error["unparsed"] = exc.unparsed
        return web.json_response(error, status=exc.status)
    return web.json_response({
        "id": result.receipt_id, "duplicate": result.duplicate, "unparsed": result.unparsed,
        "items": [json_fields({"title": item.title, "qty": item.qty, "price": item.price, "total": item.total})
                  for item in result.items],
    })


async def _add_watch(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except ValueError:
        return web.json_response({"error": "invalid_json"}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"error": "invalid_watch"}, status=400)
    try:
        watch = await request.app[WATCHLIST].add(data)
    except InvalidSettings as exc:
        return web.json_response({"error": str(exc)}, status=exc.status)
    if request.query.get("scan") == "true":
        await request.app[SCHEDULER].start(follow_up=True)
        watch["scan_pending"] = True
    return web.json_response(watch)


def _watch_id(request: web.Request) -> int | None:
    try:
        watch_id = int(request.match_info["id"])
    except ValueError:
        return None
    return watch_id if 0 < watch_id < 2**63 else None


async def _reject_watch_match(request: web.Request) -> web.Response:
    if (watch_id := _watch_id(request)) is None:
        return web.json_response({"error": "invalid_watch_id"}, status=400)
    try:
        data = await request.json()
    except ValueError:
        return web.json_response({"error": "invalid_json"}, status=400)
    if not isinstance(data, dict) or not isinstance(key := data.get("product_key"), str) or not key:
        return web.json_response({"error": "invalid_product_key"}, status=400)
    try:
        await request.app[WATCHLIST].reject(watch_id, key)
    except InvalidSettings as exc:
        return web.json_response({"error": str(exc)}, status=exc.status)
    return web.Response(status=204)


async def _delete_watch(request: web.Request) -> web.Response:
    if (watch_id := _watch_id(request)) is None:
        return web.json_response({"error": "invalid_watch_id"}, status=400)
    try:
        await request.app[WATCHLIST].dismiss(watch_id)
    except InvalidSettings as exc:
        return web.json_response({"error": str(exc)}, status=exc.status)
    return web.Response(status=204)


async def _shopping(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except ValueError:
        return web.json_response({"error": "invalid_json"}, status=400)
    if not isinstance(data, dict) or not isinstance(items := data.get("items"), list):
        return web.json_response({"error": "invalid_shopping_items"}, status=400)
    needs = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(summary := item.get("summary"), str):
            return web.json_response({"error": "invalid_shopping_items"}, status=400)
        description = item.get("description")
        if description is not None and not isinstance(description, str):
            return web.json_response({"error": "invalid_shopping_items"}, status=400)
        if description and "price_radar:plan:" in description:
            continue
        need = NeedQuery.from_todo(summary)
        if need.normalized:
            needs.setdefault(need.normalized, need.title)
    await request.app[DATABASE].sync_shopping(needs, request.app[CLOCK].now())
    return web.Response(status=204)


async def _history_scope(request: web.Request, chain: str, price_scope: str) -> str | None:
    if price_scope == "chain":
        return "*"
    if (store_id := request.query.get("store_id")) is not None:
        return store_id
    selection = (await request.app[DATABASE].store_selections()).get(chain)
    return selection.store_id if selection is not None else None


async def _history(request: web.Request) -> web.StreamResponse:
    product_key = request.query.get("product_key", "")
    chain, _, ref = product_key.partition(":")
    if chain in ONLINE_READERS:
        return await online_history(request, service=request.app[SCHEDULER].catalog.online)
    registry = request.app[DISCOVERY].registry
    if not ref or chain not in registry:
        return web.json_response({"error": "invalid_product_key"}, status=400)
    try:
        days = parse_history_days(request.query.get("days", "all"))
    except ValueError:
        return web.json_response({"error": "invalid_days"}, status=400)
    price_scope = registry[chain].price_scope
    if (scope_id := await _history_scope(request, chain, price_scope)) is None:
        return web.json_response({"error": "store_not_selected"}, status=404)
    today = request.app[CLOCK].today()
    database = request.app[DATABASE]
    include_package = await database.package_history_enabled()
    product = (await database.products_by_key([product_key])).get(product_key)
    metadata = {"product_key": product_key, "price_scope": price_scope, "scope_id": scope_id}
    metadata["reference"] = []
    if product:
        metadata.update((key, product[key]) for key in ("title", "url", "image"))
        if request.method != "HEAD":
            async with database.acquire() as connection:
                metadata["reference"] = await read_reference_history(
                    connection, product_key, chain, scope_id if price_scope == "store" else None,
                    history_window_start(today, days), today, session_id=request.app[REFERENCE_SESSION],
                )
    history = database.iter_history(product_key, scope_id, today, history_read_days(days),
                                    include_package=include_package, include_facts=True)
    return await stream_history(request, history, today, days, lambda _: metadata, include_package=include_package)


def _plan_number(raw: object, *, minimum: Decimal = Decimal(0), strict: bool = False) -> Decimal:
    # JSON-числа, а не рядки, bool, NaN чи нескінченність.
    if type(raw) not in (int, float):
        raise ValueError("invalid_plan_number")
    value = Decimal(str(raw))
    if not value.is_finite() or value > Decimal("1e9") or value < minimum or (strict and value == minimum):
        raise ValueError("invalid_plan_number")
    return value


def _parse_plan(data: object, known_chains: Collection[str], defaults: dict) -> tuple[tuple[PlanItem, ...], PlanCriteria]:
    if not isinstance(data, dict) or not isinstance(rows := data.get("items"), list) or not rows:
        raise ValueError("invalid_plan_items")
    items = []
    for row in rows:
        if not isinstance(row, dict) or len(row.keys() & {"query", "product_key"}) != 1:
            raise ValueError("invalid_plan_item")
        field = "query" if "query" in row else "product_key"
        text = row[field]
        if not isinstance(text, str) or not (text := text.strip()):
            raise ValueError("invalid_plan_item")
        if field == "product_key":
            chain, _, ref = text.partition(":")
            if chain not in known_chains or not ref:
                raise ValueError("invalid_product_key")
        unit = row.get("unit", "pack")
        if unit not in ("pack", "kg", "l"):
            raise ValueError("invalid_plan_unit")
        items.append(PlanItem(amount=_plan_number(row.get("amount"), strict=True), unit=unit, **{field: text}))
    raw = data.get("criteria", {})
    if not isinstance(raw, dict) or raw.keys() - {
        "mode", "max_stores", "chains", "max_distance_km", "store_penalty_uah", "deals_premium_pct", "max_overbuy_ratio",
    }:
        raise ValueError("invalid_plan_criteria")
    mode = raw.get("mode", defaults["mode"])
    max_stores = raw.get("max_stores", defaults["max_stores"])
    chains = raw.get("chains", [])
    if (mode not in ("cheapest", "deals_first") or type(max_stores) is not int or max_stores < 1
            or not isinstance(chains, list)
            or any(not isinstance(chain, str) or chain not in known_chains for chain in chains)):
        raise ValueError("invalid_plan_criteria")
    distance = raw.get("max_distance_km", defaults["max_distance_km"])
    numbers = {
        field: _plan_number(raw.get(field, defaults[field]),
                            minimum=Decimal(1) if field == "max_overbuy_ratio" else Decimal(0))
        for field in ("store_penalty_uah", "deals_premium_pct", "max_overbuy_ratio")
    }
    return tuple(items), PlanCriteria(
        mode=mode, max_stores=min(max_stores, len(known_chains)), chains=frozenset(chains),
        max_distance_km=float(_plan_number(distance)) if distance is not None else None, **numbers,
    )


async def _create_plan(request: web.Request) -> web.Response:
    discovery = request.app[DISCOVERY]
    try:
        data = await request.json()
    except ValueError:
        return web.json_response({"error": "invalid_json"}, status=400)
    database = request.app[DATABASE]
    state = await database.settings_state()
    settings, policy = state
    values = policy["values"]
    defaults = {field.key.removeprefix("plan_"): discovery.policy.resolve(field.key, values, settings)["value"]
                for field in PLAN_FIELDS}
    try:
        items, criteria = _parse_plan(data, discovery.registry, defaults)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    clock = request.app[CLOCK]
    matching = request.app[MATCHING]
    inputs = await prepare_plan_inputs(items, criteria, database=database, discovery=discovery,
                                       matching=matching, clock=clock, state=state)
    payload = plan(inputs, criteria)
    plan_id = uuid4()
    payload["plan_id"] = str(plan_id)
    original = [{"label": item.query or item.product_key, "product_key": item.product_key,
                 "unit": item.unit, "amount": format(item.amount, "f")} for item in items]
    now = clock.now()
    await database.save_plan(plan_id, {**payload, "_target_inputs": original}, now)
    apply_plan_visibility(payload, discovery.policy, state, now)
    await request.app[CART].add_plan_states(payload)
    return web.json_response(payload)


async def _saved_plan(request: web.Request) -> web.Response:
    database = request.app[DATABASE]
    policy = request.app[DISCOVERY].policy
    now = request.app[CLOCK].now
    raw_id = request.match_info["plan_id"]
    headers = None
    if request.query.get("for_pickup") == "true":
        headers = {"Cache-Control": "no-store"}
        try:
            plan_id = UUID(raw_id)
        except ValueError:
            payload = None
        else:
            payload = await database.saved_plan(plan_id, now(), include_recipe_inputs=True)
            if payload is not None:
                if "_recipe_inputs" in payload or "recipe" in payload:
                    try:
                        payload = await request.app[RECIPE_PLANS].require_pickup(plan_id)
                    except RecipeLibraryError as exc:
                        return web.json_response({"message": str(exc), **exc.details}, status=exc.status, headers=headers)
                    except CartRejected as exc:
                        return web.json_response(exc.payload, status=exc.status, headers=headers)
                    payload.pop("_recipe_inputs")
                apply_plan_visibility(payload, policy, await database.settings_state(), now())
    else:
        payload = await read_plan(database, policy, raw_id, now())
    if payload is None:
        return web.json_response({"error": "План не знайдено або він застарів"}, status=404, headers=headers)
    await request.app[CART].add_plan_states(payload)
    return web.json_response(payload, headers=headers)


async def _image(request: web.Request) -> web.Response:
    source = await request.app[DATABASE].watched_image(request.match_info["product_key"])
    photo = await request.app[IMAGES].get(source) if source else None
    if photo is None:
        return web.json_response({"error": "Фото немає"}, status=404)
    return web.Response(body=photo, content_type="image/jpeg")


async def _chart(request: web.Request) -> web.Response:
    product_key = request.match_info["product_key"]
    chain, _, ref = product_key.partition(":")
    registry = request.app[DISCOVERY].registry
    if not ref or chain not in registry:
        return web.json_response({"error": "invalid_product_key"}, status=400)
    try:
        days = parse_history_days(request.query.get("days", "90"), minimum=14)
    except ValueError:
        return web.json_response({"error": "invalid_days"}, status=400)
    price_scope = registry[chain].price_scope
    scope_id = await _history_scope(request, chain, price_scope)
    headers = {"Cache-Control": "no-store"}
    if scope_id is not None:
        today = request.app[CLOCK].today()
        async with request.app[DATABASE].acquire() as connection:
            reference = await read_reference_history(
                connection, product_key, chain, scope_id if price_scope == "store" else None,
                history_window_start(today, days), today, session_id=request.app[REFERENCE_SESSION],
            )
        chart = await request.app[RENDERS].chart(
            product_key, scope_id, today, days, reference=reference,
            chain_names={key: value.name for key, value in registry.items()},
        )
        if chart is not None:
            return web.Response(body=chart, content_type="image/png", headers=headers)
    return web.json_response({"error": "Історії цін немає"}, status=404, headers=headers)


async def _deal_card(request: web.Request) -> web.Response:
    body = await request.app[RENDERS].card(request.match_info["deal_id"], request.app[IMAGES])
    if body is None:
        return web.json_response({"error": "Пропозицію не знайдено"}, status=404)
    return web.Response(body=body, content_type="image/png")


async def _recipe_suggestions(request: web.Request) -> web.Response:
    return await request.app[RECIPE_SUGGESTIONS].get(request)


async def _deals(request: web.Request) -> web.Response:
    deals, fakes = [], []
    database = request.app[DATABASE]
    discovery, clock = request.app[DISCOVERY], request.app[CLOCK]
    catalog = None
    raw_limit, raw_cursor = request.query.get("limit"), request.query.get("cursor")
    async with database.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        now = clock.now()
        entries = await database.deal_entries(conn, now)
        settings, policy = await database._settings_state(conn)
        values = policy["values"]
        if (raw_limit is not None or raw_cursor is not None
                or discovery.policy.resolve("catalog_enabled", values, settings)["value"]
                or any(values.get("catalog_enabled_overrides", {}).values())):
            selection = await Runs(database, discovery.policy, clock).selection(conn)
            targets = await publication_targets(conn, selection, now)
            try:
                catalog = await read_catalog_fakes(
                    conn, targets=targets, watches=entries, now=now, policy_revision=selection.policy["revision"],
                    default_limit=selection.value("catalog_sensor_limit"), raw_limit=raw_limit, raw_cursor=raw_cursor,
                )
            except InvalidSettings as exc:
                return web.json_response({"error": str(exc)}, status=exc.status, headers={"Cache-Control": "no-store"})
    evidence = discovery.policy.resolve(PROMOTION_EVIDENCE.key, policy["values"], {})["value"]
    personal = await database.personal_offers({entry["offer"]["product_key"] for entry in entries})
    for entry in entries:
        if not evidence:
            entry["evaluation"].pop("promotion_evidence", None)
        offer = entry["offer"]
        offer.setdefault("promo_from", None)
        offer.setdefault("promo_until", None)
        rows = personalize_payload(offer, personal)
        if rows:
            parts = entry["message_parts"]
            parts[1:1] = personal_message_parts(rows)
            entry["message"] = "".join(part["text"] for part in parts)
        (fakes if entry["evaluation"]["verdict"] == "fake" else deals).append(entry)
    payload = {"deals": deals, "fakes": fakes}
    if catalog is not None:
        payload["catalog_fakes"] = catalog
    return web.json_response(payload, headers={"Cache-Control": "no-store"})


async def _scan_status(request: web.Request) -> web.Response:
    scheduler = request.app[SCHEDULER]
    running = scheduler.running
    last_scan = await request.app[DATABASE].last_scan()
    return web.json_response({"running": running or scheduler.running, "last_scan": last_scan})


async def _scan(request: web.Request) -> web.Response:
    return web.json_response({"started": await request.app[SCHEDULER].start()})


@web.middleware
async def _require_database(request: web.Request, handler):
    if request.path not in {"/health", "/api/chains"} and not await request.app[DATABASE].check_ready():
        return web.json_response({"error": "database_unavailable"}, status=503)
    try:
        return await handler(request)
    except DatabaseUnavailable:
        return web.json_response({"error": "database_unavailable"}, status=503)


async def _silpo_callback(request: web.Request) -> web.Response:
    if request.remote not in {"127.0.0.1", "::1"}:
        raise web.HTTPForbidden()
    # Справжність повернення перевіряє потік входу за URL у вбудованому браузері.
    return web.Response(text="Перевірте стан входу в панелі «Ціновий радар».",
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def create_app(
    database_url: str, *, schema: str = "price_radar", clock: Clock | None = None,
    migrations: Path = MIGRATIONS, transport: Transport | None = None, browser: BrowserTransport | None = None,
    browser_fallback: bool = True, data_dir: Path = Path("/data"), abkit_host: Path | None = None,
    scan_times: tuple[str, ...] = (), panel_port: int | None = None, silpo_base_url: str = SILPO_BASE_URL,
    recipe_settings: Callable[[], RecipeSearchSettings] | None = None,
    policy_fields: tuple[PolicyField, ...] = (), archive_dir: Path = SHARE_DIR,
    reference_sources: Collection[str] = DEFAULT_REFERENCE_SOURCES,
    reference_archive: ReferenceArchive | None = None, reference_csv: ReferenceCsv | None = None,
    bootstrap_store: LocalBootstrapStore | None = None,
) -> web.Application:
    app = web.Application(middlewares=[_require_database])
    clock = app[CLOCK] = clock or Clock()
    app[REFERENCE_SESSION] = uuid4()
    database = app[DATABASE] = Database(database_url, clock, schema=schema, migrations=migrations)

    async def local_csv(connection, source, *, today: date) -> dict:
        return await import_csv(connection, source, today=today, chains=app[DISCOVERY].registry.keys())

    async def verify_references(conn, entries):
        return await app[BOOTSTRAP].verify_references(conn, entries)

    reference_restore = reference_archive if reference_archive is not None else LocalReferenceArchive(
        session_id=app[REFERENCE_SESSION], verify=verify_references,
    )
    archive = ArchiveApi(database, clock, archive_dir, scheduler=lambda: app[SCHEDULER], reference=reference_restore,
                         reference_csv=reference_csv if reference_csv is not None else local_csv)
    accounts = app[ACCOUNTS] = AccountStore(database, Vault(data_dir / "accounts.key"), clock, data_dir)

    async def validate_recipe_cart(plan: dict, chain: str, mode: CartMode | None) -> None:
        await app[RECIPE_PLANS].validate_cart(plan, chain, mode)

    cart = app[CART] = CartApi(database, accounts, clock, recipe_validator=validate_recipe_cart)
    price_targets = PriceTargetsApi(database)
    app[RENDERS] = RenderCache(data_dir / "cards", database, clock)

    def live_recipe_settings() -> RecipeSearchSettings:
        return recipe_settings() if recipe_settings is not None else app[RECIPE_POLICIES].current.search

    commands = app[RECIPE_COMMANDS] = RecipeCommands(clock, lambda: live_recipe_settings().enabled,
                                                    journal=data_dir / "recipe-command-journal.sqlite3")

    async def stop_commands(_: web.Application) -> None:
        commands.stop()

    app.on_shutdown.append(stop_commands)

    def configure(
        app: web.Application, transport: Transport, browser: BrowserTransport | None, recipe_transport: Transport,
    ) -> None:
        if browser is not None:
            app[BROWSER] = browser
        http = app[HTTP] = HttpClient(transport, clock, PostgresPauseStore(database), browser=browser,
                                      recipe_transport=recipe_transport)
        network = app[RECIPE_NETWORK] = RecipeNetwork(http, clock, database)
        sitemaps = app[SITEMAP_JOBS] = SitemapJobs(network, clock, database, live_recipe_settings)
        recipe_search = app[RECIPE_SEARCH] = RecipeSearch(network, live_recipe_settings, clock, sitemaps, database)
        app[IMAGES] = ImageCache(data_dir / "images", http, clock)
        app[LISTEX] = Listex(http, clock)
        registry = create_registry(http, clock, product_codes=database)
        addon_values = {SCAN_TIMES.key: sorted(set(scan_times))} if scan_times else {}
        oauth = app[SILPO_OAUTH] = SilpoOAuth(http, accounts, clock, silpo_base_url)
        mcp = app[SILPO_MCP] = SilpoMcp(http, oauth, accounts)
        sync = app[ACCOUNT_SYNC] = AccountSync(database, accounts, clock)
        accounts.before_logout(sync.cancel)
        silpo = SilpoAdapter(mcp)
        sync.register_adapter("silpo", silpo, prepare=silpo.prepare_sync)
        cart.register_adapter("silpo", SilpoCart(mcp, clock, silpo.bonuses))
        policy = PolicyRegistry(registry.keys(), addon_values,
                                extra_fields=(account_sync_field(sync.supports), *recipe_policy_fields(registry.keys()),
                                              PRODUCTS_ENABLED, *CATALOG_POLICY_FIELDS, *policy_fields),
                                zakaz_chains={slug for slug, chain in registry.items() if chain.catalog == "zakaz"})
        recipes = app[RECIPE_POLICIES] = RecipePolicies(policy)
        discovery = app[DISCOVERY] = Discovery(database, clock, registry, policy)
        catalog_query_api.register(app, CatalogQueries(database, policy, clock, registry=registry))
        app[RECIPE_PLANS] = RecipePlans(database, discovery, clock, recipe_search)
        app[RECIPE_SUGGESTIONS] = RecipeSuggestions(database, discovery, clock, recipe_search, recipes,
                                                    seasonal=lambda: app.get(RECIPE_SEASONAL))
        matching = app[MATCHING] = Matching(database, discovery, clock)
        app[WATCHLIST] = Watchlist(database, discovery, clock)
        runs = Runs(database, policy, clock)
        reference = app[REFERENCE] = ReferenceSources(database, runs, http, clock, reference_sources)
        scheduler = app[SCHEDULER] = Scheduler(
            database, discovery, matching, clock, accounts, sync, mcp, app[RENDERS],
            reference=reference, online=OnlineService(database, http, clock, storage_gate=storage_gate),
            enrichment=CatalogEnrichment(database, runs, clock, OpenFoodFacts(http), app[IMAGES]),
        )

        chain_scopes = frozenset(chain.id for chain in registry.values() if chain.price_scope == "chain")
        bootstrap = app[BOOTSTRAP] = BootstrapService(
            database, clock, session_id=app[REFERENCE_SESSION],
            plan=archive_plan(scheduler.catalog.runs, chain_scopes=chain_scopes), store=bootstrap_store,
        )
        discovery.on_selection_changed = bootstrap.selection_changed

        async def apply_settings(settings: dict, policy: dict) -> None:
            scheduler.apply_settings(settings, policy)
            bootstrap.selection_changed()
            previous = recipes.current.search
            if recipes.publish(settings, policy) and recipes.current.search != previous:
                recipe_search.settings_changed()
                commands.settings_changed()
                hosts = {profile.source.host for profile in recipes.current.search.profiles}
                for profile in previous.profiles:
                    if profile.source.host not in hosts:
                        await sitemaps.remove_source(profile.source.host)

        discovery.on_settings_changed = apply_settings

    if transport is not None:
        configure(app, transport, browser, transport)

    if transport is None or panel_port is not None:
        async def _transport_context(app: web.Application):
            async with AsyncExitStack() as stack:
                engine = None
                use_fallback = transport is None and browser is None and browser_fallback
                if panel_port is not None or use_fallback:
                    # Завантаження ABKit не є запитом до магазину й не ділить налаштування його спроб.
                    downloads = await stack.enter_async_context(ClientSession(timeout=ClientTimeout(total=10),
                                                                              cookie_jar=DummyCookieJar()))
                    engine = BrowserEngine(data_dir / "abkit", downloads, host=abkit_host)
                engine_browser = browser
                if use_fallback:
                    engine_browser = BrowserTransport(engine, data_dir / "abkit-profile")
                session = await stack.enter_async_context(ClientSession(timeout=ClientTimeout(total=10),
                                                                        cookie_jar=DummyCookieJar()))
                if transport is None:
                    recipe_session = await stack.enter_async_context(public_https_session())
                    configure(app, AiohttpTransport(session), engine_browser, AiohttpTransport(recipe_session))
                if panel_port is not None:
                    app[CATALOG_ACCESS] = CatalogAccess(AiohttpTransport(session), os.environ.get("SUPERVISOR_TOKEN", ""))
                    manager = app[LOGIN_MANAGER] = LoginManager(engine, app[ACCOUNTS], clock, data_dir)
                    manager.register_flow("silpo", lambda: SilpoLoginFlow(app[SILPO_OAUTH]))
                try:
                    yield
                finally:
                    if transport is None and engine_browser is not None:
                        await engine_browser.aclose()

        app.cleanup_ctx.append(_transport_context)
    app.cleanup_ctx.append(partial(_database_context, archive=archive))
    app.cleanup_ctx.append(_scheduler_context)
    app.cleanup_ctx.append(archive.context)
    app.cleanup_ctx.append(_bootstrap_context)

    async def _recipe_context(app: web.Application):
        try:
            yield
        finally:
            await app[RECIPE_SEARCH].library.close()
            await app[SITEMAP_JOBS].close()
            await app[RECIPE_NETWORK].close()

    app.cleanup_ctx.append(_recipe_context)
    if panel_port is not None:
        async def _panel_context(app: web.Application):
            panel = create_panel(app[LOGIN_MANAGER], app[ACCOUNTS], database, recipe_search=app[RECIPE_SEARCH],
                                 matching=app[MATCHING], recipe_settings=live_recipe_settings,
                                 recipe_policies=app[RECIPE_POLICIES], discovery=app[DISCOVERY], clock=clock,
                                 images=app[IMAGES], listex=app[LISTEX], cart_api=app[CART],
                                 account_sync=app[ACCOUNT_SYNC], receipt_http=app[HTTP],
                                 recipe_plans=app[RECIPE_PLANS], recipe_commands=commands,
                                 recipe_suggestions=app[RECIPE_SUGGESTIONS], catalog_access=app[CATALOG_ACCESS],
                                 online_service=app[SCHEDULER].catalog.online, bootstrap=app[BOOTSTRAP],
                                 enrichment=app[SCHEDULER].catalog.enrichment,
                                 reference_session=app[REFERENCE_SESSION])
            runner = web.AppRunner(panel, access_log=None)
            await runner.setup()
            try:
                await web.TCPSite(runner, port=panel_port).start()
                yield
            finally:
                await runner.cleanup()

        app.cleanup_ctx.append(_panel_context)
        app.router.add_get(CALLBACK_PATH, _silpo_callback)
    bootstrap_api.register(app, BOOTSTRAP)
    archive_operation = r"/api/archive/jobs/{id:[0-9a-f]{32}}"
    app.add_routes([
        web.get("/health", _health),
        web.post("/api/archive/export", archive.export),
        web.post("/api/archive/import", archive.import_),
        web.get(archive_operation, archive.status),
        web.delete(archive_operation, archive.cancel),
        web.get("/api/chains", _chains),
        web.get("/api/catalog", _catalog),
        web.get("/api/accounts", _accounts),
        web.delete("/api/accounts/{chain}", _logout_account),
        web.post("/api/accounts/{chain}/sync", _sync_account),
        web.get("/api/cart/{chain}", cart.view),
        web.post("/api/cart/{chain}/prepare", cart.prepare),
        web.post("/api/cart/{chain}/bonuses", cart.bonuses),
        web.get("/api/settings", _get_settings),
        web.post("/api/settings", _settings),
        web.get("/api/stores", _stores),
        web.get("/api/search", _search),
        web.get("/api/compare", _compare),
        web.post("/api/availability", _availability),
        web.get("/api/watchlist", _watchlist),
        web.post("/api/watchlist", _add_watch),
        web.post("/api/watchlist/{id}/reject", _reject_watch_match),
        web.post("/api/shopping", _shopping),
        web.post("/api/recipes/commands/claim", commands.claim),
        web.post("/api/recipes/commands/{id}/result", commands.result),
        web.get("/api/receipts", _list_receipts),
        web.post("/api/receipts", _import_receipt),
        web.delete("/api/watchlist/{id}", _delete_watch),
        web.get("/api/price-targets", price_targets.get),
        web.post("/api/price-targets", price_targets.mutate),
        web.put("/api/price-targets/{id}", price_targets.mutate),
        web.delete("/api/price-targets/{id}", price_targets.mutate),
        web.get("/api/history", _history),
        web.get("/api/image/{product_key}", _image),
        web.get("/api/chart/{product_key}.png", _chart),
        web.get("/api/deals", _deals),
        web.get("/api/recipes/suggestions", _recipe_suggestions),
        web.get("/api/deals/{deal_id}/card.png", _deal_card),
        web.post("/api/plan", _create_plan),
        web.get("/api/plan/{plan_id}", _saved_plan),
        web.get("/api/scan", _scan_status),
        web.post("/api/scan", _scan),
    ])
    return app


def _local_bootstrap_store() -> LocalBootstrapStore | None:
    root, key_file, admissions_file = (os.environ.get(f"PRICE_RADAR_BOOTSTRAP_{setting}") for setting in
                                      ("DIRECTORY", "PUBLIC_KEY_FILE", "ADMISSIONS_FILE"))
    if not any((root, key_file, admissions_file)):
        return None
    if root and key_file and admissions_file:
        try:
            with Path(key_file).open("rb") as stream:
                key = Ed25519PublicKey.from_public_bytes(stream.read(33))
            with Path(admissions_file).open("rb") as stream:
                document = stream.read(MAX_MANIFEST + 1)
            if len(document) > MAX_MANIFEST:
                raise ValueError("admissions_limit")
            return LocalBootstrapStore(Path(root), key=key, admissions=read_admissions(document),
                                       staging=Path("/data/bootstrap"))
        except (OSError, ValueError, RuntimeError):
            pass
    logging.getLogger(__name__).warning("Локальний стартовий архів недоступний: перевірте налаштування довіри.")
    return None


def main() -> None:
    logging.basicConfig(level=os.environ.get("PRICE_RADAR_LOG_LEVEL", "info").upper())
    host = os.environ.get("PRICE_RADAR_ABKIT_HOST")
    app = create_app(
        os.environ.get("PRICE_RADAR_DATABASE_URL", ""),
        browser_fallback=os.environ.get("PRICE_RADAR_BROWSER_FALLBACK", "true") != "false",
        abkit_host=Path(host) if host else None,
        scan_times=tuple(os.environ.get("PRICE_RADAR_SCAN_TIMES", "").split()),
        reference_sources=os.environ.get("PRICE_RADAR_REFERENCE_SOURCES", " ".join(DEFAULT_REFERENCE_SOURCES)).split(),
        panel_port=PANEL_PORT,
        bootstrap_store=_local_bootstrap_store(),
    )
    # Порт не опублікований Supervisor; access log не зберігає запити з даними користувача.
    web.run_app(app, port=PORT, access_log=None)


if __name__ == "__main__":
    main()
