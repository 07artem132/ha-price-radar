"""Єдиний HTTP-клієнт інтеграції для add-on'а."""

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, TypeGuard
from uuid import UUID

from aiohttp import ClientError, ClientSession, ClientTimeout
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from yarl import URL

from .settings import RECIPE_POLICY_FIELDS


class AddonError(Exception):
    """Add-on недоступний або повернув некоректну відповідь."""


class AddonResponseError(AddonError):
    """Add-on відхилив запит."""

    def __init__(self, status: int, *, reason: str = "", field: str = "") -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.reason = reason
        self.field = field


PRICE_TARGET_LIFETIME = timedelta(hours=24)
_TARGET_MONEY = re.compile(r"[0-9]+\.[0-9]{2}")
_ARCHIVE_TIMEOUT = 120  # Сумісність зі старим add-on, який відповідає відразу підсумком.
_ARCHIVE_COUNTS = ("products", "prices", "reference")
_ARCHIVE_JOB_ID = re.compile(r"[0-9a-f]{32}")
_ARCHIVE_PHASES = {"starting", "writing", "publishing", "validating", "products", "prices", "reference",
                   "paused_for_scan"}
_ARCHIVE_EXPORT_NAME = re.compile(r"price-radar-[0-9]{8}-[0-9]{6}(?:-(?:[2-9]|[1-9][0-9]+))?\.jsonl\.gz")


def valid_archive_filename(name: object) -> TypeGuard[str]:
    if not isinstance(name, str) or not name.endswith((".jsonl.gz", ".csv")):
        return False
    if any(char in "/\\:" or ord(char) < 32 or ord(char) == 127 for char in name):
        return False
    try:
        return len(name.encode("utf-8")) <= 255
    except UnicodeError:
        return False


def valid_archive_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _ARCHIVE_JOB_ID.fullmatch(value) is not None


def safe_archive_text(value: object) -> bool:
    # У контракті лише короткий текст причин, без шляхів, розмітки чи traceback.
    return (isinstance(value, str) and 0 < len(value) <= 200 and value.isprintable()
            and bool(value.strip()) and not any(char in value for char in "/\\:<>"))


def _archive_counts(data: Any, keys: tuple[str, ...]) -> dict[str, int]:
    if not isinstance(data, dict) or any(type(data.get(key)) is not int or data[key] < 0 for key in keys):
        raise AddonError("invalid_archive_response")
    return {key: data[key] for key in keys}


def _archive_result(action: str, data: Any) -> dict:
    if action == "export":
        counts = _archive_counts(data, _ARCHIVE_COUNTS)
        name = data.get("file")
        if not valid_archive_filename(name) or not _ARCHIVE_EXPORT_NAME.fullmatch(name):
            raise AddonError("invalid_archive_response")
        return {"file": name, **counts}
    counts = _archive_counts(data, (*_ARCHIVE_COUNTS, "skipped"))
    kind, errors = data.get("kind"), data.get("errors")
    if kind not in ("archive", "reference") or not isinstance(errors, list) or len(errors) > 20:
        raise AddonError("invalid_archive_response")
    for error in errors:
        if (not isinstance(error, dict) or type(error.get("line")) is not int or error["line"] < 1
                or not safe_archive_text(error.get("reason"))):
            raise AddonError("invalid_archive_response")
    return {"kind": kind, **counts,
            "errors": [{"line": error["line"], "reason": error["reason"]} for error in errors]}


