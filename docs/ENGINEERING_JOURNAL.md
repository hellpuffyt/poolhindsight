# Engineering journal

Decisions, evidence and rejected approaches for version 0.1.0, 24 December 2026.

## 1. Is there a need, and room for this tool?

- A GitHub search for issues with the text "remaining connection slots are reserved" found 910 on this day.
  That is Postgres saying that it has run out of connections.
- In [dagster #20325](https://github.com/dagster-io/dagster/issues/20325), raising the limit from 100 to
  1000 did not help. HikariCP's
  [sizing guide](https://github.com/brettwooldridge/HikariCP/wiki/About-Pool-Sizing) gives a formula and
  then says to test sizes around it.
- 21 GitHub searches and three web searches for pool simulators, advisors and log replay found no tool that
  replays a log against pool sizes. The nearest is poolsim, a much broader simulator. Its README lists
  Prometheus, OpenTelemetry and PgBouncer counters as input, no statement log.
- The name `poolhindsight` was free on GitHub, npm, PyPI and crates.io.

Nobody was found asking for exactly this tool. The need for a good pool size is well documented, the wish
for a replay is not.

## 2. The hard part first

Can a log tell when a connection was busy? A throwaway script sent 15 kinds of transactions to Postgres
17.11 and printed the csvlog. Part of it, with session line, tag, virtual transaction ID and message:

```text
 9 SELECT 0/6 duration: 0.002 ms  execute <unnamed>: select $1::int
10 PARSE  0/7 duration: 0.011 ms  parse <unnamed>: select $1::int
28 SELECT 0/12 duration: 0.025 ms  statement: begin; select 19
29 COMMIT 0/13 duration: 0.025 ms  statement: commit and chain
30 SELECT 0/13 duration: 0.035 ms  statement: select 20
31 ROLLBACK 0/0 duration: 0.015 ms  statement: rollback
```

- The first plan was to look for `BEGIN` and `COMMIT` in the SQL. Lines 28 and 29 break it. The transaction
  number gets both right.
- A number that is not 0 does not always mean an open transaction: line 9 is an autocommit query of the
  extended protocol. Only `BEGIN`, or a simple statement with a number, shows that it stays open.
- The numbers have no holes when everything is logged. So a hole shows that something is missing. `VACUUM`
  used four numbers, so jumps after such commands are ignored.

Later the same reading was right for psycopg 3, psycopg2, asyncpg, pg8000 and the three protocols of
pgbench, on Postgres 17.11 (macOS) and 16 (Alpine Linux).

## 3. Mistakes found on the way

- One session seemed to have 5 transactions open at once. Log times are cut to whole milliseconds, so several
  short transactions got the same end. A session now never overlaps itself.
- A log cut off inside its last line passed, because the rest still had 24 columns, as in Postgres 13. A file
  must now end with a line break.
- The first README switched logging on and used the current file. Its older part, with slow statements only,
  would have hidden waits. The steps now start a new file, and a changed setting inside a log is refused.
- With `log_statement = all`, a pause was blamed on `BEGIN -> BEGIN`: the lines of `parse` and `bind` have no
  text there. They now say `(PARSE)`.

## 4. The replay

First come first served, one transaction at a time for each session. Checks:

- Small cases worked out by hand.
- 200,000 random arrivals against the Erlang C formula, for 1, 3 and 8 connections. The share that waits is
  within 3%, the mean wait within 6%.
- The search for the smallest pool gives the same answer as trying every size, in 200 random cases.

There are two ways a session can react to a wait. A web server gets the next request when it comes. A
batch worker starts its next job when the last one is done. The first is the default, because its waits are
longer, and `--keep-gaps` is the second.

## 5. Forecast against a real PgBouncer

`bench/run.sh` uses 32 sessions and about 40 transactions a second for 15 seconds. Each has two `pg_sleep`
queries, and half of them pause in between. The measured wait is how long `BEGIN` took. Each size ran three
times. The results are in `bench/results.json`, and the README has the table.

- Web requests: the forecast mean was 673, 401 and 99 ms for 6, 8 and 10 connections. Measured: 694 to 707,
  421 to 428, and 94 to 132 ms.
- Workers: 77, 12.3 and 0.7 ms. Measured: 92 to 96, 9.3 to 12.0, and 2.2 to 5.1 ms. The last one is too low by a
  factor of 3 to 7. The cause was not examined.
- Hot row: this run was meant to fail, and did. The forecast was 3,430, 2,320 and 1,670 ms, the measured mean
  1,023 to 1,042, 838 to 844, and 728 to 773 ms.

The recorded log is not a copy of the measured run: both have the noise of a shared machine.

## 6. Speed

A generated log of 157,484 statements (24 MB) took 7 seconds and 120 MB of memory on an Apple laptop that was busy
with other work.

Then the tool stopped keeping whole messages. 394,032 statements (81 MB) took 201 MB of memory instead of 308.

## 7. After an independent review

A reviewer tried to break the first version. It was right on complete logs of successful work, but too sure of
itself elsewhere. Each finding became a test that failed first, in `tests/test_doubt.py`.

- 200 statements cancelled after 5 seconds counted as 0 seconds, and the answer was a pool of 1. The first
  fix gave no size above 1% of such failures, which was wrong too. See section 8.
- 10 connections that were busy before the recording began or after it ended were not seen. The log cannot show most of
  them. The recording steps now have a query for it, and every report says it.
- The forecast error was in the README and not in the report. The reviewer drew sizes from random load like
  the example and tested them on a new sample. The target was missed in 22 of 40 cases after 12 seconds of
  recording, 15 of 40 after 60, and 1 of 6 after 600. So the report always ends with a warning, and calls less than 10
  minutes or 1,000 transactions short. At 1,000, the p99 still rests on 10 transactions.
- `log_duration = on` alone gave "0% idle", half of the statements sampled passed, a pool without durations gave exit
  code 0, and a crafted time zone reached the terminal. All fixed.

The `live` job in CI records new logs on a shared runner. Under heavy load on a laptop, 7 of 80 tests failed there, all on
upper time limits or on extra pauses. That job alone sets `TIMING_SLACK=10`, which loosens those limits. The logs in the
repository keep the strict ones. On another set of new logs, 80 of 80 passed with it and 78 without, at a load of about
60 on 10 cores. The job itself has not run on GitHub yet.

The recorder left its server running when it was interrupted. It now stops it.

## 8. After the second review

The 1% limit looked only at the failures' own waits. But a failure holds a connection while it runs, and everybody
else waits. In a log of 12 minutes with 60 queries a second, the reviewer had 0.2% cancelled after 30 seconds. The tool
named a pool of 2, and 11 were needed.

Two fixes were on the table. One refuses certain error codes, such as a timeout or a deadlock. It is smaller but not
safe: any error can come at the end of a long statement, for example a serialization failure, a lost connection or a
division by zero. So the other one was built. Failures count for the longest time that the log allows, back to the
last statement of the session.

- In our copy of that case, quick failures give a pool of 1 and long ones 10 (0.2%) or 25 (0.9%). No size is named.
- Ordinary quick errors, 0.2% or 1% of the same load, move the answer by one or two connections. The larger size
  is named, with a note. Refusing on any change would have blocked an answer at 0.05%.
- In 300 random cases with the real start anywhere in the possible time, the named size always met its target.
- A statement that ended with its connection was not counted at all. It is now. `tests/logs/terminated.csv` is a real one.
- A block that opened and failed in one string lost the time to its `ROLLBACK`. That is fixed too.

The forecasts in section 5 still hold: the three workloads were recorded again, and the first version and this one gave
the same p99 for every pool size. PgBouncer was not measured again.

## 9. Left out

Live connections to a server, plain-text and JSON logs, MySQL, session pooling, changing settings, and any
model of how queries speed up or slow down with fewer connections.
