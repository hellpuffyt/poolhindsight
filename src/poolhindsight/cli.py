"""Command line."""

import argparse
import json
import math
import os
import shutil
import sys
import textwrap
from pathlib import Path
from typing import Any

from . import __version__
from .log import Gap, Log, LogError, Pool, read
from .pool import idle_gaps, jobs, peak, percentile, replay, smallest

STEPS = (1, 2, 3, 5, 8, 12, 20, 30, 50, 80, 120, 200, 300, 500, 800)
UNLOGGED_LIMIT = 0.05
ENOUGH = 600, 1000  # seconds and transactions; docs/ENGINEERING_JOURNAL.md says why
CAVEAT = (
    "This is a lower limit from one recording, not a setting. Leave room: in our test a p99 forecast "
    "of 37 ms was really 69 to 90 ms. Transactions already open when the log began, or still running "
    "when it ended, can be missing."
)
COLOR = sys.stdout is not None and sys.stdout.isatty() and "NO_COLOR" not in os.environ


def failures(pool: Pool, args: argparse.Namespace) -> list[int]:
    """The smallest pool if transactions that failed were quick, and if they held as long as they can have."""
    return [
        smallest(jobs(pool.sessions, longest=longest), args.p99 / 1000, args.keep_gaps)
        for longest in (False, True)
    ]


def problems(pool: Pool, log: Log, args: argparse.Namespace) -> list[str]:
    """Reasons to think that the log leaves statements out."""
    found = [
        f"log_min_duration_statement changed at {time}. Give only files that Postgres began after it was 0."
        for time in log.changed
    ]
    if pool.shortest >= 1:
        found.append(
            f"The shortest statement in the log took {pool.shortest:.3f} ms. Fast ones seem to be left out."
        )
    if pool.unlogged > UNLOGGED_LIMIT * pool.transactions:
        found.append(
            f"Postgres counted at least {pool.unlogged} transactions that are not in the log, "
            f"which has {pool.transactions}."
        )
    if pool.unknown:
        quick, slow = failures(pool, args)
        if slow > quick + max(quick, 2):  # the larger one is safe, but this far apart it says little
            found.append(
                f"{plural(pool.unknown, 'transaction')} failed, and the log does not say how long they ran. "
                f"The smallest pool is {quick} if they were quick, and {slow} if they ran as long as "
                "possible."
            )
    if pool.no_end:
        found.append(f"{plural(pool.no_end, 'transaction')} began before the last one ended. Is it a sample?")
    if pool.lost_lines:
        found.append(f"{pool.lost_lines} lines are missing from the middle of sessions.")
    return found


def analyse(pool: Pool, log: Log, args: argparse.Namespace) -> dict[str, Any]:
    recorded = jobs(pool.sessions, longest=True)  # all figures are on the safe side of failures
    target = args.p99 / 1000
    doubts = problems(pool, log, args)

    def best_for(gap: Gap | None = None, no_idle: bool = False) -> int | None:
        work = jobs(pool.sessions, gap, no_idle, longest=True)
        return None if doubts else smallest(work, target, args.keep_gaps)

    best = best_for()
    most = peak(recorded)
    sizes = args.sizes or sorted(
        {s for s in STEPS if s < most} | {most} | ({max(1, best - 1), best} if best else set())
    )
    held = sum(hold for session in recorded for _, hold in session)
    gaps = idle_gaps(pool.sessions)
    start = min(session[0][0] for session in recorded)
    end = max(sum(session[-1]) for session in recorded)
    table = []
    for size in sizes:
        waits = replay(recorded, size, args.keep_gaps)
        table.append(
            {
                "size": size,
                "waited_share": sum(w > 0 for w in waits) / len(waits),
                "mean_ms": sum(waits) / len(waits) * 1000,
                "p95_ms": percentile(waits, 95) * 1000,
                "p99_ms": percentile(waits, 99) * 1000,
                "max_ms": max(waits) * 1000,
            }
        )
    return {
        "pool": pool.name,
        "transactions": pool.transactions,
        "sessions": len(pool.sessions),
        "seconds": end - start,
        "peak": most,
        "average": held / (end - start) if end > start else 0.0,
        "idle_share": sum(g[1] for g in gaps) / held if held else 0.0,
        "smallest": best,
        "smallest_without_idle": best_for(no_idle=True),
        "sizes": table,
        "idle_gaps": [
            {
                "after": gap[0],
                "before": gap[1],
                "seconds": seconds,
                "times": times,
                "smallest_without": best_for(gap),
            }
            for gap, seconds, times in gaps[: args.gaps]
            if seconds >= 0.01 * held  # less than that can be rounding of the log times
        ],
        "failed_statements": pool.failed,
        "failures_of_unknown_length": pool.unknown,
        "smallest_if_failures_were_quick": None if doubts else failures(pool, args)[0],
        "unfinished_transactions": pool.unfinished,
        "unlogged_transactions": pool.unlogged,
        "clock_steps_back": pool.backwards,
        "short_recording": end - start < ENOUGH[0] or pool.transactions < ENOUGH[1],
        "problems": doubts,
    }


