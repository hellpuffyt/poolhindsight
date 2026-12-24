# How the log is read

The input is one or more csvlog files of Postgres 13 or later. Anything else is refused.

## Where a transaction starts and ends

The column `virtual_transaction_id` looks like `5/38`. The number after the slash counts the transactions
of one backend. In a line that Postgres writes when a statement is done, it is the number of the
transaction that is still open, or 0.

| Lines of one session | Meaning |
|---|---|
| Statement with 0, nothing open | A transaction of one statement. It holds a connection for its duration. |
| `BEGIN` or a simple statement with 38 | Transaction 38 stays open until the client sends something else. |
| More lines with 38 | The same transaction. |
| Then a line with 0, or with 39 | That statement ended it, for example `COMMIT`, `ROLLBACK` or `COMMIT AND CHAIN`. |
| `parse`, `bind`, `execute` with 38, and no `BEGIN` | A transaction of one request, over with its last line. |

So the SQL text is not parsed, and strings with several statements work.

A transaction still open when the connection closes ends there if `log_disconnections` is on. Otherwise it
counts as open to the last line of the log, and the report says so.

## Times

A line is written at the end of a statement. Its start is that time minus the duration. Log times are cut to
whole milliseconds, so pauses are exact to about 1 ms. Pauses that add up to less than 1% of the held time
are not listed.

A pause is the time between the end of one statement and the start of the next in one transaction. The time
before a failed statement is held, but not called idle: Postgres does not log how long the statement ran.

For one-request transactions of the extended protocol, the commit itself comes after the last log line. Its
time is missing, so writes that wait for a slow disk hold a connection a little longer than shown.

## When it refuses

- A pool's shortest statement took 1 ms or more. The smallest threshold that
  `log_min_duration_statement` can have, apart from 0, is 1 ms. A log of slow statements only looks like this.
- More transactions than 5% of those logged are missing, going by the counter. `VACUUM`, `CREATE INDEX`,
  `CALL` and a few others use several numbers, so a jump after them is ignored.
- `log_min_duration_statement` changed inside the log. The part before or after can lack statements.
- More than 1% of the transactions failed with an unknown duration. Such a failure is a statement outside a
  transaction block that did not log a `parse` or `bind` line first. A failure inside a block counts from its
  `BEGIN`. More than 1% of unknown holds could hide the p99.
- A `BEGIN` comes while the transaction before it is still open. Its `COMMIT` is missing, so the log is a sample.
- Lines are missing inside a session, going by `session_line_num`.
- A file is cut off, damaged, given twice, not a csvlog, or its time zone changes.

`--allow-incomplete` turns all but the last into notes, and shows the waits without a smallest size. A real workload of slow queries only, all sent
without `BEGIN`, needs it.

## What it only notes

- A clock that goes back inside a session. The times around that moment are wrong.
- A recording under 10 minutes or 1,000 transactions.
- Transactions that never ended, and up to 1% of failures.

## Not handled

- A string such as `BEGIN; SELECT 1/0` opens a block and fails. The time to the `ROLLBACK` is lost, and the
  transaction counts as a failure of unknown length.
- A comment inside a comment, or a value without quotes other than a number or in `SET`, may be cut badly or
  shown.

## Not counted

- Background workers and replication connections.
- `auto_explain` lines, which repeat a duration.

## JSON

`pools[]` has `pool`, `transactions`, `sessions`, `seconds`, `peak`, `average` (open at once), `idle_share`,
`smallest`, `smallest_without_idle`, `sizes[]`, `idle_gaps[]`, `failed_statements`,
`unfinished_transactions`, `unlogged_transactions`, `clock_steps_back`, `short_recording` and `problems[]`.
`smallest`, `smallest_without_idle` and `smallest_without` are `null` if there are `problems`. `caveat` is the text
that ends every report. Waits end in `_ms`. A pool without an
answer is under `incomplete` with the reasons, and pools without any duration are in `no_durations`.
