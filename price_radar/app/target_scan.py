"""Збір доказів цілей поверх чинного скану, без додаткового пошуку."""

import asyncio
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime

from .clock import Clock
from .discovery import Discovery
from .plan_inputs import _within_budget
from .providers.atb import AtbProvider
from .providers.avrora import AvroraProvider
from .providers.base import Offer, Provider, ProviderError, Stock, Store
from .target_evaluation import TARGET_AGE, Location, References, TargetResult, cell_specs, evaluate_unit, public_fact


class TargetScan:
    def __init__(self, rows: Sequence[Mapping]) -> None:
        self.rows = rows
        self.definitions = [row["definition"] for row in rows]
        self.watches: dict[Location, set[int]] = defaultdict(set)
        for definition in self.definitions:
            for item, store, _ in cell_specs(definition):
                self.watches[store["chain"], store["store_id"]].add(item["watch_id"])
        self.public: dict[Location, dict[str, tuple[Offer | None, datetime]]] = defaultdict(dict)
        self.stock: dict[Location, dict[str, tuple[Stock, datetime, datetime | None]]] = defaultdict(dict)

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

    async def collect_stock(self, stores: Sequence[Store], discovery: Discovery, clock: Clock) -> None:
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

        async def collect(work: list[tuple[Store, list[Offer]]]) -> None:
            await asyncio.gather(*(check(store, offers) for store, offers in work))

        work = []
        for store in stores:
            location = store.chain, store.store_id
            if not (public := self.public.get(location)):
                continue
            known = self.stock.get(location, {})
            cached = isinstance(discovery.registry[store.chain].provider, (AtbProvider, AvroraProvider))
            offers = [offer for key, (offer, _) in public.items() if offer is not None and key not in known
                      and (offer.stock == "unknown" or cached)]
            if offers:
                work.append((store, offers))
                if cached:
                    # Кешована ознака без підтвердженої межі не є фактом цього магазину.
                    self.stock[location].update({offer.product_key: ("unknown", clock.now(), None) for offer in offers})
        if work:
            await _within_budget(collect(work), clock, 20)

    def results(self, refs: References, stores: Sequence[Store], scanned: set[str], failed: set[str],
                now: datetime) -> list[TargetResult]:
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
            evaluation, until = evaluate_unit(row, refs, coverage, now)
            results.append(TargetResult(row["id"], row["epoch"], row["observed_at"], now,
                                        refs, coverage, evaluation, until))
        return results
