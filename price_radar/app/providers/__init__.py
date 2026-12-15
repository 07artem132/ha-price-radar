"""Реєстр мереж з публічними каталогами."""

from ..clock import Clock
from ..http import HttpClient
from .base import Chain, Registry
from .silpo import SilpoProvider
from .varus import VarusProvider
from .zakaz import ZAKAZ_CHAINS, ZakazProvider


def create_registry(http: HttpClient, clock: Clock) -> Registry:
    zakaz = ZakazProvider(http, clock)
    silpo = SilpoProvider(http, clock)
    return {
        **{chain: Chain(chain, name, "store", "zakaz", zakaz) for chain, name in ZAKAZ_CHAINS.items()},
        "silpo": Chain("silpo", "Сільпо", "store", "silpo", silpo, store_ready=silpo.catalog_ready),
        "varus": Chain("varus", "Varus", "store", "varus", VarusProvider(http, clock)),
    }
