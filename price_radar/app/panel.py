"""Панель Цінового радара: окремий HTTP-сервер за ingress-проксі Supervisor."""

import asyncio
import json
import logging
import re
from collections.abc import Callable, Sequence
from decimal import Decimal, InvalidOperation
from functools import partial
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from aiohttp import WSMsgType, web

from .accounts import CHAINS
from .accounts.adapters import CartRejected
from .accounts.browser_login import LoginBusy, LoginManager
from .accounts.cart import CartApi
from .accounts.flows import LoginNeedsLogout, LoginResult
from .accounts.silpo_oauth import CHAIN as SILPO_CHAIN
from .accounts.store import AccountStore
from .accounts.sync import AccountSync
from .catalog.approval import REVIEW_PATH, review_routes
from .catalog.enrichment import CatalogEnrichment
from .catalog.preview import SETTINGS as CATALOG_SETTINGS, preview as preview_scope, scope_patch
from .catalog.food_panel import food_routes, is_food_path
from .catalog.calendar import coverage
from .cart_service import LocalCart
from .catalog.runs import Runs
from .catalog.storage_admin import storage_settings
from . import bootstrap_api, catalog_query_panel
from .bootstrap_import import BootstrapService
from .catalog.query_reader import CatalogQueries
from .catalog_access import CatalogAccess
from .online.checkout import add_basket_route
from .online.panel import HISTORY_PATH as ONLINE_HISTORY_PATH, PUBLIC_ONLINE_PATH, SELECTION_PATH, add_online_routes
from .online.service import OnlineService
from .catalog_registry import (
    activate_registry, check_registry_draft, registry_active, registry_draft, registry_history, registry_version,
    rollback_registry, save_registry_draft,
)
from .clock import Clock
from .http import HttpClient
from .db import Database, DatabaseUnavailable
from .discovery import Discovery
from .listex import Listex, ListexUnavailable

from .matching import Matching
from .media import ImageCache
from .needs import NeedQuery
from .package_panel import add_package_routes
from .payloads import json_fields, offer_payload, personalize_payload
from .plan_inputs import prepare_plan_inputs
from .plan_view import read_plan
from .planning import PlanCriteria
from .product_comparison import compare_panel_product
from .product_discounts import store_locations
from .product_external_reviews import review_variant, verified_review_gtin
from .product_history import panel_product_history, parse_history_days
from .product_panel import read_catalog, saved_products
from .product_photos import ProductPhotos
from .product_priorities import read_priorities, save_priorities
from .product_search import ProductSearch
from .providers.base import Store
from .receipt_panel import add_receipt_routes
from .recipe_calculator import RecipeCalculator
from .recipe_commands import RecipeCommandError, RecipeCommands
from .recipe_inputs import RecipeNeed
from .recipe_library import RecipeLibraryError
from .recipe_pantry import RecipePantry
from .recipe_plans import RecipePlans
from .recipe_search import RecipeSearch, RecipeSearchDisabled, RecipeSearchInputError, RecipeSearchSettings
from .recipe_settings import RecipePolicies
from .recipe_suggestions import RecipeSuggestions
from .recipe_todo import pickup_rows, shopping_rows
from .settings import PRODUCTS_ENABLED, SCHEMA_VERSION, InvalidSettings
from .target_panel import add_target_routes
from .watchlist import Watchlist

PANEL_PORT = 8099
INGRESS_PEER = "172.30.32.2"
_UI = Path(__file__).with_name("ui")
_PREFIX = re.compile(r"(?:/[a-zA-Z0-9_-]+)*/?")
_INPUT_TYPES = {"mouse", "wheel", "key", "text"}
_LOGGER = logging.getLogger(__name__)
_RECIPES_PATH = "/recipes"
_PRODUCTS_PATH = "/products"
_PRIORITIES_PATH = f"{_PRODUCTS_PATH}/priorities"
_SEARCH_PATH = f"{_PRODUCTS_PATH}/search"
_SEARCH_REFRESH_PATH = f"{_SEARCH_PATH}/refresh"
_CATALOG_QUERY_PATH = f"{_PRODUCTS_PATH}/catalog/query"
_PROFILE_PROJECTIONS = frozenset({_PRIORITIES_PATH, _SEARCH_PATH, _SEARCH_REFRESH_PATH, _CATALOG_QUERY_PATH})
_WATCHES_PATH = f"{_PRODUCTS_PATH}/watches"
_CATALOG_PATH = f"{_PRODUCTS_PATH}/catalog"
_REGISTRY_PATH = f"{_CATALOG_PATH}/registry"
_REGISTRY_READS = {"active": registry_active, "history": registry_history}
_REGISTRY_WRITES = {"check": check_registry_draft, "activate": activate_registry, "rollback": rollback_registry}
_CATALOG_PATHS = frozenset({
    f"{_CATALOG_PATH}/settings", f"{_CATALOG_PATH}/reset", f"{_CATALOG_PATH}/scope", _REGISTRY_PATH, f"{_REGISTRY_PATH}/version",
    f"{_CATALOG_PATH}/storage", f"{_CATALOG_PATH}/coverage",
    SELECTION_PATH, REVIEW_PATH,
    *(_REGISTRY_PATH + "/" + name for name in (*_REGISTRY_READS, *_REGISTRY_WRITES)),
})
_PUBLIC_PANEL_GET = frozenset({
    "/", "/panel.js", "/packages.js", "/products.js", "/product-priorities.js", "/cart.js", "/targets.js",
    "/plans.js", "/receipts.js", "/catalog.js", _PRODUCTS_PATH, f"{_PRODUCTS_PATH}/history",
    f"{_PRODUCTS_PATH}/enrichment", f"{_PRODUCTS_PATH}/enrichment/photo",
    f"{_PRODUCTS_PATH}/bootstrap", "/catalog-review.js", "/online-catalog.js", "/online-basket.js", PUBLIC_ONLINE_PATH, ONLINE_HISTORY_PATH,
})
_SKU = re.compile(r"[a-z]+:[A-Za-z0-9_-]{1,128}")
RECIPE_CALCULATOR = web.AppKey("recipe_calculator", RecipeCalculator)


def _is_recipe_path(path: str) -> bool:
    return path == _RECIPES_PATH or path.startswith(_RECIPES_PATH + "/")


def _is_product_path(path: str) -> bool:
    return path == _PRODUCTS_PATH or path.startswith(_PRODUCTS_PATH + "/")


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


_load_unique_json = partial(json.loads, object_pairs_hook=_unique_fields)


def _watch_product_key(value: object, discovery: Discovery) -> str:
    if isinstance(value, str) and 1 <= len(value) <= 256 and value.isprintable():
        chain, _, sku = value.partition(":")
        if chain in discovery.registry and sku:
            return value
    raise InvalidSettings("invalid_product_key")


