"""Records the logs in tests/logs and examples with a real Postgres and real clients.

    pip install 'psycopg[binary]'
    python tools/record_logs.py        # needs initdb, pg_ctl and pgbench in the PATH

It starts its own server on port 55471 in a temporary folder and removes it afterwards.
"""

import contextlib
import os
import random
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psycopg

LOGS = Path(__file__).parent.parent / "tests" / "logs"
DSN = "host=127.0.0.1 port=55471 user=app dbname=postgres"
CONFIG = """
listen_addresses = '127.0.0.1'
port = 55471
unix_socket_directories = ''
logging_collector = on
log_destination = 'csvlog'
log_directory = 'log'
log_filename = '%H%M%S.log'
log_disconnections = on
lc_messages = 'C'
log_timezone = 'UTC'
autovacuum = off
checkpoint_timeout = 1h
max_connections = 24
superuser_reserved_connections = 3
"""


def kinds() -> None:
    """One session with every way to begin and end a transaction that we know of."""
    db = psycopg.connect(DSN, autocommit=True)
    db.execute("CREATE TABLE t (id int PRIMARY KEY, v int)")  # 1: simple protocol
    db.execute("INSERT INTO t VALUES (%s, %s)", (1, 2))  # 2: parse, bind, execute
    db.execute("SELECT 'secret-11'")  # 3
    db.execute("SELECT %s::int", (12,))  # 4
    with db.transaction():  # 5, with 0.2 s idle
        db.execute("SELECT %s::int", (13,))
        time.sleep(0.2)
        db.execute("UPDATE t SET v = v + %s", (1,))
    db.execute("SELECT 14; SELECT 15")  # 6: two statements in one string
    try:
        db.execute("SELECT 1/0")  # 7: fails outside a transaction
    except psycopg.Error:
        pass
    try:
        with db.transaction():  # 8: fails inside, rolled back
            db.execute("SELECT 16")
            db.execute("SELECT 1/%s::int", (0,))
    except psycopg.Error:
        pass
    db.execute("BEGIN; SELECT 17")  # 9: 0.1 s idle
    time.sleep(0.1)
    db.execute("COMMIT AND CHAIN")  # 10: 0.1 s idle
    time.sleep(0.1)
    db.execute("ROLLBACK")
    db.execute("VACUUM t")  # 11
    time.sleep(0.3)  # idle outside a transaction: holds nothing
    db.execute("SELECT 18")  # 12
    with db.pipeline():  # 13: one transaction
        db.execute("SELECT %s::int", (19,))
        db.execute("SELECT %s::int", (20,))
    with db.transaction():  # 14: savepoint
        db.execute("SELECT 21")
        with db.transaction():
            db.execute("SELECT 22")
    db.execute("BEGIN")  # 15: never committed, ends with the connection after 0.2 s
    db.execute("SELECT 23")
    time.sleep(0.2)
    db.close()


def refused() -> None:
    """More connections than the server allows."""
    open_ones = []
    for _ in range(24):
        try:
            open_ones.append(psycopg.connect(DSN.replace("app", "web"), autocommit=True))
        except psycopg.OperationalError:
            pass
    for db in open_ones:
        db.execute("SELECT 1")
        db.close()


