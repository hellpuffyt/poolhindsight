# poolhindsight

Your Postgres connection pool size is a guess, and nobody knows what a smaller one would have cost.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/report-dark.png">
  <img src="docs/images/report-light.png" width="822" alt="poolhindsight examples/checkout.csv prints: 475 transactions from 17 sessions, 11 open at most, 98% of that time idle in transaction. A pool of 5 has a p99 wait of 288 ms, 8 has 47 ms, and 9 is the smallest with p99 up to 10 ms. Without the pause between SELECT FOR UPDATE and UPDATE orders, a pool of 2 would do. It ends with: this is a lower limit from one recording, not a setting.">
</picture>

poolhindsight reads a Postgres log, rebuilds every transaction in it and replays them against smaller
pools. It shows how long each would have waited for a connection, and which pauses inside transactions
cost you the most connections. In the picture, an app calls a payment service while a transaction is
open. That one pause is the difference between a pool of 9 and a pool of 2.

It only reads log files. It never connects to a database. If you have metrics and no log, use
[poolsim](https://github.com/gregorian-09/poolsim).

## Install

You need Python 3.10 or later on macOS or Linux. There are no other dependencies. The package is not on PyPI.

```sh
git clone https://github.com/hellpuffyt/poolhindsight.git
cd poolhindsight
python3 -m venv .venv
. .venv/bin/activate
pip install .
```

## 60-second example

The repository has a log of a small made-up shop, recorded on a real Postgres:

```sh
poolhindsight examples/checkout.csv
```

## Record your own server

You need Postgres 13 or later with `logging_collector = on`. Changing that one needs a restart.

**Logging every statement costs speed and can fill the disk, and the log then holds your data, passwords
included.** Try it on a test system first, watch the free space, and delete the log when you are done.

First check that nothing hides lines:

```sql
SHOW log_min_messages;                                -- must not be log, fatal or panic
SELECT r.rolname, d.datname, s.setconfig              -- must show no log_ settings
FROM pg_db_role_setting s
LEFT JOIN pg_roles r ON r.oid = s.setrole
LEFT JOIN pg_database d ON d.oid = s.setdatabase;
```

With `log_min_messages` at `log`, `fatal` or `panic`, Postgres hides errors but still logs durations, so timeouts
vanish without a trace. An app can also change these settings for its own session, which this query does not show.

Write down your old settings, then log every statement during a busy time, for 10 minutes or more:

```sql
ALTER SYSTEM SET log_destination = 'csvlog';
ALTER SYSTEM SET log_filename = 'postgresql-%Y-%m-%d_%H%M%S.log';  -- a new name for each file
ALTER SYSTEM SET log_min_duration_statement = 0;      -- every statement with its duration
ALTER SYSTEM SET log_disconnections = on;             -- shows when an abandoned transaction ended
SELECT pg_reload_conf();
SELECT pg_sleep(1);
SELECT pg_rotate_logfile();                           -- start a new file, so that it is complete
```

Run this query now, and again just before you stop:

```sql
SELECT pid, usename, datname, state, now() - xact_start AS open_for, left(query, 60) AS query
FROM pg_stat_activity
WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
  AND xact_start < now() - interval '1 second';
```

Each row is a transaction that the log shows only in part or not at all. It holds a connection, so add
it to the answer for its user and database, or record again when there is none. One that you see both times
counts once.

To stop, run `SELECT pg_rotate_logfile();` again, and only then put your old settings back. Give the tool the
`.csv` files from between the two rotations, in any order.

| Option | Meaning |
|---|---|
| `--p99 MS` | The wait you accept for 99% of transactions. The default is 10. |
| `--sizes 5,10,20` | Show these pool sizes. The smallest one that is enough is still named below the table. |
| `--pool USER@DB` | Only this user and database. Each pair is a pool of its own, as in PgBouncer. |
| `--gaps N` | How many pauses to list. The default is 3. |
| `--keep-gaps` | For batch workers: a delayed transaction also delays the next one of its session. |
| `--allow-incomplete` | Show the waits even if the log leaves things out, but no smallest size. |
| `--json` | One JSON object. |

| Exit code | Meaning |
|---|---|
| 0 | Every pool got an answer. |
| 2 | At least one did not: the log is incomplete, damaged, in another format, or has no durations for that pool. |

It refuses a log that clearly lacks statements, or has failures that could change the answer a lot, because a pool
size would look too good. If up to 5% of the transactions are missing, it does answer, with a note: if those were long,
the pool must be much larger.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/refusal-dark.png">
  <img src="docs/images/refusal-light.png" width="797" alt="poolhindsight on a log with slow statements only prints: the log is incomplete, so any pool size would look too good. The shortest statement in the log took 300.889 ms. Fast ones seem to be left out. Fix this and record again. Exit code 2.">
</picture>

## How it works

Postgres numbers the transactions of each connection and writes that number on every csvlog line.
poolhindsight uses it to see where a transaction starts and ends, for every driver and without reading
your SQL. The same number shows when transactions are missing from the log.

A transaction holds one connection from its first statement to its last, pauses included. The replay
hands out N connections, first come first served. This is what PgBouncer does with
`pool_mode = transaction`. A pause is idle time between two statements of one transaction. To find what
it costs, the replay runs again without it.

Simple rules remove values and comments from the SQL in the report. They can miss something, so look before
you share it. [docs/log.md](docs/log.md) has the exact rules.

## Is the forecast right?

[bench/run.sh](bench/run.sh) records a workload on Postgres 17.11, makes the forecast, and then runs the same
workload through a real PgBouncer 1.25.1, three times for each pool size. Waits in milliseconds:

| Workload | Pool | Mean, forecast | Mean, measured | p99, forecast | p99, measured |
|---|---|---|---|---|---|
| Web requests | 6 | 673 | 694 to 707 | 1,310 | 1,352 to 1,480 |
| Web requests | 8 | 401 | 421 to 428 | 816 | 804 to 858 |
| Web requests | 10 | 99 | 94 to 132 | 473 | 426 to 527 |
| Batch workers, `--keep-gaps` | 6 | 77 | 92 to 96 | 490 | 405 to 483 |
| Batch workers, `--keep-gaps` | 8 | 12 | 9 to 12 | 147 | 138 to 174 |
| Batch workers, `--keep-gaps` | 10 | 1 | 2 to 5 | 37 | 69 to 90 |
| Web requests, a quarter lock the same row | 6 | 3,430 | 1,023 to 1,042 | 7,835 | 1,803 to 1,941 |
| Web requests, a quarter lock the same row | 8 | 2,320 | 838 to 844 | 6,538 | 1,660 to 2,037 |
| Web requests, a quarter lock the same row | 10 | 1,670 | 728 to 773 | 3,997 | 1,768 to 2,168 |

- **Without shared locks it was close.** Large waits were within the spread of the runs or near it. Small ones
  can come out too low: for the workers with a pool of 10, p99 was 37 ms in the forecast and 69 to 90 ms in reality. So do
  not pick the smallest size with nothing to spare. The report says this too.
- **With a row that everybody wants it was far too high**, 2 to 4 times. In the recording, transactions queued
  for the row while holding a connection. With a smaller pool they queue outside instead.

These are made-up workloads of 15 seconds on one laptop.

## What it does not do

- **It does not know how fast your queries would be with a smaller pool.** It keeps the recorded times.
  Less competition for processors and locks often makes queries faster, so real waits can be shorter.
- **It cannot see what never reached the log.** If your app already has a pool, its sessions are the
  connections of that pool, and requests that queued in the app are missing. Connections that Postgres refused
  are counted, but their work is unknown.
- **It cannot prove that a log is complete.** It catches a duration threshold and often catches sampling. A
  sampled log that has only autocommit statements of the simple protocol looks complete. So does a log
  without errors because of `log_min_messages`, or one where a role or database has its own settings.
- **It is about transaction pooling.** An app pool often holds a connection for a whole request, which
  is longer. Features that need a session, such as `LISTEN` or temporary tables, are not checked.
- **It cannot see transactions that were open before the log began or still ran when it ended.** Ten busy
  connections can look like one. The query above finds them.
- **One recording is one sample.** The next hour differs, and a size chosen on a few minutes often misses its
  target on the next few. The p99 covers the whole log, so a short burst can hide in it: look at the
  longest wait, and record the burst by itself.
- **Failed statements have no duration in the log.** Outside a transaction block, it counts each one as long as it
  can have been: back to the line before in its session. If quick failures would give a far smaller pool than long
  ones, it names no size and shows both.
- **It needs memory for each statement**, not for its text. 394,032 statements in transactions of four took
  201 MB, and 400,000 single ones took 372 MB. Expect 0.5 to 1 GB for a million.

## Comparison with neighbours

Checked on 24 December 2026.

| Tool | What it does | Difference |
|---|---|---|
| [poolsim](https://github.com/gregorian-09/poolsim) | Recommends pool sizes by simulation from metrics such as request rate and p95 | Much broader, and needs no statement log. It works from summary numbers, so bursts and pauses inside transactions have to be described to it. |
| [pgreplay](https://github.com/laurenz/pgreplay) | Runs a Postgres log again on a real server | Measures the server. It does not try pool sizes. |
| [pgBadger](https://github.com/darold/pgbadger) | Reports on queries, sessions and locks in a log | Shows what happened, with no "what if". |
| [PgBouncer](https://www.pgbouncer.org/) `SHOW POOLS` | Shows clients waiting right now | Exact, for the one size you run. |

If you already run PgBouncer, changing `default_pool_size` and watching `maxwait` is the better test.

## Tests

```sh
pip install -e '.[dev]'
pytest
```

The logs in `tests/logs` were recorded on a real Postgres with
[tools/record_logs.py](tools/record_logs.py). The replay is also checked against the Erlang C formula of
queueing theory.

## Licence

[MIT](LICENSE)
