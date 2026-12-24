"""Rebuilds transactions from PostgreSQL csvlog files. docs/log.md explains the rules."""

import csv
import math
import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from itertools import pairwise
from pathlib import Path

DURATION = re.compile(
    r"duration: (\d{1,12}\.\d+) ms(?:  (?:(statement)|parse|bind|execute|fastpath)(?(2)|.*?): (.*))?", re.S
)
# With log_statement=all the text is on its own line, and the duration line has only the number.
TEXT = re.compile(r"(?:(statement)|execute)(?(1)|.*?): (.*)", re.S)
LITERAL = re.compile(
    r"""/\*.*?\*/|--[^\n]*            # comments
    |"[^"]*"                          # quoted names, kept
    |\b[eE]'(?:[^'\\]|\\.|'')*(?:'|$)
    |'(?:[^']|'')*(?:'|$)
    |\$(\w*)\$.*?(?:\$\1\$|$)
    |\$\d+|(?<![\w.])\.?\d[\w.]*""",
    re.S | re.X,
)
# These run several transactions in one statement, so the transaction counter may jump.
MANY = ("VACUUM", "ANALYZE", "CREATE INDEX", "DROP INDEX", "REINDEX", "CLUSTER", "CALL", "DO", "ALTER")

BEGIN = ("BEGIN", "START TRANSACTION")
NO_TEXT = "(text not logged)"

Gap = tuple[str, str]


class LogError(Exception):
    """The log cannot answer the question."""


@dataclass
class Transaction:
    start: float
    end: float
    explicit: bool = False
    busy: float = 0.0
    last: str = ""
    known: bool = True  # False if a statement failed: Postgres does not log its duration
    gaps: list[tuple[Gap, float]] = field(default_factory=list)
    earliest: float = math.inf  # when it can have started, if a failure hides the real start

    @property
    def hold(self) -> float:
        return max(self.end - self.start, self.busy)

    def add(self, end: float, duration: float, text: str) -> None:
        idle = end - duration - self.end
        if idle > 0 and self.last:
            self.gaps.append(((self.last, text), idle))
        self.end = max(self.end, end)
        self.busy += duration
        self.last = text


@dataclass
class Pool:
    """Everything one user did in one database. PgBouncer keeps one pool for each such pair."""

    name: str
    sessions: list[list[Transaction]] = field(default_factory=list)
    shortest: float = float("inf")  # shortest statement, in milliseconds
    failed: int = 0  # statements
    unknown: int = 0  # transactions with a failure and no known start
    no_end: int = 0  # open transactions with another BEGIN after them
    backwards: int = 0  # lines with an earlier time than the line before
    unfinished: int = 0
    lost_lines: int = 0
    unlogged: int = 0  # transactions that the counter shows and the log does not

    @property
    def transactions(self) -> int:
        return sum(map(len, self.sessions))


@dataclass(slots=True)
class Line:
    """What is kept of a log line. The whole message would take far more memory."""

    number: int
    time: float
    tag: str
    counter: int
    severity: str
    duration: float | None = None  # milliseconds
    text: str | None = None
    simple: bool = False  # sent with the simple protocol; only known if there is a text
    disconnected: bool = False
    aborted: bool = False  # refused because the block it is in has failed


def parse(number: int, time: float, counter: int, row: list[str]) -> Line:
    line = Line(number, time, sys.intern(row[7]), counter, sys.intern(row[11]), aborted=row[12] == "25P02")
    if line.severity == "LOG":
        if match := DURATION.fullmatch(row[13]):
            line.duration = float(match[1])
        else:
            match = TEXT.fullmatch(row[13])
            line.disconnected = row[13].startswith("disconnection: ")
        if match and match[match.re.groups] is not None:
            line.simple, line.text = match[match.re.groups - 1] is not None, shape(match[match.re.groups])
    return line


@dataclass
class Log:
    pools: list[Pool]
    silent: list[str]  # pools with sessions but without one statement duration
    refused: int
    changed: list[str]  # when the server's log_min_duration_statement changed