def overlap() -> None:
    """Three sessions that each hold a transaction for 0.3 s, 0.1 s apart."""

    def one(delay: float) -> None:
        with psycopg.connect(DSN, autocommit=True) as db:
            gate.wait()
            time.sleep(delay)
            db.execute("BEGIN")
            db.execute("SELECT pg_sleep(0.3)")
            db.execute("COMMIT")

    gate = threading.Barrier(3)
    threads = [threading.Thread(target=one, args=(n / 10,)) for n in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def checkout() -> None:
    """A made-up shop for 12 s: page views, and checkouts that call a slow payment service while a
    transaction is open. 16 sessions."""
    rng = random.Random(4)
    plan: list[list[tuple[float, float]]] = [[] for _ in range(16)]
    clock = 0.0
    while clock < 12:
        clock += rng.expovariate(40)
        rng.choice(plan).append((clock, rng.uniform(0.15, 0.45) if rng.random() < 0.4 else 0.0))

    def session(number: int) -> None:
        with psycopg.connect(DSN, autocommit=True) as db:
            gate.wait()
            origin = time.monotonic()
            for due, payment in plan[number]:
                time.sleep(max(0.0, origin + due - time.monotonic()))
                if not payment:
                    db.execute("SELECT id, paid FROM orders WHERE id % 500 = 1 ORDER BY paid, id")
                    continue
                with db.transaction():
                    db.execute("SELECT * FROM orders WHERE id = %s FOR UPDATE", (number,))
                    time.sleep(payment)  # the payment service
                    db.execute("UPDATE orders SET paid = true WHERE id = %s", (number,))

    with psycopg.connect(DSN, autocommit=True) as db:
        db.execute("CREATE TABLE orders AS SELECT id, false AS paid FROM generate_series(0, 9999) id")
    gate = threading.Barrier(16)
    threads = [threading.Thread(target=session, args=(n,)) for n in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def timeouts() -> None:
    """20 statements outside a transaction, each cancelled after 0.2 s."""
    with psycopg.connect(DSN, autocommit=True) as db:
        db.execute("SET statement_timeout = 200")
        for _ in range(20):
            try:
                db.execute("SELECT pg_sleep(5)")
            except psycopg.errors.QueryCanceled:
                pass


def terminated() -> None:
    """Two connections of web ended by an administrator: one runs a query for 0.3 s, the other is idle."""
    web = DSN.replace("user=app", "user=web")
    busy, idle = psycopg.connect(web, autocommit=True), psycopg.connect(web, autocommit=True)
    pids = [db.execute("SELECT pg_backend_pid()").fetchone()[0] for db in (busy, idle)]

    def query() -> None:
        with contextlib.suppress(psycopg.Error):
            busy.execute("SELECT pg_sleep(5)")

    thread = threading.Thread(target=query)
    thread.start()
    time.sleep(0.3)
    with psycopg.connect(DSN, autocommit=True) as db:
        for pid in pids:
            db.execute(f"SELECT pg_terminate_backend({pid})")
    thread.join()


def switched(folder: Path) -> None:
    """Slow statements only, then every statement, in one file."""
    pgbench("simple", folder)
    with psycopg.connect(DSN, autocommit=True) as db:
        db.execute("ALTER SYSTEM SET log_min_duration_statement = 0")
        db.execute("SELECT pg_reload_conf()")
    time.sleep(0.5)
    pgbench("simple", folder)


def pgbench(mode: str, folder: Path, count: int = 5) -> None:
    """4 clients, count transactions each, with 20 ms idle inside and 30 ms outside."""
    script = folder / "script.sql"
    script.write_text("BEGIN;\nSELECT 1;\n\\sleep 20 ms\nSELECT 2;\nEND;\n\\sleep 30 ms\n")
    command = ["pgbench", "-n", "-c4", "-j2", f"-t{count}", "-M", mode, "-f", str(script)]
    env = {**os.environ, "PGHOST": "127.0.0.1", "PGPORT": "55471", "PGUSER": "app", "PGDATABASE": "postgres"}
    subprocess.run(command, check=True, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> None:
    every = {"log_min_duration_statement": "0"}
    text = {"log_statement": "all", "log_duration": "on"}
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        data = folder / "pg"
        run = {"check": True, "stdout": subprocess.DEVNULL, "env": {**os.environ, "LC_ALL": "C"}}
        subprocess.run(["initdb", "-D", data, "-U", "app", "-A", "trust"], **run)
        with (data / "postgresql.conf").open("a") as file:
            file.write(CONFIG)
        try:
            subprocess.run(["pg_ctl", "-D", data, "-w", "-l", folder / "start.log", "start"], **run)
            with psycopg.connect(DSN, autocommit=True) as db:
                db.execute("CREATE ROLE web LOGIN")
            for log, settings, work in (
                ("kinds", every, kinds),
                ("overlap", every, overlap),
                ("checkout", every, checkout),
                ("refused", every, refused),
                ("simple", every, lambda: pgbench("simple", folder)),
                ("extended", every, lambda: pgbench("extended", folder)),
                ("prepared", every, lambda: pgbench("prepared", folder)),
                ("log-statement-all", text, lambda: pgbench("extended", folder)),
                ("slow-only", {"log_min_duration_statement": "5"}, lambda: pgbench("simple", folder)),
                ("slow-only-overlap", {"log_min_duration_statement": "100"}, overlap),
                ("switched-on-later", {"log_min_duration_statement": "250"}, lambda: switched(folder)),
                ("timeouts", every, timeouts),
                ("terminated", every, terminated),
                ("duration-only", {"log_duration": "on"}, lambda: pgbench("simple", folder)),
                ("statement-sampled", {"log_min_duration_sample": "0", "log_statement_sample_rate": "0.5"},
                 lambda: pgbench("simple", folder, 20)),
                ("half-sampled", {**every, "log_min_duration_statement": "-1",
                                  "log_transaction_sample_rate": "0.5"},
                 lambda: pgbench("extended", folder, 20)),
            ):  # fmt: skip
                with psycopg.connect(DSN, autocommit=True) as db:
                    db.execute("DROP TABLE IF EXISTS t")
                    db.execute("ALTER SYSTEM RESET ALL")
                    for key, value in settings.items():
                        db.execute(f"ALTER SYSTEM SET {key} = '{value}'")
                    db.execute("SELECT pg_reload_conf()")
                time.sleep(1.2)
                subprocess.run(["pg_ctl", "-D", data, "logrotate"], **run)
                time.sleep(0.5)
                work()
                time.sleep(0.5)
                newest = max((data / "log").glob("*.csv"))
                target = LOGS.parents[1] / "examples" if log == "checkout" else LOGS
                (target / f"{log}.csv").write_bytes(newest.read_bytes())
                print(log, newest.stat().st_size, "bytes")
        finally:
            subprocess.run(["pg_ctl", "-D", data, "-m", "immediate", "stop"], **{**run, "check": False})


def interrupted(*_: object) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second one must not stop the clean-up
    sys.exit(1)


signal.signal(signal.SIGTERM, interrupted)
main()
