"""Зіставлення за EAN або назвою і підбір за потребою у вибраних магазинах."""

import asyncio
import logging
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from datetime import timedelta
from time import perf_counter
from typing import Literal

from .accounts.budget import BudgetExhausted
from .analysis import Evaluation, evaluate
from .catalog.runs import CollectionWork
from .clock import Clock
from .db import Database, DueNeed
from .discovery import Discovery
from .needs import NeedQuery
from .normalize import gtin13
from .product_identity import ProductIdentity, brand_dictionary, fuzzy_score
from .providers.base import Offer, ProviderError, Store
from .purchases import Habit, PurchaseStats
from .settings import MIN_REAL_DISCOUNT, InvalidSettings

MATCH_INTERVAL = timedelta(days=7)
SEARCH_LIMIT = 20
_ID_ONLY_SEARCH = frozenset({"eva", "varus"})
_LOGGER = logging.getLogger(__name__)

type ComparisonMatch = tuple[Offer, Literal["source", "exact", "similar"]]


def _can_search(work: CollectionWork, chain: str) -> bool:
    return not work.scope.empty and not (work.scope.restricted and chain in _ID_ONLY_SEARCH)


class Matching:
    def __init__(self, database: Database, discovery: Discovery, clock: Clock) -> None:
        self._db = database
        self._discovery = discovery
        self._clock = clock
        self._names = {chain.id: chain.name for chain in discovery.registry.values()}
        self._brand_sources = [chain.id for chain in discovery.registry.values() if chain.catalog in ("zakaz", "silpo")]

    async def _brands(self):
        return brand_dictionary(await self._db.product_brands(self._brand_sources))

    async def _search(self, store: Store, query: str, work: CollectionWork | None = None) -> list[Offer]:
        provider = self._discovery.registry[store.chain].provider
        if work is None:
            return await provider.search(store, query, SEARCH_LIMIT)
        # EVA і VARUS повертають лише ідентифікатори пошуку: визначити категорію до деталей неможливо.
        if not _can_search(work, store.chain):
            return []
        with work.requests():
            offers = await provider.search(store, query, SEARCH_LIMIT)
        return [offer for offer in offers if work.scope.includes_native(offer.chain, offer.category)]

    async def _details(self, store: Store, ref: str) -> Offer | None:
        return await self._discovery.registry[store.chain].provider.fetch_offer(store, ref)

    async def _verified(self, store: Store, offer: Offer, work: CollectionWork | None = None) -> Offer | None:
        # Сільпо не завжди повертає штрихкоди у списку результатів.
        if offer.ean is not None or store.chain != "silpo":
            return offer
        if work is None:
            return await self._details(store, offer.product_id)
        with work.requests():
            detail = await self._details(store, offer.product_id)
        if detail is not None and work.scope.includes_native(detail.chain, detail.category):
            return detail
        return None

    async def _find(self, store: Store, ean: str, found: Sequence[Offer] = (),
                    *, work: CollectionWork | None = None) -> Offer | None:
        if store.chain == "atb":
            return None
        for offer in found:
            if offer.ean == ean:
                return offer
        for candidate in await self._search(store, ean, work):
            verified = await self._verified(store, candidate, work)
            if verified is not None and verified.ean == ean:
                return verified
        return None

    async def _find_fuzzy(self, store: Store, source: ProductIdentity, dictionary, found: Sequence[Offer] = (),
                          *, previous_query: str = "", work: CollectionWork | None = None):
        name = source.normalize(dictionary)
        if name is None:
            return None, None

        async def best(candidates):
            ranked = []
            for offer in candidates:
                if (score := fuzzy_score(source, name, offer, dictionary)) is not None:
                    ranked.append((score, offer))
            for score, offer in sorted(ranked, key=lambda item: (-item[0], item[1].product_id)):
                verified = await self._verified(store, offer, work)
                if verified is not None and verified is not offer:
                    score = fuzzy_score(source, name, verified, dictionary)
                if verified is not None and score is not None:
                    return verified, score
            return None, None

        match = await best(found)
        if match[0] is not None or previous_query.strip().casefold() == name.query:
            return match
        return await best(await self._search(store, name.query, work))

    def _report(self, store: Store, error: ProviderError | None, errors: dict) -> None:
        self._discovery.record_provider_result(store.chain, error)
        if error is not None:
            errors[store.chain] = error.as_dict()

    async def _search_selected(
        self, stores: Sequence[Store], query: str, errors: dict, incomplete: set[str] | None = None,
        *, work: CollectionWork | None = None,
    ) -> list[list[Offer]]:
        async def search(store: Store) -> list[Offer]:
            try:
                result = await self._search(store, query, work)
            except ProviderError as exc:
                if incomplete is not None and isinstance(exc.__cause__, TimeoutError):
                    incomplete.add(store.chain)
                self._report(store, exc, errors)
                return []
            except (TimeoutError, BudgetExhausted):
                if incomplete is None:
                    raise
                incomplete.add(store.chain)
                self._report(store, ProviderError("unavailable"), errors)
                return []
            self._report(store, None, errors)
            return result

        return await asyncio.gather(*(search(store) for store in stores))

    async def search(self, query: str, chains: Collection[str]) -> tuple[list[Offer], dict]:
        stores = [s for s in await self._discovery.selected_stores() if not chains or s.chain in chains]
        return await self.search_stores(query, stores)

    async def search_stores(
        self, query: str, stores: Sequence[Store], *, incomplete: set[str] | None = None,
    ) -> tuple[list[Offer], dict]:
        errors = {}
        groups = await self._search_selected(stores, query, errors, incomplete)
        offers = [offer for group in groups for offer in group]
        await self._db.remember_products(offers)
        return offers, errors

    async def compare(
        self, *, query: str, key: str, need: NeedQuery | None = None, chains: Collection[str] | None = None,
    ) -> tuple[list[Offer], dict] | None:
        stores = await self._discovery.selected_stores(chains=chains)
        result = await self._compare(stores, query=query, key=key, need=need)
        if result is None:
            return None
        matches, errors = result
        return sorted((offer for offer, _ in matches),
                      key=lambda o: (o.unit_price is None, o.unit_price, o.price, o.product_key)), errors

    async def compare_stores(
        self, stores: Sequence[Store], source: Store, product_key: str,
    ) -> tuple[list[ComparisonMatch], dict]:
        result = await self._compare(stores, key=product_key, source_store=source)
        if result is None:
            raise InvalidSettings("invalid_product", status=404)
        return result

    async def _compare(
        self, stores: Sequence[Store], *, key: str, query: str = "", need: NeedQuery | None = None,
        source_store: Store | None = None,
    ) -> tuple[list[ComparisonMatch], dict] | None:
        errors = {}

        def report_failure(store: Store, error: ProviderError | TimeoutError | BudgetExhausted) -> None:
            if not isinstance(error, ProviderError):
                if source_store is None:
                    raise error
                error = ProviderError("unavailable")
            self._report(store, error, errors)

        excluded = frozenset()
        if need is not None:
            roles = (await self._db.recipe_watch_products((need.normalized,))).get(need.normalized, {})
            excluded = frozenset(product for product, role in roles.items() if role == "excluded")
            if key in excluded:
                return None

        def eligible(offer: Offer) -> bool:
            return need is None or (offer.product_key not in excluded and need.matches_offer(offer))

        listings = {}
        anchor = None
        source_chain = None
        ean = gtin13(query)
        if key:
            product = await self._db.product_identity(key)
            if product is None:
                if need is None:
                    return None
                source_chain, _, ref = key.partition(":")
                ean = None
            else:
                source_chain, ref, ean = product
            if source_store is None:
                store = next((s for s in stores if s.chain == source_chain), None)
            else:
                if source_store.chain != source_chain:
                    return None
                store = source_store
            if store is not None:
                try:
                    anchor = await self._details(store, ref)
                except (ProviderError, TimeoutError, BudgetExhausted) as exc:
                    report_failure(store, exc)
                else:
                    if source_store is not None and anchor is not None and (
                        anchor.product_key != key or anchor.store_id != store.store_id
                    ):
                        self._report(store, ProviderError("format_changed"), errors)
                        return [], errors
                    self._report(store, None, errors)
                    if anchor is not None:
                        if need is not None and (anchor.product_key != key or not eligible(anchor)):
                            return None
                        ean = anchor.ean
                    elif need is not None:
                        return None
            elif need is not None:
                return [], errors
            # Без перевіреної пропозиції не порівнюємо за раніше збереженим EAN.
            if (need is not None or source_store is not None) and anchor is None:
                return [], errors
        elif ean is None:
            groups = await self._search_selected(stores, query, errors)
            listings = dict(zip((store.chain for store in stores), groups, strict=True))
            for store, group in zip(stores, groups, strict=True):
                if not group:
                    continue
                try:
                    anchor = await self._verified(store, group[0])
                except ProviderError as exc:
                    self._report(store, exc, errors)
                    continue
                if anchor is not None:
                    break
            ean = anchor.ean if anchor is not None else None

        async def exact(store: Store) -> Offer | None:
            if anchor is not None and store.chain == anchor.chain:
                return anchor
            if not ean or store.chain in errors or store.chain == source_chain or store.chain == "atb":
                return None
            try:
                result = await self._find(store, ean, listings.get(store.chain, ()))
            except (ProviderError, TimeoutError, BudgetExhausted) as exc:
                report_failure(store, exc)
                return None
            self._report(store, None, errors)
            return result

        matches = await asyncio.gather(*(exact(store) for store in stores))
        results: list[ComparisonMatch] = [
            (offer, "source" if offer is anchor else "exact") for offer in matches if offer is not None
        ]
        exemplar = anchor or (results[0][0] if results else None)
        if exemplar is not None:
            source = ProductIdentity.from_offer(exemplar)
            targets = [store for store, match in zip(stores, matches, strict=True)
                       if match is None and store.chain not in errors and source.allows_fuzzy(store.chain)]
            if targets:
                dictionary = await self._brands()

                async def fuzzy(store: Store):
                    try:
                        match, _ = await self._find_fuzzy(store, source, dictionary,
                                                         listings.get(store.chain, ()), previous_query=query)
                    except (ProviderError, TimeoutError, BudgetExhausted) as exc:
                        report_failure(store, exc)
                        return None
                    self._report(store, None, errors)
                    return match

                results.extend((offer, "similar") for offer in await asyncio.gather(*(fuzzy(store) for store in targets))
                               if offer is not None)
        if need is None:
            await self._db.remember_products([offer for offer, _ in results])
        else:
            results = [(offer, match) for offer, match in results if eligible(offer)]
        return results, errors

    async def due_needs(self, chains: Collection[str], interval_days: int, work: CollectionWork) -> list[DueNeed]:
        cutoff = self._clock.now() - timedelta(days=interval_days)
        before = {chain: cutoff for chain in chains if _can_search(work, chain)}
        return await self._db.due_needs(before) if before else []

    async def refresh_needs(self, stores: Sequence[Store], due: Sequence[DueNeed], *,
                            enabled: set[str], limits: Mapping[str, int], work: CollectionWork,
                            matching_failures: set[str] | None = None) -> None:
        started = perf_counter()
        _LOGGER.info("Початок підбору кандидатів: потреб %d, магазинів %d", len(due), len(stores))
        candidates = Counter()
        warned = set()
        today = self._clock.today()
        purchases = await self._db.purchases_for([check.watch_id for check in due], today)
        locations = {store.chain: store for store in stores}
        for check in due:
            requested = [locations[chain] for chain in check.chains if chain in locations
                         and _can_search(work, chain)]
            if not requested:
                continue
            untouched = enabled - {store.chain for store in requested}
            need = NeedQuery(check.title)
            errors = {}
            groups = await self._search_selected(requested, need.search_query, errors, work=work)
            if matching_failures is not None:
                matching_failures.update(errors)
            for chain, error in errors.items():
                key = chain, error["kind"]
                if key not in warned:
                    _LOGGER.warning("Підбір кандидатів у мережі %s: помилка провайдера (%s)", *key)
                    warned.add(key)
            if len(errors) == len(requested):
                continue
            habit = Habit(purchases.get(check.watch_id, ()), today)
            offers = (offer for group in groups for offer in group)
            # Невідповідь не означає, що кандидати магазину зникли.
            keep = (untouched | errors.keys()).intersection(check.candidate_chains)
            preserved_unit = check.unit if keep else None
            unit, offers = need.select(offers, set(check.rejected), habitual=habit.matches,
                                       preferred_unit=preserved_unit, limits=limits)
            checked = {store.chain for store in requested} - errors.keys()
            unit = unit or preserved_unit
            async with work.transaction():
                await self._db.replace_need_candidates(check, unit, offers, keep, checked, self._clock.now(),
                                                       complete=not untouched and not errors)
            candidates.update(offer.chain for offer in offers)
        for store in stores:
            _LOGGER.info("Підбір кандидатів у мережі %s: кандидатів %d", store.chain, candidates[store.chain])
        _LOGGER.info("Підбір кандидатів завершено за %.2f с: кандидатів %d",
                     perf_counter() - started, candidates.total())

    async def refresh(self, stores: Sequence[Store], observed: list[tuple[Offer, Store]],
                      failed: set[str], *, work: CollectionWork,
                      matching_failures: set[str] | None = None) -> None:
        if work.scope.empty:
            return
        now = self._clock.now()
        by_chain = {store.chain: store for store in stores}
        verified: dict[tuple[str, str], Offer | None] = {
            (offer.chain, offer.ean): offer for offer, _ in observed
            if offer.ean is not None and work.scope.includes_native(offer.chain, offer.category)
        }
        due = await self._db.due_product_matches(
            [store for store in stores if _can_search(work, store.chain)], now - MATCH_INTERVAL, work.scope)
        found = {}
        errors = {}
        dictionary = None
        observed_keys = {offer.product_key for offer, _ in observed}
        for source, target in due:
            if target in errors or target in failed:
                continue
            store = by_chain[target]
            match, score = None, None
            try:
                if source.ean is not None and target != "atb":
                    identity = target, source.ean
                    if identity not in verified:
                        verified[identity] = await self._find(store, source.ean, work=work)
                    match = verified[identity]
                if match is None and source.allows_fuzzy(target):
                    if dictionary is None:
                        dictionary = await self._brands()
                    match, score = await self._find_fuzzy(store, source, dictionary, work=work)
            except ProviderError as exc:
                _LOGGER.warning("Підбір відповідників у мережі %s: помилка провайдера (%s)", target, exc.kind)
                self._report(store, exc, errors)
                continue
            self._report(store, None, errors)
            async with work.transaction():
                if match is not None and match.product_key not in observed_keys and match.product_key not in found:
                    await self._db.remember_products([match])
                    found[match.product_key] = match, store
                await self._db.link_products(source, store, match, self._clock.now(), score=score)
        if matching_failures is not None:
            matching_failures.update(errors)
        async with work.transaction():
            await self._db.sync_watch_matches(work.scope)
            if found:
                active = {key for _, key, _, _ in await self._db.active_watch_products(work.scope)}
                page = [(offer, store) for key, (offer, store) in found.items() if key in active]
                await self._db.record_observation_page([offer for offer, _ in page], self._clock.now())
                observed.extend(page)

    def discount_thresholds(self, values: dict) -> dict[str, int | float]:
        return {chain: self._discovery.policy.resolve(MIN_REAL_DISCOUNT.key, values, {}, chain)["value"]
                for chain in self._discovery.registry}

    async def evaluate_groups(self, groups: dict[int, list[Offer]], thresholds: Mapping[str, int | float],
                              purchases: dict[int, PurchaseStats] | None = None, *,
                              show_promotion_evidence: bool = False
                              ) -> dict[int, list[tuple[Offer, Evaluation]]]:
        today = self._clock.today()
        scopes = {(offer.product_key, offer.scope_id) for offers in groups.values() for offer in offers}
        histories = await self._db.history_batch(scopes, today, public_as_of=self._clock.now(), completed_only=True)
        results = {}
        for group, offers in groups.items():
            purchase = purchases.get(group) if purchases is not None else None
            evaluated = []
            for offer in offers:
                scope = offer.product_key, offer.scope_id
                result = evaluate(offer, histories.get(scope, ()), today=today, min_real_discount=thresholds[offer.chain],
                                  peers=offers, chain_names=self._names, purchase=purchase,
                                  show_promotion_evidence=show_promotion_evidence)
                evaluated.append((offer, result))
            results[group] = evaluated
        return results
