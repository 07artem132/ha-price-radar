#!/usr/bin/env bash
# Лише синтетика у новому кластері: не читає DSN, PG* чи робочу БД.
set -euo pipefail
mode=${1:-mini}
backend=${5:-plain}
if [[ $# -gt 5 || ! $mode =~ ^(s1|mini|matrix|full)$ || ! $backend =~ ^(plain|timescale)$ ]]; then
  echo "Використання: bash $0 s1|mini|matrix|full [bin PostgreSQL] [Python add-on] [дерево застосунку] [plain|timescale]" >&2
  exit 2
fi
bin=${2:-$(uv run --offline --no-project -q -p 3.12 --with pgserver python -c \
  'from pathlib import Path; import pgserver; print(Path(pgserver.__file__).parent / "pginstall" / "bin")')}
python=${3:-${HOME}/.venvs/price-radar-py314/bin/python}
root=$(cd -- "$(dirname -- "$0")/.." && pwd)
contracts=$(cd -- "${4:-$root}" && pwd)
[[ $(id -u) != 0 ]] || { echo 'Запускайте від непривілейованого користувача' >&2; exit 2; }
work=$(mktemp -d /tmp/radar-history.XXXXXXXX)
clean=(env -i PATH=/usr/bin:/bin HOME="$work" LC_ALL=C.UTF-8 PYTHONDONTWRITEBYTECODE=1)
ctl=("${clean[@]}" "$bin/pg_ctl" -D "$work/pg")
cleanup() {
  if [[ -s $work/pg/postmaster.pid ]]; then "${ctl[@]}" -m fast -w stop >/dev/null || return; fi
  rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

port=55448
"${clean[@]}" "$bin/initdb" -D "$work/pg" -U radar_history -A trust -E UTF8 >/dev/null
options="-h '' -p $port -k '$work' -c unix_socket_permissions=0700 -c log_temp_files=0 -c temp_file_limit=1048576"
if [[ $backend == timescale ]]; then
  options+=" -c shared_preload_libraries=timescaledb -c timescaledb.telemetry_level=off"
fi
"${ctl[@]}" -o "$options" \
  -l "$work/server.log" -w start >/dev/null
conn=(-h "$work" -p "$port" -U radar_history -d postgres)
psql=("${clean[@]}" "$bin/psql" "${conn[@]}" -X -qAt -v ON_ERROR_STOP=1)
"${psql[@]}" -c "SELECT version(); SELECT name || '=' || setting FROM pg_settings WHERE name IN ('fsync','full_page_writes','synchronous_commit','wal_level','shared_buffers','work_mem') ORDER BY name;"
if [[ $backend == timescale ]]; then
  "${psql[@]}" -c 'CREATE DATABASE radar_timescale TEMPLATE template0'
  "${clean[@]}" "$bin/psql" -h "$work" -p "$port" -U radar_history -d radar_timescale \
    -X -qAt -v ON_ERROR_STOP=1 -c 'CREATE SCHEMA radar_ts_api; CREATE EXTENSION timescaledb WITH SCHEMA radar_ts_api'
else
  "${psql[@]}" -c "SELECT CASE WHEN EXISTS (SELECT FROM pg_available_extensions WHERE name = 'timescaledb') THEN 'timescale=not_requested' ELSE 'timescale=unavailable' END;"
fi
cd -- "$contracts"
"${clean[@]}" PYTHONPATH="$contracts:$root" "$python" -B -P "$root/tools/measure_catalog_history.py" "$work" "$mode" "$backend"
sed -n '/temporary file:/p' "$work/server.log"
