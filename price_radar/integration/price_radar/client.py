"""Єдиний HTTP-клієнт інтеграції для add-on'а."""

from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from yarl import URL


class AddonError(Exception):
    """Add-on недоступний або повернув некоректну відповідь."""


class AddonClient:
    def __init__(self, session: ClientSession, url: str) -> None:
        self._session = session
        self._url = url.rstrip("/")

    async def _request(self, method: str, path: str, *, payload: dict | None = None, timeout: int = 10) -> Any:
        try:
            async with self._session.request(
                method, self._url + path, json=payload, timeout=ClientTimeout(total=timeout), allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise AddonError(f"HTTP {response.status}")
                return await response.json()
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

    async def async_chains(self) -> list[dict]:
        return await self._request("GET", "/api/chains")

    async def async_set_settings(self, settings: dict) -> None:
        await self._request("POST", "/api/settings", payload=settings, timeout=60)

    async def async_watchlist(self) -> list[dict]:
        return await self._request("GET", "/api/watchlist")

    async def async_stores(self) -> dict:
        return await self._request("GET", "/api/stores")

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
