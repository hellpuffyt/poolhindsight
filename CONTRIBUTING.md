# Contributing

A useful bug report has the output of `poolhindsight --json`, your Postgres version, the driver, and a few log
lines that show the problem. Logs hold your data: replace names and values first.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
ruff check . && ruff format --check .
mypy
pytest
```

- A change to how the log is read needs a line in a real log that shows it. See `tools/record_logs.py`.
- A change to the replay needs a case worked out by hand, or `bench/run.sh` against a real PgBouncer.
- If the log cannot answer, the tool says so. It does not guess.
- It uses the Python standard library only.
