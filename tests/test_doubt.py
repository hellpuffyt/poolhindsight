"""Logs that must not get a confident answer. Most are written here, line by line."""

import csv
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from poolhindsight.log import LogError, read, shape

LOGS = Path(__file__).parent / "logs"
COMMAND = [sys.executable, "-m", "poolhindsight"]


def run(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*COMMAND, *map(str, args)], capture_output=True, text=True)


def write(path: Path, lines: list[tuple], zone: str = "UTC") -> Path:
    """Each line: seconds, session, transaction number, tag, severity, message."""
    numbers: dict[str, int] = {}
    with path.open("w", newline="") as file:
        for time, session, counter, tag, severity, message in lines:
            numbers[session] = numbers.get(session, 0) + 1
            stamp = (
                f"2026-01-01 {12 + int(time // 3600):02}:{int(time // 60 % 60):02}:{time % 60:06.3f} {zone}"
            )
            row = [stamp, "app", "shop", 1, "", session, numbers[session], tag, "", f"1/{counter}", 0]
            code = "25P02" if "transaction is aborted" in message else "00000"
            row += [severity, code, message, *[""] * 9, "client backend", "", 0]
            csv.writer(file).writerow(row)
    return path


def select(time: float, session: str, counter: int = 0, ms: float = 0.5, sql: str = "SELECT 1") -> tuple:
    return time, session, counter, sql.split()[0], "LOG", f"duration: {ms:.3f} ms  statement: {sql}"


def busy(seconds: int = 700, count: int = 1400) -> list[tuple]:
    return [select(1 + n * seconds / count, f"s{n % 5}") for n in range(count)]