def ms(value: float) -> str:
    return (
        f"{value / 1000:,.1f} s"
        if value >= 1000
        else f"{value:.0f} ms"
        if value >= 1 or not value
        else "<1 ms"
    )


def plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


def show(result: dict[str, Any], target: float) -> None:
    width = max(60, min(shutil.get_terminal_size().columns, 110))
    print(
        f"{result['pool']}: {plural(result['transactions'], 'transaction')} from "
        f"{plural(result['sessions'], 'session')} in {result['seconds']:,.1f} s"
    )
    print(
        f"  open at once: {result['average']:.1f} on average, {result['peak']} at most. "
        f"{result['idle_share']:.0%} of that time was idle in transaction."
    )
    print("\n  pool size   had to wait   p95 wait   p99 wait   longest")
    for row in result["sizes"]:
        chosen = row["size"] == result["smallest"]
        mark = f"   <- smallest with p99 up to {target:g} ms" if chosen else ""
        start, stop = ("\x1b[32m", "\x1b[0m") if chosen and COLOR else ("", "")
        print(
            f"{start}  {row['size']:9}   {row['waited_share']:11.1%}   {ms(row['p95_ms']):>8}   "
            f"{ms(row['p99_ms']):>8}   {ms(row['max_ms']):>7}{mark}{stop}"
        )
    if result["smallest"] and result["smallest"] not in [row["size"] for row in result["sizes"]]:
        print(f"  Smallest with p99 up to {target:g} ms: {result['smallest']}")
    if result["idle_gaps"]:
        print("\n  Idle in transaction, and the smallest pool if the app did not wait there")
        print("       idle   times   pool   between")
        for gap in result["idle_gaps"]:
            pool = gap["smallest_without"] or "?"
            lead = f"  {ms(gap['seconds'] * 1000):>9}   {gap['times']:5}   {pool:>4}   "
            for prefix, text in ((lead, gap["after"]), (" " * len(lead), "-> " + gap["before"])):
                room = width - len(prefix)
                print(prefix + (text if len(text) <= room else text[: room - 3] + "..."))
        print(f"  {'':9}   {'':5}   {result['smallest_without_idle'] or '?':>4}   (without any idle time)")
    notes = list(result["problems"])
    if result["unlogged_transactions"] and not any("counted" in note for note in notes):
        count = result["unlogged_transactions"]
        verb, were = ("is", "it was") if count == 1 else ("are", "they were")
        notes.append(
            f"{plural(count, 'transaction')} {verb} missing from the log. "
            f"If {were} long, the pool must be much larger than this."
        )
    if result["failures_of_unknown_length"] and result["smallest"]:
        notes.append(
            f"{plural(result['failures_of_unknown_length'], 'transaction')} failed, and the log does not say "
            "how long they ran. They count as long as possible, back to the line before in their "
            "session. If they "
            f"were quick, the smallest pool is {result['smallest_if_failures_were_quick']}."
        )
    if result["unfinished_transactions"]:
        notes.append(
            f"{plural(result['unfinished_transactions'], 'transaction')} never ended in the log, and "
            "counted as open until its last line."
        )
    if result["clock_steps_back"]:
        notes.append(
            f"the clock went back {plural(result['clock_steps_back'], 'time')} inside a session, "
            "so the times around that are wrong."
        )
    if result["short_recording"]:
        notes.append(
            "this is a short recording. Use 10 minutes and 1,000 transactions or more, at a busy time."
        )
    for note in notes:
        print("\n" + textwrap.fill(f"Note: {note}", width, initial_indent="  ", subsequent_indent="  "))


