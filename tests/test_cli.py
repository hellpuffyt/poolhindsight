import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

LOGS = Path(__file__).parent / "logs"
SLACK = float(os.environ.get("TIMING_SLACK", 1))


def run(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "poolhindsight", *map(str, args)], capture_output=True, text=True
    )


def test_three_overlapping_transactions():
    """Three transactions of 0.3 s, 0.1 s apart: the waits follow from arithmetic."""
    result = run(LOGS / "overlap.csv", "--json")
    assert result.returncode == 0
    (pool,) = json.loads(result.stdout)["pools"]
    assert (pool["transactions"], pool["peak"], pool["smallest"]) == (3, 3, 3)
    assert [row["size"] for row in pool["sizes"]] == [1, 2, 3]
    assert [row["max_ms"] for row in pool["sizes"]] == pytest.approx([400, 100, 0], abs=25 * SLACK)
    assert pool["idle_share"] < 0.1


def test_text_report():
    result = run(LOGS / "simple.csv", "--p99", "10")
    assert result.returncode == 0 and result.stderr == ""
    assert "20 transactions from 4 sessions" in result.stdout
    assert "smallest with p99 up to 10 ms" in result.stdout
    assert "-> SELECT ?" in result.stdout


def test_values_are_not_printed():
    result = run(LOGS / "kinds.csv", "--gaps", "99", "--allow-incomplete")
    assert "secret" not in result.stdout and "UPDATE t SET v = v + ?" in result.stdout
    assert "1 transaction failed" in result.stdout


@pytest.mark.parametrize("name", ["slow-only", "slow-only-overlap", "switched-on-later", "half-sampled"])
def test_an_incomplete_log_gets_no_answer(name):
    result = run(LOGS / f"{name}.csv")
    assert result.returncode == 2
    assert "smallest" not in result.stdout
    assert "log_min_duration_statement = 0" in result.stderr


def test_an_incomplete_log_on_request_says_so():
    result = run(LOGS / "half-sampled.csv", "--allow-incomplete")
    assert result.returncode == 0 and "not in the log" in result.stdout
    result = run(LOGS / "half-sampled.csv", "--json")
    assert result.returncode == 2 and json.loads(result.stdout)["incomplete"].keys() == {"app@postgres"}


def test_one_incomplete_pool_does_not_hide_the_others():
    result = run(LOGS / "refused.csv", LOGS / "half-sampled.csv")
    assert result.returncode == 2
    assert "web@postgres: 21 transactions" in result.stdout and "refused 3 connections" in result.stdout
    assert "app@postgres" in result.stderr and "app@postgres" not in result.stdout


@pytest.mark.parametrize(
    "args", [["missing.csv"], [LOGS / "simple.csv", "--pool", "a@b"], [LOGS / "simple.csv", "--sizes", "0"]]
)
def test_bad_arguments(args):
    result = run(*args)
    assert result.returncode == 2 and result.stderr and not result.stdout and "Traceback" not in result.stderr
