"""Кеш графіків між сканами і дисковий кеш карток пропозицій."""

import asyncio
import logging
import os
from collections import OrderedDict
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha1
from pathlib import Path
from threading import Lock

from .analysis import PricePoint, history_summary
from .clock import KYIV, Clock
from .db import Database
from .media import ImageCache
from .render import render_card, render_chart

CHART_LIMIT = 128
_LOGGER = logging.getLogger(__name__)


class RenderCache:
    def __init__(self, directory: Path, database: Database, clock: Clock) -> None:
        self._directory = directory
        self._database = database
        self._clock = clock
        self._render_lock = Lock()
        self._chart_lock = asyncio.Lock()
        self._card_locks = tuple(asyncio.Lock() for _ in range(16))
        self._chart_version: tuple[date, str | None, int | None] | None = None
        self._charts: OrderedDict[tuple[str, str, int], bytes] = OrderedDict()

    async def chart(self, product_key: str, scope_id: str, days: int) -> bytes | None:
        key = (product_key, scope_id, days)
        async with self._chart_lock:
            today = self._clock.today()
            version = (today, *await self._database.chart_generation())
            if version != self._chart_version:
                self._charts.clear()
                self._chart_version = version
            if key in self._charts:
                self._charts.move_to_end(key)
                return self._charts[key]
            history = await self._database.history(product_key, scope_id, today, max(days, 90))
            if not history or (today - history[-1]["day"]).days >= days:
                return None
            body = await asyncio.to_thread(self._draw_chart, history, today, days)
            self._charts[key] = body
            if len(self._charts) > CHART_LIMIT:
                self._charts.popitem(last=False)
            return body

    def _draw_chart(self, history: list[PricePoint], today: date, days: int) -> bytes:
        summary = history_summary(history, today)
        with self._render_lock:
            return render_chart(history, today=today, days=days, ref_price=summary["ref_price"],
                                pre_promo_min=summary["pre_promo_min"])

    async def card(self, deal_id: str, images: ImageCache) -> bytes | None:
        async with self._card_locks[hash(deal_id) % len(self._card_locks)]:
            snapshot = await self._database.card_snapshot(deal_id)
            if snapshot is None:
                return None
            first_seen, created, deal, retention_days = snapshot
            digest = sha1(f"{deal_id}:{first_seen.isoformat()}".encode(), usedforsecurity=False).hexdigest()
            path = self._directory / f"{digest}.png"
            if (body := await asyncio.to_thread(self._read_card, path, retention_days)) is not None:
                return body
            today = created.astimezone(KYIV).date()
            offer = deal["offer"]
            scope_id = "*" if offer["price_scope"] == "chain" else offer["store_id"]
            observed = datetime.fromisoformat(offer["seen_at"]).astimezone(KYIV).date()
            history = await self._database.history(offer["product_key"], scope_id, observed, 90)
            old = offer["old_price"]
            point: PricePoint = {"day": observed, "price": Decimal(str(offer["price"])),
                                 "old_price": Decimal(str(old)) if old is not None else None}
            # Пізніший скан того самого дня міг перезаписати щоденну ціну.
            if history and history[-1]["day"] == observed:
                history[-1] = point
            else:
                history.append(point)
            source = offer.get("image")
            photo = await images.get(source) if source else None
            return await asyncio.to_thread(self._draw_card, path, deal, history, photo, today)

    def _read_card(self, path: Path, retention_days: int) -> bytes | None:
        try:
            if path.stat().st_mtime > self._card_cutoff(retention_days):
                return path.read_bytes()
        except FileNotFoundError:
            pass
        return None

    def _draw_card(self, path: Path, deal: dict, history: list[PricePoint], photo: bytes | None, today: date) -> bytes:
        with self._render_lock:
            body = render_card(deal, history, photo, today=today)
            self._directory.mkdir(parents=True, exist_ok=True)
            pending = self._directory / ".card.tmp"
            pending.write_bytes(body)
            now = self._clock.now().timestamp()
            os.utime(pending, (now, now))
            pending.replace(path)
            return body

    def _card_cutoff(self, retention_days: int) -> float:
        return (self._clock.now() - timedelta(days=retention_days)).timestamp()

    async def prune_cards(self) -> None:
        days = await self._database.deal_retention_days()
        await asyncio.to_thread(self._prune_cards, self._card_cutoff(days))

    def _prune_cards(self, cutoff: float) -> None:
        with self._render_lock:
            for path in self._directory.glob("*.png"):
                try:
                    if path.stat().st_mtime <= cutoff:
                        path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    _LOGGER.warning("Не вдалося видалити прострочену картку %s", path.name)