def create_panel(
    manager: LoginManager, store: AccountStore, database: Database, *, allowed_peer: str = INGRESS_PEER,
    recipe_search: RecipeSearch | None = None, matching: Matching | None = None,
    recipe_settings: Callable[[], RecipeSearchSettings] = RecipeSearchSettings,
    recipe_policies: RecipePolicies | None = None, discovery: Discovery | None = None, clock: Clock | None = None,
    images: ImageCache | None = None, listex: Listex | None = None,
    cart_api: CartApi | None = None, recipe_plans: RecipePlans | None = None,
    recipe_commands: RecipeCommands | None = None, recipe_suggestions: RecipeSuggestions | None = None,
    catalog_access: CatalogAccess | None = None, enrichment: CatalogEnrichment | None = None,
    account_sync: AccountSync | None = None, receipt_http: HttpClient | None = None,
    online_service: OnlineService | None = None, reference_session: UUID | None = None, bootstrap: BootstrapService | None = None,
) -> web.Application:
    sockets: set[web.WebSocketResponse] = set()
    pantry = RecipePantry(database)
    panel_clock = clock if clock is not None else Clock()
    if recipe_suggestions is None and all(dep is not None for dep in (discovery, clock, recipe_search, recipe_policies)):
        recipe_suggestions = RecipeSuggestions(database, discovery, clock, recipe_search, recipe_policies)
    photos = ProductPhotos(
        database, discovery, clock, images, online_image=online_service.image_source if online_service else None,
    ) if (
        discovery is not None and clock is not None and images is not None
    ) else None
    product_search = ProductSearch(database, discovery, matching, clock) if (
        discovery is not None and matching is not None and clock is not None
    ) else None
    watchlist = Watchlist(database, discovery, clock) if discovery is not None and clock is not None else None
    cart = LocalCart(database, discovery, panel_clock, product_search) if discovery is not None else None

    @web.middleware
    async def ingress_only(request: web.Request, handler):
        path = request.path
        profile_projection = path in _PROFILE_PROJECTIONS
        try:
            peer = request.transport.get_extra_info("peername") if request.transport is not None else None
            if not peer or peer[0] != allowed_peer:
                raise web.HTTPForbidden()
            if request.headers.get("Sec-Fetch-Site") == "cross-site":
                raise web.HTTPForbidden()
            if database.state != "ok" and (path.startswith("/api/") or _is_recipe_path(path)):
                raise web.HTTPServiceUnavailable()
            if (catalog_access is not None and not profile_projection and path not in _CATALOG_PATHS
                    and not is_food_path(path) and handler is not product_photo
                    and not (request.method in ("GET", "HEAD") and path in _PUBLIC_PANEL_GET)):
                # Supervisor більше не обмежує всю панель адміністраторами.
                # Старі API домогосподарства залишаються адміністративними.
                await catalog_access.require(request, admin=True)
            response = await handler(request)
        except DatabaseUnavailable:
            headers = {"Cache-Control": "no-store"} if profile_projection else None
            raise web.HTTPServiceUnavailable(headers=headers) from None
        except web.HTTPException as error:
            if profile_projection:
                error.headers["Cache-Control"] = "no-store"
            raise
        if profile_projection and path != _CATALOG_QUERY_PATH:
            response.headers["Cache-Control"] = "no-store"
        return response

    async def index(request: web.Request) -> web.Response:
        prefix = request.headers.get("X-Ingress-Path", "")
        if not _PREFIX.fullmatch(prefix):
            raise web.HTTPBadRequest()
        admin = True
        if catalog_access is not None:
            try:
                await catalog_access.require(request, admin=True)
            except web.HTTPForbidden:
                admin = False
        html = (_UI / "index.html").read_text(encoding="utf-8")
        html = html.replace('<base href="/">', f'<base href="{prefix.rstrip("/")}/">')
        if not admin:
            html = html.replace('<body>', '<body class="public-catalog">', 1)
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def javascript(_: web.Request) -> web.FileResponse:
        return web.FileResponse(_UI / "panel.js")

    async def package_javascript(_: web.Request) -> web.FileResponse:
        return web.FileResponse(_UI / "packages.js")

    async def products_javascript(_: web.Request) -> web.FileResponse:
        return web.FileResponse(_UI / "products.js")

    async def priorities_javascript(_: web.Request) -> web.FileResponse:
        return web.FileResponse(_UI / "product-priorities.js")

    async def catalog_javascript(_: web.Request) -> web.FileResponse:
        return web.FileResponse(_UI / "catalog.js")

    async def review_javascript(_: web.Request) -> web.FileResponse:
        return web.FileResponse(_UI / "catalog-review.js")

    async def online_catalog_javascript(_: web.Request) -> web.FileResponse:
        return web.FileResponse(_UI / "online-catalog.js")

    async def online_basket_javascript(_: web.Request) -> web.FileResponse:
        return web.FileResponse(_UI / "online-basket.js")

    async def cart_javascript(_: web.Request) -> web.FileResponse:
        return web.FileResponse(_UI / "cart.js")

    async def targets_javascript(_: web.Request) -> web.FileResponse:
        return web.FileResponse(_UI / "targets.js")

    async def plans_javascript(_: web.Request) -> web.FileResponse:
        return web.FileResponse(_UI / "plans.js")

    async def receipt_javascript(_: web.Request) -> web.StreamResponse:
        return web.FileResponse(_UI / "receipts.js")

    async def saved_plan(request: web.Request) -> web.Response:
        if not _PREFIX.fullmatch(request.headers.get("X-Ingress-Path", "")):
            raise web.HTTPBadRequest()
        if discovery is None or clock is None:
            raise web.HTTPServiceUnavailable()
        payload = await read_plan(database, discovery.policy, request.match_info["plan_id"], clock.now())
        if payload is None:
            return web.json_response({"error": "План не знайдено або строк його зберігання минув."},
                                     status=404, headers={"Cache-Control": "no-store"})
        return web.json_response(payload, headers={"Cache-Control": "no-store"})

    async def product_response(payload: dict, *, from_search: bool = False) -> web.Response:
        if photos is not None:
            await photos.decorate(payload, from_search=from_search)
        else:
            for offer in payload.get("offers", ()):
                offer.pop("_has_photo", None)
        return web.json_response(payload)

    def check_product_ingress(request: web.Request) -> None:
        if not _PREFIX.fullmatch(request.headers.get("X-Ingress-Path", "")):
            raise web.HTTPBadRequest()
        if database.state != "ok":
            raise web.HTTPServiceUnavailable()

    async def products(request: web.Request) -> web.Response:
        check_product_ingress(request)
        if discovery is None or clock is None:
            raise web.HTTPServiceUnavailable()
        try:
            return await product_response(await read_catalog(database, discovery, clock, request.query))
        except InvalidSettings as exc:
            if exc.status == 409:
                raise web.HTTPConflict(text="Вибрані магазини або фільтри змінилися. Оновіть список товарів.") from None
            raise web.HTTPBadRequest(text="Некоректний фільтр або продовження списку товарів.") from None

    async def json_object(request: web.Request, message: str, *, loads=json.loads) -> dict:
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            payload = await request.json(loads=loads)
        except (ValueError, RecursionError, LookupError, InvalidOperation):
            raise web.HTTPBadRequest(text=message) from None
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text=message)
        return payload

    async def recipe_json(request: web.Request, *, loads=json.loads) -> dict:
        return await json_object(request, "Некоректний запит рецепта", loads=loads)

    async def products_search(request: web.Request, *, refresh: bool = False) -> web.Response:
        check_product_ingress(request)
        if product_search is None:
            raise web.HTTPServiceUnavailable()
        owner = None
        if "X-Remote-User-Id" in request.headers or "X-Price-Radar-Personal" in request.headers:
            if catalog_access is None:
                raise web.HTTPForbidden()
            owner = await catalog_access.require(request)
        try:
            payload = await json_object(request, "Некоректний пошук товарів", loads=_load_unique_json)
            show_hidden = payload.pop("show_hidden", False)
            if request.query or type(show_hidden) is not bool:
                raise InvalidSettings("invalid_search")
            operation = product_search.refresh if refresh else product_search.search
            return await product_response(await operation(payload, owner=owner, show_hidden=show_hidden), from_search=True)
        except web.HTTPBadRequest:
            return web.json_response({"error": "invalid_search"}, status=400)
        except InvalidSettings as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)

    async def require_products_enabled(current_discovery: Discovery) -> tuple[dict, dict]:
        settings, policy = await database.settings_state()
        values = policy["values"]
        if not current_discovery.policy.resolve(PRODUCTS_ENABLED.key, values, settings)["value"]:
            raise InvalidSettings("products_disabled", status=403)
        return settings, values

    async def product_priorities(request: web.Request) -> web.Response:
        check_product_ingress(request)
        if catalog_access is None:
            raise web.HTTPForbidden()
        owner = await catalog_access.require(request)
        if discovery is None:
            raise web.HTTPServiceUnavailable()
        if request.query:
            raise web.HTTPBadRequest()
        try:
            await require_products_enabled(discovery)
        except InvalidSettings as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)
        # A tab left open across a change of HA login must not write to the next user's profile.
        scope = sha256(f"priorities:{owner}".encode()).hexdigest()
        if request.method == "POST":
            data = await json_object(request, "Некоректні пріоритети", loads=_load_unique_json)
            if data.pop("scope", None) != scope:
                raise web.HTTPForbidden()
            if not await save_priorities(database, owner, data):
                raise web.HTTPBadRequest()
            return web.Response(status=204)
        return web.json_response({"scope": scope, **await read_priorities(database, owner)})

    async def registry_admin(request: web.Request) -> web.Response:
        check_product_ingress(request)
        if catalog_access is None:
            raise web.HTTPForbidden()
        owner = await catalog_access.require(request, admin=True)
        if clock is None or database.state != "ok":
            raise web.HTTPServiceUnavailable()
        operation = request.path.rsplit("/", 1)[1]
        status = 200
        try:
            if operation == "version":
                versions = request.query.getall("version", [])
                if len(request.query) != 1 or len(versions) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}", versions[0]):
                    raise web.HTTPBadRequest()
                version = int(versions[0])
                if version >= 2**63:
                    raise web.HTTPBadRequest()
                result = await registry_version(database, version)
            elif request.query:
                raise web.HTTPBadRequest()
            elif request.method == "POST":
                data = await json_object(request, "Некоректний запит реєстру",
                                         loads=partial(_load_unique_json, parse_float=Decimal))
                command = save_registry_draft if operation == "registry" else _REGISTRY_WRITES[operation]
                result = await command(database, data, owner, clock.now())
                if operation == "check" and not result["passed"]:
                    status = 422
            else:
                read = registry_draft if operation == "registry" else _REGISTRY_READS[operation]
                result = await read(database)
        except InvalidSettings as exc:
            result = {"error": str(exc)}
            if exc.field is not None:
                result["field"] = exc.field
            status = exc.status
        return web.json_response(result, status=status, headers={"Cache-Control": "no-store"})


    async def catalog_admin(request: web.Request) -> web.Response:
        check_product_ingress(request)
        if catalog_access is None:
            raise web.HTTPForbidden()
        if discovery is None or clock is None:
            raise web.HTTPServiceUnavailable()
        if request.path == f"{_CATALOG_PATH}/coverage":
            await catalog_access.require(request, admin=True)
            if len(request.query) != 1 or request.query.get("days") not in ("7", "30"):
                raise web.HTTPBadRequest()
            result = await coverage(database, clock.now(), int(request.query["days"]))
            return web.json_response(result, dumps=partial(json.dumps, default=lambda value: value.isoformat()),
                                     headers={"Cache-Control": "no-store"})
        if request.query:
            raise web.HTTPBadRequest()
        data = (await json_object(request, "Некоректний запит каталогу", loads=_load_unique_json)
                if request.method == "POST" else None)
        await catalog_access.require(request, admin=True)
        operation = request.path.rsplit("/", 1)[1]
        try:
            if operation == "scope":
                result = await preview_scope(database, discovery, data)
            elif operation == "storage":
                result = await storage_settings(database, clock, data)
            elif operation == "reset":
                if data is None:
                    policy = await discovery.effective_settings(include_admin=True)
                    result = {"revision": policy["revision"], **policy["reset"]}
                else:
                    if data.keys() != {"revision", "confirm_retention"}:
                        raise web.HTTPBadRequest()
                    updated, _, _ = await discovery.update({"policy": {
                        "schema_version": SCHEMA_VERSION, "revision": data["revision"], "values": {}, "reset": True,
                        "confirm_retention": data["confirm_retention"],
                    }}, is_admin=True)
                    policy = updated["policy"]
                    result = {"revision": policy["revision"], **policy["reset"]}
            else:
                if data is None:
                    policy = await discovery.effective_settings(include_admin=True)
                else:
                    updated, _, _ = await discovery.update({"policy": scope_patch(data)}, is_admin=True)
                    policy = updated["policy"]
                result = {"revision": policy["revision"], **{
                    name: policy["global"][key]["value"] for name, key in CATALOG_SETTINGS.items()
                }}
        except InvalidSettings as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def product_cart(request: web.Request) -> web.Response:
        check_product_ingress(request)
        if cart is None:
            raise web.HTTPServiceUnavailable()
        try:
            if request.query:
                raise InvalidSettings("invalid_cart_mutation")
            body = (await json_object(request, "Некоректний запит кошика", loads=_load_unique_json)
                    if request.method == "POST" else None)
            payload, status = await cart.respond(body)
            return web.json_response(payload, status=status)
        except InvalidSettings as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)

    async def product_bookmarks(request: web.Request) -> web.Response:
        check_product_ingress(request)
        if discovery is None or clock is None:
            raise web.HTTPServiceUnavailable()
        try:
            await require_products_enabled(discovery)
            if request.method in ("GET", "HEAD"):
                data = request.query
                if not data:
                    return web.json_response(await saved_products(database, discovery, clock))
            else:
                if request.query:
                    raise InvalidSettings("invalid_product")
                data = await json_object(request, "Некоректний запит обраного товару")
            if len(data) != 1 or "product_key" not in data:
                raise InvalidSettings("invalid_product")
            key = data["product_key"]
            if not isinstance(key, str) or not 1 <= len(key) <= 256 or not key.isprintable():
                raise InvalidSettings("invalid_product")
            chain, _, sku = key.partition(":")
            if chain not in discovery.registry or not sku:
                raise InvalidSettings("invalid_product")
            if request.method == "POST":
                if not await database.save_product_bookmark(key, clock.now()):
                    raise InvalidSettings("invalid_product", status=404)
                saved = True
            elif request.method == "DELETE":
                await database.delete_product_bookmark(key)
                saved = False
            else:
                saved = await database.product_bookmark_saved(key)
            return web.json_response({"saved": saved})
        except InvalidSettings as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)

    async def product_watches(request: web.Request) -> web.Response:
        check_product_ingress(request)
        if discovery is None or watchlist is None:
            raise web.HTTPServiceUnavailable()

        try:
            await require_products_enabled(discovery)
            if request.query:
                raise InvalidSettings("invalid_watch")
            if request.method in ("GET", "HEAD"):
                return web.json_response(await watchlist.read_panel())
            data = await json_object(request, "Некоректний запит стеження", loads=_load_unique_json)
            if (raw_id := request.match_info.get("id")) is None:
                kind = data.get("kind")
                if kind == "product" and data.keys() == {"kind", "product_key"}:
                    _watch_product_key(data["product_key"], discovery)
                elif kind == "need" and data.keys() == {"kind", "query"}:
                    query = data["query"]
                    if not isinstance(query, str) or not 1 <= len(query) <= 150 or not query.isprintable():
                        raise InvalidSettings("invalid_watch")
                else:
                    raise InvalidSettings("invalid_watch")
                watch = await watchlist.add(data)
                return web.json_response({"id": watch["id"]})

            if not re.fullmatch(r"[0-9]{1,19}", raw_id) or not 0 < (watch_id := int(raw_id)) < 2**63:
                raise InvalidSettings("invalid_watch_id")
            if request.method == "DELETE":
                if data:
                    raise InvalidSettings("invalid_watch")
                await watchlist.dismiss(watch_id)
            else:
                if data.keys() != {"product_key"}:
                    raise InvalidSettings("invalid_product_key")
                await watchlist.reject(watch_id, _watch_product_key(data["product_key"], discovery))
            return web.Response(status=204)
        except InvalidSettings as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)

    def product_scope(data, registry, extra: set[str]) -> tuple[str, str, str]:
        required = {"chain", "store_id", "product_key"} | extra
        if len(data) != len(required) or data.keys() != required or any(
            not isinstance(value, str) or not 1 <= len(value) <= 256 or not value.isprintable()
            for value in data.values()
        ):
            raise InvalidSettings("invalid_product")
        chain, store_id, key = data["chain"], data["store_id"], data["product_key"]
        if chain not in registry or not key.startswith(f"{chain}:"):
            raise InvalidSettings("invalid_product")
        return chain, store_id, key

    async def selected_product_stores(current_discovery: Discovery) -> list[Store]:
        await require_products_enabled(current_discovery)
        return await current_discovery.selected_stores(refresh=False)

    def product_source(stores: Sequence[Store], chain: str, store_id: str) -> Store:
        source = next((store for store in stores if (store.chain, store.store_id) == (chain, store_id)), None)
        if source is None:
            raise InvalidSettings("selection_changed", status=409)
        return source

    async def product_detail_data(request: web.Request) -> web.StreamResponse:
        check_product_ingress(request)
        compare = request.method == "POST"
        if discovery is None or clock is None or (compare and matching is None):
            raise web.HTTPServiceUnavailable()
        try:
            data = await json_object(request, "Некоректний запит деталей товару") if compare else request.query
            chain, store_id, key = product_scope(data, discovery.registry, set() if compare else {"days"})
            if not compare and data["days"] not in {"14", "30", "90", "all"}:
                raise InvalidSettings("invalid_period")
            before = await selected_product_stores(discovery)
            source = product_source(before, chain, store_id)
            identity = await database.product_identity(key)
            if identity is None or identity[0] != chain:
                raise InvalidSettings("invalid_product", status=404)
            if compare:
                result = await compare_panel_product(matching, clock, before, source, key)
                if before != await selected_product_stores(discovery):
                    raise InvalidSettings("selection_changed", status=409)
                return web.json_response(result)
            if source not in await selected_product_stores(discovery):
                raise InvalidSettings("selection_changed", status=409)
            days = parse_history_days(data["days"])
            return await panel_product_history(request, database, discovery, clock, source, key, days,
                                               reference_session=reference_session)
        except InvalidSettings as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)

    async def product_enrichment(request: web.Request, *, photo: bool = False) -> web.Response:
        check_product_ingress(request)
        if discovery is None or enrichment is None:
            raise web.HTTPNotFound()
        try:
            await require_products_enabled(discovery)
            chain, store_id, key = product_scope(request.query, discovery.registry, {"card_version"})
            content = await enrichment.read_card(chain, store_id, key, request.query["card_version"], photo=photo,
                                                 reference_session=reference_session)
        except InvalidSettings as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)
        if content is None:
            raise web.HTTPNotFound()
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if isinstance(content, bytes):
            return web.Response(body=content, content_type="image/jpeg", headers=headers)
        return web.json_response(content, headers=headers)

    async def product_reviews(request: web.Request) -> web.Response:
        check_product_ingress(request)
        if discovery is None or clock is None or listex is None:
            raise web.HTTPServiceUnavailable()
        headers = {"Cache-Control": "no-store"}
        try:
            if request.query:
                raise InvalidSettings("invalid_product")
            data = await json_object(request, "Некоректний запит оцінки товару", loads=_load_unique_json)
            extra = {"group_key"} | ({"search_token"} if "search_token" in data else set())
            chain, store_id, key = product_scope(data, discovery.registry, extra)
            group, token = review_variant(data)

            before = await selected_product_stores(discovery)
            source = product_source(before, chain, store_id)
            gtin = await verified_review_gtin(database, clock, product_search, store_locations(discovery, before),
                                              source, key, group, token)
            aggregate = await listex.lookup(gtin)
            observed_at = clock.now()
            after = await selected_product_stores(discovery)
            if source not in after:
                raise InvalidSettings("selection_changed", status=409)
            current = await verified_review_gtin(database, clock, product_search, store_locations(discovery, after),
                                                 source, key, group, token)
            if current != gtin:
                raise InvalidSettings("invalid_product", status=404)
            review = None if aggregate is None else json_fields({
                "source": "Listex", "mean": aggregate.mean, "count": aggregate.count, "observed_at": observed_at,
            })
            return web.json_response({"review": review}, headers=headers)
        except web.HTTPBadRequest:
            return web.json_response({"error": "invalid_product"}, status=400, headers=headers)
        except InvalidSettings as exc:
            return web.json_response({"error": str(exc)}, status=exc.status, headers=headers)
        except ListexUnavailable:
            return web.json_response({"error": "reviews_unavailable"}, status=503, headers=headers)

    async def product_photo(request: web.Request) -> web.Response:
        check_product_ingress(request)
        if photos is None:
            raise web.HTTPNotFound()
        fetch = request.method == "POST"
        if fetch and await json_object(request, "Некоректний запит фото"):
            raise web.HTTPBadRequest(text="Некоректний запит фото")
        body = await photos.read(request.match_info["token"], fetch=fetch)
        if body is None:
            raise web.HTTPNotFound()
        return web.Response(body=body, content_type="image/jpeg", headers={"X-Content-Type-Options": "nosniff"})

    def library():
        if recipe_search is None:
            raise web.HTTPForbidden(text="Імпорт рецептів недоступний")
        return recipe_search.library

    def library_error(error: RecipeLibraryError) -> web.Response:
        return web.json_response({"message": str(error), **error.details}, status=error.status)

    async def recipes(_: web.Request) -> web.Response:
        try:
            generation = recipe_search.require_enabled() if recipe_search is not None else None
            rows = await (database.list_recipes() if recipe_search is None else library().list())
            if recipe_search is not None:
                recipe_search.require_enabled(generation)
            return web.json_response(rows)
        except RecipeSearchDisabled:
            return library_error(RecipeLibraryError(403, "Рецепти вимкнено"))
        except RecipeLibraryError as exc:
            return library_error(exc)

    async def suggestions(request: web.Request) -> web.Response:
        if recipe_suggestions is None:
            return web.json_response({"message": "Поради щодо рецептів недоступні."}, status=503)
        return await recipe_suggestions.get(request, panel=True)

    async def calculate_recipes(request: web.Request) -> web.Response:
        calculator = request.app.get(RECIPE_CALCULATOR)
        if recipe_search is None or calculator is None:
            return library_error(RecipeLibraryError(403, "Калькуляція рецептів недоступна"))
        try:
            generation = recipe_search.require_enabled()
            data = await recipe_json(request, loads=lambda value: json.loads(value, parse_float=Decimal))

            async def calculate():
                if request.match_info.route.name == "recipe-menu-preview":
                    return await calculator.preview_menu(data, generation)
                return (await calculator.calculate(data, generation)).payload

            return web.json_response(await recipe_search.while_enabled(calculate, generation))
        except RecipeSearchDisabled:
            return library_error(RecipeLibraryError(403, "Рецепти вимкнено"))
        except RecipeLibraryError as exc:
            return library_error(exc)

    async def recipe_extra_servings(request: web.Request) -> web.Response:
        calculator = request.app.get(RECIPE_CALCULATOR)
        if recipe_search is None or calculator is None:
            return library_error(RecipeLibraryError(403, "Калькуляція рецептів недоступна"))
        try:
            generation = recipe_search.require_enabled()
            data = await recipe_json(request)
            result = await recipe_search.while_enabled(lambda: calculator.extra_servings(data, generation), generation)
            return web.json_response(result)
        except RecipeSearchDisabled:
            return library_error(RecipeLibraryError(403, "Рецепти вимкнено"))
        except RecipeLibraryError as exc:
            return library_error(exc)

    async def save_recipe_plan(request: web.Request) -> web.Response:
        calculator = request.app.get(RECIPE_CALCULATOR)
        if calculator is None or recipe_plans is None or cart_api is None:
            return library_error(RecipeLibraryError(403, "Збереження плану рецепта недоступне",
                                                   error="recipes_disabled"))
        try:
            payload = await recipe_plans.save(calculator, await recipe_json(request, loads=_load_unique_json))
            await cart_api.add_plan_states(payload)
            return web.json_response(payload, status=201)
        except RecipeSearchDisabled:
            return library_error(RecipeLibraryError(403, "Рецепти вимкнено", error="recipes_disabled"))
        except RecipeLibraryError as exc:
            return library_error(exc)

    async def prepare_recipe_cart(request: web.Request) -> web.Response:
        if cart_api is None:
            return web.json_response({"error": "unsupported"}, status=501)
        return await cart_api.prepare_plan(SILPO_CHAIN, await recipe_json(request, loads=_load_unique_json),
                                           recipe_only=True)

    async def recipe_command(request: web.Request) -> web.Response:
        if recipe_commands is None or recipe_search is None:
            return library_error(RecipeLibraryError(503, "Запис у списки Home Assistant недоступний"))
        try:
            if request.method in {"GET", "HEAD"}:
                # Результат уже підтвердженої дії можна прочитати й після вимкнення рецептів.
                command_id = request.match_info.get("command_id")
                return web.json_response(recipe_commands.status(command_id) if command_id
                                         else recipe_commands.destinations())
            generation = recipe_search.require_enabled()
            data = await recipe_json(request, loads=_load_unique_json)
            bad_request = RecipeLibraryError(400, "Некоректний запит списку Home Assistant")
            if request.path.endswith("/confirm"):
                preview_id, selected, reconcile = data.get("preview_id"), data.get("selected"), data.get("reconcile", False)
                if (data.keys() - {"preview_id", "selected", "reconcile"} or not isinstance(preview_id, str)
                        or not isinstance(selected, list) or type(reconcile) is not bool):
                    raise bad_request
                return web.json_response(await recipe_commands.confirm(preview_id, selected=selected,
                                                                      reconcile=reconcile), status=201)
            kind = data.get("kind")
            if kind not in ("shopping", "pickup"):
                raise bad_request
            destination = recipe_commands.destinations()[kind]
            optional = []
            if kind == "shopping":
                chain, version = data.get("chain"), data.get("version")
                if data.keys() - {"kind", "version", "chain"} or chain is not None and not isinstance(chain, str):
                    raise bad_request
                calculator = request.app.get(RECIPE_CALCULATOR)
                if calculator is None or recipe_policies is None:
                    raise RecipeLibraryError(503, "Калькуляція рецептів недоступна")

                async def load():
                    recipe_search.require_enabled(generation)
                    return await calculator.require_shopping(version, chain)

                calculation = await load()
                view = calculation.payload["combined"] if chain is None else calculation.payload["by_chain"][chain]
                rows, optional = shopping_rows(view, recipe_policies.current)
            else:
                plan = data.get("plan_id")
                if data.keys() != {"kind", "plan_id"} or not isinstance(plan, str) or len(plan) != 36:
                    raise bad_request
                try:
                    plan_id = UUID(plan)
                except ValueError:
                    raise bad_request from None
                if recipe_plans is None:
                    raise RecipeLibraryError(503, "Збережені плани недоступні")

                async def load():
                    recipe_search.require_enabled(generation)
                    return await recipe_plans.require_pickup(plan_id)

                rows = pickup_rows(await load())
            if not rows:
                raise RecipeLibraryError(409, "Немає рядків для додавання до списку")

            async def revalidate() -> None:
                await load()

            result = recipe_commands.preview(kind, rows, revalidate=revalidate, destination=destination)
            return web.json_response({**result, "optional": optional})
        except RecipeSearchDisabled:
            return library_error(RecipeLibraryError(403, "Рецепти вимкнено", error="recipes_disabled"))
        except RecipeLibraryError as exc:
            return library_error(exc)
        except RecipeCommandError as exc:
            return web.json_response(exc.details, status=exc.status)
        except CartRejected as exc:
            return web.json_response(exc.payload, status=exc.status)

    async def recipe_pantry(request: web.Request) -> web.Response:
        if recipe_search is None or recipe_policies is None:
            return library_error(RecipeLibraryError(403, "Комора недоступна"))
        try:
            generation = recipe_search.require_enabled()
            policy = recipe_policies.current

            def check_enabled() -> None:
                recipe_search.require_enabled(generation)
                if not recipe_policies.current.pantry_enabled:
                    raise RecipeLibraryError(403, "Комору вимкнено")
                if recipe_policies.current is not policy:
                    raise RecipeLibraryError(409, "Налаштування рецептів змінилися. Перевірте запас ще раз")

            check_enabled()
            today = panel_clock.today() if policy.pantry_lots_enabled else None
            if request.method in {"GET", "HEAD"}:
                result = await pantry.view(today=today, reminder_days=policy.pantry_reminder_days)
                check_enabled()
            else:
                data = await recipe_json(request)
                check_enabled()
                result = await pantry.adjust(data, check_enabled, confirm=request.path.endswith("/confirm"),
                                             today=today, reminder_days=policy.pantry_reminder_days)
            return web.json_response(result)
        except RecipeSearchDisabled:
            return library_error(RecipeLibraryError(403, "Рецепти вимкнено"))
        except RecipeLibraryError as exc:
            return library_error(exc)

    async def preview_recipe(request: web.Request) -> web.Response:
        try:
            return web.json_response(await library().preview(await recipe_json(request)))
        except RecipeLibraryError as exc:
            return library_error(exc)

    async def confirm_recipe(request: web.Request) -> web.Response:
        try:
            status, recipe = await library().confirm(await recipe_json(request))
            return web.json_response(recipe, status=status)
        except RecipeLibraryError as exc:
            return library_error(exc)

    async def recipe_details(request: web.Request) -> web.Response:
        try:
            return web.json_response(await library().get(request.match_info["id"]))
        except RecipeLibraryError as exc:
            return library_error(exc)

    async def change_ingredient_query(request: web.Request) -> web.Response:
        try:
            recipe = await library().change_query(request.match_info["id"], request.match_info["ingredient_id"],
                                                  await recipe_json(request))
            return web.json_response(recipe)
        except RecipeLibraryError as exc:
            return library_error(exc)

    async def ingredient_alternatives(request: web.Request) -> web.Response:
        if recipe_search is None or matching is None or discovery is None or clock is None:
            raise web.HTTPForbidden(text="Пошук товарів для рецептів недоступний")

        def unavailable(status: str, message: str) -> dict:
            return {"status": status, "offers": [], "chains": [], "message": message}

        async def collect() -> dict:
            query = await library().ingredient_query(recipe_id, ingredient_id, data)
            if query is None:
                return unavailable("complete", "Спочатку виберіть товарний відповідник")
            policy = recipe_policies.current if recipe_policies is not None else None
            chains = policy.chains if policy is not None else None
            revision = (recipe_id, ingredient_id, data["revision"], data["memory_revision"], chains)
            snapshot = await prepare_plan_inputs((), PlanCriteria(), database=database, discovery=discovery,
                                                 matching=matching, clock=clock, recipes=(RecipeNeed(ingredient_id, query),),
                                                 recipe_chains=chains, recipe_revision=revision)
            await library().ingredient_query(recipe_id, ingredient_id, data)
            if snapshot.status == "error":
                return unavailable("error", "Не вдалося перевірити ціни чи наявність у магазинах")
            if snapshot.status == "incomplete" or (snapshot.valid_until is not None
                    and not await snapshot.is_current(database, clock, revision=revision)):
                return unavailable("incomplete", "Не вдалося завершити перевірку. Спробуйте ще раз")
            if recipe_policies is not None and recipe_policies.current is not policy:
                return unavailable("incomplete", "Налаштування рецептів змінилися. Перевірте варіанти ще раз")
            if not snapshot.rows:
                return unavailable("complete", "Немає вибраних магазинів для перевірки")
            reasons = set().union(*(row.reasons for row in snapshot.rows))
            message = ("Наявність частини товарів або умови видачі не підтверджені"
                       if reasons & {"unknown_stock", "pickup_unknown"} else
                       "Для частини товарів немає актуальної ціни" if reasons & {"stale", "no_price"} else None)
            offers = [{"product_key": candidate.offer.product_key, "title": candidate.offer.title,
                       "store_name": row.store.name, "price": float(candidate.price)}
                      for row in snapshot.rows for candidate in row.candidates if candidate.purchasable]
            return {"status": "complete", "offers": offers,
                    "chains": list(dict.fromkeys(row.store.chain for row in snapshot.rows)),
                    "message": message or (None if offers else "Доступних відповідних товарів не знайдено")}

        try:
            generation = recipe_search.require_enabled()
            recipe_id, ingredient_id = request.match_info["id"], request.match_info["ingredient_id"]
            data = await recipe_json(request)
            return web.json_response(await recipe_search.while_enabled(collect, generation))
        except RecipeLibraryError as exc:
            return library_error(exc)
        except RecipeSearchDisabled:
            raise web.HTTPForbidden(text="Рецепти вимкнено") from None

    async def delete_recipe(request: web.Request) -> web.Response:
        try:
            await library().delete(request.match_info["id"], await recipe_json(request))
            return web.Response(status=204)
        except RecipeLibraryError as exc:
            return library_error(exc)

    async def recipe_photo(request: web.Request) -> web.Response:
        try:
            if "id" in request.match_info:
                url = (await library().get(request.match_info["id"]))["photo_url"]
            else:
                url = library().preview_photo(request.match_info["preview_id"], request.match_info["dish_key"])
            if url is None:
                raise RecipeLibraryError(404, "Фото джерела недоступне")
        except RecipeLibraryError as exc:
            return library_error(exc)
        return web.Response(status=303, headers={"Location": url, "Referrer-Policy": "no-referrer"})

    async def configure_recipes(request: web.Request) -> web.Response:
        if recipe_policies is None or discovery is None:
            raise web.HTTPNotFound()
        if request.method == "POST":
            if request.content_type != "application/json":
                raise web.HTTPUnsupportedMediaType()
            try:
                body = await request.json()
            except (ValueError, RecursionError, LookupError):
                return web.json_response({"error": "invalid_json"}, status=400)
            try:
                await discovery.update(recipe_policies.patch(body))
            except InvalidSettings as exc:
                error = {"error": str(exc)}
                if exc.field is not None:
                    error["field"] = exc.field
                return web.json_response(error, status=exc.status)
        return web.json_response(recipe_policies.response(*await database.settings_state()))

    async def recipe_sources(_: web.Request) -> web.Response:
        return web.json_response(recipe_search.catalog() if recipe_search is not None else {
            "enabled": True, "sources": [],
        })

    async def search_recipes(request: web.Request) -> web.Response:
        if recipe_search is None:
            raise web.HTTPForbidden(text="Пошук рецептів недоступний")
        # Не приймаємо простий міжсайтовий POST із HTML-форми; міжсайтовий JSON потребує CORS.
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            payload = await request.json()
        except (ValueError, RecursionError, LookupError):
            raise web.HTTPBadRequest(text="Некоректний запит пошуку") from None
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="Некоректний запит пошуку")
        try:
            sources = await recipe_search.search(payload.get("query"), payload.get("sources"))
        except RecipeSearchDisabled:
            raise web.HTTPForbidden(text="Рецепти вимкнено") from None
        except RecipeSearchInputError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
        return web.json_response({"sources": sources})

    async def cancel_sitemap(request: web.Request) -> web.Response:
        if recipe_search is None:
            raise web.HTTPForbidden(text="Пошук рецептів недоступний")
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            payload = await request.json()
        except (ValueError, RecursionError, LookupError):
            raise web.HTTPBadRequest(text="Некоректний запит скасування") from None
        if (not isinstance(payload, dict) or not isinstance(host := payload.get("source"), str)
                or not isinstance(job_id := payload.get("job_id"), str)):
            raise web.HTTPBadRequest(text="Виберіть оновлення для скасування")
        try:
            return web.json_response({"cancelled": await recipe_search.cancel_sitemap(host, job_id)})
        except RecipeSearchDisabled:
            raise web.HTTPForbidden(text="Рецепти вимкнено") from None

    async def compare_recipe_sku(request: web.Request) -> web.Response:
        def check_enabled() -> int | None:
            try:
                if recipe_search is not None:
                    return recipe_search.require_enabled()
                if not recipe_settings().enabled:
                    raise RecipeSearchDisabled
            except RecipeSearchDisabled:
                raise web.HTTPForbidden(text="Рецепти вимкнено") from None
            return None

        if matching is None:
            raise web.HTTPForbidden(text="Рецепти вимкнено")
        generation = check_enabled()
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            data = await request.json()
        except (ValueError, RecursionError, LookupError):
            raise web.HTTPBadRequest(text="Некоректний запит порівняння") from None
        if not isinstance(data, dict):
            raise web.HTTPBadRequest(text="Некоректний запит порівняння")
        key, query, chains = data.get("product_key"), data.get("query"), data.get("chains")
        if (not isinstance(key, str) or not _SKU.fullmatch(key) or not isinstance(query, str)
                or not 1 <= len(query := query.strip()) <= 150 or not query.isprintable()
                or (chains is not None and (not isinstance(chains, list) or len(chains) > 16
                    or any(not isinstance(chain, str) or not re.fullmatch(r"[a-z]{1,24}", chain) for chain in chains)))):
            raise web.HTTPBadRequest(text="Некоректний товар, складник або мережа")
        policy = recipe_policies.current if recipe_policies is not None else None
        if policy is not None and policy.chains is not None:
            chains = policy.chains if chains is None else policy.chains_for(chains)

        async def compare() -> dict:
            result = await matching.compare(query="", key=key, need=NeedQuery(query), chains=chains)
            if result is None:
                raise web.HTTPNotFound(text="Відповідний товар не знайдено")
            offers, errors = result
            personal = await database.personal_offers(tuple(offer.product_key for offer in offers), for_recipe=True)
            if recipe_policies is not None and recipe_policies.current is not policy:
                raise web.HTTPConflict(text="Налаштування рецептів змінилися. Перевірте варіанти ще раз")
            payload = []
            for offer in offers:
                row = offer_payload(offer)
                personalize_payload(row, personal)
                payload.append(row)
            return {"offers": payload, "errors": errors}

        try:
            if recipe_search is not None:
                result = await recipe_search.while_enabled(compare, generation)
            else:
                result = await compare()
                check_enabled()
            return web.json_response(result)
        except RecipeSearchDisabled:
            raise web.HTTPForbidden(text="Рецепти вимкнено") from None

    async def prevent_data_caching(request: web.Request, response: web.StreamResponse) -> None:
        if request.path == _CATALOG_QUERY_PATH:
            response.headers["Cache-Control"] = "private, no-store"
        elif request.path.startswith("/api/") or _is_product_path(request.path) or _is_recipe_path(request.path):
            response.headers["Cache-Control"] = "no-store"

    async def accounts(_: web.Request) -> web.Response:
        rows = await store.list()
        for row in rows:
            row["login_supported"] = manager.supports(row["chain"])
        return web.json_response(rows, headers={"Cache-Control": "no-store"})

    async def logout(request: web.Request) -> web.Response:
        chain = request.match_info["chain"]
        if chain not in CHAINS:
            raise web.HTTPNotFound()
        try:
            return web.json_response(await manager.logout(chain))
        except LoginBusy:
            raise web.HTTPConflict() from None

    async def inputs(socket: web.WebSocketResponse):
        async for message in socket:
            if message.type != WSMsgType.TEXT:
                continue
            try:
                events = json.loads(message.data)
            except (ValueError, RecursionError):
                continue
            if (isinstance(events, list) and 0 < len(events) <= 32 and
                    all(isinstance(event, dict) and isinstance(event.get("type"), str) and
                        event["type"] in _INPUT_TYPES for event in events)):
                yield events

    async def login(request: web.Request) -> web.WebSocketResponse:
        chain = request.match_info["chain"]
        if chain not in CHAINS:
            raise web.HTTPNotFound()
        if not manager.supports(chain):
            raise web.HTTPNotImplemented()
        socket = web.WebSocketResponse(autoclose=False, max_msg_size=16384)
        try:
            async with manager.session(chain) as session:
                if chain == SILPO_CHAIN and await store.state(chain) in ("connected", "error"):
                    raise web.HTTPConflict(text="Спершу вийдіть з поточного акаунта.")
                await socket.prepare(request)
                sockets.add(socket)
                try:
                    result = await session.run(socket.send_bytes, inputs(socket))
                    if isinstance(result, LoginResult):
                        await manager.complete(chain, result)
                        status = "connected"
                    else:
                        status = result
                except LoginNeedsLogout:
                    status = "logout_first"
                except Exception as exc:
                    # Винятки браузера або потоку входу можуть містити секрети й введені дані.
                    _LOGGER.warning("Сесія входу %s перервалась (%s).", chain, type(exc).__name__)
                    status = "error"
            if status != "closed" and not socket.closed:
                try:
                    await socket.send_json({"status": status})
                except ConnectionError:
                    pass
            await socket.close()
            return socket
        except LoginBusy:
            raise web.HTTPConflict() from None
        finally:
            sockets.discard(socket)

    async def shutdown(_: web.Application) -> None:
        await asyncio.gather(*(socket.close() for socket in sockets))

    app = web.Application(middlewares=[ingress_only])
    if all(dep is not None for dep in (recipe_search, recipe_policies, discovery, matching, clock)):
        app[RECIPE_CALCULATOR] = RecipeCalculator(database=database, discovery=discovery, matching=matching,
                                                 clock=clock, search=recipe_search, policies=recipe_policies, pantry=pantry)
    app.on_response_prepare.append(prevent_data_caching)
    app.on_shutdown.append(shutdown)
    app.add_routes([
        *food_routes(database, catalog_access, clock, loads=_load_unique_json, check_ingress=check_product_ingress),
        *review_routes(Runs(database, discovery.policy, clock) if discovery is not None and clock is not None else None,
                       catalog_access, loads=_load_unique_json, check_ingress=check_product_ingress),
        web.get("/", index),
        web.get("/panel.js", javascript),
        web.get("/packages.js", package_javascript),
        web.get("/products.js", products_javascript),
        web.get("/product-priorities.js", priorities_javascript),
        web.get("/cart.js", cart_javascript),
        web.get("/targets.js", targets_javascript),
        web.get("/plans.js", plans_javascript),
        web.get("/receipts.js", receipt_javascript),
        web.get("/catalog.js", catalog_javascript),
        web.get("/catalog-review.js", review_javascript),
        web.get("/online-catalog.js", online_catalog_javascript),
        web.get("/online-basket.js", online_basket_javascript),
        web.get("/api/plans/{plan_id}", saved_plan),
        web.get(_PRODUCTS_PATH, products),
        web.post(_SEARCH_PATH, products_search),
        web.post(_SEARCH_REFRESH_PATH, partial(products_search, refresh=True)),
        web.get(f"{_PRODUCTS_PATH}/history", product_detail_data),
        web.post(f"{_PRODUCTS_PATH}/compare", product_detail_data),
        web.post(f"{_PRODUCTS_PATH}/reviews", product_reviews),
        web.get(f"{_PRODUCTS_PATH}/enrichment", product_enrichment),
        web.get(f"{_PRODUCTS_PATH}/enrichment/photo", partial(product_enrichment, photo=True)),
        web.get(f"{_PRODUCTS_PATH}/bookmarks", product_bookmarks),
        web.post(f"{_PRODUCTS_PATH}/bookmarks", product_bookmarks),
        web.delete(f"{_PRODUCTS_PATH}/bookmarks", product_bookmarks),
        web.get(_PRIORITIES_PATH, product_priorities),
        web.post(_PRIORITIES_PATH, product_priorities),
        web.get(_REGISTRY_PATH, registry_admin),
        web.post(_REGISTRY_PATH, registry_admin),
        web.get(f"{_REGISTRY_PATH}/version", registry_admin),
        *(web.get(f"{_REGISTRY_PATH}/{name}", registry_admin) for name in _REGISTRY_READS),
        *(web.post(f"{_REGISTRY_PATH}/{name}", registry_admin) for name in _REGISTRY_WRITES),
        web.get(f"{_CATALOG_PATH}/settings", catalog_admin),
        web.post(f"{_CATALOG_PATH}/settings", catalog_admin),
        web.post(f"{_CATALOG_PATH}/scope", catalog_admin),
        web.get(f"{_CATALOG_PATH}/reset", catalog_admin),
        web.post(f"{_CATALOG_PATH}/reset", catalog_admin),
        web.get(f"{_CATALOG_PATH}/coverage", catalog_admin),
        web.get(f"{_CATALOG_PATH}/storage", catalog_admin),
        web.post(f"{_CATALOG_PATH}/storage", catalog_admin),
        web.get(f"{_PRODUCTS_PATH}/cart", product_cart),
        web.post(f"{_PRODUCTS_PATH}/cart", product_cart),
        web.get(_WATCHES_PATH, product_watches),
        web.post(_WATCHES_PATH, product_watches),
        web.delete(f"{_WATCHES_PATH}/{{id}}", product_watches),
        web.post(f"{_WATCHES_PATH}/{{id}}/reject", product_watches),
        web.get(f"{_PRODUCTS_PATH}/photo/{{token}}", product_photo, allow_head=False),
        web.post(f"{_PRODUCTS_PATH}/photo/{{token}}", product_photo),
        web.get(_RECIPES_PATH, recipes),
        web.get(f"{_RECIPES_PATH}/settings", configure_recipes),
        web.post(f"{_RECIPES_PATH}/settings", configure_recipes),
        web.get(f"{_RECIPES_PATH}/sources", recipe_sources),
        web.get(f"{_RECIPES_PATH}/suggestions", suggestions),
        web.post(f"{_RECIPES_PATH}/search", search_recipes),
        web.post(f"{_RECIPES_PATH}/sitemap/cancel", cancel_sitemap),
        web.post(f"{_RECIPES_PATH}/compare", compare_recipe_sku),
        web.post(f"{_RECIPES_PATH}/calculate", calculate_recipes),
        web.post(f"{_RECIPES_PATH}/extra-servings", recipe_extra_servings),
        web.post(f"{_RECIPES_PATH}/menu-preview", calculate_recipes, name="recipe-menu-preview"),
        web.post(f"{_RECIPES_PATH}/plan", save_recipe_plan),
        web.post(f"{_RECIPES_PATH}/cart/prepare", prepare_recipe_cart),
        web.get(f"{_RECIPES_PATH}/commands", recipe_command),
        web.post(f"{_RECIPES_PATH}/commands/preview", recipe_command),
        web.post(f"{_RECIPES_PATH}/commands/confirm", recipe_command),
        web.get(f"{_RECIPES_PATH}/commands/{{command_id}}", recipe_command),
        web.get(f"{_RECIPES_PATH}/pantry", recipe_pantry),
        web.post(f"{_RECIPES_PATH}/pantry/preview", recipe_pantry),
        web.post(f"{_RECIPES_PATH}/pantry/confirm", recipe_pantry),
        web.post(f"{_RECIPES_PATH}/import", preview_recipe),
        web.post(f"{_RECIPES_PATH}/import/confirm", confirm_recipe),
        web.get(f"{_RECIPES_PATH}/import/{{preview_id}}/{{dish_key}}/photo", recipe_photo, allow_head=False),
        web.get(f"{_RECIPES_PATH}/{{id}}", recipe_details),
        web.post(f"{_RECIPES_PATH}/{{id}}/ingredients/{{ingredient_id}}/correspondence", change_ingredient_query),
        web.post(f"{_RECIPES_PATH}/{{id}}/ingredients/{{ingredient_id}}/alternatives", ingredient_alternatives),
        web.post(f"{_RECIPES_PATH}/{{id}}/delete", delete_recipe),
        web.get(f"{_RECIPES_PATH}/{{id}}/photo", recipe_photo, allow_head=False),
        web.get("/api/accounts", accounts),
        web.delete("/api/accounts/{chain}", logout),
        web.get("/api/accounts/{chain}/login", login, allow_head=False),
    ])
    async def bootstrap_status(request: web.Request) -> web.Response:
        check_product_ingress(request)
        if bootstrap is None or database.schema_version < bootstrap_api.SCHEMA_VERSION:
            status = bootstrap_api.UNAVAILABLE
        else:
            status = bootstrap_api.health_fields(await bootstrap.status())
        return web.json_response(status, headers={"Cache-Control": "no-store"})

    app.router.add_get(f"{_PRODUCTS_PATH}/bootstrap", bootstrap_status)
    add_package_routes(app, database)
    if catalog_access is not None and account_sync is not None and receipt_http is not None:
        add_receipt_routes(
            app, database, panel_clock, receipt_http, account_sync, check_ingress=check_product_ingress,
            read_body=partial(json_object, message="Некоректний запит чека", loads=_load_unique_json),
        )
    if online_service is not None:
        add_online_routes(app, online_service, catalog_access, photos)
    if discovery is not None and clock is not None:
        add_target_routes(app, database, discovery, clock)
        catalog_query_panel.register(
            app, CatalogQueries(database, discovery.policy, clock, registry=discovery.registry), catalog_access,
            check_ingress=check_product_ingress, photos=photos,
        )
        if online_service is not None:
            add_basket_route(app, database, discovery, clock, online_service,
                             check_ingress=check_product_ingress, product_search=product_search)
    return app