def printable(text: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in text)


@lru_cache(maxsize=4096)
def shape(sql: str) -> str:
    """The statement without its values and comments, on one line and safe to print."""

    def replace(match: re.Match[str]) -> str:
        found = match[0]
        return found if found[0] == '"' else " " if found[:2] in ("/*", "--") else "?"

    text = " ".join(LITERAL.sub(replace, sql).split())
    text = re.sub(r"^.*\*/", "?", text)  # what is left of a comment inside a comment
    text = re.sub(r"^(SET (?:SESSION |LOCAL )?[\w.]+ ?(?:=|TO)).*", r"\1 ?", text, flags=re.I)
    text = re.sub(r"([-+*/=<>(,] ?)-\?", r"\1?", text)  # a minus sign belongs to the value
    text = re.sub(r"\?(?:\s*,\s*\?)+", "?, ...", text)
    return sys.intern(printable(text).rstrip("; ") or "(empty)")


def rows(path: Path) -> Iterator[list[str]]:
    csv.field_size_limit(2**31 - 1)
    with path.open("rb") as raw:
        if raw.seek(0, 2) and raw.seek(-1, 2) and raw.read(1) != b"\n":
            raise LogError(f"{path}: the last line is cut off. Give a file that Postgres has finished with")
    with path.open(encoding="utf-8", errors="replace", newline="") as file:
        reader = csv.reader(file, strict=True)
        try:
            for row in reader:
                # Postgres 13 writes 24 columns, 14 and later write 26.
                if len(row) not in (24, 26):
                    raise LogError(
                        f"{path}, line {reader.line_num}: {len(row)} columns, not the 24 or 26 of a Postgres "
                        "csvlog (version 13 or later). Is it a plain-text log, or cut off?"
                    )
                yield row
        except csv.Error as error:
            raise LogError(f"{path}, line {reader.line_num}: broken or cut off ({error})") from None


def seconds(stamp: str) -> float:
    return (datetime.fromisoformat(stamp) - datetime(2000, 1, 1)).total_seconds()


def read(paths: Iterable[Path]) -> Log:
    sessions: dict[tuple[str, str], list[Line]] = {}
    begins: dict[tuple[str, str], float] = {}
    refused, zones, first, last = 0, set(), math.inf, -math.inf
    changed = []
    for path in paths:
        for row in rows(path):
            try:
                stamp, zone = row[0].rsplit(" ", 1)
                time = seconds(stamp)
                begin = seconds(row[8].rsplit(" ", 1)[0]) if row[8] else -math.inf
                number, counter = int(row[6]), int(row[9].rpartition("/")[2] or 0)
            except (ValueError, TypeError):
                raise LogError(f"{path}: not a Postgres csvlog: {row[0]!r:.60}") from None
            zones.add(printable(zone))
            first, last = min(first, time), max(last, time)
            refused += row[12] == "53300"
            if row[13].startswith('parameter "log_min_duration_statement" '):
                changed.append(printable(row[0]))
            if row[23] == "client backend" and row[1] and row[2]:
                key = printable(f"{row[1]}@{row[2]}"), row[5]
                begins[key] = begin
                sessions.setdefault(key, []).append(parse(number, time, counter, row))
    if len(zones) > 1:
        raise LogError(f"the time zone changes inside the log ({', '.join(sorted(zones))})")

    pools: dict[str, Pool] = {}
    for key, lines in sessions.items():
        name = key[0]
        lines.sort(key=lambda line: line.number)
        pool = pools.setdefault(name, Pool(name))
        if transactions := rebuild(lines, pool, max(first, begins[key]), last):
            pool.sessions.append(transactions)
    for pool in pools.values():
        pool.sessions.sort(key=lambda session: session[0].start)
    found = [pool for pool in pools.values() if pool.shortest < float("inf")]
    if not found:
        raise LogError(
            "no statement durations in the log. It needs log_min_duration_statement = 0 "
            "and English messages (lc_messages = 'C')"
        )
    silent = [name for name, pool in pools.items() if pool not in found]
    return Log(sorted(found, key=lambda pool: -pool.transactions), silent, refused, changed)


