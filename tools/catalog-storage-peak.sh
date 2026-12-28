#!/usr/bin/env bash
# Run from Linux/WSL; never use an existing PostgreSQL server or data directory.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
export PYTHONDONTWRITEBYTECODE=1
python=${PYTHON:-python3}
case ${1:-storage} in
    storage) trials=(control doubled no-package); probe=catalog_storage_peak_probe.py ;;
    search|search-small) trials=("$1"); probe=catalog_search_probe.py ;;
    *) echo 'Використання: catalog-storage-peak.sh [storage|search|search-small]' >&2; exit 2 ;;
esac
bin=$(uv run --no-project -q -p 3.12 --with pgserver==0.1.4 python -c \
    'from pathlib import Path; import pgserver; print(Path(pgserver.__file__).parent / "pginstall" / "bin")')
export PATH="$bin:$PATH"
work=$(mktemp -d /tmp/catalog-peak.XXXXXXXX)
port=55450
PGDATA=''
unset PGHOSTADDR PGSERVICE PGDATABASE PGOPTIONS PGTARGETSESSIONATTRS
cleanup() {
    if [[ -n $PGDATA && -f $PGDATA/postmaster.pid ]]; then
        pg_ctl -D "$PGDATA" -m fast -w stop >&2 || return
    fi
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# The shared test fixture permits only IPv4 loopback. Require an ephemeral
# password even there; keep the server socket in the private mktemp directory.
for trial in "${trials[@]}"; do
    export CATALOG_PEAK_TRIAL=$trial CATALOG_PEAK_RUN="$work/$trial"
    export PGDATA="$CATALOG_PEAK_RUN/pgdata" PGHOST=127.0.0.1 PGPORT=$port PGUSER=postgres
    socket="$CATALOG_PEAK_RUN/socket"
    mkdir -p -- "$socket"
    PGPASSWORD=$(openssl rand -hex 24)
    export PGPASSWORD
    initdb -D "$PGDATA" -U postgres --auth-local=trust --auth-host=scram-sha-256 \
        --pwfile=<(printf '%s\n' "$PGPASSWORD") -E UTF8 --locale=C.UTF-8 >/dev/null
    pg_ctl -D "$PGDATA" -l "$CATALOG_PEAK_RUN/postgres.log" -w start -o \
        "-p $port -k $socket -c listen_addresses=$PGHOST -c wal_level=replica -c fsync=on -c full_page_writes=on -c synchronous_commit=on" >/dev/null
    createdb catalog_peak_source
    export PRICE_RADAR_TEST_DSN="postgresql://postgres@$PGHOST:$port/catalog_peak_source"
    "$python" -m pytest -q --tb=short --show-capture=no -p no:cacheprovider \
        "tests/addon/$probe" >&2
    cat -- "$CATALOG_PEAK_RUN/report.json"
    pg_ctl -D "$PGDATA" -m fast -w stop >/dev/null
    # Keep only the report (the next trial uses the control quota).
    rm -rf -- "$PGDATA" "$socket" "$CATALOG_PEAK_RUN/snapshot.dump" "$CATALOG_PEAK_RUN/postgres.log" "$CATALOG_PEAK_RUN/addon"
done
