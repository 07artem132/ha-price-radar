"""Контроль TimescaleDB для денних цін; інсталяція розширення належить адміністратору."""

import re
from collections.abc import Collection
from datetime import date, timedelta

from asyncpg import Connection, PostgresError

from .history.retention import CATALOG_DAYS_SQL, HISTORY_DAYS_SQL
from .settings import CATALOG_COMPRESSION_AFTER, CATALOG_COMPRESSION_ENABLED

MIGRATION = 46

_REQUIRED_API = (
    "create_hypertable", "add_compression_policy", "remove_compression_policy",
    "add_retention_policy", "remove_retention_policy", "alter_job", "run_job",
)

_EXTENSION_SQL = """
    SELECT e.oid, e.extversion, n.oid AS namespace, quote_ident(n.nspname) AS api
    FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
    WHERE e.extname = 'timescaledb'
"""


async def lock(connection: Connection, schema: str) -> None:
    await connection.execute("SELECT pg_advisory_xact_lock(hashtext($1))", schema)


async def _create(connection: Connection, api: str, table: str, *, migrate_data: bool) -> None:
    await connection.execute(f"""
        SELECT {api}.create_hypertable($1::text::regclass, 'day'::name,
            chunk_time_interval => INTERVAL '7 days', create_default_indexes => false,
            migrate_data => $2::boolean)
        """, table, migrate_data)


async def _enable_compression(connection: Connection, table: str) -> None:
    await connection.execute(f"""
        ALTER TABLE {table} SET (timescaledb.compress,
            timescaledb.compress_segmentby = 'product_key, scope_id',
            timescaledb.compress_orderby = 'day DESC')
        """)


async def _add_policy(connection: Connection, api: str, table: str, days: int, *, compression: bool) -> int:
    routine, argument = ("add_compression_policy", "compress_after") if compression else (
        "add_retention_policy", "drop_after")
    return await connection.fetchval(f"""
        SELECT {api}.{routine}($1::text::regclass, {argument} => $2::interval,
            initial_start => now() + INTERVAL '1 day', timezone => 'Europe/Kyiv')
        """, table, timedelta(days=days))


async def eligibility(connection: Connection) -> tuple[str | None, str | None]:
    extension = await connection.fetchrow(_EXTENSION_SQL)
    if extension is None:
        return None, "timescaledb_not_installed"
    version = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", extension["extversion"])
    if version is None or tuple(map(int, version.groups())) < (2, 31, 0):
        return None, "timescaledb_version_unsupported"
    if await connection.fetchval("SELECT current_setting('timescaledb.license', true)") != "timescale":
        return None, "timescaledb_community_required"
    if not await connection.fetchval("""
        SELECT has_schema_privilege($1::oid, 'USAGE')
            AND has_schema_privilege(to_regnamespace('timescaledb_information'), 'USAGE')
            AND has_table_privilege(to_regclass('timescaledb_information.jobs'), 'SELECT')
            AND pg_has_role((SELECT relowner FROM pg_class WHERE oid = 'prices'::regclass), 'USAGE')
            AND (SELECT rolcanlogin FROM pg_roles WHERE rolname = current_user)
            AND current_setting('timescaledb.enable_dml_decompression', true) = 'on'
            AND current_setting('timescaledb.restoring', true) = 'off'
            AND current_setting('timescaledb.max_background_workers', true)::int >= 3
            AND current_setting('max_worker_processes')::int >= 3
            AND NOT EXISTS (
                SELECT FROM unnest($3::text[]) AS required(name)
                WHERE NOT EXISTS (
                    SELECT FROM pg_proc p JOIN pg_depend d ON d.objid = p.oid
                    WHERE d.classid = 'pg_proc'::regclass AND d.refclassid = 'pg_extension'::regclass
                        AND d.deptype = 'e' AND d.refobjid = $2::oid
                        AND p.pronamespace = $1 AND p.proname = required.name
                        AND has_function_privilege(p.oid, 'EXECUTE')
                )
            )
        """, extension["namespace"], extension["oid"], _REQUIRED_API):
        return None, "timescaledb_configuration_or_privileges"

    # Глухий savepoint перевіряє встановлений API/feature flags під роллю add-on,
    # не торкаючись реальних цін. Незвичні помилки не є причиною для fallback.
    api = extension["api"]
    probe = "_history_storage_probe"
    savepoint = connection.transaction()
    await savepoint.start()
    try:
        await connection.execute(f"CREATE TABLE {probe} (day date NOT NULL, product_key text, scope_id text)")
        await _create(connection, api, probe, migrate_data=False)
        await _enable_compression(connection, probe)
        await _add_policy(connection, api, probe, CATALOG_COMPRESSION_AFTER.default, compression=True)
        retention = await _add_policy(connection, api, probe, 365, compression=False)
        await connection.execute(f"SELECT 1 FROM {api}.alter_job($1, scheduled => false)", retention)
    except PostgresError as exc:
        if exc.sqlstate not in {"0A000", "42501"}:
            raise
        return None, "timescaledb_configuration_or_privileges"
    finally:
        await savepoint.rollback()
    return api, None


