# Changelog

## 0.1.0 (unreleased)

First version.

- Rebuilds transactions from Postgres csvlog files and replays them against pools of any size.
- Finds the smallest pool that meets a p99 wait.
- Lists the pauses inside transactions, with the pool size without each.
- Refuses incomplete, damaged and unknown logs, and logs with many failures of unknown length.
- Ends every report with what the answer is worth.
