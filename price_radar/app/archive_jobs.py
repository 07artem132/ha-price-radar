"""Обмежений журнал операцій власного архіву в схемі Цінового радара."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from uuid import uuid4

from asyncpg import Connection

from .archive_format import ArchiveInputError
from .db import Database, DatabaseUnavailable

_LOGGER = logging.getLogger(__name__)
_KEEP = 32
_LIMIT = {"import": 1, "export": 2}
_BUSY = {"import": "Імпорт уже триває.", "export": "Експорт уже триває."}
_INTERRUPTED = "Add-on перезапущено. Перевірте файл або повторіть імпорт."
_CANCELLED = "Операцію архіву скасовано."
_UNAVAILABLE = {"error": "Журнал операцій архіву недоступний."}
_NOT_FOUND = {"error": "Операцію архіву не знайдено."}
_LOCK_SCOPE = "'archive_jobs'::regclass::oid::integer"


@dataclass(slots=True)
class ArchiveJob:
    action: str
    id: str = field(default_factory=lambda: uuid4().hex)
    phase: str = "starting"
    processed: int = 0
    total: int | None = None
    task: asyncio.Task | None = None
    ready: asyncio.Future | None = None
    finishing: bool = False
    cancel_requested: bool = False

    def progress(self, phase: str, processed: int = 0, total: int | None = None) -> None:
        self.phase, self.processed, self.total = phase, processed, total

    def status(self) -> dict:
        return {"id": self.id, "action": self.action, "state": "running", "phase": self.phase,
                "processed": self.processed, "total": self.total}

    def finish(self, state: str, http_status: int, payload: dict) -> dict:
        return {**self.status(), "state": state, "http_status": http_status,
                **({"result": payload} if state == "completed" else payload)}


class ArchiveJobs:
    def __init__(self, database: Database, remove_partials: Callable[[list[str]], Awaitable[None]]) -> None:
        self._database = database
        self._remove_partials = remove_partials
        self._active: dict[str, ArchiveJob] = {}
        self._available = False

    async def open(self) -> None:
        async with self._database.acquire() as connection:
            # Історичні набори міграцій відкриваються без підтримки операцій архіву.
            self._available = bool(await connection.fetchval("SELECT to_regclass('archive_jobs')"))
            if self._available:
                async with connection.transaction():
                    await self._lock_journal(connection)
                    exports = await self._recover(connection, startup=True)
                if exports:
                    await self._remove_partials(exports)

    @staticmethod
    async def _lock_journal(connection: Connection) -> None:
        # Нуль зарезервовано для коротких змін журналу; решта ключів — живі сеанси операцій.
        await connection.execute(f"SELECT pg_advisory_xact_lock({_LOCK_SCOPE}, 0)")

    async def _recover(self, connection: Connection, *, startup: bool = False) -> list[str]:
        pending = await connection.fetch(f"""
            SELECT id, action FROM archive_jobs
            WHERE terminal IS NULL AND pg_try_advisory_xact_lock({_LOCK_SCOPE}, seq)
            """)
        exports = []
        if startup:
            # Інший процес міг уже позначити операцію, не маючи доступу до її /share.
            exports.extend(await connection.fetchval("""
                SELECT COALESCE(array_agg(id), ARRAY[]::text[]) FROM archive_jobs
                WHERE action = 'export' AND terminal->>'state' = 'interrupted'
                """))
        for job_id, action in pending:
            terminal = ArchiveJob(action, id=job_id).finish("interrupted", 503, {"error": _INTERRUPTED})
            await self._record(connection, job_id, terminal)
            if action == "export":
                exports.append(job_id)
        if pending:
            await self._trim(connection)
        return exports

    async def _admit(self, connection: Connection, job: ArchiveJob) -> bool:
        async with connection.transaction():
            await self._lock_journal(connection)
            exports = await self._recover(connection)
            count = await connection.fetchval(
                "SELECT count(*) FROM archive_jobs WHERE terminal IS NULL AND action = $1", job.action,
            )
            admitted = count < _LIMIT[job.action]
            if admitted:
                seq = await connection.fetchval(
                    "INSERT INTO archive_jobs (id, action) VALUES ($1, $2) RETURNING seq", job.id, job.action,
                )
                # До commit і відповіді 202. PostgreSQL звільнить замок лише після виходу сеансу.
                await connection.execute(f"SELECT pg_advisory_lock({_LOCK_SCOPE}, $1)", seq)
        if exports:
            await self._remove_partials(exports)
        return admitted

    @staticmethod
    async def _trim(connection: Connection) -> None:
        await connection.execute("""
            DELETE FROM archive_jobs WHERE seq IN (
                SELECT seq FROM archive_jobs WHERE terminal IS NOT NULL ORDER BY finished_seq DESC OFFSET $1
            )
            """, _KEEP)

    @staticmethod
    async def _record(connection: Connection, job_id: str, terminal: dict) -> bool:
        return bool(await connection.fetchval("""
            UPDATE archive_jobs SET terminal = $2, finished_seq = nextval('archive_jobs_finished_seq')
            WHERE id = $1 AND terminal IS NULL RETURNING true
            """, job_id, terminal))

    async def _finish(self, connection: Connection, job: ArchiveJob, terminal: dict) -> dict:
        await self._lock_journal(connection)
        if not await self._record(connection, job.id, terminal):
            # Скасування могло надійти вже після фіксації імпорту.
            return await connection.fetchval("SELECT terminal FROM archive_jobs WHERE id = $1", job.id) or terminal
        await self._trim(connection)
        return terminal

    async def complete_import(self, connection: Connection, job: ArchiveJob, result: dict) -> None:
        # Підсумок і власні точки стають видимі разом або разом відкочуються.
        await self._finish(connection, job, job.finish("completed", 200, result))

    async def status(self, job_id: str) -> tuple[int, dict]:
        if not self._available or self._database.state != "ok":
            return 503, _UNAVAILABLE
        try:
            async with self._database.acquire() as connection:
                row = await connection.fetchrow("SELECT action, terminal FROM archive_jobs WHERE id = $1", job_id)
                if row is not None and row["terminal"] is None:
                    if job := self._active.get(job_id):
                        return 200, job.status()
                    async with connection.transaction():
                        await self._lock_journal(connection)
                        exports = await self._recover(connection)
                        row = await connection.fetchrow("SELECT action, terminal FROM archive_jobs WHERE id = $1", job_id)
                    if exports:
                        await self._remove_partials(exports)
        except DatabaseUnavailable:
            return 503, _UNAVAILABLE
        if row is None:
            return 404, _NOT_FOUND
        return 200, row["terminal"] or ArchiveJob(row["action"], id=job_id).status()

    async def cancel(self, job_id: str) -> tuple[int, dict]:
        status, operation = await self.status(job_id)
        if status != 200 or operation["state"] != "running":
            return status, operation
        job = self._active.get(job_id)
        if job is None:
            return 409, {"error": "Операція виконується в іншому екземплярі add-on’а."}
        if not job.finishing and not job.cancel_requested:
            job.cancel_requested = True
            job.task.cancel()
        return 200, await asyncio.shield(job.task)

    def start(self, action: str, run: Callable[[ArchiveJob, Connection], Awaitable[dict]]) -> tuple[int, ArchiveJob | dict]:
        if not self._available or self._database.state != "ok":
            return 503, _UNAVAILABLE
        if sum(job.action == action for job in self._active.values()) >= _LIMIT[action]:
            return 409, {"error": _BUSY[action]}
        job = ArchiveJob(action, ready=asyncio.get_running_loop().create_future())
        job.task = asyncio.create_task(self._run(job, run), name=f"archive-{action}-{job.id}")
        self._active[job.id] = job
        return 202, job

    async def _run(self, job: ArchiveJob, run: Callable[[ArchiveJob, Connection], Awaitable[dict]]) -> dict:
        try:
            async with self._database.archive_connection() as connection:
                if not await self._admit(connection, job):
                    return job.finish("failed", 409, {"error": _BUSY[job.action]})
                job.ready.set_result(True)
                terminal = await self._process(job, connection, run)
                job.finishing = True
                if job.action == "export" or terminal["state"] != "completed":
                    async with connection.transaction():
                        terminal = await self._finish(connection, job, terminal)
                return terminal
        except DatabaseUnavailable:
            return job.finish("failed", 503, _UNAVAILABLE)
        finally:
            if not job.ready.done():
                job.ready.set_result(False)
            self._active.pop(job.id)

    @staticmethod
    async def _process(job: ArchiveJob, connection: Connection,
                       run: Callable[[ArchiveJob, Connection], Awaitable[dict]]) -> dict:
        try:
            async with asyncio.timeout(24 * 60 * 60):
                result = await run(job, connection)
            return job.finish("completed", 200, result)
        except asyncio.CancelledError:
            if job.cancel_requested:
                return job.finish("cancelled", 409, {"error": _CANCELLED})
            return job.finish("interrupted", 503, {"error": _INTERRUPTED})
        except TimeoutError:
            return job.finish("failed", 503, {
                "error": "Вичерпано час обробки архіву. Перевірте файл або повторіть імпорт.",
            })
        except (OSError, ArchiveInputError) as exc:
            if job.action == "export":
                return job.finish("failed", 500, {"error": "Не вдалося записати власний архів."})
            if isinstance(exc, FileNotFoundError):
                return job.finish("failed", 404, {"error": "Файл архіву не знайдено."})
            if isinstance(exc, ArchiveInputError):
                return job.finish("failed", 400, {"error": str(exc)})
            return job.finish("failed", 500, {"error": "Не вдалося прочитати власний архів."})
        except DatabaseUnavailable:
            return job.finish("failed", 503, {"error": "PostgreSQL недоступний."})
        except Exception as exc:
            _LOGGER.error("Операція архіву %s завершилася помилкою %s.", job.action, type(exc).__name__)
            return job.finish("failed", 500, {"error": "Не вдалося завершити операцію архіву."})

    async def close(self) -> None:
        active = tuple(self._active.values())
        await asyncio.gather(*(job.ready for job in active))
        for job in active:
            if not job.task.done() and not job.finishing and not job.cancel_requested:
                job.task.cancel()
        await asyncio.gather(*(job.task for job in active))
