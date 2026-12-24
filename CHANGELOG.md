# Changelog

## 0.1.0 (24 December 2026)

First version.

- Rebuilds transactions from Postgres csvlog files and replays them against pools of any size.
- Finds the smallest pool that meets a p99 wait.
- Lists the pauses inside transactions, with the pool size without each.
- Refuses incomplete, damaged and unknown logs, and logs where failures could change the answer a lot.
- Counts failures of unknown length for as long as they can have run.
- Ends every report with what the answer is worth.