def test_timeouts_get_no_size(tmp_path):
    """H1: 10 sessions, each cancelled after 5 s, again and again. About 10 connections were busy."""
    lines = busy()
    for n in range(200):
        lines.append((5 + n // 10 * 5, f"t{n % 10}", n // 10 + 1, "SELECT", "ERROR", "canceling statement"))
    path = write(tmp_path / "log.csv", lines)
    result = run(path)
    assert result.returncode == 2 and "smallest" not in result.stdout
    assert "200 transactions failed" in result.stderr
    result = run(path, "--allow-incomplete")
    assert result.returncode == 0 and "<-" not in result.stdout
    assert json.loads(run(path, "--allow-incomplete", "--json").stdout)["pools"][0]["smallest"] is None


def test_timeouts_recorded_on_a_real_server():
    # a fast server also logs queries under 1 ms, so the check for left-out ones may or may not apply
    assert run(LOGS / "timeouts.csv", "--allow-incomplete").returncode == 0
    (pool,) = read([LOGS / "timeouts.csv"]).pools
    holds = [t.start - t.earliest for session in pool.sessions for t in session if not t.known]
    assert len(holds) == pool.unknown == 20 and min(holds) > 0.19


def test_a_few_failures_are_only_a_note(tmp_path):
    lines = [*busy(), (800.0, "t", 1, "SELECT", "ERROR", "division by zero")]
    result = run(write(tmp_path / "log.csv", lines))
    assert result.returncode == 0 and "1 transaction failed" in result.stdout


def web(
    failures: int, held: float, severity: str = "ERROR", text: str = "canceling statement"
) -> list[tuple]:
    """12 minutes with 60 queries a second from 20 sessions. Some more hold a connection and then fail."""
    rng = random.Random(3)
    lines = [
        select(n / 60 + rng.random() / 60, f"s{n % 20}", ms=rng.uniform(0.5, 10)) for n in range(720 * 60)
    ]
    for n in range(failures):
        start, session = rng.uniform(1, 720 - held), f"f{n}"
        lines += [select(start, session), (start + held, session, 1, "SELECT", severity, text)]
    return lines


@pytest.mark.parametrize("failures", [86, 390])  # 0.2% and 0.9%
def test_a_few_long_timeouts_get_no_size(tmp_path, failures):
    """A failure of 30 s holds a connection all that time, and makes the others wait."""
    result = run(write(tmp_path / "log.csv", web(failures, 30)))
    assert result.returncode == 2 and "smallest" not in result.stdout
    assert "The smallest pool is 1 if they were quick, and" in result.stderr


@pytest.mark.parametrize(
    ("severity", "text"),
    [
        ("ERROR", "could not serialize access due to concurrent update"),
        ("ERROR", "division by zero"),  # in the last row of a long scan
        ("FATAL", "terminating connection due to administrator command"),
        ("FATAL", "connection to client lost"),
    ],
)
def test_any_failure_can_be_long(tmp_path, severity, text):
    result = run(write(tmp_path / "log.csv", web(86, 30, severity, text)))
    assert result.returncode == 2 and "if they were quick" in result.stderr


def test_a_line_in_the_middle_of_a_statement_is_not_its_start(tmp_path):
    lines = web(86, 30)
    lines += [
        (t - 1, s, c, tag, "LOG", "process 1 still waiting")
        for t, s, c, tag, level, _ in lines
        if level == "ERROR"
    ]
    lines.sort(key=lambda line: line[0])
    assert run(write(tmp_path / "log.csv", lines)).returncode == 2


@pytest.mark.parametrize("share", [0.002, 0.01])
def test_quick_errors_do_not_block_an_answer(tmp_path, share):
    """Queries fail at once, in sessions that sent their last query a third of a second before."""
    rng = random.Random(5)
    lines = [
        (*line[:2], 1, "SELECT", "ERROR", "duplicate key value") if rng.random() < share else line
        for line in web(0, 1)
    ]
    result = run(write(tmp_path / "log.csv", lines))
    assert result.returncode == 0 and "If they were quick, the smallest pool is 1" in " ".join(
        result.stdout.split()
    )
    (row,) = [line.split() for line in result.stdout.splitlines() if "<- smallest" in line]
    assert int(row[0]) in (2, 3), "named on the safe side"


def test_a_new_connection_that_fails_at_once(tmp_path):
    """Nothing came before the failure, but the log says when the session began."""
    path = write(tmp_path / "log.csv", [*busy(), (650.0, "new", 1, "SELECT", "ERROR", "syntax error")])
    path.write_text(path.read_text().replace("new,1,SELECT,,", "new,1,SELECT,2026-01-01 12:10:49 UTC,"))
    (pool,) = read([path]).pools
    (failure,) = pool.sessions[-1]
    assert failure.start - failure.earliest == pytest.approx(1)


def test_statements_after_the_failure_do_not_close_the_block(tmp_path):
    """Postgres writes them with transaction number 0."""
    aborted = "ERROR", "current transaction is aborted, commands ignored until end of transaction block"
    lines = [
        select(1, "s"),
        (2, "s", 1, "SELECT", "ERROR", "division by zero"),
        (3, "s", 0, "SELECT", *aborted),
        (4, "s", 0, "SELECT", *aborted),
        select(9, "s", sql="ROLLBACK"),
    ]
    (pool,) = read([write(tmp_path / "log.csv", lines)]).pools
    assert [round(t.hold) for t in pool.sessions[0]] == [0, 7]
    assert pool.unknown == 1


def test_missing_transactions_are_explained(tmp_path):
    """0.2% of the numbers are skipped: a note must say what that can mean."""
    lines, counter = [], 0
    for n in range(1500):
        counter += 1 + (n % 500 == 250)
        begin = select(1 + n / 2, "s", counter, sql="BEGIN")
        lines += [begin, select(1.01 + n / 2, "s", sql="COMMIT")]
    result = run(write(tmp_path / "log.csv", lines))
    text = " ".join(result.stdout.split())
    assert "3 transactions are missing from the log. If they were long, the pool must be much larger" in text


def test_a_block_that_opens_and_fails_in_one_string(tmp_path):
    lines = [
        select(1, "s"),
        (2, "s", 1, "SELECT", "ERROR", "division by zero"),
        select(9, "s", sql="ROLLBACK"),
    ]
    (pool,) = read([write(tmp_path / "log.csv", lines)]).pools
    assert [round(t.hold) for t in pool.sessions[0]] == [0, 7]


def test_statements_ended_with_their_connection():
    """Recorded: one session was terminated while it ran a query for 0.3 s, one while it was idle."""
    (pool,) = [pool for pool in read([LOGS / "terminated.csv"]).pools if pool.name == "web@postgres"]
    assert pool.unknown == 1
    (failure,) = [t for session in pool.sessions for t in session if not t.known]
    assert 0.25 < failure.start - failure.earliest < 5


def test_a_failure_inside_a_block_has_a_known_hold(tmp_path):
    lines = busy()
    for n in range(100):
        t, s = 5.0 + n, f"t{n}"
        lines += [select(t, s, 1, sql="BEGIN"), (t + 0.5, s, 1, "SELECT", "ERROR", "timeout")]
        lines.append(select(t + 0.6, s, 0, sql="ROLLBACK"))
    assert run(write(tmp_path / "log.csv", lines)).returncode == 0


def test_every_answer_says_what_it_is(tmp_path):
    """H2 and H3."""
    path = write(tmp_path / "log.csv", busy())
    text = " ".join(run(path).stdout.split())
    assert "lower limit from one recording, not a setting" in text
    assert "already open when the log began, or still running when it ended" in text
    assert "short recording" not in text
    report = json.loads(run(path, "--json").stdout)
    assert "not a setting" in report["caveat"] and report["pools"][0]["short_recording"] is False


@pytest.mark.parametrize(("seconds", "count"), [(60, 1400), (700, 900), (1, 1)])
def test_a_short_recording_says_so(tmp_path, seconds, count):
    path = write(tmp_path / "log.csv", busy(seconds, count))
    assert "short recording" in run(path).stdout
    assert json.loads(run(path, "--json").stdout)["pools"][0]["short_recording"] is True


def test_idle_time_without_statement_text():
    """M1: log_duration = on alone. This is the pgbench run that is almost only idle."""
    (pool,) = json.loads(run(LOGS / "duration-only.csv", "--json").stdout)["pools"]
    assert pool["idle_share"] > 0.5
    assert pool["idle_gaps"][0]["after"] == "(text not logged)"


def test_text_of_an_earlier_statement_is_not_used_again(tmp_path):
    def plain(time, counter):
        return time, "s", counter, "SELECT", "LOG", "duration: 0.500 ms"

    lines = [select(1, "s", 1, sql="BEGIN"), plain(2, 1), plain(3, 1), select(4, "s", sql="COMMIT")]
    (pool,) = read([write(tmp_path / "log.csv", lines)]).pools
    names = [gap for gap, _ in pool.sessions[0][0].gaps]
    assert names == [
        ("BEGIN", "(text not logged)"),
        ("(text not logged)",) * 2,
        ("(text not logged)", "COMMIT"),
    ]


def test_statement_sampling():
    """M2: half of the statements, so some COMMITs are missing."""
    result = run(LOGS / "statement-sampled.csv")
    assert result.returncode == 2 and "began before" in result.stderr


def test_commit_and_begin_in_one_string_is_fine(tmp_path):
    lines = [
        select(1, "s", 1, sql="BEGIN"),
        select(2, "s", 2, sql="COMMIT; BEGIN"),
        select(3, "s", sql="COMMIT"),
    ]
    (pool,) = read([write(tmp_path / "log.csv", lines)]).pools
    assert [round(t.hold) for t in pool.sessions[0]] == [1, 1] and pool.no_end == 0


def test_a_pool_without_durations_is_not_answered(tmp_path):
    """M3."""
    path = write(tmp_path / "log.csv", busy())
    with path.open(newline="") as file:
        row = next(csv.reader(file))
    row[1], row[5], row[13] = "web", "w", "disconnection: session time: 0:00:01"
    with path.open("a", newline="") as file:
        csv.writer(file).writerow(row)
    result = run(path)
    assert result.returncode == 2 and "web@shop" in result.stderr and "app@shop" in result.stdout
    assert run(path, "--pool", "app@shop").returncode == 0


def test_control_characters_in_the_time_zone(tmp_path):
    """M5."""
    lines = [*busy(), (1.0, "p", 0, "", "LOG", 'parameter "log_min_duration_statement" changed to "0"')]
    evil = write(tmp_path / "evil.csv", lines, zone="\x1b[2JEVIL")
    good = write(tmp_path / "good.csv", [select(1, "other")])
    for args in ([evil], [evil, good]):
        result = run(*args)
        assert result.returncode == 2 and "EVIL" in result.stderr and "\x1b" not in result.stderr


def test_a_clock_that_runs_backwards(tmp_path):
    """M6."""
    lines = busy()
    lines += [select(800, "back"), select(740, "back")]
    result = run(write(tmp_path / "log.csv", lines))
    assert "clock went back" in result.stdout


@pytest.mark.parametrize(
    ("sql", "secret"),
    [
        ("SELECT * FROM t WHERE x = .75 OR x = -.5", "5"),
        ("SELECT /* a /* b */ secretname */ 1", "secret"),
        ("SET app.user = alice", "alice"),
        ("set local app.user to alice", "alice"),
    ],
)
def test_more_values_that_must_not_show(sql, secret):
    assert secret not in shape(sql)


def test_an_offset_in_the_time(tmp_path):
    path = write(tmp_path / "log.csv", [select(1, "s")])
    path.write_text(path.read_text().replace(" UTC", "+05:00 UTC"))
    with pytest.raises(LogError, match="not a Postgres csvlog"):
        read([path])


def test_an_impossible_duration(tmp_path):
    path = write(tmp_path / "log.csv", [(1, "s", 0, "SELECT", "LOG", f"duration: {'9' * 400}.000 ms")])
    with pytest.raises(LogError, match="no statement durations"):
        read([path])


@pytest.mark.skipif(os.name != "posix", reason="needs sh")
@pytest.mark.parametrize("end", [">&-", "| true", "--json | true"])
def test_output_that_nobody_reads(end):
    command = f"'{sys.executable}' -m poolhindsight '{LOGS / 'simple.csv'}' {end}"
    result = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
    assert "Traceback" not in result.stderr and "Exception" not in result.stderr


def test_the_smallest_size_shows_even_if_not_asked_for():
    result = run(LOGS / "simple.csv", "--sizes", "1")
    assert "Smallest with p99 up to 10 ms: 4" in result.stdout
