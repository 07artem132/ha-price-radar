"""Реєстр мереж з публічними каталогами."""

from ..clock import Clock
from ..http import HttpClient
from .atb import AtbProvider
from .avrora import AvroraProvider, ProductCodes
from .base import Chain, Registry
from .eva import EvaProvider
from .silpo import SilpoProvider
from .varus import VarusProvider
from .zakaz import ZAKAZ_CHAINS, ZakazProvider


def create_registry(http: HttpClient, clock: Clock, *, product_codes: ProductCodes | None = None) -> Registry:
    zakaz = ZakazProvider(http, clock)
    silpo = SilpoProvider(http, clock)
    return {
        **{chain: Chain(chain, name, "store", "zakaz", zakaz) for chain, name in ZAKAZ_CHAINS.items()},
        "silpo": Chain("silpo", "Сільпо", "store", "silpo", silpo, store_ready=silpo.catalog_ready),
        "atb": Chain("atb", "АТБ", "store", "atb", AtbProvider(http, clock), local_catalog=True),
        "avrora": Chain("avrora", "Аврора", "chain", "avrora", AvroraProvider(http, clock, product_codes),
                        local_catalog=True),
        "varus": Chain("varus", "Varus", "store", "varus", VarusProvider(http, clock), local_catalog=True),
        "eva": Chain("eva", "EVA", "chain", "eva", EvaProvider(http, clock), local_catalog=True),
    }
