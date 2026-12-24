# Security

## Reporting a problem

Use GitHub's private vulnerability reporting: the **Security** tab of this repository, then **Report a
vulnerability**. Please do not open a public issue for it. Only the latest version gets fixes.

What counts: a log file that runs code, writes a file or controls your terminal, and values from your SQL
that appear in the report.

## What to know

- It reads the files you name. It writes nothing and uses no network.
- A log of every statement can hold passwords and personal data. Keep it as safe as the database and delete
  it when you are done.
- The report has user, database, table and column names. Values are removed with simple rules, so look
  before you share it.
