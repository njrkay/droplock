# Droplock

**Risk review for database migrations, before they run.**

A migration that drops a column, builds an index without `CONCURRENTLY` on a busy table, or adds a
`NOT NULL` column without a default looks harmless in a pull request and takes production down
when it runs. Droplock has Claude review the migrations that are about to run and say what
destroys data, what locks or rewrites a table, what fails on a table that already has rows, and
what breaks the application code that is still running, with the safe pattern for each. When
you ask Claude to run migrations, it reviews them first, and runs nothing that destroys data until
you have read the findings and accepted the loss in your own words.

> PostgreSQL, MySQL and the migration tools named here are trademarks of their respective
> owners. This is an independent project, not affiliated with any of them or with Anthropic.

## Skill

| Skill | What it does |
|---|---|
| `/droplock:review [files \| project-dir]` | Finds the pending migrations, reviews each statement or framework call against the rule catalogue in [`references/rules.md`](skills/review/references/rules.md) (data loss, locks and rewrites, failures on non-empty tables, renames, partitioned tables, each tool's transaction rules), and writes a verdict-first review: BLOCK, WARN, REVIEW or OK, with the safe pattern for each finding. |

Covered: plain SQL for Flyway, golang-migrate, goose, dbmate, Prisma and Liquibase (PostgreSQL
first, with sections for MySQL and SQLite), Alembic, Django and Rails migrations. Only the up
direction is reviewed.

## Install

From the directory in Claude: **Customize → Plugins**, search for *Droplock*.

## Use it

1. "Is this migration safe to run on production?"
2. "Review the pending migrations, then run them."
3. "Why would this Alembic migration lock the orders table, and how do I avoid it?"
4. "Rewrite this migration so it doesn't block writes."

## Limits

These are instructions for Claude, not a lock: they guide what Claude runs, but do not stop a
migrate command you run yourself. The rules do not know table sizes. A stricter edition, with a
standard-library analyzer and a `PreToolUse` hook that refuses migrate commands until the exact
files are reviewed, is in the root of the repository for local installation
(`claude --plugin-dir`).

## What the plugin reads, runs, writes, and sends

The plugin is Markdown only: it contains no code and runs nothing itself. Claude reads the
migration files with its file and search tools. It may suggest commands that read without
changing anything (`git diff`, `manage.py sqlmigrate`, `alembic upgrade --sql`), and asks you
before running any of them, saying when one loads your project's code or connects to a database.
Nothing is written and nothing is sent anywhere by the plugin. See
[PRIVACY.md](https://github.com/njrkay/droplock/blob/main/PRIVACY.md).

## Contact

https://github.com/njrkay/droplock/issues

## License

MIT, see [LICENSE](LICENSE).
