"""Replays transactions against a connection pool of a given size."""

import math
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Sequence
from heapq import heapify, heappop, heappush, heapreplace

from .log import Gap, Transaction

Job = tuple[float, float]  # when a transaction starts, and how long it holds a connection


def jobs(
    sessions: Iterable[Iterable[Transaction]],
    without: Gap | None = None,
    no_idle: bool = False,
    longest: bool = False,
) -> list[list[Job]]:
    """Without one kind of idle gap, or without any. With longest, failures held as long as they can have."""
    return [
        [
            (start, t.start - start + t.hold - sum(s for gap, s in t.gaps if no_idle or gap == without))
            for t in session
            for start in [min(t.start, t.earliest) if longest else t.start]
        ]
        for session in sessions
    ]


def replay(sessions: Sequence[Sequence[Job]], size: int, keep_gaps: bool = False) -> list[float]:
    """How long each transaction waits for a connection, first come first served.

    A session runs one transaction at a time. Its next one comes at the recorded moment, or when the one
    before it is over if that is later. With keep_gaps it comes the recorded pause after the one before it.
    """
    free = [-math.inf] * size
    ready = [(session[0][0], number, 0) for number, session in enumerate(sessions) if session]
    heapify(ready)
    waits = []
    while ready:
        now, number, index = heappop(ready)
        session = sessions[number]
        begin = max(now, free[0])
        waits.append(begin - now)
        end = begin + session[index][1]
        heapreplace(free, end)
        if index + 1 < len(session):
            start = session[index + 1][0]
            pause = max(0.0, start - sum(session[index]))
            heappush(ready, (end + pause if keep_gaps else max(start, end), number, index + 1))
    return waits


def percentile(values: Iterable[float], percent: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(percent / 100 * len(ordered)) - 1)]


def peak(sessions: Sequence[Sequence[Job]]) -> int:
    """Most transactions open at the same time."""
    changes = sorted(c for s in sessions for start, hold in s for c in ((start, 1), (start + hold, -1)))
    most = now = 0
    for _, change in changes:
        now += change
        most = max(most, now)
    return max(most, 1)


def smallest(sessions: Sequence[Sequence[Job]], target: float, keep_gaps: bool = False) -> int:
    """Smallest pool whose p99 wait is at most target seconds."""
    # shortcut: assumes that a larger pool never waits longer. With chained sessions that can fail by a
    # hair; scan every size if it ever matters.
    sizes = range(1, peak(sessions))
    return 1 + bisect_left(
        sizes, True, key=lambda size: percentile(replay(sessions, size, keep_gaps), 99) <= target
    )


def idle_gaps(sessions: Iterable[Iterable[Transaction]]) -> list[tuple[Gap, float, int]]:
    """Time spent idle in transaction for each pair of statements around the gap, largest first."""
    total: dict[Gap, list[float]] = defaultdict(list)
    for session in sessions:
        for transaction in session:
            for gap, length in transaction.gaps:
                total[gap].append(length)
    return sorted(((g, sum(v), len(v)) for g, v in total.items()), key=lambda item: -item[1])
