"""Мережі з акаунтами та адреса панелі Home Assistant."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_URL
from yarl import URL

CONF_ADDON_SLUG = "addon_slug"
ACCOUNT_CHAINS = {"silpo": "Сільпо", "atb": "АТБ", "varus": "Varus"}
ACCOUNT_STATES = ["needs_login", "connected", "expired", "error"]


def account_panel_url(entry: ConfigEntry) -> str:
    slug = entry.data.get(CONF_ADDON_SLUG)
    if not slug:
        # У старих або ручних записах Supervisor перетворює '_' у '-' для імені хоста.
        # Якщо вказано іншу адресу, використовуємо slug локально встановленого add-on'а.
        host = URL(entry.data[CONF_URL]).host or ""
        slug = host.replace("-", "_") if host.endswith("-price-radar") else "local_price_radar"
    return str(URL.build(path=f"/app/{slug}"))
