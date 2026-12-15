"""Реєстр мереж з публічними каталогами."""

from ..clock import Clock
from ..http import HttpClient
from .base import Chain, Registry
from .zakaz import ZAKAZ_CHAINS, ZakazProvider


def create_registry(http: HttpClient, clock: Clock) -> Registry:
    zakaz = ZakazProvider(http, clock)
    return {chain: Chain(chain, name, "store", "zakaz", zakaz) for chain, name in ZAKAZ_CHAINS.items()}