def rebuild(lines: list[Line], pool: Pool, begin: float, log_end: float) -> list[Transaction]:
    """One session's transactions.

    Postgres numbers the transactions of a backend, and writes the number of the one that is open when
    the line is logged, or 0. So the number shows where a transaction starts and ends without reading SQL.
    """
    done: list[Transaction] = []
    current: Transaction | None = None
    counter = 0  # of the current transaction
    seen = 0  # last number seen
    spent = 0  # transactions since then that were logged with 0
    jumps = False
    simple, text = True, NO_TEXT
    since = begin  # a statement that fails now cannot have started before this

    def close() -> None:
        nonlocal current
        if current:
            done.append(current)
        current = None

    for before, line in zip([None, *lines], lines, strict=False):
        if before:
            if line.number == before.number:
                raise LogError("the same log line appears twice. Was one file given twice?")
            pool.lost_lines += line.number - before.number - 1
            pool.backwards += line.time < before.time
        failed = line.severity in ("ERROR", "FATAL", "PANIC")

        if (line.duration is not None or failed) and line.counter and line.counter != seen:
            if seen and not jumps:
                pool.unlogged += max(0, line.counter - seen - 1 - spent)
            seen, spent, jumps = line.counter, 0, False
        jumps = jumps or line.tag.startswith(MANY)

        if line.duration is not None:
            pool.shortest = min(pool.shortest, line.duration)
            duration = line.duration / 1000
            if line.text is not None:
                simple, text = line.simple, line.text
            elif line.tag in ("PARSE", "BIND"):
                simple, text = False, printable(f"({line.tag})")  # log_statement=all has no text for these
            same = line.counter != 0 and line.counter == counter
            if current and not current.known and line.tag in ("ROLLBACK", "COMMIT"):
                current.explicit = True  # one string opened the block and failed
            if current and current.explicit and not same and text.upper().startswith(BEGIN):
                pool.no_end += 1
                close()
            if current and (same or current.explicit):
                current.add(line.time, duration, text)
                if same:
                    current.explicit = current.explicit or simple or line.tag in BEGIN
                    text, since = NO_TEXT, line.time
                    continue
                # An open transaction stays open until the client sends something. This line ended it.
                close()
                if line.counter:  # COMMIT AND CHAIN, or "COMMIT; BEGIN" in one string
                    current = Transaction(line.time, line.time, True, last=text)
            else:
                close()
                spent += line.counter == 0
                current = Transaction(line.time - duration, line.time, busy=duration, last=text)
                current.explicit = line.counter != 0 and (simple or line.tag in BEGIN)
                if not line.counter:
                    close()
            counter, text = line.counter, NO_TEXT
        elif failed:
            if current and not current.known and line.aborted:
                current.explicit = True  # these lines have the number 0, but the block is still open
            inside = current is not None and (current.explicit or line.counter == counter)
            if not inside and (not line.counter or line.tag in ("startup", "authentication")):
                close()
                continue  # the connection failed, not a statement
            pool.failed += 1
            if current and inside:
                current.end = max(current.end, line.time)
                current.last = ""  # the time since the last statement was not idle, and is unknown
                current.known = False
            else:
                close()
                pool.unknown += 1
                current = Transaction(line.time, line.time, known=False, earliest=min(since, line.time))
                counter = line.counter
            if line.severity != "ERROR" or line.tag == "COMMIT":
                close()
        elif line.disconnected:
            if current and current.explicit:
                current.end = max(current.end, line.time)
            close()
        elif line.text is not None:
            simple, text = line.simple, line.text
        if line.duration is not None or failed or line.text is not None:
            since = line.time

    if current and current.explicit:
        current.end = log_end
        pool.unfinished += 1
    close()
    # Log times are cut to whole milliseconds, so short transactions of one session can seem to overlap.
    for previous, transaction in pairwise(done):
        late = max(0.0, previous.start + previous.hold - transaction.start)
        transaction.start += late
        transaction.end += late
    return done
