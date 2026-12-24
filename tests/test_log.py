"""The logs in tests/logs come from a real Postgres: see tools/record_logs.py."""

import csv
import os
from pathlib import Path

import pytest

from poolhindsight.log import LogError, Pool, Transaction, read, shape

LOGS = Path(__file__).parent / "logs"
SLACK = float(os.environ.get("TIMING_SLACK", 1))  # above 1 only for logs just recorded on a busy machine


def only(name: str) -> Pool:
    (pool,) = read([LOGS / f"{name}.csv"]).pools
    return pool


def idle(transaction: Transaction) -> float:
    return sum(length for _, length in transaction.gaps)


def edited(tmp_path: Path, name: str, change) -> Path:
    """A copy of a real log with some rows changed. change(row) gives the new row, or None to drop it."""
    path = tmp_path / "log.csv"
    with (LOGS / f"{name}.csv").open(newline="") as source, path.open("w", newline="") as target:
        rows = (change(row) for row in csv.reader(source))
        csv.writer(target).writerows(row for row in rows if row)
    return path


def test_every_kind_of_transaction():
    pool = only("kinds")
    (session,) = pool.sessions
    # The comments in tools/record_logs.py number these.
    assert len(session) == 15
    idles = {number: idle(t) for number, t in enumerate(session, 1) if idle(t) > 0.05}
    assert idles.keys() == {5, 9, 10} if SLACK == 1 else idles.keys() >= {5, 9, 10}
    assert 0.19 < idles[5] < 0.4 * SLACK and 0.09 < idles[9] < 0.3 * SLACK and 0.09 < idles[10] < 0.3 * SLACK
    assert 0.19 < session[14].hold < 0.4 * SLACK, "ended by the disconnection"
    assert [n for n, t in enumerate(session, 1) if not t.known] == [7, 8]
    assert (pool.failed, pool.unfinished, pool.unlogged, pool.lost_lines) == (2, 0, 0, 0)


def test_a_pause_outside_a_transaction_holds_nothing():
    (session,) = only("kinds").sessions
    vacuum, after = session[10], session[11]
    assert after.start - (vacuum.start + vacuum.hold) > 0.29


@pytest.mark.parametrize("mode", ["simple", "extended", "prepared", "log-statement-all"])
def test_pgbench_in_each_protocol(mode):
    pool = only(mode)
    real = [t for session in pool.sessions for t in session if idle(t) > 0.015]
    assert len(pool.sessions) == 4 and len(real) == 20
    assert all(0.018 < t.hold < 0.08 * SLACK for t in real)
    after = "(PARSE)" if mode == "log-statement-all" else "SELECT ?"
    longest = [max(t.gaps, key=lambda gap: gap[1])[0] for t in real]
    assert longest.count(("SELECT ?", after)) >= 18 / SLACK  # a busy machine can add a longer pause elsewhere
    others = [t for session in pool.sessions for t in session if t not in real]
    assert sum(t.hold for t in others) < 0.02 * SLACK  # preparing statements
    assert pool.unlogged == 0


def test_a_transaction_open_at_the_end_is_counted(tmp_path):
    path = edited(tmp_path, "kinds", lambda row: None if row[13].startswith("disconnection") else row)
    (pool,) = read([path]).pools
    assert pool.unfinished == 1


def test_a_closed_connection_is_not_open_for_ever():
    assert only("kinds").unfinished == 0


def test_a_failed_commit_ends_the_transaction(tmp_path):
    def change(row):
        if row[7] == "COMMIT" and row[13].endswith("COMMIT"):
            row[11], row[12], row[13] = "ERROR", "23503", "violates foreign key constraint"
        return row

    (pool,) = read([edited(tmp_path, "overlap", change)]).pools
    assert pool.transactions == 3 and pool.failed == 3 and pool.unfinished == 0


def test_time_before_a_failure_is_not_called_idle(tmp_path):
    """A statement that fails after 200 ms leaves no duration, and must not look like an idle app."""

    def change(row):
        if "UPDATE t SET" in row[13]:
            row[11], row[13] = "ERROR", "canceling statement due to statement timeout"
        return row

    (pool,) = read([edited(tmp_path, "kinds", change)]).pools
    fifth = pool.sessions[0][4]
    assert fifth.hold > 0.19 and idle(fifth) < 0.05 and not fifth.known


