"""Кеш графіків між сканами і дисковий кеш карток пропозицій."""

import asyncio
import os
from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha1
from pathlib import Path
from threading import Lock

from .analysis import PricePoint, history_summary
from .clock import KYIV, Clock
from .db import DEAL_RETENTION, Database
from .media import ImageCache
from .render import render_card, render_chart

CHART_LIMIT = 128
CARD_AGE = DEAL_RETENTION.total_seconds()


class RenderCache:
    def __init__(self, directory: Path, database: Database, clock: Clock) -> None:
        self._directory = directory
        self._database = database
        self._clock = clock
        self._render_lock = Lock()
        self._chart_lock = asyncio.Lock()
        self._card_locks = tuple(asyncio.Lock() for _ in range(16))
        self._chart_scan: str | None = None
        self._charts: OrderedDict[tuple[str, str, int], bytes] = OrderedDict()

    async def chart(self, product_key: str, scope_id: str, days: int) -> bytes | None:
        key = (product_key, scope_id, days)
        async with self._chart_lock:
            scan = await self._database.last_scan()
            if scan != self._chart_scan:
                self._charts.clear()
                self._chart_scan = scan
            if key in self._charts:
                self._charts.move_to_end(key)
                return self._charts[key]
            today = self._clock.today()
            history = await self._database.history(product_key, scope_id, today)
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
        digest = sha1(deal_id.encode(), usedforsecurity=False).hexdigest()
        async with self._card_locks[int(digest[0], 16)]:
            snapshot = await self._database.card_snapshot(deal_id)
            if snapshot is None:
                return None
            path = self._directory / f"{digest}.png"
            if (body := await asyncio.to_thread(self._read_card, path)) is not None:
                return body
            created, deal = snapshot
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

    def _read_card(self, path: Path) -> bytes | None:
        try:
            if self._clock.now().timestamp() - path.stat().st_mtime < CARD_AGE:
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

    async def prune_cards(self) -> None:
        await asyncio.to_thread(self._prune_cards)

    def _prune_cards(self) -> None:
        with self._render_lock:
            cutoff = self._clock.now().timestamp() - CARD_AGE
            for path in self._directory.glob("*.png"):
                if path.stat().st_mtime <= cutoff:
                    path.unlink()
