"""Одноразові команди запису в HA; стан належить циклу подій add-on'а."""

import asyncio
import json
import sqlite3
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from aiohttp import web

from .clock import Clock

KINDS = ("shopping", "pickup")
CONTACT = timedelta(seconds=15)
CLAIM_WAIT = timedelta(seconds=5)
DEADLINE = timedelta(seconds=120)
RETENTION = timedelta(days=1)
PREVIEW_TTL = timedelta(minutes=15)
MAX_PREVIEWS = 16
MAX_ROWS = 1000
MAX_JOURNAL_COMMANDS = 256
MAX_JOURNAL_ROWS = 8192
RESULTS = {"ready", "added", "present", "error", "uncertain", "cancelled"}
POSITIVE = {"added", "present"}
NO_STORE = {"Cache-Control": "no-store"}


class RecipeCommandError(ValueError):
    def __init__(self, status: int, error: str, message: str, **details) -> None:
        super().__init__(message)
        self.status = status
        self.details = {"error": error, "message": message, **details}


@dataclass(frozen=True, slots=True)
class RecipeCommandRow:
    id: str
    summary: str
    description: str


@dataclass(frozen=True, slots=True)
class _Target:
    revision: str
    name: str
    status: str


UNAVAILABLE = _Target("", "", "unavailable")


@dataclass(slots=True)
class _Recipient:
    session: str
    targets: dict[str, _Target]
    seen: datetime


@dataclass(slots=True)
class _Preview:
    kind: str
    target: _Target
    epoch: object
    rows: tuple[RecipeCommandRow, ...]
    expires_at: datetime
    reconciliation: object | None
    revalidate: Callable[[], Awaitable[None]] | None


@dataclass(slots=True)
class _Command:
    id: str
    kind: str
    session: str
    revision: str
    expires_at: datetime
    row_ids: tuple[str, ...]
    rows: tuple[RecipeCommandRow, ...] | None
    reports: dict[str, str] = field(default_factory=dict)
    end_report: str | None = None
    in_flight: str | None = None
    stopped: str | None = None
    reason: str | None = None
    purge_at: datetime | None = None

    @property
    def next_row(self) -> str:
        return self.row_ids[len(self.reports)]

    def delivery(self) -> dict:
        return {"id": self.id, "kind": self.kind, "revision": self.revision,
                "expires_at": self.expires_at.isoformat(), "rows": [asdict(row) for row in self.rows]}

    def status(self) -> dict:
        if self.stopped is None:
            status = "waiting" if self.rows is not None else "claimed"
        elif self.in_flight is not None or self.stopped == "uncertain" or "uncertain" in self.reports.values():
            status = "uncertain"
        elif all(self.reports.get(row) in POSITIVE for row in self.row_ids):
            status = "success"
        elif any(report in POSITIVE for report in self.reports.values()):
            status = "partial"
        else:
            status = self.stopped
        remaining = "pending" if self.stopped is None else "expired" if self.stopped == "expired" else "cancelled"
        data = {"id": self.id, "kind": self.kind, "status": status, "expires_at": self.expires_at.isoformat(),
                "rows": [{"id": row, "status": self.reports.get(
                    row, "uncertain" if self.stopped is not None and self.in_flight == row else remaining
                )} for row in self.row_ids]}
        if self.reason is not None:
            data["reason"] = self.reason
        return data


def _invalid() -> RecipeCommandError:
    return RecipeCommandError(400, "invalid_command_request", "Некоректний запит команди HA.")


def _conflict() -> RecipeCommandError:
    return RecipeCommandError(409, "command_not_current", "Рядок або команда HA більше не чинні.")


def _unknown() -> RecipeCommandError:
    return RecipeCommandError(404, "command_not_found", "Команду HA не знайдено.")


def _uuid(value: object) -> str:
    if not isinstance(value, str) or len(value) != 36:
        raise _invalid()
    try:
        return str(UUID(value))
    except ValueError:
        raise _invalid() from None


async def _request(request: web.Request) -> dict:
    if request.content_type != "application/json":
        raise RecipeCommandError(415, "json_required", "Потрібен запит JSON.")
    try:
        data = await request.json()
    except ValueError:
        raise _invalid() from None
    if not isinstance(data, dict):
        raise _invalid()
    return data