def test_auto_explain_is_not_counted_twice(tmp_path):
    def change(row):
        if "pg_sleep" in row[13]:
            row[13] = "duration: 300.000 ms  plan:\nQuery Text: SELECT pg_sleep(0.3)"
        return row

    (pool,) = read([edited(tmp_path, "overlap", change)]).pools
    assert all(t.busy < 0.05 for session in pool.sessions for t in session)


def test_refused_connections_are_counted():
    log = read([LOGS / "refused.csv"])
    assert log.refused == 3
    assert log.pools[0].transactions == 21


def test_unlogged_transactions_show_in_the_counter():
    assert only("half-sampled").unlogged >= 4


def test_lost_lines_are_counted(tmp_path):
    path = edited(tmp_path, "overlap", lambda row: None if "pg_sleep" in row[13] else row)
    assert read([path]).pools[0].lost_lines == 3


def test_a_rotated_log_can_be_given_in_any_order(tmp_path):
    lines = (LOGS / "simple.csv").read_text().splitlines(keepends=True)
    parts = [tmp_path / "1.csv", tmp_path / "2.csv"]
    parts[0].write_text("".join(lines[:60]))
    parts[1].write_text("".join(lines[60:]))
    assert read(reversed(parts)).pools == [only("simple")]


def without_number(row):
    row[9] = "x/y"
    return row


def mixed_zones(row):
    if row[7] == "COMMIT":
        row[0] = row[0].replace("UTC", "CET")
    return row


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda row: row[:23], "23 columns"),
        (without_number, "not a Postgres csvlog"),
        (mixed_zones, "time zone changes"),
        (lambda row: None, "no statement durations"),
        (lambda row: [*row[:13], row[13].replace("duration", "Dauer"), *row[14:]], "lc_messages"),
    ],
)
def test_input_it_does_not_understand(tmp_path, change, message):
    with pytest.raises(LogError, match=message):
        read([edited(tmp_path, "overlap", change)])


def test_a_cut_off_file(tmp_path):
    text = (LOGS / "overlap.csv").read_text()
    path = tmp_path / "cut.csv"
    for part in (text[:-20], text[: text.index("pg_sleep")], text[: text.index("pg_sleep")] + "\n"):
        path.write_text(part)
        with pytest.raises(LogError, match="cut off"):
            read([path])


def test_names_cannot_control_the_terminal(tmp_path):
    def change(row):
        row[1] = "app\x1b[2J"
        return row

    assert read([edited(tmp_path, "overlap", change)]).pools[0].name == "app?[2J@postgres"


def test_a_plain_text_log(tmp_path):
    path = tmp_path / "postgres.log"
    path.write_text("2026-12-24 06:00:00.000 UTC [1] LOG:  duration: 0.1 ms  statement: SELECT 1\n")
    with pytest.raises(LogError, match="plain-text"):
        read([path])


def test_the_same_file_twice():
    with pytest.raises(LogError, match="twice"):
        read([LOGS / "simple.csv"] * 2)


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT * FROM t WHERE a = 'it''s' AND b = 12.5e3", "SELECT * FROM t WHERE a = ? AND b = ?"),
        ("select E'a\\'b', $1 , $2;", "select ?, ..."),
        ('UPDATE "T 1" SET v2 = -- note\n 3', 'UPDATE "T 1" SET v2 = ?'),
        ("SELECT $f$ it's $f$ /* user 7 */ IN (1, 2,3)", "SELECT ? IN (?, ...)"),
        ("SELECT 'never closed", "SELECT ?"),
        ("SELECT \x1b[31m", "SELECT ?[?"),
        (
            "UPDATE t SET a = a + -5, b = b - 5 WHERE c IN (-1, 2)",
            "UPDATE t SET a = a + ?, b = b - ? WHERE c IN (?, ...)",
        ),
        ("", "(empty)"),
    ],
)
def test_shape_hides_values(sql, expected):
    assert shape(sql) == expected
