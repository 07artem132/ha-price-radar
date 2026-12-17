"""Збір доказів цілей поверх чинного скану, без додаткового пошуку."""

import asyncio
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, time, timedelta
from threading import Event
from time import monotonic

from .clock import KYIV, Clock
from .discovery import Discovery
from .plan_inputs import _within_budget
from .providers.atb import AtbProvider
from .providers.avrora import AvroraProvider
from .providers.base import Offer, Provider, ProviderError, Stock, Store
from .providers.eva import EvaProvider
from .target_evaluation import TARGET_AGE, Location, References, TargetResult, cell_specs, evaluate_unit, public_fact
from .target_list import evaluate_list


class TargetScan:
    def __init__(self, rows: Sequence[Mapping]) -> None:
        self.rows = rows
        self.definitions = [row["definition"] for row in rows]
        self.list_definitions = [definition for definition in self.definitions if definition["kind"] == "list"]
        self.watches: dict[Location, set[int]] = defaultdict(set)
        for definition in self.definitions:
            for item, store, _ in cell_specs(definition):
                self.watches[store["chain"], store["store_id"]].add(item["watch_id"])
        self.public: dict[Location, dict[str, tuple[Offer | None, datetime]]] = defaultdict(dict)
        self.stock: dict[Location, dict[str, tuple[Stock, datetime, datetime | None]]] = defaultdict(dict)
        self.pickup: dict[Location, dict[str, dict]] = defaultdict(dict)

    def needed(self, location: Location, active: Mapping[str, Mapping[int, str | None]]) -> set[str]:
        if (watches := self.watches.get(location)) is None:
            return set()
        return {key for key, positions in active.items() if not watches.isdisjoint(positions)}

    def record_stock(self, store: Store, offers: Sequence[Offer], stocks: Mapping[str, Stock], at: datetime,
                     provider: Provider) -> None:
        location = store.chain, store.store_id
        if (public := self.public.get(location)) is None:
            return
        cached = isinstance(provider, (AtbProvider, AvroraProvider))
        for offer in offers:
            if offer.product_key not in public:
                continue
            value = stocks.get(offer.product_key, "unknown")
            until = provider.availability_until(store, offer.product_id) if cached and value != "unknown" else None
            self.stock[location][offer.product_key] = value, at, until

    async def collect(self, stores: Sequence[Store], discovery: Discovery, clock: Clock, refs: References) -> None:
        async def check(store: Store, offers: list[Offer]) -> None:
            provider = discovery.registry[store.chain].provider
            started = clock.now()
            try:
                stocks = await provider.availability(store, offers)
            except (ProviderError, TimeoutError) as exc:
                if isinstance(exc, ProviderError):
                    discovery.record_provider_result(store.chain, exc)
                stocks = {}
            self.record_stock(store, offers, stocks, started, provider)

        pickup_keys = defaultdict(set)
        for definition in self.list_definitions:
            for _, store, cell in cell_specs(definition):
                if store["chain"] == "eva" and (reference := refs.get(cell)) is not None:
                    pickup_keys[store["chain"], store["store_id"]].update(reference[2])

        async def pickup(store: Store, offers: list[Offer]) -> None:
            provider = discovery.registry[store.chain].provider
            assert isinstance(provider, EvaProvider)
            location = store.chain, store.store_id
            for offer in offers:
                stock = self.stock.get(location, {}).get(offer.product_key)
                if (stock[0] if stock is not None else offer.stock) not in ("in_stock", "running_out"):
                    continue
                until = datetime.combine(clock.today() + timedelta(days=1), time(), KYIV)
                try:
                    terms = await provider.pickup_terms(store, offer.product_id)
                except (ProviderError, TimeoutError) as exc:
                    if isinstance(exc, ProviderError):
                        discovery.record_provider_result(store.chain, exc)
                    continue
                if terms is not None and terms.fee >= 0 and (terms.free_from is None or terms.free_from >= 0):
                    self.pickup[location][offer.product_key] = {
                        "fee": str(terms.fee), "free_from": str(terms.free_from) if terms.free_from is not None else None,
                        "until": until.isoformat(),
                    }

        async def collect() -> None:
            await asyncio.gather(*(check(store, offers) for store, offers in work))
            await asyncio.gather(*(pickup(store, offers) for store, offers in pickup_work))

        work, pickup_work = [], []
        for store in stores:
            location = store.chain, store.store_id
            if not (public := self.public.get(location)):
                continue
            known = self.stock.get(location, {})
            cached = isinstance(discovery.registry[store.chain].provider, (AtbProvider, AvroraProvider))
            offers = [offer for key, (offer, _) in public.items() if offer is not None and key not in known
                      and (offer.stock == "unknown" or cached)]
            if (keys := pickup_keys.get(location)) is not None:
                candidates = [offer for key, (offer, _) in public.items()
                              if key in keys and offer is not None and offer.pickup_mode == "online_pickup"]
                if candidates:
                    pickup_work.append((store, candidates))
            if offers:
                work.append((store, offers))
                if cached:
                    # Кешована ознака без підтвердженої межі не є фактом цього магазину.
                    self.stock[location].update({offer.product_key: ("unknown", clock.now(), None) for offer in offers})
        if work or pickup_work:
            await _within_budget(collect(), clock, 20)

    async def results(self, refs: References, stores: Sequence[Store], scanned: set[str], failed: set[str],
                      now: datetime) -> list[TargetResult]:
        if not self.list_definitions:
            return self._results(refs, stores, scanned, failed, now, None)
        cancelled = Event()
        try:
            return await asyncio.to_thread(self._results, refs, stores, scanned, failed, now, cancelled)
        finally:
            cancelled.set()

    def _results(self, refs: References, stores: Sequence[Store], scanned: set[str], failed: set[str],
                 now: datetime, cancelled: Event | None) -> list[TargetResult]:
        deadline = monotonic() + 2

        def expired() -> bool:
            return cancelled is not None and (cancelled.is_set() or monotonic() >= deadline)

        locations = {(store.chain, store.store_id) for store in stores}
        proofs: dict[Location, dict[str, dict]] = defaultdict(dict)
        for location, offers in self.public.items():
            stock = self.stock.get(location, {})
            for key, (offer, at) in offers.items():
                if key in stock:
                    value, stock_at, until = stock[key]
                    proof = public_fact(offer, at, stock=value, stock_at=stock_at, stock_until=until)
                else:
                    proof = public_fact(offer, at)
                if "price" in proof and (pickup := self.pickup.get(location, {}).get(key)) is not None:
                    proof["pickup"] = pickup
                proofs[location][key] = proof
        results = []
        for row in self.rows:
            definition = row["definition"]
            if not any(store["chain"] in scanned for store in definition["stores"]):
                continue
            previous = row["coverage"]
            coverage = dict(previous)
            for _, store, cell in cell_specs(definition):
                location = store["chain"], store["store_id"]
                reference = refs.get(cell)
                if location[0] not in scanned:
                    continue
                if reference is None or location not in locations:
                    coverage.pop(cell, None)
                    continue
                _, _, keys, checked = reference
                if keys:
                    exact = proofs.get(location, {})
                    facts = [exact.get(key, {"issue": "collection_error"}) for key in keys]
                elif location[0] in failed or checked is None:
                    facts = [{"issue": "collection_error" if location[0] in failed else "insufficient_coverage"}]
                else:
                    until = datetime.fromisoformat(checked) + TARGET_AGE
                    facts = [{"until": until.isoformat()}]
                coverage[cell] = {"reference": reference, "facts": facts}
            if coverage == previous and (last := row["evaluation"]) is not None and not any(
                issue["code"] == "calculation_limit" for issue in last.get("issues", ())
            ):
                continue
            evaluation, until = (evaluate_unit(row, refs, coverage, now) if definition["kind"] == "unit"
                                 else evaluate_list(row, refs, coverage, now, expired))
            results.append(TargetResult(row["id"], row["epoch"], row["observed_at"], now,
                                        refs, coverage, evaluation, until))
        return results
