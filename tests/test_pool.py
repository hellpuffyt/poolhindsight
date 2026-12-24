import math
import random

import pytest

from poolhindsight.log import Transaction
from poolhindsight.pool import idle_gaps, jobs, peak, percentile, replay, smallest


def test_worked_out_by_hand():
    three = [[(0.0, 3.0)], [(1.0, 3.0)], [(2.0, 3.0)]]
    assert replay(three, 1) == [0, 2, 4]
    assert replay(three, 2) == [0, 0, 1]
    assert replay(three, 3) == [0, 0, 0]
    assert peak(three) == 3
    assert smallest(three, 0) == 3
    assert smallest(three, 1) == 2


def test_a_delayed_session():
    # B waits 4 s for A. Its next transaction was due at 6: at once when B is late, or 4 s after the first.
    sessions = [[(0.0, 5.0)], [(1.0, 1.0), (3.0, 1.0)], [(6.5, 2.0)]]
    assert replay(sessions, 1) == [0, 4, 0, 0.5]  # B ends at 6, next at once, C waits from 6.5 to 7
    assert replay(sessions, 1, keep_gaps=True) == [0, 4, 0, 1.5]  # C first, next is due at 7 and waits to 8.5


def test_back_to_back_is_not_an_overlap():
    assert peak([[(0.0, 1.0), (1.0, 1.0)]]) == 1


def test_first_come_first_served():
    # The long one asked first, so the short one waits behind it.
    assert replay([[(0.0, 1.0)], [(0.1, 5.0)], [(0.2, 0.1)]], 1) == pytest.approx([0, 0.9, 5.8])


@pytest.mark.parametrize(("servers", "load"), [(1, 0.5), (3, 2.0), (8, 6.0)])
def test_against_the_erlang_c_formula(servers, load):
    """Independent arrivals and exponential holds have a known chance of waiting and a known mean wait."""
    rng = random.Random(1)
    clock, sessions = 0.0, []
    for _ in range(200_000):
        clock += rng.expovariate(load)
        sessions.append([(clock, rng.expovariate(1))])
    waits = replay(sessions, servers)
    top = load**servers / math.factorial(servers) * servers / (servers - load)
    chance = top / (sum(load**k / math.factorial(k) for k in range(servers)) + top)
    assert sum(w > 0 for w in waits) / len(waits) == pytest.approx(chance, rel=0.03)
    assert sum(waits) / len(waits) == pytest.approx(chance / (servers - load), rel=0.06)


@pytest.mark.parametrize("keep_gaps", [False, True])
def test_smallest_agrees_with_trying_every_size(keep_gaps):
    rng = random.Random(2)
    for _ in range(100):
        sessions = [
            [(start, rng.expovariate(2)) for start in sorted(rng.uniform(0, 20) for _ in range(8))]
            for _ in range(10)
        ]
        # A session cannot overlap itself.
        for session in sessions:
            for i in range(1, len(session)):
                session[i] = (max(session[i][0], sum(session[i - 1])), session[i][1])
        good = [
            size
            for size in range(1, peak(sessions) + 1)
            if percentile(replay(sessions, size, keep_gaps), 99) <= 0.2
        ]
        assert smallest(sessions, 0.2, keep_gaps) == good[0]
        assert percentile(replay(sessions, peak(sessions), keep_gaps), 100) == pytest.approx(0, abs=1e-9)


def test_removing_an_idle_gap():
    first = Transaction(0.0, 10.0, gaps=[(("a", "b"), 6.0), (("b", "c"), 1.0)])
    second = Transaction(5.0, 6.0, gaps=[(("a", "b"), 0.5)])
    sessions = [[first], [second]]
    assert idle_gaps(sessions) == [(("a", "b"), 6.5, 2), (("b", "c"), 1.0, 1)]
    assert jobs(sessions, ("a", "b")) == [[(0.0, 4.0)], [(5.0, 0.5)]]
    assert jobs(sessions, no_idle=True) == [[(0.0, 3.0)], [(5.0, 0.5)]]
    assert smallest(jobs(sessions), 0) == 2
    assert smallest(jobs(sessions, ("a", "b")), 0) == 1


def test_the_named_size_is_enough_wherever_a_failure_really_began():
    """The truth is anywhere between at once and the whole time since the line before."""
    rng = random.Random(4)
    missed = 0
    for _ in range(300):
        cautious, truth = [], []
        for _ in range(12):
            clock, a, b = rng.uniform(0, 5), [], []
            while clock < 60:
                gap, hold = rng.expovariate(1), rng.expovariate(5)
                if rng.random() < 0.05:
                    a.append((clock, gap + hold))
                    real = rng.uniform(0, gap + hold)
                    b.append((clock + gap + hold - real, real))
                else:
                    a.append((clock + gap, hold))
                    b.append((clock + gap, hold))
                clock += gap + hold
            cautious.append(a)
            truth.append(b)
        missed += percentile(replay(truth, smallest(cautious, 0.05)), 99) > 0.05
    assert missed == 0


def test_percentile_is_the_nearest_rank():
    values = [float(n) for n in range(1, 101)]
    assert (percentile(values, 99), percentile(values, 95), percentile([5.0], 99)) == (99, 95, 5)