def sizes(value: str) -> list[int]:
    found = sorted({int(part) for part in value.split(",")})
    if found[0] < 1:
        raise ValueError
    return found


def milliseconds(value: str) -> float:
    number = float(value)
    if not (math.isfinite(number) and number >= 0):
        raise ValueError
    return number


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="poolhindsight",
        description="Replays the transactions in a Postgres csvlog against smaller connection pools.",
    )
    result.add_argument("log", nargs="+", type=Path, help="csvlog file; give all files of a rotated log")
    result.add_argument("--sizes", type=sizes, metavar="N,N", help="pool sizes to show")
    result.add_argument(
        "--p99",
        type=milliseconds,
        default=10,
        metavar="MS",
        help="wait you accept for 99%% of them (10)",
    )
    result.add_argument("--pool", metavar="USER@DB", help="only this user and database")
    result.add_argument("--gaps", type=int, default=3, metavar="N", help="idle gaps to list (3)")
    result.add_argument(
        "--keep-gaps",
        action="store_true",
        help="a delayed session delays its next transaction too (batch workers)",
    )
    result.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="show the waits, but no smallest size, if things are missing",
    )
    result.add_argument("--json", action="store_true", help="one JSON object")
    result.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return result


def run(args: argparse.Namespace) -> int:
    log: Log = read(args.log)
    pools = [pool for pool in log.pools if args.pool in (None, pool.name)]
    if not pools:
        raise LogError(f"no {args.pool} in the log. It has: {', '.join(pool.name for pool in log.pools)}")
    silent = [name for name in log.silent if args.pool in (None, name)]
    incomplete = (
        {} if args.allow_incomplete else {p.name: found for p in pools if (found := problems(p, log, args))}
    )
    results = [analyse(pool, log, args) for pool in pools if pool.name not in incomplete]
    if args.json:
        report = {
            "caveat": CAVEAT,
            "p99_ms": args.p99,
            "refused_connections": log.refused,
            "pools": results,
            "incomplete": incomplete,
            "no_durations": silent,
        }
        print(json.dumps(report, indent=2))
        return 2 if incomplete or silent else 0
    for number, result in enumerate(results):
        if number:
            print()
        show(result, args.p99)
    if log.refused:
        print(f"\nNote: Postgres refused {plural(log.refused, 'connection')}. Their work is not in the log.")
    if results:
        width = max(60, min(shutil.get_terminal_size().columns, 110))
        print("\n" + textwrap.fill(CAVEAT, width))
    sys.stdout.flush()
    for name, found in incomplete.items():
        print(
            f"poolhindsight: {name}: the log is incomplete, so any pool size would look too good.",
            *(f"  {problem}" for problem in found),
            "  Fix this and record again with log_min_duration_statement = 0.",
            "  With --allow-incomplete you get the table, but no smallest size.",
            sep="\n",
            file=sys.stderr,
        )
    for name in silent:
        print(f"poolhindsight: {name}: no statement durations, so no answer.", file=sys.stderr)
    return 2 if incomplete or silent else 0


def main() -> int:
    args = parser().parse_args()
    if sys.stdout is None:
        return 2  # nobody can see the answer
    try:
        code = run(args)
        sys.stdout.flush()
        return code
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())  # or Python complains at exit
        return 2
    except (LogError, OSError) as error:
        print(f"poolhindsight: {error}", file=sys.stderr)
        return 2
