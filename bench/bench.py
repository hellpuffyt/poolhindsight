"""Compares predicted waits with waits measured on a real PgBouncer. bench/run.sh starts it."""

import glob
import json
import math
import os
import random
import statistics
import subprocess
import sys
import threading
import time

import psycopg

SESSIONS, RATE, REPEATS = 32, 40, 3
SECONDS = float(os.environ.get("BENCH_SECONDS", 15))  # for each run
SIZES = (6, 8, 10)
DIRECT = "host=127.0.0.1 port=55471 user=app dbname=shop"
POOLED = "host=127.0.0.1 port=55472 user=app dbname=shop"
WORK, HERE = sys.argv[1:3]


def workload(name: str, seed: int = 7) -> list[list[tuple[float, float, float, float]]]:
    """For each session: when a transaction is due or the pause before it, then query, idle, query."""
    rng = random.Random(seed)
    plan: list[list[tuple[float, float, float, float]]] = [[] for _ in range(SESSIONS)]
    clock = 0.0
    while clock < SECONDS:
        clock += rng.expovariate(RATE)
        idle = rng.expovariate(1 / 0.15) if rng.random() < 0.5 else 0.0
        work = (rng.expovariate(1 / 0.04), idle, rng.expovariate(1 / 0.04))
        due = clock if name != "workers" else rng.expovariate(RATE / SESSIONS)
        rng.choice(plan).append((due, *work))
    return plan


def session(dsn: str, name: str, plan: list, gate: threading.Barrier, waits: list) -> None:
    with psycopg.connect(dsn, autocommit=True, prepare_threshold=None) as db:
        gate.wait()
        origin = time.monotonic()
        for due, first, idle, second in plan:
            time.sleep(due if name == "workers" else max(0, origin + due - time.monotonic()))
            asked = time.monotonic()
            db.execute("BEGIN")
            waits.append(time.monotonic() - asked)
            if name == "hotrow":  # every fourth transaction or so wants the same row
                row = 0 if first < 0.012 else random.randrange(1, 1000)
                db.execute(f"UPDATE stock SET n = n + 1 WHERE id = {row}")
            db.execute(f"SELECT pg_sleep({first:.6f})")
            time.sleep(idle)
            db.execute(f"SELECT 'paid', pg_sleep({second:.6f})")
            db.execute("COMMIT")


def drive(dsn: str, name: str) -> list[float]:
    plan = [p for p in workload(name) if p]
    waits: list[float] = []
    gate = threading.Barrier(len(plan))
    threads = [threading.Thread(target=session, args=(dsn, name, p, gate, waits)) for p in plan]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if len(waits) != sum(map(len, plan)):
        sys.exit("a session failed")
    return waits


def bouncer(command: str) -> list:
    admin = "host=127.0.0.1 port=55472 user=app dbname=pgbouncer"
    with psycopg.connect(admin, autocommit=True, cursor_factory=psycopg.ClientCursor) as db:
        cursor = db.execute(command)
        return cursor.fetchall() if cursor.description else []


def percentile(values: list[float], percent: float) -> float:
    ordered = sorted(values)
    return ordered[math.ceil(percent / 100 * len(ordered)) - 1]


def main() -> None:
    results = {}
    for name in ("scheduled", "workers", "hotrow"):
        with psycopg.connect(DIRECT, autocommit=True) as db:
            db.execute("SELECT pg_rotate_logfile()")
        time.sleep(1.5)
        drive(DIRECT, name)
        time.sleep(1)
        log = max(glob.glob(f"{WORK}/pg/log/*.csv"))
        command = [sys.executable, "-m", "poolhindsight", log, "--json", "--pool", "app@shop"]
        command += ["--sizes", ",".join(map(str, SIZES))] + (["--keep-gaps"] if name == "workers" else [])
        report = json.loads(
            subprocess.check_output(command, env={**os.environ, "PYTHONPATH": f"{HERE}/../src"})
        )
        rows = []
        for predicted in report["pools"][0]["sizes"]:
            bouncer(f"SET default_pool_size = {predicted['size']}")
            bouncer("RECONNECT")
            runs = []
            for _ in range(REPEATS):
                waits = [w * 1000 for w in drive(POOLED, name)]
                runs.append([statistics.mean(waits), percentile(waits, 95), percentile(waits, 99)])
            row = {"size": predicted["size"], "predicted": predicted, "measured_mean_p95_p99_ms": runs}
            rows.append(row)
            print(name, json.dumps(row), flush=True)
        results[name] = {
            "peak": report["pools"][0]["peak"],
            "smallest": report["pools"][0]["smallest"],
            "rows": rows,
        }
    with open(f"{HERE}/results.json", "w") as file:
        json.dump(results, file, indent=1)


main()