def _archive_operation(data: Any) -> dict:
    if not isinstance(data, dict) or not valid_archive_id(data.get("id")):
        raise AddonError("invalid_archive_response")
    action, state, phase = data.get("action"), data.get("state"), data.get("phase")
    processed, total = data.get("processed"), data.get("total")
    if (action not in ("export", "import")
            or state not in ("running", "completed", "failed", "interrupted", "cancelled")
            or not isinstance(phase, str) or phase not in _ARCHIVE_PHASES or type(processed) is not int or processed < 0
            or total is not None and (type(total) is not int or total < processed)):
        raise AddonError("invalid_archive_response")
    operation = {"id": data["id"], "action": action, "state": state, "phase": phase,
                 "processed": processed, "total": total}
    if state == "completed":
        operation["result"] = _archive_result(action, data.get("result"))
    elif state != "running":
        error, status = data.get("error"), data.get("http_status")
        if not safe_archive_text(error) or type(status) is not int or not 400 <= status <= 599:
            raise AddonError("invalid_archive_response")
        operation.update(error=error, http_status=status)
    return operation


@dataclass(frozen=True, slots=True)
class PriceTargetCandidate:
    key: str
    name: str
    kind: str
    amount_uah: str
    threshold_uah: str
    unit: str
    crossed_at: datetime
    valid_until: datetime
    link: str

    @classmethod
    def from_payload(cls, row: Any) -> "PriceTargetCandidate":
        if not isinstance(row, dict):
            raise AddonError("invalid_price_targets")
        fields = ("key", "target_id", "name", "kind", "amount_uah", "threshold_uah", "unit",
                  "crossed_at", "valid_until", "link")
        if any(not isinstance(row.get(field), str) for field in fields):
            raise AddonError("invalid_price_targets")
        key, target_id, name, kind, amount, threshold, unit, crossed, until, link = (row[f] for f in fields)
        try:
            canonical_id = str(UUID(target_id))
            crossed_at = dt_util.parse_datetime(crossed)
            valid_until = dt_util.parse_datetime(until)
        except ValueError as error:
            raise AddonError("invalid_price_targets") from error
        if (canonical_id != target_id or not re.fullmatch(re.escape(target_id) + r":\d+:\d+", key)
                or not name.strip() or len(name) > 100 or not _TARGET_MONEY.fullmatch(amount)
                or not _TARGET_MONEY.fullmatch(threshold)
                or not (kind == "unit" and unit in {"kg", "l", "pcs"} or kind == "list" and unit == "list")
                or crossed_at is None or crossed_at.tzinfo is None
                or valid_until is None or valid_until.tzinfo is None
                or not timedelta(0) < valid_until - crossed_at <= PRICE_TARGET_LIFETIME
                or link != f"?tab=targets&target={target_id}"):
            raise AddonError("invalid_price_targets")
        return cls(key, name, kind, amount, threshold, unit, crossed_at, valid_until, link)


