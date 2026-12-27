"""Графіки з чинної історії та дисковий кеш карток пропозицій."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha1
from pathlib import Path
from threading import Lock

from .analysis import SUMMARY_HISTORY_DAYS, PricePoint, history_read_days, history_summary, history_window_start
from .clock import KYIV, Clock
from .db import Database
from .media import ImageCache
from .reference.presentation import ChartReference, ReferenceSeries, chart_reference
from .render import CHART_COLUMNS, render_card, render_history_chart

_LOGGER = logging.getLogger(__name__)


def _keep_column(points: list[PricePoint], *extrema: PricePoint | None) -> None:
    selected = {point["day"]: point for point in extrema if point is not None}
    points.extend(selected[day] for day in sorted(selected))


async def _chart_points(
    history: AsyncIterator[PricePoint], today: date, days: int | None, reference_start: date | None,
) -> tuple[int, int, list[PricePoint], list[PricePoint]]:
    start = history_window_start(today, days) if days is not None else None
    span = (today - start).days + 1 if start is not None else 0
    recent_start = history_window_start(today, SUMMARY_HISTORY_DAYS)
    points = []
    recent = []
    column = -1
    observed_days = 0
    first = last = low = high = old_low = old_high = None
    async for point in history:
        day, price, old = point["day"], point["price"], point["old_price"]
        if day >= recent_start:
            recent.append(point)
        if start is None:
            start = min(day, reference_start) if reference_start is not None else day
            span = (today - start).days + 1
        if day < start:
            continue
        observed_days += 1
        if span <= CHART_COLUMNS:
            points.append(point)
            continue
        # На кожному стовпці лишаємо межі та екстремуми обох цін.
        bucket = (day - start).days * CHART_COLUMNS // span
        if bucket != column:
            if first is not None:
                _keep_column(points, first, last, low, high, old_low, old_high)
            column = bucket
            first = last = low = high = point
            old_low = old_high = point if old is not None else None
        else:
            last = point
            if price < low["price"]:
                low = point
            if price > high["price"]:
                high = point
            if old is not None:
                if old_low is None or old < old_low["old_price"]:
                    old_low = point
                if old_high is None or old > old_high["old_price"]:
                    old_high = point
    if column != -1:
        _keep_column(points, first, last, low, high, old_low, old_high)
    if not span and reference_start is not None:
        span = (today - reference_start).days + 1
    return span, observed_days, points, recent


class RenderCache:
    def __init__(self, directory: Path, database: Database, clock: Clock) -> None:
        self._directory = directory
        self._database = database
        self._clock = clock
        self._render_lock = Lock()
        self._card_locks = tuple(asyncio.Lock() for _ in range(16))

    async def chart(
        self, product_key: str, scope_id: str, today: date, days: int | None, *,
        reference: Sequence[ReferenceSeries], chain_names: dict[str, str],
    ) -> bytes | None:
        chain = product_key.partition(":")[0]
        external = chart_reference(reference, chain=chain, start=history_window_start(today, days), end=today,
                                   chain_names=chain_names)
        oldest = min((row.points[0][0] for row in external), default=None) if days is None else None
        async with self._database.iter_history(product_key, scope_id, today, history_read_days(days)) as history:
            span, observed_days, points, recent = await _chart_points(history, today, days, oldest)
        if not points and not external:
            return None
        return await asyncio.to_thread(self._draw_chart, points, recent, today, span, observed_days, external)

    def _draw_chart(
        self, points: list[PricePoint], recent: list[PricePoint], today: date, days: int, observed_days: int,
        external: Sequence[ChartReference],
    ) -> bytes:
        summary = history_summary(recent, today)
        with self._render_lock:
            return render_history_chart(points, today=today, days=days, ref_price=summary["ref_price"],
                                        pre_promo_min=summary["pre_promo_min"], observed_days=observed_days,
                                        external=external)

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
            scope = offer["product_key"], scope_id
            histories = await self._database.history_batch((scope,), observed, 90, completed_only=True)
            old = offer["old_price"]
            point: PricePoint = {"day": observed, "price": Decimal(str(offer["price"])),
                                 "old_price": Decimal(str(old)) if old is not None else None}
            # За день пропозиції використовуємо її знімок, а не пізнішу денну ціну.
            history = histories.get(scope)
            if history is None:
                history = [point]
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
