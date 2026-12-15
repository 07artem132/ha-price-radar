"""Сталі інтеграції Цінового радара."""

DOMAIN = "price_radar"
NAME = "Ціновий радар"
API_VERSION = 1
CONF_RADIUS_KM = "radius_km"
CONF_CHAINS = "chains"
CONF_MIN_REAL_DISCOUNT = "min_real_discount"
DEFAULT_SETTINGS = {CONF_RADIUS_KM: 5, CONF_CHAINS: [], CONF_MIN_REAL_DISCOUNT: 15}
RESTART_NOTIFICATION = "price_radar_restart"