class AddonClient:
    def __init__(self, session: ClientSession, url: str) -> None:
        self._session = session
        self._url = url.rstrip("/")

    async def _request(self, method: str, path: str, *, payload: dict | None = None, timeout: int = 10,
                       params: dict[str, str | list[str]] | None = None, expected_status: int = 200,
                       result_statuses: tuple[int, ...] = (), detail_statuses: tuple[int, ...] = ()) -> Any:
        try:
            async with self._session.request(
                method, self._url + path, json=payload, params=params, timeout=ClientTimeout(total=timeout),
                allow_redirects=False,
            ) as response:
                if response.status != expected_status and response.status not in result_statuses:
                    if response.status in detail_statuses:
                        try:
                            details = await response.json()
                        except (ClientError, ValueError):
                            details = None
                        if isinstance(details, dict):
                            reason, field = details.get("error"), details.get("field")
                            raise AddonResponseError(response.status,
                                                     reason=reason if isinstance(reason, str) else "",
                                                     field=field if isinstance(field, str) else "")
                    raise AddonResponseError(response.status)
                return None if response.status == 204 else await response.json()
        except (ClientError, TimeoutError, ValueError) as error:
            raise AddonError("cannot_connect") from error

    async def async_media(
        self, path: str, content_type: str, *, params: dict[str, str] | None,
    ) -> tuple[int, bytes]:
        try:
            async with self._session.get(
                self._url + path, params=params, timeout=ClientTimeout(total=60), allow_redirects=False,
            ) as response:
                if response.status in (400, 404, 503):
                    return response.status, b""
                if response.status != 200 or response.content_type != content_type:
                    raise AddonError("invalid_media")
                return 200, await response.read()
        except (ClientError, TimeoutError) as error:
            raise AddonError("cannot_connect") from error

    async def async_health(self) -> dict:
        health = await self._request("GET", "/health")
        if (not isinstance(health, dict) or type(health.get("api_version")) is not int
                or not isinstance(health.get("database"), str)):
            raise AddonError("invalid_health")
        return health

    async def _bootstrap(self, method: str, suffix: str = "", **kwargs) -> dict:
        data = await self._request(method, f"/api/bootstrap{suffix}", **kwargs)
        if not isinstance(data, dict) or not isinstance(data.get("state"), str):
            raise AddonError("invalid_bootstrap")
        return data

    async def async_bootstrap_preview(self, chains: list[str], *, since: str | None = None) -> dict:
        params: dict[str, str | list[str]] = {"chain": chains}
        if since is not None:
            params["since"] = since
        return await self._bootstrap("GET", "/preview", params=params, timeout=3)

    async def async_bootstrap_status(self) -> dict:
        return await self._bootstrap("GET")

    async def async_bootstrap_choose(self, *, download: bool, since: str | None = None) -> dict:
        return await self._bootstrap("POST", "/choice", payload={"download": download, "since": since}, timeout=3)

    async def async_bootstrap_start(self, since: str | None) -> dict:
        return await self._bootstrap("POST", "/start", payload={"since": since}, detail_statuses=(400,))

    async def async_bootstrap_stop(self) -> dict:
        return await self._bootstrap("POST", "/stop")

    async def async_bootstrap_resume(self) -> dict:
        return await self._bootstrap("POST", "/resume")

    async def async_bootstrap_refresh(self) -> dict:
        return await self._bootstrap("POST", "/refresh")

    async def async_price_target_candidates(self) -> list[PriceTargetCandidate]:
        data = await self._request("GET", "/api/price-targets", params={"projection": "candidates"})
        if (not isinstance(data, dict) or type(data.get("enabled")) is not bool
                or not isinstance(data.get("candidates"), list)):
            raise AddonError("invalid_price_targets")
        return [PriceTargetCandidate.from_payload(row) for row in data["candidates"]] if data["enabled"] else []

    async def async_recipe_suggestions(self, *, servings: int | None = None, limit: int | None = None) -> dict:
        params = {}
        for key, value, maximum in (("servings", servings, 24), ("limit", limit, 10)):
            if value is not None:
                if type(value) is not int or not 1 <= value <= maximum:
                    raise ValueError(f"invalid_{key}")
                params[key] = str(value)
        data = await self._request("GET", "/api/recipes/suggestions", params=params, timeout=3)
        if not (isinstance(data, dict) and isinstance(data.get("suggestions"), list)
                and (data.get("reason") is None or isinstance(data["reason"], str))
                and type(data.get("truncated")) is bool):
            raise AddonError("invalid_recipe_suggestions")
        return data

    async def async_recipe_suggestion_summary(self) -> dict:
        data = await self._request("GET", "/api/recipes/suggestions", params={"summary": "true"}, timeout=3)
        if isinstance(data, dict) and data.keys() == {"minimum_uah", "expires_at"}:
            amount, expiry = data["minimum_uah"], data["expires_at"]
            if amount is None and expiry is None:
                return data
            if type(amount) in (float, int) and 0 <= amount < float("inf") and isinstance(expiry, str):
                try:
                    if datetime.fromisoformat(expiry).utcoffset() is not None:
                        return data
                except ValueError:
                    pass
        raise AddonError("invalid_recipe_suggestion_summary")

    async def async_catalog(self, filters: dict[str, str]) -> dict:
        data = await self._request("GET", "/api/catalog", params=filters)
        if not isinstance(data, dict) or data.get("schema_version") != 1 or type(data.get("enabled")) is not bool:
            raise AddonError("invalid_catalog")
        return data

    async def async_catalog_query(self, query: dict) -> dict:
        data = await self._request("POST", "/api/catalog/query", payload=query, detail_statuses=(400, 409))
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise AddonError("invalid_catalog")
        return data

    async def async_chains(self) -> list[dict]:
        return await self._request("GET", "/api/chains")

    async def async_accounts(self) -> list[dict]:
        try:
            return await self._request("GET", "/api/accounts")
        except AddonResponseError as error:
            if error.status != 404:
                raise
            # Старі add-on'и з тією самою версією API ще не мають акаунтів.
            return []

    async def async_set_settings(self, settings: dict) -> bool:
        result = await self._request("POST", "/api/settings", payload=settings, params={"scan": "true"}, timeout=60)
        return result.get("scan_pending") is True

    async def async_initialize_settings(self, settings: dict) -> tuple[bool, bool]:
        result = await self._request("POST", "/api/settings", payload=settings, timeout=60,
                                     params={"scan": "true", "initialize": "true"})
        modern = result.get("settings_schema_version") == 1
        if modern:
            await self.async_settings()
        return modern, result.get("scan_pending") is True

    async def async_settings(self) -> dict:
        result = await self._request("GET", "/api/settings")
        policy = result.get("policy") if isinstance(result, dict) else None
        if (not isinstance(policy, dict) or type(policy.get("schema_version")) is not int
                or policy["schema_version"] != 1 or type(policy.get("revision")) is not int
                or any(not isinstance(policy.get(key), dict) for key in ("values", "global", "chains"))):
            raise AddonError("unsupported_settings")
        return policy

    async def async_write_policy(self, policy: dict, changes: dict, *, confirm_retention: dict | None = None) -> dict:
        def intended(settings: dict) -> dict:
            pending = settings.get("pending_retention")
            return settings["values"] | (pending["values"] if pending else {})

        expected = intended(policy) | changes
        expected = {key: value for key, value in expected.items() if value is not None}
        confirmed = await self._submit_policy(policy, changes, confirm_retention=confirm_retention)
        actual = {key: value for key, value in intended(confirmed).items() if value is not None}
        if (confirmed["revision"] < policy["revision"] or actual != expected
                or any(key in RECIPE_POLICY_FIELDS and key in actual and not RECIPE_POLICY_FIELDS[key].accepts(actual[key])
                       for key in changes)):
            raise AddonError("unconfirmed_settings")
        return confirmed

    async def async_reset_policy(self, policy: dict) -> dict:
        reset = policy["reset"]
        confirmed = await self._submit_policy(policy, {}, confirm_retention=reset["shortenings"], reset=True)
        remaining = confirmed.get("reset")
        if (not isinstance(remaining, dict) or remaining.get("changed") is not False
                or confirmed["revision"] < policy["revision"] + int(reset["changed"])):
            raise AddonError("unconfirmed_settings")
        pending = confirmed.get("pending_retention")
        for key, target in reset["shortenings"].items():
            if confirmed["global"].get(key) == reset["global"].get(key):
                continue  # Скан міг вже застосувати скорочення.
            if not (isinstance(pending, dict) and isinstance(pending.get("values"), dict)
                    and isinstance(pending.get("shortenings"), dict)
                    and key in pending["values"] and pending["values"][key] is None
                    and pending["shortenings"].get(key) == target):
                raise AddonError("unconfirmed_settings")
        return confirmed

    async def _submit_policy(self, policy: dict, changes: dict, *,
                             confirm_retention: dict | None = None, reset: bool = False) -> dict:
        section = {"schema_version": policy["schema_version"], "revision": policy["revision"], "values": changes}
        if confirm_retention is not None:
            section["confirm_retention"] = confirm_retention
        if reset:
            section["reset"] = True
        try:
            await self._request("POST", "/api/settings", payload={"policy": section}, timeout=60, detail_statuses=(400,))
        except AddonResponseError as error:
            if error.status in (400, 403, 404, 405, 409):
                raise
        except AddonError:
            # Відповідь могла загубитися після запису; не повторюємо POST.
            pass
        return await self.async_settings()

    async def async_sync_shopping(self, items: list[dict[str, str | None]]) -> None:
        await self._request("POST", "/api/shopping", payload={"items": items}, expected_status=204)

    async def async_import_receipt(self, payload: dict[str, str]) -> dict:
        return await self._request("POST", "/api/receipts", payload=payload, timeout=60)

    async def async_archive_status(self, job_id: str) -> dict:
        return await self._get_archive_operation("GET", job_id)

    async def async_cancel_archive(self, job_id: str) -> dict:
        return await self._get_archive_operation("DELETE", job_id)

    async def _get_archive_operation(self, method: str, job_id: str) -> dict:
        if not valid_archive_id(job_id):
            raise AddonError("invalid_archive_response")
        data = await self._request(method, f"/api/archive/jobs/{job_id}", detail_statuses=(404, 409, 503))
        operation = _archive_operation(data)
        if operation["id"] != job_id:
            raise AddonError("invalid_archive_response")
        return operation

    async def _run_archive(self, action: str, *, background: bool, payload: dict | None = None) -> dict:
        data = await self._request("POST", f"/api/archive/{action}", payload=payload, timeout=_ARCHIVE_TIMEOUT,
                                   params={"background": "1"}, result_statuses=(202,), detail_statuses=(400, 404, 409, 503))
        if not isinstance(data, dict) or "id" not in data:
            return _archive_result(action, data)
        operation = _archive_operation(data)
        if operation["action"] != action:
            raise AddonError("invalid_archive_response")
        return operation if background else await self.async_wait_archive(operation)

    async def async_wait_archive(self, operation: dict) -> dict:
        job_id, action = operation["id"], operation["action"]
        while operation["state"] == "running":
            await asyncio.sleep(2)
            try:
                operation = await self.async_archive_status(job_id)
            except AddonError:
                raise AddonResponseError(
                    503, reason=f"Стан операції {job_id} недоступний. Перевірте його окремо.",
                ) from None
            if operation["action"] != action:
                raise AddonError("invalid_archive_response")
        if operation["state"] == "completed":
            return operation["result"]
        raise AddonResponseError(operation["http_status"], reason=operation["error"])

    async def async_export_archive(self, *, background: bool = False) -> dict:
        return await self._run_archive("export", background=background)

    async def async_import_archive(self, name: str, *, background: bool = False) -> dict:
        return await self._run_archive("import", background=background, payload={"file": name})

    async def async_search(self, query: str, chain: str | None = None) -> dict:
        params = {"q": query}
        if chain is not None:
            params["chain"] = chain
        return await self._request("GET", "/api/search", params=params, timeout=60)

    async def async_search_evaluated(self, query: str, chains: list[str] | None = None) -> dict:
        params = {"q": query, "evaluate": "true"}
        if chains:
            params["chains"] = ",".join(chains)
        return await self._request("GET", "/api/search", params=params, timeout=60)

    async def async_compare(self, **params: str) -> dict:
        return await self._request("GET", "/api/compare", params=params, timeout=60)

    async def async_availability(self, product_keys: list[str]) -> dict:
        return await self._request("POST", "/api/availability", payload={"product_keys": product_keys}, timeout=60)

    async def async_history(self, product_key: str, *, store_id: str | None = None,
                            days: int | Literal["all"] | None = None) -> dict:
        params = {"product_key": product_key}
        if store_id is not None:
            params["store_id"] = store_id
        if days is not None:
            params["days"] = str(days)
        return await self._request("GET", "/api/history", params=params)

    async def async_plan(self, items: list[dict], criteria: dict) -> dict:
        return await self._request("POST", "/api/plan", payload={"items": items, "criteria": criteria}, timeout=60)

    async def async_saved_plan(self, plan_id: str, *, for_pickup: bool = False) -> dict:
        params = {"for_pickup": "true"} if for_pickup else None
        return await self._request("GET", f"/api/plan/{plan_id}", params=params)

    async def async_claim_recipe_command(self, session: str, targets: dict, *, close: bool = False) -> dict | None:
        payload = {"session": session, "targets": targets}
        if close:
            payload["close"] = True
        result = await self._request("POST", "/api/recipes/commands/claim", payload=payload, timeout=2 if close else 10)
        if not isinstance(result, dict) or "command" not in result:
            raise AddonError("invalid_recipe_claim")
        return result["command"]

    async def async_report_recipe_command(self, command_id: str, session: str, row: str, status: str) -> None:
        result = await self._request("POST", f"/api/recipes/commands/{command_id}/result",
                                     payload={"session": session, "row": row, "status": status})
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise AddonError("invalid_recipe_ack")

    async def async_view_cart(self, chain: str) -> dict:
        return await self._request("GET", f"/api/cart/{chain}", timeout=60, result_statuses=(409, 501))

    async def async_prepare_cart(self, chain: str, plan_id: str, mode: str | None = None) -> dict:
        payload = {"plan_id": plan_id}
        if mode is not None:
            payload["mode"] = mode
        return await self._request("POST", f"/api/cart/{chain}/prepare", payload=payload,
                                   timeout=60, result_statuses=(400, 409, 501))

    async def async_apply_bonuses(self, chain: str, amount: int | float) -> dict:
        return await self._request("POST", f"/api/cart/{chain}/bonuses", payload={"amount": amount},
                                   timeout=60, result_statuses=(400, 409, 501))

    async def async_watchlist(self) -> list[dict]:
        return await self._request("GET", "/api/watchlist")

    async def async_add_watch(self, payload: dict) -> dict:
        return await self._request("POST", "/api/watchlist", payload=payload, params={"scan": "true"})

    async def async_remove_watch(self, watch_id: int) -> None:
        await self._request("DELETE", f"/api/watchlist/{watch_id}", expected_status=204)

    async def async_reject_match(self, watch_id: int, product_key: str) -> None:
        await self._request("POST", f"/api/watchlist/{watch_id}/reject",
                            payload={"product_key": product_key}, expected_status=204)

    async def async_scan_now(self) -> None:
        await self._request("POST", "/api/scan")

    async def async_scan_running(self) -> bool:
        try:
            status = await self._request("GET", "/api/scan")
        except AddonResponseError as error:
            if error.status not in (404, 405):
                raise
            # Старий add-on не повідомляє стан скану.
            return False
        if not isinstance(status, dict) or not isinstance(status.get("running"), bool):
            raise AddonError("invalid_scan_status")
        return status["running"]

    async def async_city_override(self) -> str | None:
        return (await self._request("GET", "/api/stores", params={"location": "true"}))["city_override"]

    async def async_stores(self, *, chain: str | None = None, all_stores: bool = False) -> dict:
        params = {}
        if chain is not None:
            params["chain"] = chain
        if all_stores:
            params["all"] = "true"
        return await self._request("GET", "/api/stores", params=params or None, timeout=60 if all_stores else 10)

    async def async_deals(self) -> dict:
        return await self._request("GET", "/api/deals")


def async_get_client(hass: HomeAssistant, url: str) -> AddonClient:
    return AddonClient(async_get_clientsession(hass), url)


def addon_url(value: str) -> str:
    try:
        url = URL(value.strip())
        if url.scheme in {"http", "https"} and url.host and url.port and not (
            url.user or url.password or url.query or url.fragment
        ):
            return str(url).rstrip("/")
    except ValueError as error:
        raise AddonError("invalid_url") from error
    raise AddonError("invalid_url")
