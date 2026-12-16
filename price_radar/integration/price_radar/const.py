"""Сталі інтеграції Цінового радара."""

DOMAIN = "price_radar"
NAME = "Ціновий радар"
API_VERSION = 1
MAX_HISTORY_DAYS = 365
CONF_RADIUS_KM = "radius_km"
CONF_RADIUS_OVERRIDES = "radius_overrides"
CONF_CHAINS = "chains"
CONF_CITY_OVERRIDE = "city_override"
CONF_STORE_OVERRIDES = "store_overrides"
CONF_MIN_REAL_DISCOUNT = "min_real_discount"
CONF_NOTIFY_TARGET = "notify_target"
CONF_QUIET_HOURS = "quiet_hours"
CONF_NOTIFY_REPEAT_DAYS = "notify_repeat_days"
DEFAULT_NOTIFY_REPEAT_DAYS = 7
MAX_NOTIFY_REPEAT_DAYS = 30
CONF_TODO_ENTITY = "todo_entity"
CONF_POLL_INTERVAL = "poll_interval"
DEFAULT_POLL_MINUTES = 30
CONF_PICKUP_TODO_ENTITY = "pickup_todo_entity"
DEFAULT_QUIET_HOURS = {"start": "22:00:00", "end": "08:00:00"}
PRICE_LABEL = "онлайн-ціна"
DEFAULT_SETTINGS = {CONF_RADIUS_KM: 5, CONF_CHAINS: [], CONF_MIN_REAL_DISCOUNT: 15}
DISCOVERY_OPTIONS = (*DEFAULT_SETTINGS, CONF_CITY_OVERRIDE, CONF_RADIUS_OVERRIDES, CONF_STORE_OVERRIDES)
RESTART_NOTIFICATION = "price_radar_restart"
PLAN_MARKER = "price_radar:plan:"
