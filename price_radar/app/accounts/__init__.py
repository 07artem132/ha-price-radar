"""Акаунти торговельних мереж."""

from typing import Literal

CHAINS = ("silpo", "atb", "varus")
AccountState = Literal["needs_login", "connected", "expired", "error"]
AccountReason = Literal["tools_changed", "format_changed", "blocked", "network"]
