"""Доведена область обходу для планувальника та попереднього перегляду. Без запитів до мереж."""

from ..providers.base import Chain
from .capacity import PAGE_ROUTES
from .scope import CollectionScope

_UNSUPPORTED_COVERAGE = {
    'avrora': 'branch_availability_requires_product_requests',
    'eva': 'search_is_bounded_and_branch_inventory_unavailable',
}


def unsupported_reason(chain: Chain, scope: CollectionScope) -> str | None:
    catalog = chain.catalog
    if catalog not in PAGE_ROUTES:
        return _UNSUPPORTED_COVERAGE.get(catalog, 'coverage_unverified')
    if catalog == 'atb' and not scope.selected_only:
        return 'full_store_inventory_unverified'
    if scope.restricted and (not scope.empty or catalog == 'atb') and not scope.mapped_groups(chain.id):
        return 'selected_roots_unverified'
    return None