async def price_chunk_oids(connection: Connection, schema: str) -> list[int]:
    """Фізичні таблиці цін поза власною схемою, зокрема стиснені тижні TimescaleDB 2.31."""
    if not await connection.fetchval("""
        SELECT count(*) = 2 FROM pg_extension e
        JOIN pg_depend d ON d.refclassid = 'pg_extension'::regclass AND d.refobjid = e.oid AND d.deptype = 'e'
        JOIN pg_class c ON d.classid = 'pg_class'::regclass AND c.oid = d.objid
        JOIN pg_attribute a ON a.attrelid = c.oid
        WHERE e.extname = 'timescaledb' AND c.relnamespace = to_regnamespace('_timescaledb_catalog')
            AND (c.relname, a.attname) IN (('chunk', 'relid'), ('compression_settings', 'compress_relid'))
            AND has_schema_privilege(c.relnamespace, 'USAGE') AND has_table_privilege(c.oid, 'SELECT')
        """):
        return []
    # Стиснена таблиця не успадковує prices. Її підтверджує лише зв’язок із власним тижнем.
    return await connection.fetchval("""
        SELECT ARRAY(
            SELECT rel FROM pg_inherits i
            JOIN _timescaledb_catalog.chunk c ON c.relid = i.inhrelid
            LEFT JOIN _timescaledb_catalog.compression_settings s ON s.relid = i.inhrelid
            CROSS JOIN LATERAL (VALUES (i.inhrelid), (s.compress_relid::oid)) AS physical(rel)
            WHERE i.inhparent = to_regclass(format('%I.prices', $1::text)) AND rel IS NOT NULL
        )
        """, schema)


async def reserve_chunks(connection: Connection, days: Collection[date] | None) -> None:
    # Під час створення chunk TimescaleDB копіює FK до products. Два скани з
    # RowExclusive на products не можуть одночасно підвищити цей замок після
    # захоплення гіпертаблиці. Випереджаємо DDL лише для відсутнього тижня.
    # Архів може відновлювати довільні роки в одній транзакції.
    if days is None or await connection.fetchval("""
        SELECT EXISTS (
            SELECT FROM unnest($1::date[]) d(day)
            WHERE NOT EXISTS (
                SELECT FROM timescaledb_information.chunks c
                WHERE c.hypertable_schema = current_schema() AND c.hypertable_name = 'prices'
                  AND c.range_start <= d.day::timestamp AT TIME ZONE 'UTC'
                  AND c.range_end > d.day::timestamp AT TIME ZONE 'UTC'
            )
        )
        """, days):
        await connection.execute("LOCK TABLE products IN SHARE ROW EXCLUSIVE MODE")


async def convert(connection: Connection, api: str) -> None:
    """Виклик лише в транзакції під lock; таблиці блокуються в порядку FK."""
    await connection.execute("LOCK TABLE products IN SHARE ROW EXCLUSIVE MODE")
    await connection.execute("LOCK TABLE prices IN ACCESS EXCLUSIVE MODE")
    await _create(connection, api, "prices", migrate_data=True)
    await _enable_compression(connection, "prices")
    await reconcile(connection, api)


async def extension_api(connection: Connection) -> str:
    api = await connection.fetchval(f"SELECT api FROM ({_EXTENSION_SQL}) AS extension")
    if api is None:
        raise PostgresError("TimescaleDB required for migrated history")
    return api


async def reconcile(connection: Connection, api: str, *, run_retention_on: date | None = None) -> None:
    """Синхронізує Jobs API з чинними (не pending) значеннями D2/D5."""
    policy = await connection.fetchrow(f"""
        SELECT {HISTORY_DAYS_SQL} AS watch_days, {CATALOG_DAYS_SQL} AS catalog_days,
            COALESCE((SELECT value::boolean FROM settings WHERE key = $1), $2) AS compress,
            COALESCE((SELECT value::int FROM settings WHERE key = $3), $4) AS compression_days,
            (CURRENT_TIMESTAMP AT TIME ZONE 'Europe/Kyiv')::date AS today
        """, f"policy.{CATALOG_COMPRESSION_ENABLED.key}", CATALOG_COMPRESSION_ENABLED.default,
        f"policy.{CATALOG_COMPRESSION_AFTER.key}", CATALOG_COMPRESSION_AFTER.default)
    watch, catalog = policy["watch_days"], policy["catalog_days"]
    retention = max(watch, catalog) if watch is not None and catalog is not None else None
    today = policy["today"]
    # Більші строки ще не можуть зачепити жодної дати застосунку.
    # Не передаємо довільне число днів у native віднімання від дати.
    compression = policy["compression_days"]
    if not policy["compress"] or compression >= today.toordinal():
        compression = None
    jobs = {job["proc_name"]: job for job in await connection.fetch("""
        SELECT job_id, proc_name, scheduled, (config ->> 'compress_after')::interval AS compress_after,
            (config ->> 'drop_after')::interval AS drop_after
        FROM timescaledb_information.jobs
        WHERE hypertable_schema = current_schema() AND hypertable_name = 'prices'
            AND proc_schema = '_timescaledb_functions' AND proc_name IN ('policy_compression', 'policy_retention')
        """)}

    for name, days, argument, scheduled in (
        ("compression", compression, "compress_after", True),
        ("retention", retention, "drop_after", False),
    ):
        job = jobs.get(f"policy_{name}")
        if job is not None and (days is None or job[argument] != timedelta(days=days)):
            await connection.execute(f"SELECT {api}.remove_{name}_policy('prices'::regclass)")
            job = None
        if days is None:
            continue
        if job is None:
            job_id = await _add_policy(connection, api, "prices", days, compression=scheduled)
        else:
            job_id = job["job_id"]
        if (job is None and not scheduled) or (job is not None and job["scheduled"] != scheduled):
            await connection.execute(f"SELECT 1 FROM {api}.alter_job($1, scheduled => $2)", job_id, scheduled)
        if (name == "retention" and run_retention_on is not None
                and today <= run_retention_on and days < today.toordinal()):
            # Лише наш планувальник, під тим самим lock, що зміна політики: жодних
            # незалежних фонових видалень за вже нечинними (коротшими) строками.
            await connection.execute("SET LOCAL TIME ZONE 'Europe/Kyiv'")
            await connection.execute(f"CALL {api}.run_job($1)", job_id)
