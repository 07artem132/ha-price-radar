#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
  start|stop) ;;
  *) echo "Використання: $0 start|stop" >&2; exit 2 ;;
esac

bin=$(uv run --no-project -q -p 3.12 --with pgserver python -c 'import pgserver, pathlib; print(pathlib.Path(pgserver.__file__).parent / "pginstall" / "bin")')
data="$HOME/.cache/price-radar-pg"
case "$1" in
  start)
    if [[ ! -f "$data/PG_VERSION" ]]; then
      "$bin/initdb" -D "$data" -U postgres --auth=trust -E UTF8
    fi
    if ! "$bin/pg_ctl" -D "$data" status >/dev/null; then
      "$bin/pg_ctl" -D "$data" -o '-p 55432 -k /tmp -c listen_addresses=localhost' -l "$data/log" -w start
    fi
    ;;
  stop)
    if "$bin/pg_ctl" -D "$data" status >/dev/null 2>&1; then
      "$bin/pg_ctl" -D "$data" -m fast -w stop
    fi
    ;;
esac
