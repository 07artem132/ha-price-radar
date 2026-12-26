"""Спільна квота БД, не розмір диска Home Assistant. Викликається після перевірки адміністратора."""

from ..clock import Clock
from ..db import Database
from ..settings import InvalidSettings
from .capacity import configure_storage, measure_storage, storage_gate


async def storage_settings(database: Database, clock: Clock, data: dict | None) -> dict:
    if data is not None:
        if (data.keys() != {'revision', 'quota_bytes', 'reserve_bytes'}
                or any(type(n) is not int or not 0 <= n < 2**53 for n in data.values())
                or not 0 < data['reserve_bytes'] < data['quota_bytes']):
            raise InvalidSettings('invalid_catalog_storage')
    async with database.acquire() as conn, conn.transaction():
        if data is not None:
            revision = await conn.fetchval('''
                UPDATE catalog_storage_revision SET revision=revision+1 WHERE revision=$1 RETURNING revision
            ''', data['revision'])
            if revision is None:
                raise InvalidSettings('storage_changed', status=409)
            await configure_storage(conn, quota_bytes=data['quota_bytes'], reserve_bytes=data['reserve_bytes'])
        state = await conn.fetchrow('''
            SELECT revision, quota_bytes, reserve_bytes FROM catalog_storage_revision
            LEFT JOIN catalog_storage_policy USING (singleton) FOR SHARE OF catalog_storage_revision
        ''')
        size = await measure_storage(conn, now=clock.now())
        return {**state, 'database_bytes': size, 'reason': await storage_gate(conn)}
