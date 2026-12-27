"""Внутрішні команди стартового архіву під middleware сервера."""

from datetime import date

from aiohttp import web

from .bootstrap_import import BootstrapService

SCHEMA_VERSION = 50
UNAVAILABLE = {"state": "unavailable", "reason": "database_unavailable"}
_HEALTH_FIELDS = ("state", "reason", "enabled", "priority_days", "since", "revision", "applied_revision",
                  "checked_at", "released_on", "available_periods", "received_periods", "download_bytes",
                  "expanded_bytes", "received_bytes", "accepted", "excluded", "unclassified")


def health_fields(status: dict) -> dict:
    value = _reported(status)
    return {key: value.get(key) for key in _HEALTH_FIELDS}


def _since(value: object) -> date | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value)
        except ValueError:
            pass
        else:
            if day.isoformat() == value:
                return day
    raise ValueError("invalid_since")


def _reply(value: dict, *, status: int = 200) -> web.Response:
    return web.json_response(value, status=status, headers={"Cache-Control": "no-store"})


def _invalid(error: ValueError) -> web.Response:
    reason = str(error)
    if reason not in {"invalid_since", "invalid_chains", "invalid_priority_days"}:
        reason = "invalid_payload"
    return _reply({"error": reason}, status=400)


def _reported(value: dict) -> dict:
    if (value.get("available_periods") is None and value.get("applied_revision") is None
            and not value.get("received_bytes")):
        unknown = ("received_periods", "received_bytes", "accepted", "excluded", "unselected",
                   "unclassified", "expired", "conflicts")
        return {**value, **dict.fromkeys(key for key in unknown if key in value)}
    return value


def _public(value: dict) -> web.Response:
    # Не передавати внутрішні ключі плану, шляхи або URL сховища чи джерел до HA.
    public = {key: val for key, val in _reported(value).items() if key != "policy"}
    if (sources := public.get("sources")) is not None:
        public["sources"] = [{key: row[key] for key in ("id", "level", "attribution")} for row in sources]
    return _reply(public)


def register(app: web.Application, service_key: web.AppKey[BootstrapService]) -> None:
    """Додає маршрути до внутрішнього API; сховище й довіра не є параметрами IPC."""

    async def status(request: web.Request) -> web.Response:
        service = request.app[service_key]
        if service.db.schema_version < SCHEMA_VERSION:
            return _reply(UNAVAILABLE, status=503)
        return _public(await service.status())

    async def preview(request: web.Request) -> web.Response:
        service = request.app[service_key]
        if service.db.schema_version < SCHEMA_VERSION:
            return _reply(UNAVAILABLE, status=503)
        if set(request.query) - {"chain", "since"} or len(request.query.getall("since", ())) > 1:
            return _reply({"error": "invalid_payload"}, status=400)
        try:
            since = _since(request.query.get("since"))
            result = await service.preview(chains=request.query.getall("chain", ()), since=since)
            return _public({**result, "since": since.isoformat() if since else None})
        except ValueError as error:
            return _invalid(error)

    async def command(request: web.Request) -> web.Response:
        service = request.app[service_key]
        if service.db.schema_version < SCHEMA_VERSION:
            return _reply(UNAVAILABLE, status=503)
        action = request.match_info["action"]
        payload = {}
        if request.can_read_body:
            try:
                payload = await request.json()
            except ValueError:
                return _reply({"error": "invalid_payload"}, status=400)
        allowed = {"start": {"priority_days", "since"}, "choice": {"download", "since"}}.get(action, ())
        if not isinstance(payload, dict) or set(payload).difference(allowed) or request.query:
            return _reply({"error": "invalid_payload"}, status=400)
        if action == "stop":
            return _public(await service.stop())
        if action == "resume":
            return _public(await service.resume())
        if action == "refresh":
            service.selection_changed()
            return _public(await service.status())
        try:
            since = _since(payload.get("since"))
            if action == "choice":
                download = payload.get("download")
                if type(download) is not bool or not download and since is not None:
                    return _reply({"error": "invalid_payload"}, status=400)
                return _public(await service.choose(download=download, since=since))
            return _public(await service.start(priority_days=payload.get("priority_days", 90), since=since))
        except ValueError as error:
            return _invalid(error)

    app.add_routes([
        web.get("/api/bootstrap", status),
        web.get("/api/bootstrap/preview", preview),
        web.post(r"/api/bootstrap/{action:choice|start|stop|resume|refresh}", command),
    ])
