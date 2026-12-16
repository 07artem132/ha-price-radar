"""OAuth і PKCE для офіційного MCP Сільпо."""

import asyncio
import base64
import hashlib
import json
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

from aiohttp import ClientError
from yarl import URL

from ..clock import Clock
from ..http import HostBlocked, HostPaused, HttpClient
from .adapters import AccountFailure, SessionExpired
from .flows import LoginNeedsLogout, LoginPage, LoginResult
from .store import AccountStore

SILPO_BASE_URL = "https://mcp.silpo.ua"
CALLBACK_PATH = "/oauth/silpo/callback"
CALLBACK_URL = f"http://localhost:8097{CALLBACK_PATH}"
CHAIN = "silpo"
_LOGGER = logging.getLogger(__name__)


class InvalidOAuthCallback(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class _Endpoints:
    authorization: str
    token: str
    registration: str
    revocation: str | None


@dataclass(frozen=True, slots=True)
class _Pending:
    state: str
    verifier: str
    client_id: str
    expires: datetime


class SilpoOAuth:
    def __init__(self, http: HttpClient, store: AccountStore, clock: Clock, base_url: str = SILPO_BASE_URL) -> None:
        self._http, self._store, self._clock = http, store, clock
        self._base = URL(base_url).origin()
        self.resource = str(self._base / "mcp")
        self._endpoints: _Endpoints | None = None
        self._client_id: str | None = None
        self._pending: _Pending | None = None
        self._login_lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        store.register_revoker(CHAIN, self.revoke)

    def _trusted_url(self, value: object) -> URL:
        if not isinstance(value, str):
            raise AccountFailure("format_changed")
        try:
            url = URL(value)
            if (url.host and url.user is None and not url.fragment
                    and (url.scheme == "https" or (self._base.scheme == "http" and url.origin() == self._base))):
                return url
        except ValueError:
            pass
        raise AccountFailure("format_changed")

    async def _request(self, method: str, url: str, **kwargs):
        try:
            return await self._http.request(method, url, browser_fallback=False, **kwargs)
        except (HostPaused, HostBlocked):
            raise AccountFailure("blocked") from None
        except (ClientError, OSError):
            raise AccountFailure("network") from None

    @staticmethod
    def _document(response) -> dict:
        if not 200 <= response.status < 300:
            raise AccountFailure("network")
        try:
            data = response.json()
        except (ValueError, UnicodeError):
            raise AccountFailure("format_changed") from None
        if not isinstance(data, dict):
            raise AccountFailure("format_changed")
        return data

    async def _discover(self) -> _Endpoints:
        if self._endpoints is not None:
            return self._endpoints
        issuer = self._base
        path = ".well-known/oauth-authorization-server"
        response = await self._request("GET", str(issuer / path))
        if response.status == 404:
            resource_metadata = await self._request("GET", str(self._base / ".well-known/oauth-protected-resource/mcp"))
            if resource_metadata.status == 404:
                resource_metadata = await self._request("GET", str(self._base / ".well-known/oauth-protected-resource"))
            document = self._document(resource_metadata)
            servers = document.get("authorization_servers")
            if document.get("resource") != self.resource or not isinstance(servers, list) or not servers:
                raise AccountFailure("format_changed")
            issuer = self._trusted_url(servers[0])
            response = await self._request("GET", str(issuer.origin() / path) + issuer.path.rstrip("/"))
        doc = self._document(response)
        if self._trusted_url(doc.get("issuer")) != issuer:
            raise AccountFailure("format_changed")
        self._endpoints = _Endpoints(
            *(str(self._trusted_url(doc.get(key))) for key in (
                "authorization_endpoint", "token_endpoint", "registration_endpoint")),
            str(self._trusted_url(revoke)) if (revoke := doc.get("revocation_endpoint")) else None,
        )
        return self._endpoints

    async def begin(self) -> str:
        async with self._login_lock:
            endpoints = await self._discover()
            current = await self._store.get_secret(CHAIN)
            client_id = (current or {}).get("client_id") or self._client_id
            if not client_id:
                response = await self._request("POST", endpoints.registration, headers={"Content-Type": "application/json"},
                                               data=json.dumps({"redirect_uris": [CALLBACK_URL],
                                                                "token_endpoint_auth_method": "none",
                                                                "grant_types": ["authorization_code", "refresh_token"],
                                                                "client_name": "Ціновий радар"}))
                client_id = self._document(response).get("client_id")
                if not isinstance(client_id, str) or not client_id:
                    raise AccountFailure("format_changed")
                self._client_id = client_id
            verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
            self._pending = _Pending(state, verifier, client_id, self._clock.now() + timedelta(minutes=10))
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            return str(URL(endpoints.authorization).extend_query({
                "client_id": client_id, "redirect_uri": CALLBACK_URL, "response_type": "code",
                "state": state, "code_challenge": challenge, "code_challenge_method": "S256", "resource": self.resource,
            }))

    async def _token(self, previous: dict, **grant) -> tuple[dict, datetime]:
        endpoints = await self._discover()
        response = await self._request("POST", endpoints.token,
                                       data={"client_id": previous["client_id"], "resource": self.resource, **grant})
        doc = self._document(response)
        access, duration = doc.get("access_token"), doc.get("expires_in")
        refresh = doc.get("refresh_token", previous.get("refresh_token"))
        kind = doc.get("token_type")
        if (not isinstance(kind, str) or kind.lower() != "bearer" or not isinstance(access, str) or not access
                or not isinstance(duration, (int, float)) or isinstance(duration, bool)
                or not isfinite(duration) or duration <= 0
                or (refresh is not None and (not isinstance(refresh, str) or not refresh))):
            raise AccountFailure("format_changed")
        now = self._clock.now()
        try:
            expires = now + timedelta(seconds=duration)
            refresh_at = now + timedelta(seconds=0.8 * duration)
        except OverflowError:
            raise AccountFailure("format_changed") from None
        return ({**previous, "access_token": access, "refresh_token": refresh,
                 "refresh_at": refresh_at.isoformat()}, expires)

    async def complete(self, callback_url: str) -> LoginResult:
        url = URL(callback_url)
        pending = self._pending
        state = url.query.getall("state", [])
        codes = url.query.getall("code", [])
        if (url.with_query(None) != URL(CALLBACK_URL) or pending is None or self._clock.now() >= pending.expires
                or len(state) != 1 or not secrets.compare_digest(state[0].encode(), pending.state.encode())
                or len(codes) != 1 or not codes[0] or "error" in url.query):
            raise InvalidOAuthCallback("Недійсне повернення OAuth")
        self._pending = None
        secret, expires = await self._token({"client_id": pending.client_id}, grant_type="authorization_code",
                                            code=codes[0], code_verifier=pending.verifier, redirect_uri=CALLBACK_URL)
        # Сесія ще не збережена: профіль читаємо лише з новим токеном.
        from .silpo_mcp import PROFILE, SilpoMcp, ToolsChanged
        mcp = SilpoMcp(self._http, self, self._store, login_token=secret["access_token"])
        try:
            profile = await mcp.call_tool(PROFILE, {})
        except ToolsChanged:
            profile = None
        phone = profile.get("phone") if isinstance(profile, dict) else None
        digits = "".join(char for char in phone if char in "0123456789") if isinstance(phone, str) else ""
        if len(digits) == 10 and digits.startswith("0"):
            digits = f"38{digits}"
        phone = digits if len(digits) == 12 and digits.startswith("380") else None
        previous = await self._store.get_secret(CHAIN)
        if previous is not None and (phone is None or phone != previous.get("phone")):
            try:
                await self.revoke(secret)
            except ClientError:
                _LOGGER.warning("Не вдалося відкликати відхилену сесію Сільпо.")
            raise LoginNeedsLogout
        if phone is not None:
            secret["phone"] = phone
        label = f"+380•••••{phone[-2:]}" if phone else "Картка Сільпо"
        return LoginResult(secret, label, expires)

    async def access_token(self) -> str:
        async with self._refresh_lock:
            secret = await self._store.get_secret(CHAIN)
            if not secret or not secret.get("access_token"):
                raise SessionExpired
            if (at := secret.get("refresh_at")) is not None and self._clock.now() >= datetime.fromisoformat(at):
                return await self._refresh(secret)
            return secret["access_token"]

    async def refresh_on_401(self, rejected_token: str | None = None) -> str:
        async with self._refresh_lock:
            secret = await self._store.get_secret(CHAIN)
            if not secret or not secret.get("access_token"):
                raise SessionExpired
            if rejected_token is not None and secret["access_token"] != rejected_token:
                return secret["access_token"]
            return await self._refresh(secret)

    async def _refresh(self, secret: dict) -> str:
        try:
            if not (refresh := secret.get("refresh_token")) or not secret.get("client_id"):
                raise SessionExpired
            updated, expires = await self._token(secret, grant_type="refresh_token", refresh_token=refresh)
        except AccountFailure:
            await self._store.set_session_state(CHAIN, "expired")
            raise SessionExpired from None
        await self._store.update_secret(CHAIN, updated, expires)
        return updated["access_token"]

    async def revoke(self, secret: dict) -> None:
        token = secret.get("refresh_token") or secret.get("access_token")
        if not token or not secret.get("client_id"):
            return
        try:
            endpoint = (await self._discover()).revocation
            if endpoint is not None:
                response = await self._request("POST", endpoint, data={"client_id": secret["client_id"], "token": token,
                                               "token_type_hint": "refresh_token" if secret.get("refresh_token") else "access_token"})
                if not 200 <= response.status < 300:
                    raise AccountFailure("network")
        except AccountFailure:
            raise ClientError("Відкликання сесії Сільпо недоступне") from None


class SilpoLoginFlow:
    def __init__(self, oauth: SilpoOAuth) -> None:
        self._oauth = oauth

    async def begin(self) -> str:
        return await self._oauth.begin()

    async def check(self, page: LoginPage) -> LoginResult | None:
        if URL(page.url).with_query(None) != URL(CALLBACK_URL):
            return None
        try:
            return await self._oauth.complete(page.url)
        except InvalidOAuthCallback:
            return None
