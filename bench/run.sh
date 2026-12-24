#!/bin/sh
# Records workloads on Postgres, predicts the waits, then measures them behind PgBouncer.
# Needs Postgres 14 or later and pgbouncer in the PATH, and psycopg in the Python that runs it.
# Takes about 10 minutes. Uses ports 55471 and 55472, and a temporary folder that it removes.
#     PYTHON=.venv/bin/python bench/run.sh
set -eu
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
export LC_ALL=C
stop() {
  if [ -f "$work/pgbouncer.pid" ]; then kill "$(cat "$work/pgbouncer.pid")"; fi
  pg_ctl -D "$work/pg" -m immediate stop >/dev/null
  rm -rf "$work"
}
initdb -D "$work/pg" -U app -A trust >/dev/null
cat >>"$work/pg/postgresql.conf" <<C
listen_addresses = '127.0.0.1'
port = 55471
unix_socket_directories = ''
logging_collector = on
log_destination = 'csvlog'
log_directory = 'log'
log_filename = '%H%M%S.log'
log_min_duration_statement = 0
log_disconnections = on
lc_messages = 'C'
log_timezone = 'UTC'
C
pg_ctl -D "$work/pg" -w -l "$work/start.log" start >/dev/null
trap stop EXIT
psql -q -h 127.0.0.1 -p 55471 -U app postgres -c "CREATE DATABASE shop"
psql -q -h 127.0.0.1 -p 55471 -U app shop \
  -c "CREATE TABLE stock AS SELECT id, 0 AS n FROM generate_series(0, 999) id" \
  -c "CREATE UNIQUE INDEX ON stock (id)"
cat >"$work/pgbouncer.ini" <<C
[databases]
shop = host=127.0.0.1 port=55471 user=app
[pgbouncer]
listen_addr = 127.0.0.1
listen_port = 55472
unix_socket_dir =
auth_type = any
admin_users = app
pool_mode = transaction
max_client_conn = 200
logfile = $work/pgbouncer.log
pidfile = $work/pgbouncer.pid
C
pgbouncer -q -d "$work/pgbouncer.ini"
postgres --version
pgbouncer --version | head -1
sleep 1
"${PYTHON:-python3}" "$here/bench.py" "$work" "$here"