class RecipeCommands:
    def __init__(self, clock: Clock, enabled: Callable[[], bool], *, journal: Path) -> None:
        self.clock = clock
        self.enabled = enabled
        self._journal_path = journal
        self._journal_loaded = False
        self._journal_failed = False
        self._stopped = False
        self._changed = asyncio.Event()
        self._recipient: _Recipient | None = None
        self._last_session: str | None = None
        self._epochs = {kind: object() for kind in KINDS}
        self._retired: dict[str, datetime] = {}
        self._previews: dict[str, _Preview] = {}
        self._active: dict[str, _Command] = {}
        self._commands: dict[str, _Command] = {}
        self._journal: deque[tuple[datetime, str]] = deque()
        self._journal_rows = 0
        self._reconcile: dict[str, object] = {}

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    @staticmethod
    def _storage_error() -> RecipeCommandError:
        return RecipeCommandError(503, "command_journal_unavailable", "Журнал команд Home Assistant недоступний.")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._journal_path, timeout=0)
        try:
            db.execute("CREATE TABLE IF NOT EXISTS commands (id TEXT PRIMARY KEY, purge_at TEXT, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS reconciliation (kind TEXT PRIMARY KEY)")
        except sqlite3.Error:
            db.close()
            raise
        return db

    def _restore(self, now: datetime) -> None:
        if self._journal_failed:
            raise self._storage_error()
        if self._journal_loaded:
            return
        self._journal_loaded = True
        if not self._journal_path.exists():
            return
        try:
            with closing(self._connect()) as db:
                self._reconcile = {kind: object() for kind, in db.execute("SELECT kind FROM reconciliation")}
                records = db.execute("SELECT id, purge_at, data FROM commands ORDER BY purge_at IS NULL, purge_at").fetchall()
            for key, purge, raw in records:
                meta = json.loads(raw)
                command = _Command(key, meta["kind"], meta["session"], "", datetime.fromisoformat(meta["expires"]),
                                   tuple(meta["ids"]), None, meta["reports"], meta["end"], meta["in_flight"],
                                   meta["stopped"], meta["reason"], datetime.fromisoformat(purge) if purge else None)
                self._commands[key] = command
                self._journal_rows += len(command.row_ids)
                if command.purge_at is not None:
                    self._journal.append((command.purge_at, key))
                else:
                    # No live command or row payload is reconstructed. Only a terminal status survives restart.
                    self._active[command.kind] = command
                    unreported = meta["claimed"] and command.in_flight is None and not command.reports
                    self._finish(command, now, "uncertain" if unreported else "cancelled", "recipient_unavailable")
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            self._journal_failed = True
            raise self._storage_error() from None

    def _save(self, command: _Command | None = None, *, expired: list[str] | None = None) -> None:
        try:
            self._journal_path.parent.mkdir(parents=True, exist_ok=True)
            with closing(self._connect()) as db, db:
                if command is not None:
                    meta = {"kind": command.kind, "session": command.session, "expires": command.expires_at.isoformat(),
                            "ids": command.row_ids, "claimed": command.rows is None, "reports": command.reports,
                            "end": command.end_report, "in_flight": command.in_flight, "stopped": command.stopped,
                            "reason": command.reason}
                    purge = command.purge_at.isoformat(timespec="microseconds") if command.purge_at else None
                    db.execute("INSERT OR REPLACE INTO commands VALUES (?, ?, ?)",
                               (command.id, purge, json.dumps(meta, separators=(",", ":"))))
                    db.execute("DELETE FROM reconciliation")
                    db.executemany("INSERT INTO reconciliation VALUES (?)", ((kind,) for kind in self._reconcile))
                if expired:
                    db.executemany("DELETE FROM commands WHERE id = ?", ((key,) for key in expired))
        except (OSError, sqlite3.Error):
            # Do not acknowledge anything recoverable as a write authorization unless its fence is durable.
            self._journal_failed = True
            raise self._storage_error() from None

    def _finish(self, command: _Command, now: datetime, status: str, reason: str | None = None) -> None:
        command.rows = None
        command.stopped = status
        command.reason = reason
        del self._active[command.kind]
        command.purge_at = now + RETENTION
        self._journal.append((command.purge_at, command.id))
        interrupted = reason in {"recipient_unavailable", "expired"} and any(
            report in POSITIVE for report in command.reports.values()
        )
        if command.in_flight is not None or status == "uncertain" or interrupted:
            self._reconcile[command.kind] = object()
        self._save(command)

    def _invalidate(self, kind: str, now: datetime, reason: str) -> None:
        self._epochs[kind] = object()
        if command := self._active.get(kind):
            # Without a row permit or result, the delivery itself may have been lost.
            # A known in-flight row remains uncertain until its permitted report arrives.
            unreported = command.rows is None and command.in_flight is None and not command.reports
            self._finish(command, now, "uncertain" if reason == "recipient_unavailable" and unreported else "cancelled",
                         reason)

    def _disconnect(self, now: datetime) -> None:
        self._recipient = None
        for kind in KINDS:
            self._invalidate(kind, now, "recipient_unavailable")
        self._notify()

    def _advance(self) -> datetime:
        now = self.clock.now()
        self._restore(now)
        if self._journal and self._journal[0][0] <= now:
            expired = []
            while self._journal and self._journal[0][0] <= now:
                _, key = self._journal.popleft()
                self._journal_rows -= len(self._commands.pop(key).row_ids)
                expired.append(key)
            self._save(expired=expired)
        while self._retired:
            key = next(iter(self._retired))
            if self._retired[key] > now:
                break
            del self._retired[key]
        while self._previews:
            key = next(iter(self._previews))
            if self._previews[key].expires_at > now:
                break
            del self._previews[key]
        recipient = self._recipient
        if recipient is not None and now - recipient.seen > CONTACT:
            self._disconnect(now)
        disabled = self._stopped or not self.enabled()
        if disabled:
            self._previews.clear()
        for kind in KINDS:
            if command := self._active.get(kind):
                if command.expires_at <= now:
                    self._finish(command, now, "expired", "expired")
                elif disabled:
                    reason = "recipient_unavailable" if self._stopped else "recipes_disabled"
                    self._finish(command, now, "cancelled", reason)
        return now

    def settings_changed(self) -> None:
        try:
            self._advance()
        except RecipeCommandError:
            pass  # Settings have already taken effect; journal errors surface on command operations.
        finally:
            self._notify()

    def stop(self) -> None:
        self._stopped = True
        try:
            self._disconnect(self.clock.now())
        except RecipeCommandError:
            pass  # A failed journal also fences all subsequent operations.
        finally:
            self._notify()

    def destinations(self) -> dict:
        self._advance()
        targets = self._recipient.targets if not self._stopped and self.enabled() and self._recipient else {}
        return {kind: asdict(targets.get(kind, UNAVAILABLE)) for kind in KINDS}

    def _destination(self, kind: str) -> _Target:
        if kind not in KINDS:
            raise _invalid()
        if not self.enabled():
            raise RecipeCommandError(403, "recipes_disabled", "Рецепти вимкнено.")
        if self._stopped or self._recipient is None:
            raise RecipeCommandError(503, "recipient_unavailable", "Немає активного зв’язку з Home Assistant.",
                                     destination=asdict(UNAVAILABLE))
        return self._recipient.targets[kind]

    def _check_destination(self, kind: str, *, destination: dict | None = None, epoch: object | None = None) -> _Target:
        target = self._destination(kind)
        if (epoch is not None and epoch is not self._epochs[kind]) or (destination is not None and destination != asdict(target)):
            raise RecipeCommandError(409, "target_changed", "Список змінився. Перегляньте рядки ще раз.",
                                     destination=asdict(target))
        if target.status != "ready":
            raise RecipeCommandError(409, "target_incompatible",
                                     "Список недоступний або несумісний. Виберіть сумісний Local to-do.",
                                     destination=asdict(target))
        return target

    def preview(self, kind: str, rows: Iterable[RecipeCommandRow], *,
                revalidate: Callable[[], Awaitable[None]] | None = None, destination: dict | None = None) -> dict:
        now = self._advance()
        target = self._check_destination(kind, destination=destination)
        immutable = tuple(rows)
        if not 1 <= len(immutable) <= MAX_ROWS or len({row.id for row in immutable}) != len(immutable):
            raise RecipeCommandError(400, "invalid_command_rows", "Немає придатного набору рядків для запису в HA.")
        if len(self._previews) == MAX_PREVIEWS:
            del self._previews[next(iter(self._previews))]
        key = str(uuid4())
        reconciliation = self._reconcile.get(kind)
        self._previews[key] = _Preview(kind, target, self._epochs[kind], immutable,
                                       now + PREVIEW_TTL, reconciliation, revalidate)
        return {"preview_id": key, "kind": kind, "destination": asdict(target),
                "rows": [asdict(row) for row in immutable], "reconciliation_required": reconciliation is not None}

    def _confirmable(self, key: str, reconcile: bool) -> _Preview:
        if not self.enabled():
            raise RecipeCommandError(403, "recipes_disabled", "Рецепти вимкнено.")
        if (preview := self._previews.get(key)) is None:
            raise RecipeCommandError(409, "preview_expired", "Перегляньте рядки ще раз.")
        self._check_destination(preview.kind, epoch=preview.epoch)
        blocker = self._reconcile.get(preview.kind)
        if blocker is not None and (not reconcile or blocker is not preview.reconciliation):
            raise RecipeCommandError(409, "reconciliation_required",
                                     "Звірте список Home Assistant і підтвердьте новий перегляд.")
        if preview.kind in self._active:
            raise RecipeCommandError(409, "command_pending", "Дочекайтеся результату попередньої команди HA.")
        return preview

    async def confirm(self, preview_id: str, *, reconcile: bool = False, selected: list[str] | None = None) -> dict:
        now = self._advance()
        if selected is not None and (not isinstance(selected, list) or not selected
                                     or any(not isinstance(row, str) for row in selected)
                                     or len(set(selected)) != len(selected)):
            raise _invalid()
        if command := self._commands.get(preview_id):
            if selected is not None and set(selected) != set(command.row_ids):
                raise _conflict()
            return command.status()
        preview = self._confirmable(preview_id, reconcile)
        rows = preview.rows
        if selected is not None:
            selected_ids = set(selected)
            rows = tuple(row for row in rows if row.id in selected_ids)
            if len(rows) != len(selected_ids):
                raise _invalid()
        if preview.revalidate is not None:
            await preview.revalidate()
            now = self._advance()
            if command := self._commands.get(preview_id):
                if tuple(row.id for row in rows) != command.row_ids:
                    raise _conflict()
                return command.status()
            self._confirmable(preview_id, reconcile)
        if len(self._commands) >= MAX_JOURNAL_COMMANDS or self._journal_rows + len(rows) > MAX_JOURNAL_ROWS:
            raise RecipeCommandError(503, "command_journal_full", "Журнал команд Home Assistant заповнено.")
        command = _Command(preview_id, preview.kind, self._recipient.session, preview.target.revision,
                           now + DEADLINE, tuple(row.id for row in rows), rows)
        del self._previews[preview_id]
        self._commands[preview_id] = self._active[preview.kind] = command
        self._journal_rows += len(rows)
        self._reconcile.pop(preview.kind, None)
        self._save(command)
        self._notify()
        return command.status()

    def status(self, command_id: str) -> dict:
        self._advance()
        if (command := self._commands.get(command_id)) is None:
            raise _unknown()
        return command.status()

    def _retire(self, session: str, now: datetime) -> None:
        self._retired.pop(session, None)
        self._retired[session] = now + RETENTION

    def _announce(self, session: str, targets: dict[str, _Target], now: datetime) -> None:
        recipient = self._recipient
        if recipient is None or recipient.session != session:
            if self._last_session is not None and self._last_session != session:
                self._retire(self._last_session, now)
            if recipient is not None:
                self._disconnect(now)
            self._recipient = _Recipient(session, targets, now)
            self._last_session = session
        else:
            for kind, target in targets.items():
                if target != recipient.targets[kind]:
                    self._invalidate(kind, now, "target_changed")
            recipient.targets = targets
            recipient.seen = now

    async def _claim(self, session: str, targets: dict[str, _Target], *, close: bool) -> dict | None:
        now = self._advance()
        if close:
            self._retire(session, now)
            if self._recipient is not None and self._recipient.session == session:
                self._disconnect(now)
            return None
        if self._stopped or session in self._retired:
            return None
        self._announce(session, targets, now)
        deadline = now + CLAIM_WAIT

        async def wait_until_deadline() -> None:
            await self.clock.sleep((deadline - self.clock.now()).total_seconds())

        timer = asyncio.create_task(wait_until_deadline())
        try:
            while self._advance() < deadline and not self._stopped:
                if self._recipient is None or self._recipient.session != session:
                    break
                for command in self._active.values():
                    if (command.session == session and command.rows is not None
                            and targets[command.kind] == self._recipient.targets[command.kind]):
                        delivery = command.delivery()
                        command.rows = None
                        self._save(command)
                        return delivery
                signal = asyncio.create_task(self._changed.wait())
                try:
                    done, _ = await asyncio.wait((timer, signal), return_when=asyncio.FIRST_COMPLETED)
                    if timer in done:
                        break
                finally:
                    signal.cancel()
                    await asyncio.gather(signal, return_exceptions=True)
        finally:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
        return None

    def _report(self, command_id: str, session: str, row: str | None, status: str) -> None:
        now = self._advance()
        if (command := self._commands.get(command_id)) is None:
            raise _unknown()
        if command.session != session or command.rows is not None:
            raise _conflict()
        if row is None and status == command.end_report:
            return
        if row is not None and (previous := command.reports.get(row)) is not None:
            if previous != status:
                raise _conflict()
            return
        if command.stopped is not None:
            # Only a final report for the already-authorized write may arrive after the fence closes.
            if row is None or row != command.in_flight or status == "ready":
                raise _conflict()
            command.reports[row] = status
            command.in_flight = None
            self._save(command)
            return
        recipient = self._recipient
        if recipient is None or recipient.session != session or recipient.targets[command.kind].revision != command.revision:
            raise _conflict()
        if row is None:
            if status not in {"error", "uncertain", "cancelled"}:
                raise _conflict()
            recipient.seen = now
            command.end_report = status
            self._finish(command, now, status)
            return
        if row != command.next_row:
            raise _conflict()
        if status == "ready":
            if command.in_flight is not None:
                raise _conflict()
            recipient.seen = now
            command.in_flight = row
            self._save(command)
            return
        if status == "added" and command.in_flight != row:
            raise _conflict()
        recipient.seen = now
        command.reports[row] = status
        command.in_flight = None
        if status not in POSITIVE or len(command.reports) == len(command.row_ids):
            self._finish(command, now, status)
        else:
            self._save(command)

    async def claim(self, request: web.Request) -> web.Response:
        try:
            data = await _request(request)
            if not {"session", "targets"} <= data.keys() <= {"session", "targets", "close"}:
                raise _invalid()
            session = _uuid(data["session"])
            close = data.get("close", False)
            raw = data["targets"]
            if not isinstance(close, bool) or not isinstance(raw, dict) or set(raw) != set(KINDS):
                raise _invalid()
            targets = {}
            for kind, item in raw.items():
                if (not isinstance(item, dict) or set(item) != {"revision", "name", "status"}
                        or any(not isinstance(value, str) or len(value) > 256 for value in item.values())
                        or (item["status"] == "ready" and (not item["revision"] or not item["name"]))):
                    raise _invalid()
                targets[kind] = _Target(**item)
            return web.json_response({"command": await self._claim(session, targets, close=close)}, headers=NO_STORE)
        except RecipeCommandError as exc:
            return web.json_response(exc.details, status=exc.status, headers=NO_STORE)

    async def result(self, request: web.Request) -> web.Response:
        try:
            data = await _request(request)
            if not {"session", "status"} <= data.keys() <= {"session", "row", "status"}:
                raise _invalid()
            status, row = data["status"], data.get("row")
            if not isinstance(status, str) or status not in RESULTS or ("row" in data and not isinstance(row, str)):
                raise _invalid()
            self._report(request.match_info["id"], _uuid(data["session"]), row, status)
            return web.json_response({"ok": True}, headers=NO_STORE)
        except RecipeCommandError as exc:
            return web.json_response(exc.details, status=exc.status, headers=NO_STORE)
