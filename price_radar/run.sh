#!/usr/bin/with-contenv bashio
# shellcheck shell=bash
set -e

export PRICE_RADAR_DATABASE_URL="$(bashio::config 'database_url')"
export PRICE_RADAR_SCAN_TIMES="$(bashio::config 'scan_times')"
export PRICE_RADAR_BROWSER_FALLBACK="$(bashio::config 'browser_fallback')"
export PRICE_RADAR_REFERENCE_SOURCES="$(bashio::config 'reference_sources')"
export PRICE_RADAR_LOG_LEVEL="$(bashio::config 'log_level')"
if bashio::config.has_value 'bootstrap_directory'; then
  export PRICE_RADAR_BOOTSTRAP_DIRECTORY="$(bashio::config 'bootstrap_directory')"
fi
if bashio::config.has_value 'bootstrap_public_key_file'; then
  export PRICE_RADAR_BOOTSTRAP_PUBLIC_KEY_FILE="$(bashio::config 'bootstrap_public_key_file')"
fi
if bashio::config.has_value 'bootstrap_admissions_file'; then
  export PRICE_RADAR_BOOTSTRAP_ADMISSIONS_FILE="$(bashio::config 'bootstrap_admissions_file')"
fi

mkdir -p /share/price_radar

restart_required=0
if bashio::config.true 'install_integration'; then
  src=/integration/price_radar
  dst=/homeassistant/custom_components/price_radar
  if ! diff -rq -x __pycache__ "$src" "$dst" >/dev/null 2>&1; then
    mkdir -p "$(dirname "$dst")"
    rm -rf "$dst"
    cp -r "$src" "$dst"
    restart_required=1
    bashio::log.warning "Інтеграцію Цінового радара оновлено. Перезапустіть Home Assistant."
  fi
fi

(
  for _ in $(seq 1 60); do
    if curl -fsS --max-time 2 http://127.0.0.1:8097/health >/dev/null 2>&1; then
      if declare -F bashio::app.hostname >/dev/null; then
        hostname=$(bashio::app.hostname)
      else
        hostname=$(bashio::addon.hostname)
      fi
      config=$(jq -n --arg host "$hostname" '{host: $host, port: 8097}')
      if ! bashio::discovery price_radar "$config" >/dev/null; then
        bashio::log.warning "Не вдалося опублікувати виявлення Цінового радара."
      fi
      break
    fi
    sleep 2
  done

  if [ "$restart_required" = 1 ]; then
    body=$(jq -n '{notification_id: "price_radar_restart", title: "Ціновий радар: потрібен перезапуск", message: "Add-on встановив або оновив інтеграцію «Ціновий радар». [Перезапустити Home Assistant](/config/system)."}')
    for _ in $(seq 1 30); do
      if curl -fsS --max-time 5 -H "Authorization: Bearer ${SUPERVISOR_TOKEN}" \
        -H 'Content-Type: application/json' -d "$body" \
        http://supervisor/core/api/services/persistent_notification/create >/dev/null 2>&1; then
        exit 0
      fi
      sleep 10
    done
    bashio::log.warning "Не вдалося створити повідомлення про перезапуск Home Assistant."
  fi
) &

cd /
exec python3 -m app.server
